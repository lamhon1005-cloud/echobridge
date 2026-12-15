"""Gemini 同传直通链路回归：连续推流、1 对 1 对齐、顺句草稿与双窗整块渲染。"""
from __future__ import annotations

import os
import time
from types import SimpleNamespace

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from echobridge import capabilities as caps
from echobridge.config import AppConfig
from echobridge.engine import Engine, PROVISIONAL_MAX_CHARS
from echobridge.events import Event
from echobridge.mt.llm import LlmTranslator, SYSTEM
from echobridge.ui import overlay as O
from echobridge.ui.panel import ControlPanel
from echobridge.ui.textflow import display_units, wrap_lines


def _cfg(provider: str = "gemini_transcribe", src: str = "zh", dst: str = "en") -> AppConfig:
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = provider
    cfg.asr.language = "auto"
    cfg.azure.language = cfg.mt.source_lang = src
    cfg.mt.target_lang = dst
    cfg.mt.provider = "deepseek"
    cfg.ui.motion = "off"
    cfg.ui.overlay_width = 1000
    cfg.ui.overlay_height = 320
    cfg.save = lambda *a, **kw: None
    return cfg


class _FakeMt:
    name = "deepseek"
    streaming = True
    supports_context = True
    glossary_mode = "prompt"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def translate_stream(self, text, context=None, *, on_progress=None, terms=None, **kwargs):
        self.calls.append(text)
        if on_progress:
            on_progress(text[:2])
            on_progress(text)
        return f"EN:{text}"

    def translate(self, text, context=None, terms=None):
        self.calls.append(text)
        return f"EN:{text}"


class _FakeGemini:
    name = "gemini_transcribe"
    continuous_audio = True
    uses_server_turns = True
    keep_server_turn_open = True
    provides_translation = False
    last_decode_ms = 1.0
    dropped_ms = 0.0

    def __init__(self) -> None:
        self.text = ""
        self.final = None
        self.segments: list[int] = []

    def warmup(self): return 0.0
    def set_segment(self, seg): self.segments.append(seg)
    def reset(self): pass
    def close(self): pass
    def bind_stream_audit(self, cb): pass
    def bind_final_sink(self, cb): self._sink = cb
    def take_sentence_flag(self): return self.final is not None

    def accept(self, _pcm):
        return self.final if self.final is not None else self.text

    def take_final(self, _seg):
        t, self.final = self.final, None
        return (t, "") if t is not None else None


def _frame(seq: int, t: float):
    from echobridge.engine import Frame
    return Frame(seq, t, np.zeros(320, dtype=np.float32))


def test_capabilities_direct_turn_matrix():
    cfg = _cfg()
    assert caps.uses_direct_turn_interp(cfg)
    assert not caps.uses_live_caption_units(cfg)
    assert not caps.uses_spoken_reading_groups(cfg)
    assert not caps.uses_caption_en_audit(cfg)

    cfg.mt.provider = "passthrough"
    assert not caps.uses_direct_turn_interp(cfg)

    cfg2 = _cfg(provider="azure_mai_sdk")
    assert not caps.uses_direct_turn_interp(cfg2)


def test_display_units_direct_returns_whole_turn():
    cfg = _cfg()
    text = "第一句。第二句！第三句？"
    assert display_units(text, cfg) == [text]
    # 其他引擎仍按句分块（行为不变）
    cfg2 = _cfg(provider="volc")
    assert len(display_units(text, cfg2)) >= 2


def test_llm_prompt_sequential_rules_and_max_tokens_relaxed():
    assert "顺句直译" in SYSTEM and "保持开放" in SYSTEM and "不猜" in SYSTEM
    cfg = _cfg()
    cfg.mt.api_key = "k"
    tr = LlmTranslator(cfg.mt, client_factory=lambda **kw: None)
    req = tr.prepare_request("字" * 1000)
    assert req["payload"]["max_tokens"] == 1200
    assert PROVISIONAL_MAX_CHARS == 600


def test_direct_engine_draft_and_same_text_promotion_zero_extra_call():
    cfg = _cfg()
    events: list[Event] = []
    eng = Engine(cfg, events.append)
    fake = _FakeGemini()
    mt = _FakeMt()
    eng._asr = fake
    eng._translate = True
    eng._provisional_on = True
    eng._mt = mt
    eng._mai_draft_enabled = True
    eng._glossary = None
    eng._term_watch = None

    # 连续直通：首个 interim 才建段
    fake.text = "如果我们把所有资源"
    eng._process(_frame(1, 0.0), 0.0, 0.0)
    assert eng._seg is not None and eng._seg.id == 1
    assert fake.segments == [1]

    # 模拟已经说了 1 秒，触发首译草稿
    eng._seg.t_onset = time.perf_counter() - 1.0
    eng._process(_frame(2, 0.1), 0.1, 0.0)
    job = eng._mai_draft_job
    assert job is not None and job[2] is True and job[0] == 1
    eng._execute_mt(job, False)
    drafts = [e for e in events if e.kind == "draft_translation" and e.text == "EN:如果我们把所有资源"]
    assert drafts, events
    assert eng._direct_drafts[1][0] == "如果我们把所有资源"

    # 服务端 final 只差末尾句号：定稿 0ms 晋升，不再调用翻译接口
    calls_before = len(mt.calls)
    fake.final = "如果我们把所有资源。"
    eng._process(_frame(3, 0.2), 0.2, 0.0)
    assert eng._seg is None
    # 取出最终翻译任务并执行
    assert len(eng._mt_inbox) == 1
    item = eng._mt_inbox.popleft()
    eng._execute_mt(item, False)
    assert len(mt.calls) == calls_before
    finals = [e for e in events if e.kind == "translation" and not e.meta.get("stream_preview")]
    assert finals and finals[-1].text == "EN:如果我们把所有资源"
    assert finals[-1].meta["rev"] == 1


def test_direct_engine_second_turn_gets_new_segment_id():
    cfg = _cfg()
    events: list[Event] = []
    eng = Engine(cfg, events.append)
    fake = _FakeGemini()
    eng._asr = fake
    eng._translate = False
    eng._provisional_on = False
    eng._mt = None
    eng._term_watch = None

    fake.text = "第一回合"
    eng._process(_frame(1, 0.0), 0.0, 0.0)
    assert eng._seg.id == 1
    fake.text = "第一回合结束"
    eng._process(_frame(2, 0.1), 0.1, 0.0)
    assert eng._seg.id == 1  # 未闭合回合不提前开新行
    fake.final = "第一回合结束。"
    eng._process(_frame(3, 0.2), 0.2, 0.0)
    fake.text = "第二回合开始"
    eng._process(_frame(4, 0.3), 0.3, 0.0)
    assert eng._seg.id == 2
    finals = [e for e in events if e.kind == "final"]
    assert [(e.seg_id, e.text) for e in finals] == [(1, "第一回合结束。")]


def test_panel_and_overlay_direct_one_segment_one_block(qapp):
    cfg = _cfg()
    panel, ov = ControlPanel(cfg), O.Overlay(cfg)
    panel.resize(780, 700)
    ov.resize(cfg.ui.overlay_width, cfg.ui.overlay_height)
    panel.show(); ov.show(); qapp.processEvents()
    try:
        src1 = "第一句完整的话。第二句也很完整。"
        dst1 = "The first sentence is complete. The second one is complete too."
        src2 = "下一回合只有一句。"
        dst2 = "The next turn has only one sentence."
        for v in (panel, ov):
            v.apply_event(Event("final", 1, src1, meta={"rev": 1, "vid": 1, "seg": 1}))
            v.apply_event(Event("translation", 1, dst1, meta={
                "rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 1, "cover_text": src1,
            }))
            v.apply_event(Event("final", 2, src2, meta={"rev": 1, "vid": 1, "seg": 2}))
            v.apply_event(Event("translation", 2, dst2, meta={
                "rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 1, "cover_text": src2,
            }))
            v._flush_dirty()
            if hasattr(v, "_flush_layout"):
                v._flush_layout()
        qapp.processEvents()
        assert len(panel._blocks[1]) == 1 and len(ov._blocks[1]) == 1
        assert len(panel._blocks[2]) == 1 and len(ov._blocks[2]) == 1
        assert "第一句完整的话" in panel._blocks[1][0].src.text()
        assert "The second one" in " ".join(panel._blocks[1][0].dst.text().split())
        assert ov._blocks[1][0].caption[0] == src1
        assert ov._blocks[1][0].caption[2] == dst1
    finally:
        panel.close(); ov.close()


def test_panel_and_overlay_keep_draft_until_final_translation(qapp):
    cfg = _cfg()
    panel, ov = ControlPanel(cfg), O.Overlay(cfg)
    panel.resize(780, 700)
    ov.resize(cfg.ui.overlay_width, cfg.ui.overlay_height)
    panel.show(); ov.show(); qapp.processEvents()
    try:
        src1 = "机器人和自动化正在快速改变工厂。"
        draft = "Robotics and automation are rapidly changing factories."
        revised = "机器人和自动化技术正在迅速改变现代工厂。"
        final_dst = "Robotics and automation technology is rapidly transforming modern factories."
        for v in (panel, ov):
            v.apply_event(Event("partial", 1, src1, meta={"vid": 1, "seg": 1}))
            v.apply_event(Event("draft_translation", 1, draft, meta={
                "seq": 1, "cover_text": src1, "cover_rev": 0, "attach_rev": 0,
            }))
            v._flush_dirty()
        assert ov._blocks[1][0].caption[2] == draft
        assert "Robotics" in panel._blocks[1][0].dst.text()

        # final 改写原文、终译尚未到达：借 DraftHandoff 保留可读草稿，不闪回 …
        for v in (panel, ov):
            v.apply_event(Event("final", 1, revised, meta={"rev": 1, "vid": 2, "seg": 1}))
            v._flush_dirty()
            if hasattr(v, "_flush_layout"):
                v._flush_layout()
        qapp.processEvents()
        assert ov._blocks[1][0].caption[2] == draft
        assert "Robotics" in panel._blocks[1][0].dst.text()
        assert 1 in ov._draft_handoff.timers and 1 in panel._draft_handoff.timers

        for v in (panel, ov):
            v.apply_event(Event("translation", 1, final_dst, meta={
                "rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 2,
                "cover_text": revised,
            }))
            v._flush_dirty()
            if hasattr(v, "_flush_layout"):
                v._flush_layout()
        qapp.processEvents()
        assert ov._blocks[1][0].caption[2] == final_dst
        assert final_dst in panel._blocks[1][0].dst.text().replace("\n", " ")
    finally:
        panel.close(); ov.close()


def test_wrap_lines_stable_without_tail_rebalance():
    def measure(s: str) -> int:
        return len(s) * 10
    base = "abcdefghij " * 4
    lines1 = wrap_lines(base, measure, 180, balance_tail=False, han_words=False)
    lines2 = wrap_lines(base + "klmnop.", measure, 180, balance_tail=False, han_words=False)
    assert lines2[: len(lines1) - 1] == lines1[:-1]
    assert lines2[-1].startswith(lines1[-1])


def test_overlay_direct_in_place_update_during_wipe(qapp):
    cfg = _cfg()
    cfg.ui.motion = "soft"
    cfg.ui.motion_ms = 450
    ov = O.Overlay(cfg)
    ov.resize(1000, 320)
    ov.history = 2
    ov.show(); qapp.processEvents()
    try:
        ov.apply_event(Event("final", 1, "第一段。", meta={"rev": 1, "vid": 1, "seg": 1}))
        ov.apply_event(Event("translation", 1, "First segment.", meta={
            "rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 1, "cover_text": "第一段。",
        }))
        ov._flush_dirty(); ov._flush_layout(); qapp.processEvents()
        ov.apply_event(Event("final", 2, "第二段开始。", meta={"rev": 1, "vid": 1, "seg": 2}))
        ov._flush_dirty(); ov._flush_layout(); qapp.processEvents()
        assert ov._wipe_busy
        anim = ov._wipe_anim
        assert anim.duration() == 450
        # 动画期间当前行原地长字：允许更新，不打断动画
        ov.apply_event(Event("partial", 2, "第二段开始，继续往下说。", meta={"vid": 2, "seg": 2}))
        ov._dirty_timer.stop()
        ov._flush_dirty()
        qapp.processEvents()
        assert ov._wipe_anim is anim and anim.duration() == 450
        assert "继续往下说" in ov._blocks[2][0].caption[0]
    finally:
        ov.close()


INTERVIEW_563 = (
    "Can I ask you about China? It's, you know, this time last year, many people at the "
    "same conference said it was a good opportunity, remains a good opportunity. It's "
    "structurally bullish. It's still a good opportunity. The market doesn't seem to be "
    "responding. Just your sense if are we too bearish? Are we just not patient enough? "
    "How do you look at the Chinese market? So we're about to celebrate next year, we'll "
    "celebrate 40 years in Hong Kong. We've had a JV in China for over 20 years. You know, "
    "the innovation that's happening in China is amazing. Precisely."
)


def test_direct_engine_soft_cut_long_interview_splits_segments_and_promotes_drafts():
    import re as _re

    from echobridge.asr.factory import build_asr

    cfg = _cfg(provider="gemini_transcribe", src="en", dst="zh")
    cfg.gemini_transcribe.api_key = "AIza-offline-test-key-12345"
    cfg.gemini_transcribe.auto_language = True
    asr = build_asr(cfg)
    asr._closed = True  # accept() 只返回 _current_text()，不走网络
    events: list[Event] = []
    eng = Engine(cfg, events.append)
    mt = _FakeMt()
    eng._asr = asr
    eng._translate = True
    eng._provisional_on = True
    eng._mt = mt
    eng._mai_draft_enabled = True
    eng._glossary = None
    eng._term_watch = None
    notes: list[tuple[str, dict]] = []
    orig_note = eng._mt_note
    eng._mt_note = lambda kind, **kw: (notes.append((kind, kw)), orig_note(kind, **kw))

    sample = INTERVIEW_563
    seq = 0
    shown_len = 0
    shrinks = 0

    def drain_finals() -> None:
        while True:
            try:
                item = eng._mt_inbox.popleft()
            except IndexError:
                break
            eng._execute_mt(item, False)

    for n in range(10, len(sample) + 1, 25):
        asr._handle({"serverContent": {"interimInputTranscription": {"text": sample[:n]}}})
        if asr.take_sentence_flag():
            shown_len = 0  # 本帧会落句并换新段：显示长度重新计
        else:
            cur = asr._current_text()
            if len(cur) < shown_len:
                shrinks += 1
            shown_len = len(cur)
        seq += 1
        eng._process(
            _frame(seq, n * 0.2), time.perf_counter(), 0.0,
        )
        # 每帧把当前展示文本作为草稿送译一次（模拟 0.65s 草稿节奏）
        if eng._seg is not None:
            seg = eng._seg
            now = time.perf_counter()
            seg.t_onset = now - 1.0
            seg.last_prov_t = now - 10.0
            seg.last_prov_len = -100
            eng._maybe_provisional(seg, now)
            job = eng._mai_draft_job
            if job is not None:
                eng._mai_draft_job = None
                eng._execute_mt(job, False)
        drain_finals()

    # 末尾补发整段 563 字 raw_final：只剩最后 1–2 句新段
    asr._handle({"serverContent": {"inputTranscription": {"text": sample}}})
    seq += 1
    eng._process(_frame(seq, 999 * 0.2), time.perf_counter(), 0.0)
    drain_finals()

    finals = [e for e in events if e.kind == "final" and not e.meta.get("placeholder")]
    assert len(finals) == 6
    assert [e.seg_id for e in finals] == [1, 2, 3, 4, 5, 6]
    for e in finals:
        ends = _re.findall(r"[.?!]+(?=\s|$)", e.text)
        assert 1 <= len(ends) <= 2, e.text
        assert len(e.text) <= 220
    assert finals[-1].text == (
        "You know, the innovation that's happening in China is amazing. Precisely."
    )
    # 全文 0 重复 0 漏字
    assert " ".join(e.text for e in finals) == sample
    assert shrinks == 0
    # 5 个软切段全部命中同文 0ms 晋升；只有末尾真 final 段调用一次终译
    promoted_rows = [kw.get("row") for kind, kw in notes if kind == "mt_promote"]
    assert promoted_rows == [1, 2, 3, 4, 5]
    assert mt.calls.count(finals[-1].text) == 1
    # 每段都有译文事件
    translated = {e.seg_id for e in events if e.kind == "translation"}
    assert translated == {1, 2, 3, 4, 5, 6}


def test_direct_provisional_draft_not_stuck_at_600_chars():
    cfg = _cfg(provider="gemini_transcribe", src="en", dst="zh")
    events: list[Event] = []
    eng = Engine(cfg, events.append)
    fake = _FakeGemini()
    mt = _FakeMt()
    eng._asr = fake
    eng._translate = True
    eng._provisional_on = True
    eng._mt = mt
    eng._mai_draft_enabled = True
    eng._glossary = None
    eng._term_watch = None

    long_text = ("alpha beta gamma delta epsilon zeta eta theta " * 15).strip()
    assert len(long_text) > PROVISIONAL_MAX_CHARS
    fake.text = long_text
    eng._process(_frame(1, 0.0), 0.0, 0.0)
    job = eng._mai_draft_job
    assert job is not None
    assert len(job[1]) == len(long_text) > PROVISIONAL_MAX_CHARS


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


class _IncMt:
    """顺句增量翻译桩：每轮返回下一段仅「新增」译文，记录送的原文切片。"""

    name = "deepseek"
    incremental = streaming = supports_context = True
    glossary_mode = "prompt"

    def __init__(self, *answers: str) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, object]] = []

    def translate_stream(self, text, step, *, on_progress=None, terms=None, **opts):
        self.calls.append((text, step))
        ans = self.answers.pop(0)
        if on_progress is not None:
            on_progress(ans)
        return ans


def test_direct_turn_restores_spoken_interpreter_and_appends_only_new_tail():
    """Gemini 直通 + DeepSeek 必须继续走顺句解释器：定稿只译新增尾巴，不改写已读译文。"""
    cfg = _cfg()
    assert caps.uses_direct_turn_interp(cfg)
    events: list[Event] = []
    eng = Engine(cfg, events.append)
    fake = _FakeGemini()
    mt = _IncMt("In the first half, our R&D spending,", "continued to grow.")
    eng._asr = fake
    eng._translate = True
    eng._provisional_on = True
    eng._mt = mt
    eng._glossary = None
    eng._term_watch = None
    # 生产 start() 的同一判定：直通路径不能再把顺句解释器关掉
    assert eng._wants_spoken_interpreter() is True
    eng._open_spoken_interpreter()
    eng._mai_draft_enabled = False
    eng._live_caption_done = True

    # 草稿：带停顿的稳定前缀先译出并上屏
    fake.text = "上半年，我们的研发投入，"
    eng._process(_frame(1, 0.0), 0.0, 0.0)
    assert len(eng._mtq.queue) == 1
    draft_item = eng._take_mt(0.1)
    eng._execute_mt(draft_item, False)
    drafts = [e for e in events if e.kind == "draft_translation"]
    assert drafts and drafts[-1].text == "In the first half, our R&D spending,"
    assert [c[0] for c in mt.calls] == ["上半年，我们的研发投入，"]

    # 定稿仅追加「继续增长。」：只翻译新增尾巴，整句译文保留已读前缀并向后续写
    fake.final = "上半年，我们的研发投入，继续增长。"
    eng._process(_frame(3, 0.2), 0.2, 0.0)
    with eng._mt_gate_lock:
        while eng._mt_inbox:
            eng._mtq.put_nowait(eng._mt_inbox.popleft())
    final_item = eng._take_mt(0.1)
    eng._execute_mt(final_item, False)
    assert [c[0] for c in mt.calls] == ["上半年，我们的研发投入，", "继续增长。"]
    finals = [e for e in events if e.kind == "translation"]
    assert finals and finals[-1].text == "In the first half, our R&D spending, continued to grow."
    assert finals[-1].text.startswith(drafts[-1].text)
    assert not [e for e in events if e.kind == "error"]
