"""P4-07-A：满队定稿必须显式失败，停机必须等排空。

这些用例只跑 `Engine` 的翻译队列/线程，不建 ASR、不联网。
"""

from __future__ import annotations

import queue
import threading
import time
import types

import pytest

from echobridge.config import AppConfig
from echobridge.engine import Engine
from echobridge.subtitle import LineBook
from echobridge.usage import UsageTracker


class BlockingMT:
    name = "fake-block"
    supports_context = False
    glossary_mode = "none"

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.gate = threading.Event()
        self.calls: list[str] = []

    def translate(self, text: str, context) -> str:
        self.calls.append(text)
        self.entered.set()
        if len(self.calls) == 1:
            self.gate.wait(5)
        return "T:" + text


def _engine(
    tmp_path, *, feeder: bool = True, workers: bool = True, mt=None
) -> tuple[Engine, object, list]:
    events: list = []
    cfg = AppConfig()
    cfg.mode = "interp"
    # 本文件验的是两级队列本身，与"出厂默认用哪家翻译"无关；
    # 钉成非本地引擎，才不会走到 llamacpp 的「草稿给定稿让路」分支。
    cfg.mt.provider = "deepseek"
    eng = Engine(cfg, events.append)
    eng._translate = True
    eng._provisional_on = True
    eng._book = LineBook()
    eng._mtq = queue.Queue(maxsize=12)
    eng._stop = threading.Event()
    eng._usage = UsageTracker(path=tmp_path / "usage.json")
    mt = mt or BlockingMT()
    eng._mt = mt
    if workers and feeder:
        eng._feeder_t = threading.Thread(
            target=eng._mt_feeder_loop, name="feeder-test", daemon=True
        )
        eng._feeder_t.start()
    if workers:
        eng._mt_t = threading.Thread(target=eng._mt_loop, name="mt-test", daemon=True)
        eng._mt_t.start()
    eng.running = True
    eng._cap = None
    eng._loop_t = None
    return eng, mt, events


def _finish(eng: Engine, timeout: float = 4.0) -> None:
    """测试收尾：停生产者 + 关 feeder 入口，等 MT 把两级队列排空后退出。

    `_engine()` 不走真正的 `stop()`，没有 `_signal_mt_stop`；必须在这里
    手动置 `_feeder_stop`（close 之后才置的那道闸），否则 feeder 会一直等。
    """
    eng._stop.set()
    eng._feeder_stop.set()
    with eng._mt_gate_lock:
        eng._mt_inbox_cv.notify_all()
    assert _wait(lambda: not eng._mt_t.is_alive(), timeout)


def _wait(pred, timeout: float = 4.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


def _errors(events: list) -> list:
    return [
        e
        for e in events
        if e.kind == "error" and (e.meta or {}).get("scope") == "mt"
        and (e.meta or {}).get("reason", "").startswith(("queue_full", "queue_overflow"))
    ]


def _published_rows(events: list) -> set[int]:
    return {e.seg_id for e in events if e.kind == "translation"}


def test_fifteen_finals_all_accepted_via_inbox(tmp_path) -> None:
    """15 条连发：1 条在译 + 14 条进 inbox（≤16），全部发布、0 失败。

    C 版这里会因 `_mtq` 满挤掉 2 条；B 版有入站缓冲，定稿一条不丢。
    """
    eng, mt, events = _engine(tmp_path)

    eng._enqueue_mt(1, "inflight", 1, 1)
    assert mt.entered.wait(2.0), "第一条应已经进入 translate"
    for row in range(2, 16):
        eng._enqueue_mt(row, f"final{row}", 1, row)

    assert _errors(events) == [], "14 条 ≤ inbox 16，不应出现满队失败"

    mt.gate.set()
    assert _wait(lambda: len(_published_rows(events)) == 15, 8.0)
    _finish(eng)

    assert len(mt.calls) == 15
    assert _published_rows(events) == set(range(1, 16))
    assert eng._usage.chars_total("fake-block") == sum(len(t) for t in mt.calls)


class BlockingCloseAsr:
    def __init__(self) -> None:
        self.entered = threading.Event()
        self.gate = threading.Event()
        self.closed = False

    def close(self) -> None:
        self.entered.set()
        self.gate.wait(5)
        self.closed = True


def test_prune_records_removed_version(tmp_path) -> None:
    """正常取代要留下实际移除的 row/rev，供账本判定。"""
    eng, mt, _events = _engine(tmp_path)
    eng._enqueue_mt(1, "inflight", 1, 1)
    assert mt.entered.wait(2.0)
    eng._enqueue_mt(2, "part", 1, 2)
    eng._enqueue_mt(2, "part of that pool.", 2, 2)
    assert eng._mt_superseded == [{"row": 2, "rev": 1, "by_rev": 2}]
    mt.gate.set()
    _finish(eng)


def test_start_blocked_while_asr_close_is_running(tmp_path) -> None:
    """close() 阻塞时 draining 必须仍为 True；invalidate 不能提前摘掉旧实例。"""
    eng, mt, events = _engine(tmp_path)
    asr = BlockingCloseAsr()
    eng._asr = asr

    stopper = threading.Thread(target=eng.stop, daemon=True)
    stopper.start()
    assert asr.entered.wait(2.0), "应进入 close()"
    assert eng.draining
    with pytest.raises(RuntimeError, match="仍在排空"):
        eng.start(capture=False)

    # 排空中改配置：旧识别器引用必须保留，等 close 完成后再置空。
    eng.invalidate()
    assert eng._asr is asr
    assert eng._invalidate_pending

    asr.gate.set()
    assert _wait(lambda: any(e.kind == "status" and e.text == "stopped" for e in events), 5.0)
    assert asr.closed
    assert eng._asr is None
    assert not eng.draining
    mt.gate.set()
    assert eng._mt_t.join(2.0) is None


class FastMT:
    name = "fake-fast"
    supports_context = False
    glossary_mode = "none"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def translate(self, text: str, context) -> str:
        self.calls.append(text)
        return "T:" + text


def test_late_final_from_producer_is_translated_before_stopped(tmp_path) -> None:
    """音频线程超时后仍投递一条定稿：它必须先结案，再发 stopped。"""
    eng, _mt, events = _engine(tmp_path)
    eng._mt = FastMT()
    eng._producer_timeout_s = 0.2
    eng._mt_drain_timeout_s = 0.5

    producer_in = threading.Event()
    producer_gate = threading.Event()

    def fake_loop() -> None:
        producer_in.set()
        producer_gate.wait(5)
        eng._enqueue_mt(9, "late final", 1, 9)

    eng._loop = fake_loop
    eng._prod_done.clear()   # 模拟 start()：生产者还没结束
    eng._mt_exit_ok.clear()   # close 完成前 MT 不能退
    eng._loop_t = threading.Thread(target=eng._loop_thread, name="producer-test", daemon=True)
    eng._loop_t.start()
    assert producer_in.wait(2.0)

    stopper = threading.Thread(target=eng.stop, daemon=True)
    stopper.start()
    assert _wait(
        lambda: any(
            e.kind == "status"
            and e.text == "draining"
            and (e.meta or {}).get("timeout")
            for e in events
        ),
        3.0,
    )
    assert eng.draining
    assert not any(e.kind == "status" and e.text == "stopped" for e in events)

    producer_gate.set()
    assert _wait(
        lambda: any(e.kind == "status" and e.text == "stopped" for e in events),
        5.0,
    )
    late = [
        i
        for i, e in enumerate(events)
        if e.kind == "translation" and e.seg_id == 9
    ]
    stopped = [
        i for i, e in enumerate(events) if e.kind == "status" and e.text == "stopped"
    ]
    assert late and stopped and late[0] < stopped[0]
    assert not eng.draining


def test_loop_waits_grace_period_for_last_frame(tmp_path) -> None:
    """采集超时后的宽限期内，最后一帧仍要被处理，再 flush。"""
    eng, _mt, _events = _engine(tmp_path, workers=False)
    eng._q = queue.Queue(maxsize=10)
    eng._stop = threading.Event()
    eng._drain_deadline = time.perf_counter() + 0.4
    eng._t_started = time.perf_counter()
    eng._silent_notified = True
    processed, flushed = [], []
    eng._maybe_end_on_gap = lambda: None
    eng._sweep_awaiting = lambda now: None
    eng._process = lambda frame, now, backlog: processed.append(frame)
    eng._flush_on_stop = lambda now: flushed.append(now)

    t = threading.Thread(target=eng._loop, name="loop-test", daemon=True)
    t.start()
    time.sleep(0.05)
    eng._stop.set()
    # 让循环先经历一次 Queue.Empty（旧代码会在这里直接 break）
    time.sleep(0.15)
    # 尾帧走**带场次的采集入口**：宽限期内接收闸门还开着，必须收进来
    eng._on_block_for(eng.run_no, types.SimpleNamespace(t=time.perf_counter(), seq=1, pcm=None))
    t.join(2.0)
    assert len(processed) == 1, "宽限期内的最后一帧应被处理"
    assert flushed, "退出前必须执行 _flush_on_stop"
    assert eng._stale_frames == 0


class CloseEnqueueAsr:
    def __init__(self, eng) -> None:
        self.eng = eng

    def close(self) -> None:
        # close 期间同步补交最后一条定稿：闸门还开着，必须被接纳并消费
        self.eng._enqueue_mt(9, "late close final", 1, 9)


def test_close_enqueued_final_is_consumed_and_late_callback_rejected(tmp_path) -> None:
    eng, _mt, events = _engine(tmp_path)
    eng._mt = FastMT()
    eng._asr = CloseEnqueueAsr(eng)
    # 模拟 start()：MT 退出闸门还没打开
    eng._mt_exit_ok.clear()

    stopper = threading.Thread(target=eng.stop, daemon=True)
    stopper.start()
    assert _wait(
        lambda: any(e.kind == "status" and e.text == "stopped" for e in events),
        5.0,
    )
    assert any(e.kind == "translation" and e.seg_id == 9 for e in events)
    assert eng._mt_stale_dropped == 0

    # close 返回后的旧 ASR 回调：必须被隔离，不能留下无人消费的定稿
    eng._enqueue_mt(10, "stale callback", 1, 10)
    assert eng._mt_stale_dropped == 1
    assert not any(e.kind == "translation" and e.seg_id == 10 for e in events)


def test_start_blocked_while_stop_summary_is_rendered(tmp_path) -> None:
    """摘要生成期间仍算 draining：start 不能抢跑，否则会 started → stopped。"""
    eng, _mt, events = _engine(tmp_path)
    eng._mt = FastMT()
    entered, gate = threading.Event(), threading.Event()

    def slow_summary():
        entered.set()
        gate.wait(5)
        return {}

    eng._lat.summary = slow_summary
    stopper = threading.Thread(target=eng.stop, daemon=True)
    stopper.start()
    assert entered.wait(3.0), "应进入摘要生成"
    assert eng.draining
    with pytest.raises(RuntimeError, match="仍在排空"):
        eng.start(capture=False)

    gate.set()
    assert _wait(
        lambda: any(e.kind == "status" and e.text == "stopped" for e in events),
        5.0,
    )
    assert not eng.draining
    assert eng._stop_complete
    stopped = next(e for e in events if e.kind == "status" and e.text == "stopped")
    assert stopped.meta.get("run") == eng.run_no


def test_old_asr_callback_after_new_run_is_ignored(tmp_path) -> None:
    eng, _mt, events = _engine(tmp_path, workers=False)
    eng._run_no = 2
    eng._on_asr_final_guarded(1, 9, "old run final", "")
    assert eng._mt_stale_dropped == 1
    assert not any(e.kind == "final" for e in events)


def test_stop_reports_draining_until_thread_exits(tmp_path) -> None:
    eng, mt, events = _engine(tmp_path)

    eng._enqueue_mt(1, "inflight", 1, 1)
    assert mt.entered.wait(2.0)
    for row in range(2, 6):
        eng._enqueue_mt(row, f"final{row}", 1, row)

    stopper = threading.Thread(target=eng.stop, name="stop-test", daemon=True)
    stopper.start()

    # 2s 超时后应先发 draining(timeout=True)，不能发 stopped。
    assert _wait(
        lambda: any(
            e.kind == "status"
            and e.text == "draining"
            and (e.meta or {}).get("timeout")
            for e in events
        ),
        4.0,
    )
    assert eng.draining
    assert eng._mt_t.is_alive()
    assert not any(e.kind == "status" and e.text == "stopped" for e in events)
    with pytest.raises(RuntimeError, match="仍在排空"):
        eng.start(capture=False)
    assert any(
        e.kind == "status"
        and e.text == "draining"
        and (e.meta or {}).get("queued_finals", 0) >= 4
        for e in events
    )

    mt.gate.set()
    assert _wait(
        lambda: any(e.kind == "status" and e.text == "stopped" for e in events),
        5.0,
    )
    assert not eng.draining
    assert _published_rows(events) == {1, 2, 3, 4, 5}
    assert not eng.running


# ---------------------------------------------------------------- A 第三轮三处交错
class StubAsr:
    """只提供 start/stop 需要的接口：绑定 sink、close。"""

    name = "stub-asr"
    provides_translation = False

    def __init__(self) -> None:
        self.sink = None
        self.closed = False

    def bind_final_sink(self, fn) -> None:
        self.sink = fn

    def close(self) -> None:
        self.closed = True


def _bare_engine(tmp_path) -> tuple[Engine, list]:
    """不经 `_engine()` 的干净引擎：让真正的 start()/stop() 走完整状态机。"""
    events: list = []
    cfg = AppConfig()
    cfg.mode = "interp"
    eng = Engine(cfg, events.append)
    eng._translate = True
    eng._provisional_on = True
    eng._mt = FastMT()
    eng._usage = UsageTracker(path=tmp_path / "usage.json")
    eng._asr = StubAsr()
    return eng, events


class _ClaimHoldEngine(Engine):
    """在 stop 认领「`_stop_complete=False`」那一刻停住，复现 A 的交错窗口。

    旧实现里 `running=False` 与 `_stop_complete=False` 是两条裸赋值，start()
    可以正好落在中间看到「已停 + 收尾完成」；新实现两条都在状态锁内。
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        object.__setattr__(self, "hold_claim", False)
        self.claim_entered = threading.Event()
        self.claim_gate = threading.Event()

    def __setattr__(self, name, value):
        if (
            name == "_stop_complete"
            and value is False
            and getattr(self, "hold_claim", False)
        ):
            object.__setattr__(self, "hold_claim", False)
            self.claim_entered.set()
            self.claim_gate.wait(5)
        object.__setattr__(self, name, value)


def test_start_cannot_slip_into_stop_claim(tmp_path) -> None:
    """stop 认领到一半时 start() 不能开第二场；放开后应抛「仍在排空」。"""
    events: list = []
    cfg = AppConfig()
    cfg.mode = "interp"
    eng = _ClaimHoldEngine(cfg, events.append)
    eng._translate = True
    eng._provisional_on = True
    eng._mt = FastMT()
    eng._usage = UsageTracker(path=tmp_path / "usage.json")
    eng._asr = StubAsr()
    eng.start(capture=False)
    run0 = eng.run_no
    loop0, mt0 = eng._loop_t, eng._mt_t
    started0 = sum(1 for e in events if e.kind == "status" and e.text == "started")

    eng.hold_claim = True
    stopper = threading.Thread(target=eng.stop, daemon=True)
    stopper.start()
    assert eng.claim_entered.wait(3.0), "应停在停止认领处"

    errors: list[Exception] = []

    def do_start() -> None:
        try:
            eng.start(capture=False)
        except Exception as e:  # noqa: BLE001 - 断言具体信息
            errors.append(e)

    starter = threading.Thread(target=do_start, daemon=True)
    starter.start()
    time.sleep(0.2)
    # 关键：认领未完成时不能有新一场（线程、场次号都不能变）
    assert eng.run_no == run0
    assert eng._loop_t is loop0 and eng._mt_t is mt0

    eng.claim_gate.set()
    starter.join(3.0)
    stopper.join(5.0)
    assert errors and "仍在排空" in str(errors[0])
    assert eng.run_no == run0
    assert sum(1 for e in events if e.kind == "status" and e.text == "started") == started0
    assert not eng.draining


def test_asr_sink_rejected_after_stopped(tmp_path) -> None:
    """stopped 之后旧识别器的已绑定 sink 送尾包：一条事件都不发。"""
    eng, events = _bare_engine(tmp_path)
    seen: list[tuple] = []
    eng._on_asr_final = lambda seg, src, dst, **_kw: seen.append((seg, src, dst))
    eng.start(capture=False)
    sink = eng._asr.sink
    assert sink is not None

    stopper = threading.Thread(target=eng.stop, daemon=True)
    stopper.start()
    assert _wait(lambda: any(e.kind == "status" and e.text == "stopped" for e in events), 5.0)

    before = len(events)
    sink(9, "tail text", "tail translation")
    assert seen == [], "关闸后的回调不能进发布路径"
    assert len(events) == before
    assert eng._mt_stale_dropped == 1


def test_accepted_callback_blocks_mt_exit_until_enqueued(tmp_path) -> None:
    """已接纳回调暂停到 close 返回后：放行时先发布/入队，再 stopped。"""
    eng, events = _bare_engine(tmp_path)
    eng.start(capture=False)
    sink = eng._asr.sink
    entered, gate = threading.Event(), threading.Event()

    def slow_final(seg_id, src, dst, **_kw) -> None:
        entered.set()
        gate.wait(5.0)
        eng._enqueue_mt(seg_id, "late final", 1, seg_id)

    eng._on_asr_final = slow_final
    caller = threading.Thread(target=lambda: sink(9, "late final", ""), daemon=True)
    caller.start()
    assert entered.wait(3.0), "回调应已通过入口闸门"

    stopper = threading.Thread(target=eng.stop, daemon=True)
    stopper.start()
    # close 已返回、闸门已关，但回调还没走完 -> MT 不能退、不能报 stopped
    assert _wait(lambda: eng._asr.closed, 3.0)
    time.sleep(0.3)
    assert eng.draining
    assert not any(e.kind == "status" and e.text == "stopped" for e in events)

    gate.set()
    assert _wait(lambda: any(e.kind == "status" and e.text == "stopped" for e in events), 5.0)
    caller.join(2.0)
    assert any(e.kind == "translation" and e.seg_id == 9 for e in events)


def test_capture_gate_isolates_old_run_frames_and_errors(tmp_path) -> None:
    """旧场的帧/设备错误不能进新场；本场帧照常入队。"""
    eng, _mt, events = _engine(tmp_path, workers=False)
    eng._q = queue.Queue(maxsize=10)
    frame = types.SimpleNamespace(t=time.perf_counter(), seq=1, pcm=None)

    # 收尾已关闭接收：同场的迟到帧也不收
    eng._run_no = 2
    eng._accept_frames = False
    eng._on_block_for(2, frame)
    assert eng._q.empty() and eng._stale_frames == 1

    # 新一场：旧场帧与旧设备错误都隔离，且不刷错误事件
    eng._accept_frames = True
    eng._on_block_for(1, frame)
    eng._on_error_for(1, RuntimeError("old device gone"))
    assert eng._q.empty() and eng._stale_frames == 3
    assert not any(e.kind == "error" for e in events)

    # 本场帧正常进队
    eng._on_block_for(2, frame)
    assert eng._q.qsize() == 1


# ---------------------------------------------------------------- A 第四轮三处阻断
class _BarrierStopEvent(threading.Event):
    """在 `_stop.set()` 那一刻停住，用来检查「信号发出时截止时间是否已经就位」。"""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.gate = threading.Event()
        self.hold = False

    def set(self) -> None:
        # 先真的置位，再停住：这样音频线程能看到「已停止」，正是 A 复现的交错。
        super().set()
        if self.hold:
            self.entered.set()
            self.gate.wait(5.0)


def test_stop_sets_deadline_before_stop_signal_and_flushes_once(tmp_path) -> None:
    """`_stop` 发出时截止时间必须已就位；尾句恰好 flush 一次，且在 stopped 之前。"""
    eng, events = _bare_engine(tmp_path)
    eng._stop = _BarrierStopEvent()
    eng.start(capture=False)
    order: list[str] = []
    eng._flush_on_stop = lambda now: order.append("flush")
    real_emit = eng._emit

    def spy(ev) -> None:
        if ev.kind == "status" and ev.text == "stopped":
            order.append("stopped")
        real_emit(ev)

    eng._emit = spy
    eng._stop.hold = True
    stopper = threading.Thread(target=eng.stop, daemon=True)
    stopper.start()
    assert eng._stop.entered.wait(3.0), "应停在 _stop.set() 处"
    # 给音频线程一个空转窗口：旧实现会在这里看到「已停止 + 截止时间 0」直接退出，
    # 新实现会因为截止时间已就位而继续等。
    _wait(lambda: not eng._loop_t.is_alive(), 0.4)
    deadline_at_signal = eng._drain_deadline
    eng._stop.gate.set()
    stopper.join(10.0)

    assert order.count("flush") == 1, f"尾句应恰好 flush 一次，实际 {order}"
    assert order.index("flush") < order.index("stopped"), "必须先落稿再发 stopped"
    assert deadline_at_signal > 0, "置 _stop 之前必须先设排空截止时间"
    # 同处不能再重复发 started
    assert sum(1 for e in events if e.kind == "status" and e.text == "started") == 1


class _RaceQueue(queue.Queue):
    """第一次判空时停住，让测试在 flush 前把一帧塞进队列。"""

    def __init__(self, maxsize: int = 10) -> None:
        super().__init__(maxsize=maxsize)
        self.race = threading.Event()
        self.gate = threading.Event()
        self.once = True

    def get(self, block: bool = True, timeout: float | None = None):
        try:
            return super().get(block=block, timeout=timeout)
        except queue.Empty:
            if self.once:
                self.once = False
                self.race.set()
                self.gate.wait(5.0)
            raise


def test_frames_received_before_flush_are_processed(tmp_path) -> None:
    """判空后、flush 前入队的帧，必须处理完再 flush，不能被收尾当残留清掉。"""
    eng, _mt, _events = _engine(tmp_path, workers=False)
    q = _RaceQueue()
    eng._q = q
    eng._stop = threading.Event()
    eng._stop.set()
    eng._drain_deadline = time.perf_counter() + 0.05
    eng._t_started = time.perf_counter()
    eng._silent_notified = True
    eng._run_no = 1
    eng._accept_frames = True
    order: list = []
    eng._maybe_end_on_gap = lambda: None
    eng._sweep_awaiting = lambda now: None
    eng._process = lambda frame, now, backlog: order.append(("frame", frame.seq))
    eng._flush_on_stop = lambda now: order.append(("flush", None))

    t = threading.Thread(target=eng._loop, name="loop-race", daemon=True)
    t.start()
    assert q.race.wait(3.0), "循环应经历一次空队列"
    # 空队列与 flush 之间：宽限期还没结束，帧照常接收
    eng._on_block_for(1, types.SimpleNamespace(t=time.perf_counter(), seq=7, pcm=None))
    q.gate.set()
    t.join(3.0)

    assert ("frame", 7) in order, "flush 前收到的帧不能丢"
    assert order.index(("frame", 7)) < order.index(("flush", None))
    assert eng._q.empty()
    assert eng._stale_frames == 0


class _CountingAsr:
    name = "count-asr"
    provides_translation = False

    def __init__(self) -> None:
        self.closed = 0
        self.sink = None

    def bind_final_sink(self, fn) -> None:
        self.sink = fn

    def close(self) -> None:
        self.closed += 1


class _BlockingWarmupAsr:
    """预热阻塞的降级候选：用于把「安装」和「停止认领」排成两种顺序。"""

    name = "candidate"
    provides_translation = False

    def __init__(self) -> None:
        self.warm_entered = threading.Event()
        self.warm_gate = threading.Event()
        self.closed = 0

    def warmup(self) -> None:
        self.warm_entered.set()
        self.warm_gate.wait(5.0)

    def close(self) -> None:
        self.closed += 1


def _fallback_fixture(tmp_path, monkeypatch):
    from echobridge import engine as engine_mod

    eng, events = _bare_engine(tmp_path)
    old = _CountingAsr()
    eng._asr = old
    eng.cfg.asr.provider = "volc"          # 让降级顺序里还有候选
    eng.start(capture=False)
    cand = _BlockingWarmupAsr()
    monkeypatch.setattr(engine_mod, "build_asr", lambda cfg, on_error=None: cand)
    return eng, old, cand, events


def test_fallback_candidate_closed_when_stop_claimed_first(tmp_path, monkeypatch) -> None:
    """停止先认领：候选不安装、就地关闭；旧实例只被停止流程关一次。"""
    eng, old, cand, _events = _fallback_fixture(tmp_path, monkeypatch)
    worker = threading.Thread(target=eng._fallback_asr, daemon=True)
    worker.start()
    assert cand.warm_entered.wait(3.0), "候选应进入预热"

    stopper = threading.Thread(target=eng.stop, daemon=True)
    stopper.start()
    stopper.join(10.0)
    assert not eng.running

    cand.warm_gate.set()
    worker.join(3.0)
    assert cand.closed == 1, "未安装的候选必须关掉，且只关一次"
    assert old.closed == 1, "旧实例只应由停止流程关一次"
    assert eng._asr is None
    assert not any(e.kind == "status" and e.text == "asr_fallback" for e in _events)


def test_fallback_installed_then_stop_closes_it_once(tmp_path, monkeypatch) -> None:
    """安装先完成：停止流程关的是新实例；旧实例由降级关一次，不能重复。"""
    eng, old, cand, events = _fallback_fixture(tmp_path, monkeypatch)
    worker = threading.Thread(target=eng._fallback_asr, daemon=True)
    worker.start()
    assert cand.warm_entered.wait(3.0)
    cand.warm_gate.set()
    worker.join(3.0)
    assert eng._asr is cand, "预热完成后应安装候选"
    assert old.closed == 1, "被替换的旧实例应关一次"
    assert any(e.kind == "status" and e.text == "asr_fallback" for e in events)

    stopper = threading.Thread(target=eng.stop, daemon=True)
    stopper.start()
    stopper.join(10.0)
    assert cand.closed == 1, "停止流程应关掉新实例，且只关一次"
    assert old.closed == 1


# ---------------------------------------------------------------- P4-07-B 入站缓冲
def _pump(eng: Engine, until, timeout: float = 8.0) -> bool:
    """手动推 feeder（测试里没起 feeder 线程时），直到 `until()` 成立。"""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if until():
            return True
        eng._feeder_step()
        time.sleep(0.005)
    return bool(until())


def _finish_manual(eng: Engine, timeout: float = 8.0) -> None:
    """无 feeder 线程的引擎收尾：手动 step 到 done，再等 MT 退出。"""
    eng._stop.set()
    eng._feeder_stop.set()
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        eng._feeder_step()
        if eng._feeder_done.is_set():
            break
        time.sleep(0.005)
    assert eng._feeder_done.is_set(), "feeder 未能退出"
    assert _wait(lambda: not eng._mt_t.is_alive(), timeout)


def _start_inflight(eng: Engine, mt: BlockingMT) -> None:
    """投第 1 条并手动转交，确认已进入 translate（测试里 feeder 未起线程）。"""
    eng._enqueue_mt(1, "inflight", 1, 1)
    assert _pump(eng, lambda: mt.entered.is_set(), 2.0), "第一条应已经进入 translate"


def test_fifteen_finals_with_feeder_paused(tmp_path) -> None:
    """§1.3-1：先确认第 1 条在译，暂停 feeder 投余下 14 条，放行后 15 条全发布。"""
    eng, mt, events = _engine(tmp_path, feeder=False)
    _start_inflight(eng, mt)
    for row in range(2, 16):
        eng._enqueue_mt(row, f"final{row}", 1, row)

    p = eng.pending
    assert p["queued_finals"] == 14 and p["inflight"] == 1 and p["inbox"] == 14
    assert _errors(events) == []

    mt.gate.set()
    assert _pump(eng, lambda: len(_published_rows(events)) == 15)
    _finish_manual(eng)
    assert len(mt.calls) == 15
    assert _published_rows(events) == set(range(1, 16))


def test_drafts_fill_mtq_but_finals_still_accepted(tmp_path) -> None:
    """§1.3-2：`_mtq` 12 格全是草稿，定稿仍进 inbox、不被挤掉、终态 15 全发布。"""
    eng, mt, events = _engine(tmp_path, feeder=False)
    _start_inflight(eng, mt)
    for i in range(12):
        eng._mtq.put_nowait(
            (-(i + 1), f"draft{i}", True, time.perf_counter(), 1, -(i + 1), None)
        )
    assert eng._mtq.full()

    for row in range(2, 17):
        eng._enqueue_mt(row, f"final{row}", 1, row)
    assert len(eng._mt_inbox) == 15
    assert _errors(events) == [], "草稿占满不能导致定稿被拒"

    mt.gate.set()
    want = set(range(1, 17))
    assert _pump(eng, lambda: len(_published_rows(events) & want) == 16)
    _finish_manual(eng)
    assert _errors(events) == []


def test_same_row_replacement_publishes_new_rev(tmp_path) -> None:
    """§1.3-3：rev1 记 superseded（实际移除），rev2 正常发布。"""
    eng, mt, events = _engine(tmp_path, feeder=False)
    _start_inflight(eng, mt)
    eng._enqueue_mt(2, "part", 1, 2)
    eng._enqueue_mt(2, "part of that pool.", 2, 2)
    assert eng._mt_superseded == [{"row": 2, "rev": 1, "by_rev": 2}]

    mt.gate.set()
    assert _pump(eng, lambda: 2 in _published_rows(events))
    _finish_manual(eng)


def test_stop_drains_full_inbox_before_stopped(tmp_path) -> None:
    """§1.3-4：满队时停止，已接纳定稿全部结案，`stopped` 在最后一条之后。"""
    eng, events = _bare_engine(tmp_path)
    mt = BlockingMT()
    eng._mt = mt
    eng.start(capture=False)

    eng._enqueue_mt(1, "inflight", 1, 1)
    assert mt.entered.wait(2.0)
    # 先填满 `_mtq` 12 格，再投 inbox 16 条：瞬时 29 条 = 1 在译 + 12 + 16。
    for i in range(12):
        eng._mtq.put_nowait(
            (100 + i, f"q{i}", False, time.perf_counter(), 1, 100 + i, None)
        )
    for row in range(2, 18):
        eng._enqueue_mt(row, f"final{row}", 1, row)
    p = eng.pending
    assert p["queued_finals"] == 28 and p["inbox"] == 16 and p["inflight"] == 1

    stopper = threading.Thread(target=eng.stop, daemon=True)
    stopper.start()
    mt.gate.set()
    assert _wait(
        lambda: any(e.kind == "status" and e.text == "stopped" for e in events), 15.0
    )
    assert _published_rows(events) == set(range(1, 18)) | set(range(100, 112))
    idx_stopped = next(
        i for i, e in enumerate(events) if e.kind == "status" and e.text == "stopped"
    )
    idx_last = max(i for i, e in enumerate(events) if e.kind == "translation")
    assert idx_last < idx_stopped


def test_inbox_overflow_rejects_thirtieth(tmp_path) -> None:
    """§1.3-5a：16 inbox + 12 `_mtq` + 1 在译占满，第 30 条立即显式失败。"""
    eng, mt, events = _engine(tmp_path, feeder=False)
    _start_inflight(eng, mt)
    for i in range(12):
        eng._mtq.put_nowait(
            (100 + i, f"q{i}", False, time.perf_counter(), 1, 100 + i, None)
        )
    for row in range(2, 18):
        eng._enqueue_mt(row, f"final{row}", 1, row)
    p = eng.pending
    assert p["queued_finals"] == 28 and p["inflight"] == 1 and p["inbox"] == 16

    eng._enqueue_mt(30, "overflow", 1, 30)
    dropped = _errors(events)
    assert len(dropped) == 1
    assert dropped[0].meta.get("reason") == "queue_overflow_final_dropped"
    assert (dropped[0].meta.get("row"), dropped[0].meta.get("rev")) == (30, 1)

    mt.gate.set()
    want = set(range(1, 18)) | set(range(100, 112))
    assert _pump(eng, lambda: _published_rows(events) >= want, 15.0)
    _finish_manual(eng)
    assert _published_rows(events) >= want


def test_tail_packet_accepted_with_free_slot(tmp_path) -> None:
    """§1.3-5b：有空位时已获准尾包入队成功、不被拒、最终 published。"""
    eng, mt, events = _engine(tmp_path, feeder=False)
    _start_inflight(eng, mt)
    eng._enqueue_mt(2, "second", 1, 2)
    eng._enqueue_mt(9, "tail packet", 1, 9)
    assert _errors(events) == []

    mt.gate.set()
    assert _pump(eng, lambda: 9 in _published_rows(events))
    _finish_manual(eng)
    assert eng._mt_stale_dropped == 0


# ---------------------------------------------------------------- B1a / B1b / B2 / B3
class StepMT:
    """每条翻译都停在 `release` 上，测试逐条放行，精确停在任意中间态。"""

    name = "step-mt"
    supports_context = False
    glossary_mode = "none"

    def __init__(self) -> None:
        self.calls = 0
        self.entered: queue.Queue[str] = queue.Queue()
        self.release: queue.Queue[int] = queue.Queue()

    def translate(self, text, context=None, *, terms=None) -> str:
        self.calls += 1
        self.entered.put(text)
        self.release.get(timeout=15)
        return "T:" + text


class _CloseWithTail:
    """close() 阻塞；放行时在 close 内部补交一条尾包（模拟识别器刷最后一句）。"""

    name = "close-tail"
    provides_translation = False

    def __init__(self, eng: Engine) -> None:
        self.eng = eng
        self.entered = threading.Event()
        self.gate = threading.Event()
        self.closed = False

    def close(self) -> None:
        self.entered.set()
        self.gate.wait(5)
        self.eng._enqueue_mt(9, "close tail", 1, 9)
        self.closed = True


def test_b1a_feeder_waits_for_close_tail(tmp_path) -> None:
    """B1a：close 未返回、队列空、在途 0，feeder 也不能退；尾包要 published 在 stopped 前。"""
    eng, events = _bare_engine(tmp_path)
    eng._mt = FastMT()
    asr = _CloseWithTail(eng)
    eng._asr = asr
    eng.start(capture=False)

    stopper = threading.Thread(target=eng.stop, daemon=True)
    stopper.start()
    assert asr.entered.wait(3.0), "应进入 close()"
    # `_stop` 已置、inbox/held 空、在途 0，但 close 还没返回 -> feeder 不能 done
    assert eng._feeder_stop.is_set() is False
    assert eng._feeder_done.is_set() is False
    assert eng.draining

    asr.gate.set()
    assert _wait(
        lambda: any(e.kind == "status" and e.text == "stopped" for e in events), 5.0
    )
    assert 9 in _published_rows(events)
    idx_tail = next(
        i for i, e in enumerate(events) if e.kind == "translation" and e.seg_id == 9
    )
    idx_stopped = next(
        i for i, e in enumerate(events) if e.kind == "status" and e.text == "stopped"
    )
    assert idx_tail < idx_stopped


def test_b1b_feeder_waits_for_accepted_callback(tmp_path) -> None:
    """B1b：inbox 空但已获准回调还在途，feeder 不能退；放行后 published 在 stopped 前。"""
    eng, events = _bare_engine(tmp_path)
    eng._mt = FastMT()
    eng.start(capture=False)
    sink = eng._asr.sink
    entered, gate = threading.Event(), threading.Event()

    def slow_final(seg_id, src, dst, **_kw) -> None:
        entered.set()
        gate.wait(5.0)
        eng._enqueue_mt(seg_id, "late final", 1, seg_id)

    eng._on_asr_final = slow_final
    caller = threading.Thread(target=lambda: sink(9, "late final", ""), daemon=True)
    caller.start()
    assert entered.wait(3.0), "回调应已通过入口闸门"

    stopper = threading.Thread(target=eng.stop, daemon=True)
    stopper.start()
    assert _wait(lambda: eng._feeder_stop.is_set(), 3.0)
    assert not eng._feeder_done.is_set(), "在途回调未归零，feeder 不能退"

    gate.set()
    assert _wait(
        lambda: any(e.kind == "status" and e.text == "stopped" for e in events), 5.0
    )
    caller.join(2.0)
    assert 9 in _published_rows(events)
    idx_tail = next(
        i for i, e in enumerate(events) if e.kind == "translation" and e.seg_id == 9
    )
    idx_stopped = next(
        i for i, e in enumerate(events) if e.kind == "status" and e.text == "stopped"
    )
    assert idx_tail < idx_stopped


def test_b2_pending_counts_transfer_once(tmp_path) -> None:
    """B2：转交瞬间取 `pending`，同一条只出现一次，`queued` 不因转交跳增。

    构造「held 已取出、`_mtq` 满」的中间态：`_feeder_step` 返回 False，
    但 pending 里 inbox(含 held) 仍是 1，不会变成 2。
    """
    eng, mt, _events = _engine(tmp_path, feeder=False)
    _start_inflight(eng, mt)
    for i in range(12):
        eng._mtq.put_nowait(
            (-(i + 1), f"draft{i}", True, time.perf_counter(), 1, -(i + 1), None)
        )
    eng._enqueue_mt(2, "final2", 1, 2)

    before = eng.pending
    assert before["queued_finals"] == 1 and before["inbox"] == 1

    assert eng._feeder_step() is False, "`_mtq` 满，转交应停在 held"
    during = eng.pending
    assert during["queued_finals"] == 1, "同一条不能被算两次"
    assert during["inbox"] == 1, "held 计入 inbox 占用"

    eng._mtq.get_nowait()          # 腾一格
    assert eng._feeder_step() is True
    after = eng.pending
    assert after["queued_finals"] == 1 and after["inbox"] == 0

    _finish_manual(eng)


def test_b3_full_queue_counts_and_tail_packet(tmp_path) -> None:
    """B3 四步：28 -> 27 -> 28；尾包 published 先于 stopped。"""
    mt = StepMT()
    eng, mt, events = _engine(tmp_path, feeder=True, mt=mt)
    eng._enqueue_mt(1, "inflight", 1, 1)
    assert _pump(eng, lambda: not mt.entered.empty(), 2.0)

    # ① 29 条占满：1 在译 + 12 `_mtq` + 16 inbox
    for i in range(12):
        eng._mtq.put_nowait(
            (100 + i, f"q{i}", False, time.perf_counter(), 1, 100 + i, None)
        )
    for row in range(2, 18):
        eng._enqueue_mt(row, f"final{row}", 1, row)
    p = eng.pending
    assert p["queued_finals"] == 28 and p["inflight"] == 1 and p["inbox"] == 16

    # ② feeder 不在锁内等容量：测试线程立刻拿得到共享锁
    got = eng._mt_gate_lock.acquire(timeout=0.5)
    assert got, "等容量不能占着 `_mt_gate_lock`"
    eng._mt_gate_lock.release()

    # ③ 完成一次转交：放行第 1 条 -> MT 取下一条 -> feeder 补一格
    mt.release.put(1)
    assert _wait(
        lambda: eng.pending["queued_finals"] == 27
        and eng.pending["inbox"] == 15
        and eng.pending["inflight"] == 1,
        3.0,
    ), f"转交后应为 27/1，实际 {eng.pending}"

    # ④ 尾包入队后回到 28
    eng._enqueue_mt(99, "tail packet", 1, 99)
    assert eng.pending["queued_finals"] == 28

    stopper = threading.Thread(target=eng.stop, daemon=True)
    stopper.start()
    want = set(range(1, 18)) | set(range(100, 112)) | {99}
    end = time.monotonic() + 20.0
    while time.monotonic() < end:
        if not mt.entered.empty():
            mt.release.put(1)
        if any(e.kind == "status" and e.text == "stopped" for e in events):
            break
        time.sleep(0.005)
    assert any(e.kind == "status" and e.text == "stopped" for e in events)
    assert _published_rows(events) >= want
    idx_tail = next(
        i for i, e in enumerate(events) if e.kind == "translation" and e.seg_id == 99
    )
    idx_stopped = next(
        i for i, e in enumerate(events) if e.kind == "status" and e.text == "stopped"
    )
    assert idx_tail < idx_stopped
