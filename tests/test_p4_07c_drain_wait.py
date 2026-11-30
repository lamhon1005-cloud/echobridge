"""P4-07-C：宿主停机等待的两个边界。

C 的目标是让宿主等到**本场**排空，或有界超时后明确结案。这里只测宿主侧的
`wait_drained` / `stop_and_wait`，不碰真实设备与网络。
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

from echobridge.config import AppConfig
from echobridge.drain import stop_and_wait, timeout_note
from echobridge.engine import Engine
from echobridge.usage import UsageTracker


class _StubAsr:
    name = "stub-asr"
    provides_translation = False

    def __init__(self) -> None:
        self.sink = None
        self.closed = 0

    def bind_final_sink(self, fn) -> None:
        self.sink = fn

    def close(self) -> None:
        self.closed += 1


class _BlockingCloseAsr(_StubAsr):
    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.gate = threading.Event()

    def close(self) -> None:
        self.entered.set()
        self.gate.wait(10.0)
        super().close()


class _FastMT:
    name = "fast-mt"
    supports_context = False
    glossary_mode = "none"

    def translate(self, text: str, context) -> str:
        return "T:" + text


def _bare_engine(tmp_path) -> tuple[Engine, list]:
    events: list = []
    cfg = AppConfig()
    cfg.mode = "interp"
    eng = Engine(cfg, events.append)
    eng._translate = True
    eng._provisional_on = True
    eng._mt = _FastMT()
    eng._usage = UsageTracker(path=tmp_path / "usage.json")
    eng._asr = _StubAsr()
    return eng, events


def test_wait_drained_does_not_misread_initial_complete(tmp_path) -> None:
    """运行中 `_stop_complete` 是 True（初值）；等待不能把它当成“已排空”。"""
    eng, _events = _bare_engine(tmp_path)
    eng.start(capture=False)
    try:
        assert eng.running and eng._stop_complete
        t0 = time.monotonic()
        # 还没人调 stop()：必须等到 deadline 后返回 False，不能立刻 True
        assert eng.wait_drained(t0 + 0.2) is False
        assert time.monotonic() - t0 >= 0.15
    finally:
        eng.stop()
        assert eng.wait_drained(time.monotonic() + 5.0) is True


def test_stop_and_wait_normal_path_is_true(tmp_path) -> None:
    """正常停止：预算内排空，结案账为 ok、队列为空。"""
    eng, _events = _bare_engine(tmp_path)
    eng.start(capture=False)
    res = stop_and_wait(eng, 5.0)
    assert res["drain_ok"] is True
    assert res["run"] == eng.run_no, "结案结果必须带场次号，宿主才能判能否复用"
    assert res["queued"] == 0 and res["queued_finals"] == 0
    assert res["budget_ms"] == 5000.0
    assert not eng.draining


def test_stop_and_wait_times_out_when_close_blocks(tmp_path) -> None:
    """`asr.close()` 超过预算：宿主按 deadline 返回 False，并报出待译条数。"""
    eng, events = _bare_engine(tmp_path)
    asr = _BlockingCloseAsr()
    eng._asr = asr
    eng.start(capture=False)

    t0 = time.monotonic()
    res = stop_and_wait(eng, 0.3)
    elapsed_ms = (time.monotonic() - t0) * 1000
    assert res["drain_ok"] is False
    assert 250 <= elapsed_ms <= 1500, f"应按 0.3s 预算返回，实际 {elapsed_ms:.0f}ms"
    assert "drain_timeout" in timeout_note(res)
    # 没停完：仍在排空、没有 stopped
    assert eng.draining
    assert not any(e.kind == "status" and e.text == "stopped" for e in events)

    asr.gate.set()
    assert eng.wait_drained(time.monotonic() + 5.0, run=eng.run_no) is True
    assert asr.closed == 1


def test_wait_drained_returns_true_after_new_run_started(tmp_path) -> None:
    """等的那一场已经结束、又开了新场：不该卡在新场里。"""
    eng, _events = _bare_engine(tmp_path)
    eng.start(capture=False)
    run1 = eng.run_no
    assert stop_and_wait(eng, 5.0)["drain_ok"] is True

    # 第二场也用替身：不能让它去加载真实的本地模型（隔离环境里会失败）
    eng._asr = _StubAsr()
    eng.start(capture=False)
    try:
        assert eng.run_no > run1
        assert eng.wait_drained(time.monotonic() + 0.2, run=run1) is True
    finally:
        eng.stop()
        assert eng.wait_drained(time.monotonic() + 5.0) is True


def test_bench_aborts_rounds_after_drain_timeout() -> None:
    """基准：`drain_ok=false` 的轮次必须中止后续轮次，不能连跑。"""
    import importlib.util

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "bench_e2e_for_test", root / "tools" / "bench_e2e.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    assert mod.should_abort_rounds({"drain_ok": False}) is True
    assert mod.should_abort_rounds({"drain_ok": True}) is False
    # 老摘要没有这个字段：按“没超时”处理，保持兼容
    assert mod.should_abort_rounds({}) is False

def _wait(pred, timeout: float = 4.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


def test_completion_after_deadline_is_not_reported_as_drained(tmp_path) -> None:
    """完成时刻晚于 deadline：即使之后才观察到“已完成”，也必须报 False。"""
    eng, _events = _bare_engine(tmp_path)
    asr = _BlockingCloseAsr()
    eng._asr = asr
    eng.start(capture=False)
    run = eng.run_no
    deadline = time.monotonic() + 0.3

    threading.Thread(target=eng.stop, kwargs={"run": run}, daemon=True).start()
    assert asr.entered.wait(3.0), "应进入 close()"
    time.sleep(0.35)          # 保证完成时刻晚于 deadline
    asr.gate.set()
    assert _wait(lambda: not eng.draining, 5.0), "close 释放后应完成收尾"

    # 此刻“已经完成”，但完成时刻在 deadline 之后，不能算按时排空
    assert eng.wait_drained(deadline, run=run, poll=0.5) is False


def test_late_stop_for_old_run_does_not_stop_new_run(tmp_path) -> None:
    """旧场的停止请求延迟到新场才执行：不能把第 2 场停掉。"""
    eng, _events = _bare_engine(tmp_path)
    eng.start(capture=False)
    run1 = eng.run_no
    assert stop_and_wait(eng, 5.0)["drain_ok"] is True
    assert not eng.running

    eng._asr = _StubAsr()
    eng.start(capture=False)
    run2 = eng.run_no
    assert run2 > run1

    # 迟到的后台 stop（带旧场 run）：锁内校验应直接返回
    eng.stop(run1)
    time.sleep(0.2)
    assert eng.running, "旧场的停止请求不该停掉第 2 场"
    assert eng.run_no == run2

    eng.stop(run2)
    assert eng.wait_drained(time.monotonic() + 5.0, run=run2) is True


class _TimeoutEngine:
    """替身：stop 很快，但 wait_drained 一直报超时（模拟 close 卡住）。"""

    instances: list["_TimeoutEngine"] = []

    def __init__(self, cfg, on_event) -> None:
        import queue

        self.calls: list[str] = []
        self.running = False
        self._q = queue.Queue()      # CLI 会读 `_q.qsize()` 报告队列余量
        _TimeoutEngine.instances.append(self)

    def prepare(self) -> None:
        pass

    def start(self, capture: bool = False) -> None:
        self.running = True

    def push(self, block) -> None:
        pass

    @property
    def run_no(self) -> int:
        return 1

    def stop(self, run: int | None = None) -> None:
        self.running = False

    def wait_drained(self, deadline=None, run=None, poll: float = 0.02) -> bool:
        return False

    @property
    def pending(self) -> dict:
        return {"queued": 0, "queued_finals": 2, "inflight": 1}


def test_transcribe_cli_reports_drain_timeout(tmp_path, monkeypatch, capsys) -> None:
    """正式 CLI（transcribe）超时必须打印 drain_timeout 并返回非 0。"""
    import argparse

    from echobridge import cli as cli_mod
    from echobridge import engine as engine_mod

    _TimeoutEngine.instances.clear()
    monkeypatch.setattr(engine_mod, "Engine", _TimeoutEngine)

    root = Path(__file__).resolve().parents[1]
    args = argparse.Namespace(
        wav=str(root / "samples" / "speech_zh.mp3"), no_mt=True, realtime=False
    )
    code = cli_mod.cmd_transcribe(args)
    out = capsys.readouterr().out
    assert code == 3, "超时退出码应非 0"
    assert "drain_timeout" in out
    assert "queued_finals=2" in out


def test_expired_result_does_not_flip_when_next_run_stops(tmp_path) -> None:
    """旧场已过期的结论，不能因为下一场开始停止而翻成 True。"""
    eng, _events = _bare_engine(tmp_path)
    asr = _BlockingCloseAsr()
    eng._asr = asr
    eng.start(capture=False)
    run1 = eng.run_no
    deadline = time.monotonic() + 0.2

    threading.Thread(target=eng.stop, kwargs={"run": run1}, daemon=True).start()
    assert asr.entered.wait(3.0)
    time.sleep(0.25)          # 完成一定晚于 deadline
    asr.gate.set()
    assert _wait(lambda: not eng.draining, 5.0)
    assert eng.wait_drained(deadline, run=run1) is False

    # 第 2 场：开始停止前 / 认领后，旧场的结论都必须还是 False
    eng._asr = _StubAsr()
    eng.start(capture=False)
    run2 = eng.run_no
    assert eng.wait_drained(deadline, run=run1) is False, "下一场启动后旧结论被改写"
    eng.stop(run2)
    assert _wait(lambda: not eng.running, 3.0), "第 2 场应已认领停止"
    assert eng.wait_drained(deadline, run=run1) is False, "下一场认领停止后旧结论被改写"
    assert eng.wait_drained(time.monotonic() + 5.0, run=run2) is True


def test_bench_failure_summary_does_not_read_ledger() -> None:
    """超时摘要不依赖 Collector：迟到写入还在跑也能落盘。"""
    import argparse
    import importlib.util

    root = Path(__file__).resolve().parents[1]
    spec = importlib.util.spec_from_file_location(
        "bench_e2e_for_summary", root / "tools" / "bench_e2e.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    from echobridge.config import AppConfig

    args = argparse.Namespace(
        provider="p", lang="zh", dst="en", pacing="fast", tag=""
    )
    drain = {
        "drain_ok": False,
        "drain_ms": 12.3,
        "budget_ms": 10.0,
        "queued_finals": 2,
    }
    import numpy as np

    cfg = AppConfig()
    summary = mod._drain_failure_summary(
        args, cfg, Path("clip.wav"), np.zeros(16000, dtype=np.float32), 1, drain
    )
    assert summary["rows"] == 0 and summary["metrics"] == {}
    assert summary["clock_ok"] is False and summary["clock_reason"] == "drain_timeout"
    assert summary["drain_ok"] is False
    assert summary["drain_timeout_ms"] == 12.3
    assert summary["queued_finals"] == 2
    assert summary["evidence_complete"] is False
    # 主循环要读的键必须齐
    for key in ("rows", "rows_measurable", "clock_ok", "clock_reason", "metrics", "mt"):
        assert key in summary
