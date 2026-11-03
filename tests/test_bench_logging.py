"""旁路日志的并发完整性与故障隔离（R2）。

三条要求对应三个用例组：
1. 多线程 `note()` 跨 64 条刷盘边界，记录不丢、不重；
2. 写入与关闭交错，异常不外抛给调用方；
3. 写盘失败后：final 照常发布，同时 `bench.status()` 标出"证据不完整"。

全部用可控的阻塞/抛错替身，**不靠 sleep 等竞态**。
"""

from __future__ import annotations

import json
import threading
import types

import pytest

from echobridge import bench
from echobridge.config import AppConfig
from echobridge.engine import Engine

P1 = "啊，我们都知道就是说A股它有每年都有很多交易的机会。"
P2 = "啊，所以呢我们说呃这个呃A股3800左右呢，我们会呃看到一个比较好的监察机会。"


@pytest.fixture(autouse=True)
def _clean_bench():
    """每条用例前后都把旁路恢复成关闭态，避免污染其它测试。"""
    bench.close()
    yield
    bench.close()


def _read(path) -> list[dict]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


class _OnceBlockingFile:
    """第一次 write 卡住，直到测试放行；之后透传真文件。

    用它把"两个线程同时刷盘"变成**确定**的交错：
    旧实现没有锁，B 会在 A 卡住时把 A 尚未清空的缓冲再写一遍 → 重复；
    有锁的实现在这里表现为 B 阻塞。
    """

    def __init__(self, fh) -> None:
        self.fh = fh
        self.entered = threading.Event()
        self.gate = threading.Event()
        self._first = True

    def write(self, s: str) -> int:
        if self._first:
            self._first = False
            self.entered.set()
            assert self.gate.wait(5.0), "gate 没有放行"
        return self.fh.write(s)

    def flush(self):
        return self.fh.flush()

    def close(self):
        return self.fh.close()


# ------------------------------------------------------------------ 1. 并发完整
def test_two_writers_cross_flush_boundary_without_loss(tmp_path):
    """两个写线程同时跨 64 条刷盘边界；每条 id 恰好出现一次。

    这是**确定性**反例：让 A 卡在第一次刷盘的 `write` 上，此时 B 也到达刷盘点。
    旧实现（无锁）会把 A 未清空的缓冲再写一遍 → 同一批记录出现两次。
    """
    path = tmp_path / "log.jsonl"
    sess = bench.bind(path, probe="concurrency")
    stub = _OnceBlockingFile(sess._fh)
    sess._fh = stub
    per = 64

    def worker(tag: str) -> None:
        for i in range(per):
            bench.note("tick", rid=f"{tag}-{i}")

    ta = threading.Thread(target=worker, args=("a",))
    ta.start()
    assert stub.entered.wait(5.0), "A 没有走到刷盘"
    tb = threading.Thread(target=worker, args=("b",))
    tb.start()
    stub.gate.set()
    ta.join(5.0)
    tb.join(5.0)
    bench.close()

    ids = [r["rid"] for r in _read(path) if r.get("kind") == "tick"]
    assert len(ids) == 2 * per, f"条数不对：{len(ids)}"
    assert len(set(ids)) == 2 * per, "有记录重复"


def test_session_end_reports_total_not_pending(tmp_path):
    """`session_end.records` 是累计条数，不是刷盘后清零的 pending。"""
    path = tmp_path / "log.jsonl"
    bench.bind(path)
    for i in range(130):          # 跨两次刷盘
        bench.note("tick", rid=i)
    bench.close()
    end = [r for r in _read(path) if r.get("kind") == "session_end"]
    assert end and end[-1]["records"] == 131      # 130 条 + bind 自己写的 session


# ------------------------------------------------------------------ 2. 交错
class _BlockingFile:
    """可控阻塞的写入替身：第一次 write 会卡住，直到测试放行。"""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.gate = threading.Event()
        self.closed = False

    def write(self, s: str) -> int:
        self.entered.set()
        assert self.gate.wait(5.0), "gate 没有放行"
        return len(s)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


def test_write_and_close_interleave_without_exception(tmp_path):
    """写线程卡在刷盘上时，另一线程 close()；两边都不抛异常。"""
    path = tmp_path / "log.jsonl"
    sess = bench.bind(path)
    stub = _BlockingFile()
    sess._fh = stub
    out: dict = {}

    def writer() -> None:
        try:
            for i in range(200):       # 跨多次刷盘，close 可能落在任意一条之间
                bench.note("tick", rid=i)
            out["write"] = "ok"
        except BaseException as exc:   # noqa: BLE001 - 要捕获一切泄漏
            out["write"] = exc

    def closer() -> None:
        try:
            bench.close()
            out["close"] = "ok"
        except BaseException as exc:   # noqa: BLE001
            out["close"] = exc

    tw = threading.Thread(target=writer)
    tw.start()
    assert stub.entered.wait(5.0), "写线程没有走到刷盘"
    tc = threading.Thread(target=closer)
    tc.start()
    stub.gate.set()                   # 放行刷盘，close 随后拿到锁
    tw.join(5.0)
    tc.join(5.0)

    assert out.get("write") == "ok", out
    assert out.get("close") == "ok", out


# ------------------------------------------------------------------ 3. 故障隔离
class _BoomFile:
    def write(self, *_a, **_k):
        raise OSError("disk full")

    def flush(self):
        raise OSError("disk full")

    def close(self):
        raise OSError("disk full")


def test_write_failure_is_recorded_and_swallowed(tmp_path):
    """写盘失败：不抛给调用方，会话停用，原因留在 status 里。"""
    path = tmp_path / "log.jsonl"
    sess = bench.bind(path)
    sess._fh = _BoomFile()

    for i in range(70):               # 第 64 条必刷盘 → 必然失败
        bench.note("tick", rid=i)     # 不抛

    st = bench.status()
    assert st["ok"] is False
    assert "OSError" in st["error"] and "disk full" in st["error"]
    bench.close()                     # 关闭也不能抛
    assert bench.status()["ok"] is False      # 关掉之后仍然记得失败


def test_final_still_published_when_log_fails(tmp_path):
    """日志坏了，final 必须照常发布——旁路不能拖垮主链路。"""
    path = tmp_path / "log.jsonl"
    sess = bench.bind(path)
    sess._fh = _BoomFile()
    for i in range(70):
        bench.note("tick", rid=i)
    assert bench.status()["ok"] is False

    cfg = AppConfig()
    cfg.asr.provider = "aliyun"
    cfg.azure.language = "zh"
    cfg.mt.provider = "passthrough"
    cfg.mode = "interp"
    seen: list = []
    eng = Engine(cfg, seen.append)
    eng._rows = eng._new_rows()
    eng._dedupe_strip = True
    seg = types.SimpleNamespace(id=1, t_onset=0.0, t_last_audio=0.0, text="")
    eng._publish_final_phrases(seg, P1 + P2, 1.0, 1.0, False)

    finals = [e for e in seen if e.kind == "final"]
    assert len(finals) == 2, [e.text for e in finals]
    assert finals[-1].text.startswith("啊，所以呢")
    assert bench.status()["ok"] is False      # 证据仍被标记为不完整


def test_disabled_bench_does_not_touch_session():
    """关闭状态：note() 直接返回，不建会话、不取锁。"""
    assert bench.ENABLED is False
    bench.note("tick", rid=1)                  # 不抛、不产生会话
    st = bench.status()
    assert st["enabled"] is False and st["records"] == 0
