"""P4-07 探针：用可控阻塞替身复现「满队」与「停机排空」。

只做诊断，不改运行时行为。三类终态逐条核对：

  published   该版本已发出 `translation` 事件；
  superseded  同一行有更新的版本已发布（旧版本被取代，属正常）；
  failed      `_note_mt(ok=False)`，或队列满时显式记了失败；
  silent      既没发布、也没被取代、也没有失败记录 —— **这是要闭合的洞**。

用法：
    PYTHONPATH=src .venv/Scripts/python.exe tools/p4_07_probe.py
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import tempfile
import threading
import time
from pathlib import Path

# 探针的 stop() 会触发 usage.save()；隔离到临时 home，别碰用户 logs/usage.json。
os.environ["ECHOBRIDGE_HOME"] = tempfile.mkdtemp(prefix="eb-p4-07-")

from echobridge.config import AppConfig  # noqa: E402
from echobridge.engine import Engine
from echobridge.subtitle import LineBook


class BlockingMT:
    """第一次调用阻塞，直到 `release()`；后续调用立刻返回。"""

    name = "fake-block"
    supports_context = False
    glossary_mode = "none"

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.calls: list[str] = []
        self.empty_texts: set[str] = set()

    def release(self) -> None:
        self.gate.set()

    def translate(self, text: str, context) -> str:
        self.calls.append(text)
        self.entered.set()
        if len(self.calls) == 1:
            self.gate.wait(10)
        if text in self.empty_texts:
            return ""
        return "T:" + text


class Probe:
    """可控引擎：`feeder=False` 时由场景手动 `pump()` 转交，便于停在中间态。"""

    def __init__(self, *, feeder: bool = True) -> None:
        cfg = AppConfig()
        cfg.mode = "interp"
        self.events: list = []
        self.jobs: list[dict] = []
        self.enqueued: list[dict] = []
        self.eng = Engine(cfg, self.events.append)
        self.eng._translate = True
        self.eng._provisional_on = True
        self.eng._book = LineBook()
        self.eng._mtq = queue.Queue(maxsize=12)
        self.eng._stop = threading.Event()
        self.eng.running = True
        self.eng._cap = None
        self.eng._loop_t = None
        self.mt = BlockingMT()
        self.eng._mt = self.mt
        self._feeder = feeder
        self._wrap()

    def _wrap(self) -> None:
        eng = self.eng
        orig_enqueue = eng._enqueue_mt
        orig_note = eng._note_mt

        def enqueue(row_id, text, rev=None, seg_id=None):
            if rev is not None:
                self.enqueued.append(
                    {"row_id": row_id, "rev": rev, "draft": False, "text": text}
                )
            return orig_enqueue(row_id, text, rev, seg_id)

        def note(*args, **kwargs):
            self.jobs.append(
                {
                    "row_id": args[0],
                    "seg_id": args[1],
                    "rev": args[2],
                    "draft": bool(args[3]),
                    "ok": bool(args[9]),
                    "in_len": int(kwargs.get("in_len") or 0),
                }
            )
            return orig_note(*args, **kwargs)

        eng._enqueue_mt = enqueue
        eng._note_mt = note

    def start(self) -> None:
        if self._feeder:
            self.eng._feeder_t = threading.Thread(
                target=self.eng._mt_feeder_loop, name="feeder-probe", daemon=True
            )
            self.eng._feeder_t.start()
        self.eng._mt_t = threading.Thread(
            target=self.eng._mt_loop, name="mt-probe", daemon=True
        )
        self.eng._mt_t.start()

    def pump(self, until=None, limit: float = 5.0) -> bool:
        """手动推 feeder（`feeder=False` 的场景用）。"""
        end = time.monotonic() + limit
        while time.monotonic() < end:
            if until is not None and until():
                return True
            self.eng._feeder_step()
            time.sleep(0.005)
        return bool(until()) if until is not None else True

    def finish(self, timeout: float = 5.0) -> bool:
        """收尾：关 feeder 入口 + 停 MT，等两级队列排空。"""
        self.eng._stop.set()
        self.eng._feeder_stop.set()
        with self.eng._mt_gate_lock:
            self.eng._mt_inbox_cv.notify_all()
        if self._feeder and self.eng._feeder_t is not None:
            self.eng._feeder_t.join(timeout)
        return self.join(timeout)

    def join(self, timeout: float = 5.0) -> bool:
        self.eng._mt_t.join(timeout)
        return not self.eng._mt_t.is_alive()

    def ledger(self) -> list[dict]:
        # 每行保留**所有**已发布版本：旧版本先发布、新版本后发布时，
        # 旧版本仍是 published，不能因为行里还有更高 rev 就改写成 superseded。
        published: dict[int, set[int]] = {}
        failures: dict[tuple[int, int], str] = {}
        superseded = {
            (int(x["row"]), int(x["rev"])) for x in self.eng._mt_superseded
        }
        for ev in self.events:
            if ev.kind == "translation":
                rev = int((ev.meta or {}).get("rev", -1))
                published.setdefault(ev.seg_id, set()).add(rev)
            elif ev.kind == "error" and (ev.meta or {}).get("scope") == "mt":
                reason = str((ev.meta or {}).get("reason") or "")
                key = (
                    int((ev.meta or {}).get("row", ev.seg_id)),
                    int((ev.meta or {}).get("rev", -1)),
                )
                if reason.startswith("queue_overflow"):
                    failures[key] = "overflow"
                elif reason.startswith("queue_full"):
                    failures[key] = "failed"

        out = []
        for item in self.enqueued:
            row, rev = item["row_id"], item["rev"]
            job = next(
                (j for j in self.jobs if j["row_id"] == row and j["rev"] == rev and not j["draft"]),
                None,
            )
            revs = published.get(row, set())
            if rev in revs:
                state = "published"
            elif (row, rev) in failures:
                # 满队明确失败后，后来 rev 发布也不能把旧版本改写成 superseded
                state = failures[(row, rev)]
            elif (row, rev) in superseded:
                # 只认 `_prune_obsolete_mt` 的真实移除记录；rev2 空结果不影响 rev1
                state = "superseded"
            elif job is None:
                state = "silent"
            elif not job["ok"]:
                state = "failed"
            else:
                state = "unpublished"
            out.append({"row": row, "rev": rev, "state": state, "text": item["text"]})
        return out


def _wait(pred, limit: float = 5.0) -> bool:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


def _wait_status(events: list, text: str, *, timeout: bool | None = None, limit: float = 5.0) -> bool:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        for ev in events:
            if ev.kind != "status" or ev.text != text:
                continue
            if timeout is None or bool((ev.meta or {}).get("timeout")) == timeout:
                return True
        time.sleep(0.01)
    return False


def _wait_published(events: list, row: int, rev: int, limit: float = 5.0) -> bool:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if any(
            ev.kind == "translation"
            and ev.seg_id == row
            and int((ev.meta or {}).get("rev", -1)) == rev
            for ev in events
        ):
            return True
        time.sleep(0.01)
    return False


def _states(ledger: list[dict]) -> dict:
    return {
        s: sum(1 for x in ledger if x["state"] == s)
        for s in ("published", "failed", "overflow", "silent", "superseded")
    }


def _published_n(events: list) -> int:
    return sum(1 for e in events if e.kind == "translation")


def scenario_full() -> dict:
    """15 条连发（1 在译 + 14 进 inbox）：全部发布、0 失败、0 silent。"""
    p = Probe(feeder=False)
    p.start()
    p.eng._enqueue_mt(1, "inflight", 1, 1)
    assert p.pump(lambda: p.mt.entered.is_set(), 2.0), "第一条应进入 translate"
    for i in range(2, 16):
        p.eng._enqueue_mt(i, f"final{i}", 1, i)
    assert len(p.eng._mt_inbox) == 14, "14 条应全部被 inbox 接纳"
    p.mt.release()
    assert p.pump(lambda: _published_n(p.events) >= 15, 10.0), "15 条应全部发布"
    p.finish()
    ledger = p.ledger()
    return {
        "scenario": "full",
        "inbox_peak": 14,
        "calls": len(p.mt.calls),
        "states": _states(ledger),
        "ledger": ledger,
    }


def scenario_stop() -> dict:
    """1 条在飞阻塞 + 4 条排队，然后 stop()：看排空状态与线程是否一致。"""
    p = Probe(feeder=True)
    p.start()
    p.eng._enqueue_mt(1, "inflight", 1, 1)
    assert p.mt.entered.wait(2.0), "第一条应进入 translate"
    for i in range(2, 6):
        p.eng._enqueue_mt(i, f"final{i}", 1, i)
    t0 = time.perf_counter()
    stopper = threading.Thread(target=p.eng.stop, daemon=True)
    stopper.start()
    # stop() 应在约 2s 后返回，并先发 draining(timeout=True)；不能发 stopped。
    assert _wait_status(p.events, "draining", timeout=True, limit=4.0), "缺少 draining(timeout=True)"
    stopper.join(2.0)
    elapsed = (time.perf_counter() - t0) * 1000
    left = p.eng.pending
    alive_at_return = p.eng._mt_t.is_alive() if p.eng._mt_t else None
    draining_at_return = p.eng.draining
    stopped_before_release = any(ev.kind == "status" and ev.text == "stopped" for ev in p.events)
    p.mt.release()
    stopped_after_release = _wait_status(p.events, "stopped", limit=5.0)
    p.finish()
    ledger = p.ledger()
    return {
        "scenario": "stop",
        "stop_ms": round(elapsed, 1),
        "queue_left_at_return": left.get("queued", 0),
        "finals_left_at_return": left.get("queued_finals", 0),
        "inbox_left_at_return": left.get("inbox", 0),
        "thread_alive_at_return": alive_at_return,
        "draining_at_return": draining_at_return,
        "stopped_before_release": stopped_before_release,
        "stopped_after_release": stopped_after_release,
        "draining_after_release": p.eng.draining,
        "states": _states(ledger),
        "ledger": ledger,
    }


def scenario_supersede() -> dict:
    """同一行先排旧版本、再排新版本：旧版本应被 `_prune_obsolete_mt` 取代。"""
    p = Probe(feeder=True)
    p.start()
    p.eng._enqueue_mt(1, "inflight", 1, 1)
    assert p.mt.entered.wait(2.0)
    p.eng._enqueue_mt(2, "part of that pool", 1, 2)
    p.eng._enqueue_mt(2, "part of that pool every single day.", 2, 2)
    p.mt.release()
    assert _wait_published(p.events, 2, 2)
    p.finish()
    ledger = p.ledger()
    return {"scenario": "supersede", "states": _states(ledger), "ledger": ledger}


def scenario_full_then_revise() -> dict:
    """满队下 15 条全发布；随后同 row 补发 rev2，两者都留在 published。"""
    p = Probe(feeder=True)
    p.start()
    p.eng._enqueue_mt(1, "inflight", 1, 1)
    assert p.mt.entered.wait(2.0)
    for i in range(2, 16):
        p.eng._enqueue_mt(i, f"final{i}", 1, i)
    p.mt.release()
    assert _wait(lambda: _published_n(p.events) >= 15, 10.0), "队列应已排空"

    p.eng._enqueue_mt(2, "final2 revised", 2, 2)
    assert _wait_published(p.events, 2, 2)
    p.finish()
    ledger = p.ledger()
    return {"scenario": "full_then_revise", "states": _states(ledger), "ledger": ledger}


def scenario_supersede_then_empty() -> dict:
    """rev1 被队列真实移除、rev2 返回空：rev1=superseded，rev2=failed。"""
    p = Probe(feeder=True)
    p.start()
    p.eng._enqueue_mt(1, "inflight", 1, 1)
    assert p.mt.entered.wait(2.0)
    p.mt.empty_texts.add("part of that pool every single day.")
    p.eng._enqueue_mt(2, "part of that pool", 1, 2)
    p.eng._enqueue_mt(2, "part of that pool every single day.", 2, 2)
    p.mt.release()
    assert _wait_published(p.events, 1, 1)
    assert _wait(lambda: any(j["row_id"] == 2 and j["rev"] == 2 for j in p.jobs), 3.0)
    p.finish()
    ledger = p.ledger()
    return {"scenario": "supersede_then_empty", "states": _states(ledger), "ledger": ledger}


def scenario_republish() -> dict:
    """旧版本先发布、新版本后发布：旧版本仍是 published，不能被改写成 superseded。"""
    p = Probe(feeder=True)
    p.start()
    p.eng._enqueue_mt(1, "inflight", 1, 1)
    assert p.mt.entered.wait(2.0)
    p.mt.release()
    assert _wait_published(p.events, 1, 1)

    p.eng._enqueue_mt(2, "part of that pool.", 1, 2)
    assert _wait_published(p.events, 2, 1)
    p.eng._enqueue_mt(2, "part of that pool every single day.", 2, 2)
    assert _wait_published(p.events, 2, 2)

    p.finish()
    ledger = p.ledger()
    return {"scenario": "republish", "states": _states(ledger), "ledger": ledger}


def scenario_overflow() -> dict:
    """16 inbox + 12 `_mtq` + 1 在译占满，第 30 条显式 overflow；已接纳 29 条全结案。"""
    p = Probe(feeder=False)
    p.start()
    p.eng._enqueue_mt(1, "inflight", 1, 1)
    assert p.pump(lambda: p.mt.entered.is_set(), 2.0)
    for i in range(12):
        row = 100 + i
        p.eng._mtq.put_nowait(
            (row, f"q{i}", False, time.perf_counter(), 1, row, None)
        )
        p.enqueued.append({"row_id": row, "rev": 1, "draft": False, "text": f"q{i}"})
    for row in range(2, 18):
        p.eng._enqueue_mt(row, f"final{row}", 1, row)
    assert p.eng.pending["queued_finals"] == 28
    p.eng._enqueue_mt(30, "overflow", 1, 30)
    p.mt.release()
    assert p.pump(lambda: _published_n(p.events) >= 29, 15.0)
    p.finish()
    ledger = p.ledger()
    return {"scenario": "overflow", "states": _states(ledger), "ledger": ledger}


def scenario_tail() -> dict:
    """有空位时已获准尾包入队成功、published，且不发生 stale 丢弃。"""
    p = Probe(feeder=False)
    p.start()
    p.eng._enqueue_mt(1, "inflight", 1, 1)
    assert p.pump(lambda: p.mt.entered.is_set(), 2.0)
    p.eng._enqueue_mt(2, "second", 1, 2)
    p.eng._enqueue_mt(9, "tail packet", 1, 9)
    p.mt.release()
    assert p.pump(lambda: _published_n(p.events) >= 3, 10.0)
    p.finish()
    ledger = p.ledger()
    return {
        "scenario": "tail",
        "stale_dropped": p.eng._mt_stale_dropped,
        "states": _states(ledger),
        "ledger": ledger,
    }


def scenario_drafts_full() -> dict:
    """`_mtq` 12 格全被草稿占满，15 条定稿仍全部接纳并发布。"""
    p = Probe(feeder=False)
    p.start()
    p.eng._enqueue_mt(1, "inflight", 1, 1)
    assert p.pump(lambda: p.mt.entered.is_set(), 2.0)
    for i in range(12):
        p.eng._mtq.put_nowait(
            (-(i + 1), f"draft{i}", True, time.perf_counter(), 1, -(i + 1), None)
        )
    for row in range(2, 17):
        p.eng._enqueue_mt(row, f"final{row}", 1, row)
    assert len(p.eng._mt_inbox) == 15
    p.mt.release()
    assert p.pump(lambda: _published_n(p.events) >= 16, 15.0)
    p.finish()
    ledger = p.ledger()
    return {"scenario": "drafts_full", "states": _states(ledger), "ledger": ledger}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="P4-07 满队/停机排空探针")
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)

    results = [
        scenario_full(),
        scenario_stop(),
        scenario_supersede(),
        scenario_full_then_revise(),
        scenario_supersede_then_empty(),
        scenario_republish(),
        scenario_overflow(),
        scenario_tail(),
        scenario_drafts_full(),
    ]
    print(json.dumps(results, ensure_ascii=False, indent=2))
    if args.out:
        Path(args.out).write_text(
            json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
