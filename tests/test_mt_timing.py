"""P4-04-T1：翻译计时的直接分段与闭合。

A 的要求：
  - 直接记入队、出队、调用起止，不再用"总耗时减准备"反推排队；
  - 排队 / 准备 / 日志开销 / 调用四段之和与总耗时闭合；
  - 负值明确报异常，不截零。

用可控时钟 + 阻塞日志替身；不接云端。
"""

from __future__ import annotations

import json
import threading
import time
import types

import pytest

from echobridge import bench
from echobridge.config import AppConfig
from echobridge.engine import Engine
from echobridge.mt.glossary import Glossary, Term, plan_injection as real_plan_injection
import echobridge.engine as engine_mod


class ManualClock:
    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def set(self, t: float) -> None:
        self.t = t


class FakeMt:
    name = "fake"
    supports_context = True
    glossary_mode = "prompt"

    def __init__(self, clock: ManualClock, call_end: float) -> None:
        self.clock = clock
        self.call_end = call_end
        self.calls = []
        self.done = threading.Event()

    def translate(self, text, context=None, *, terms=None):
        self.calls.append({"text": text, "terms": terms})
        self.clock.set(self.call_end)
        self.done.set()
        return "译文"


@pytest.fixture(autouse=True)
def _clean_bench():
    old = bench.ALLOW_TEXT
    bench.close()
    yield
    bench.close()
    bench.ALLOW_TEXT = old


def _read(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def _run(tmp_path, monkeypatch, *, plan_done: float, call_end: float):
    path = tmp_path / "timing.jsonl"
    bench.bind(path, probe="mt_timing")
    captured = []
    bench.subscribe(captured.append)

    real_note = bench.note

    def note_wrapper(kind, **fields):
        # 日志阻塞替身：mt_glossary 构造/写入花 200ms
        if kind == "mt_glossary":
            clock.set(1.25)
        real_note(kind, **fields)

    clock = ManualClock(1.0)
    monkeypatch.setattr(engine_mod.bench, "note", note_wrapper)

    def plan_wrapper(*args, **kwargs):
        p = real_plan_injection(*args, **kwargs)
        clock.set(plan_done)
        return p

    monkeypatch.setattr(engine_mod, "plan_injection", plan_wrapper)

    cfg = AppConfig()
    cfg.mt.target_lang = "zh"
    cfg.mt.glossary_domain = "general"
    cfg.asr.language = "en"
    cfg.azure.language = "en"
    eng = Engine(cfg, lambda _e: None, clock=clock)
    eng._translate = True
    eng._mt = FakeMt(clock, call_end)
    eng._glossary = Glossary(
        [Term("Series B", "B轮融资", "en", "zh", "general", True)]
    )

    eng._mtq.put_nowait((1, "Series B", False, 0.0, 1, 1))
    t = threading.Thread(target=eng._mt_loop, daemon=True)
    t.start()
    assert eng._mt.done.wait(2.0), "MT 线程没有处理任务"
    eng._stop.set()
    t.join(2.0)
    assert not t.is_alive()
    bench.close()
    return path, captured, eng


def test_segments_sum_and_log_cost_is_overhead(tmp_path, monkeypatch):
    path, captured, _ = _run(
        tmp_path, monkeypatch, plan_done=1.05, call_end=1.75
    )
    rec = [r for r in _read(path) if r["kind"] == "mt"][0]
    assert rec["wait_ms"] == 1000.0          # 0 → 1.0
    assert rec["prepare_ms"] == 50.0         # 1.0 → 1.05
    assert rec["overhead_ms"] == 200.0       # 1.05 → 1.25（日志替身）
    assert rec["call_ms"] == 500.0           # 1.25 → 1.75
    assert rec["total_ms"] == 1750.0         # 0 → 1.75
    assert abs(rec["closure_ms"]) < 0.05
    assert rec["timing_error"] == ""
    assert rec["ok"] is True

    sub = [r for r in captured if r["kind"] == "mt"][0]
    assert sub == rec


def test_negative_segment_reports_error_without_clamping(tmp_path, monkeypatch):
    events = []
    # 先不经过 _run 的事件参数，直接复制其流程，便于收事件
    path = tmp_path / "neg.jsonl"
    bench.bind(path, probe="mt_timing_negative")
    real_note = bench.note

    def note_wrapper(kind, **fields):
        if kind == "mt_glossary":
            clock.set(1.10)
        real_note(kind, **fields)

    clock = ManualClock(1.0)
    monkeypatch.setattr(engine_mod.bench, "note", note_wrapper)

    def plan_wrapper(*args, **kwargs):
        p = real_plan_injection(*args, **kwargs)
        clock.set(0.95)  # 比出队时刻还早 → prepare 为负
        return p

    monkeypatch.setattr(engine_mod, "plan_injection", plan_wrapper)

    cfg = AppConfig()
    cfg.mt.target_lang = "zh"
    cfg.mt.glossary_domain = "general"
    cfg.asr.language = "en"
    cfg.azure.language = "en"
    eng = Engine(cfg, events.append, clock=clock)
    eng._translate = True
    eng._mt = FakeMt(clock, 1.00)  # 比 call_start(1.10) 早 → call 为负
    eng._glossary = Glossary(
        [Term("Series B", "B轮融资", "en", "zh", "general", True)]
    )
    eng._mtq.put_nowait((1, "Series B", False, 0.0, 1, 1))
    t = threading.Thread(target=eng._mt_loop, daemon=True)
    t.start()
    assert eng._mt.done.wait(2.0)
    eng._stop.set()
    t.join(2.0)
    bench.close()

    rec = [r for r in _read(path) if r["kind"] == "mt"][0]
    assert rec["prepare_ms"] == -50.0, "负值必须原样记录，不能截零"
    assert rec["call_ms"] == -100.0
    assert "negative" in rec["timing_error"]
    assert any("翻译计时异常" in e.text for e in events)


# ------------------------------------------------------------------ 草稿入队时钟
def _draft_engine(clock: ManualClock, call_end: float):
    """造一个能走真实草稿路径的引擎：段→行映射就位，消费端不会把草稿当"已收口"。"""
    cfg = AppConfig()
    cfg.mt.target_lang = "zh"
    cfg.asr.language = "en"
    cfg.azure.language = "en"
    eng = Engine(cfg, lambda _e: None, clock=clock)
    eng._provisional_on = True
    eng._mt = FakeMt(clock, call_end)
    seg = types.SimpleNamespace(
        id=7, t_onset=0.0, text="我们现在开始吧，各位。", last_prov_t=0.0, last_prov_len=0
    )
    row_id, _ = eng._rows.preview(seg.id, seg.text)  # 建立段→行映射
    eng._seg = seg
    return eng, seg, row_id


def test_draft_enqueue_uses_engine_clock_not_audio_now(tmp_path):
    """调用方节流时间不能充当 MT 入队时间：入队戳必须是引擎时钟，否则等待为负。"""
    path = tmp_path / "draft.jsonl"
    bench.bind(path, probe="mt_timing_draft")
    clock = ManualClock(1000.0)
    eng, seg, row_id = _draft_engine(clock, call_end=1000.5)

    # 受控双时钟：节流时间 1010.0 与引擎时钟 1000.0 不同源（回放就是合成帧时钟）
    eng._maybe_provisional(seg, now=1010.0)
    item = eng._mtq.queue[0]
    assert item[0] == row_id and item[2] is True
    assert item[3] == 1000.0, "草稿入队时间戳必须取 self._clock()"

    t = threading.Thread(target=eng._mt_loop, daemon=True)
    t.start()
    assert eng._mt.done.wait(2.0), "正常草稿应该照常翻译"
    eng._stop.set()
    t.join(2.0)
    bench.close()

    rec = [r for r in _read(path) if r["kind"] == "mt"][0]
    assert rec["wait_ms"] >= 0.0
    assert rec["wait_ms"] == 0.0
    assert rec["timing_error"] == "", "统一时钟后不应再有负等待"
    assert rec["ok"] is True
    assert eng._mt.calls and "我们现在" in eng._mt.calls[0]["text"]


def test_stale_draft_expires_through_real_enqueue(tmp_path):
    """过期判断也用同一时钟：超过 stale_s 的草稿不送翻译、不留记录。"""
    path = tmp_path / "draft_stale.jsonl"
    bench.bind(path, probe="mt_timing_draft_stale")
    clock = ManualClock(1000.0)
    eng, seg, row_id = _draft_engine(clock, call_end=1000.5)

    # 受控双时钟：旧实现会把节流时间 1010 记成 t_enq，过期判断随之失效
    eng._maybe_provisional(seg, now=1010.0)
    assert eng._mtq.qsize() == 1
    assert eng._mtq.queue[0][3] == 1000.0
    clock.set(1000.0 + eng.cfg.interim.stale_s + 1.0)  # 消费前就过期

    t = threading.Thread(target=eng._mt_loop, daemon=True)
    t.start()
    for _ in range(50):
        if eng._mtq.empty():
            break
        time.sleep(0.02)
    eng._stop.set()
    t.join(2.0)
    bench.close()

    assert eng._mtq.empty(), "过期草稿应被消费端取走并丢弃"
    assert eng._mt.calls == [], "过期草稿不得送去翻译"
    assert not path.exists() or [r for r in _read(path) if r["kind"] == "mt"] == []
