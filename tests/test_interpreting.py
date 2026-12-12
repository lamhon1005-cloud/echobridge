"""Offline interpreting replays. No provider keys or microphone required."""
import json
import os
import threading
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from echobridge.config import AppConfig
from echobridge.engine import Engine
from echobridge.events import Event
from echobridge.mt import interpreting as ip
from echobridge.mt.base import TranslationError
from echobridge.mt.deepseek import build
from echobridge.mt.glossary import Glossary, Term, TermHint


class Fake:
    name = "deepseek"
    incremental = streaming = supports_context = True
    glossary_mode = "prompt"

    def __init__(self, *responses):
        self.responses = iter(responses)
        self.calls = []

    def translate_stream(self, text, step, *, terms, on_progress, **options):
        self.calls.append((text, step, terms))
        answer = next(self.responses)
        if callable(answer):
            return answer(on_progress)
        on_progress(answer)
        return answer


def engine(*answers, provider="gemini_transcribe", src="zh"):
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = provider
    cfg.mt.provider = "deepseek"
    cfg.azure.language = cfg.mt.source_lang = cfg.asr.language = src
    cfg.mt.target_lang = "en" if src == "zh" else "zh"
    events = []
    eng = Engine(cfg, events.append)
    eng._mt = Fake(*answers)
    eng._interpreter = ip.Session(ip.Boundaries(None, src, cfg.mt.target_lang, None))
    eng._clock = lambda: 5.
    return eng, events


def deliver(eng, text, *, row=1, draft=False):
    line = eng._book.get(row)
    rev = line.rev if draft else line.apply_source(text)
    assert rev is not None
    eng._interpreter.latest[row] = (rev, text)
    eng._execute_mt((row, text, draft, 4.9, rev, row), False)


def visible(events):
    assert not [e for e in events if e.kind == "error"]
    values = [e.text for e in events if e.kind in ("translation", "draft_translation")]
    assert all(b.startswith(a) for a, b in zip(values, values[1:]))
    return values


@pytest.mark.parametrize("provider", ["azure_mai_sdk", "google", "qwen_cloud_asr", "gemini_transcribe", "volc"])
def test_draft_then_final_only_translates_uncovered_source(provider):
    eng, events = engine("In the first half,", "our R&D spending", "rose by 15%.", provider=provider)
    deliver(eng, "上半年，", draft=True)
    deliver(eng, "上半年，我们的研发投入", draft=True)
    deliver(eng, "上半年，我们的研发投入增长了15%。")
    deliver(eng, "上半年我们的研发投入增长了15%！")
    assert visible(events)[-1] == "In the first half, our R&D spending rose by 15%."
    assert [c[0] for c in eng._mt.calls] == ["上半年，", "我们的研发投入", "增长了15%。"]
    assert eng._mt.calls[2][1].target == "In the first half, our R&D spending"


def test_english_first_draft_has_terms(tmp_path):
    eng, events = engine("患者出现心房颤动，", "但无其他症状。", src="en")
    path = tmp_path / "terms.csv"
    path.write_text("source,target,src_lang,dst_lang,domain,mandatory\natrial fibrillation,心房颤动,en,zh,medicine,true\n",
                    encoding="utf8")
    eng.cfg.deepseek.glossary_path = str(path)
    eng.cfg.deepseek.glossary_domain = "medicine"
    eng._build_glossary()
    deliver(eng, "Patients developed atrial fibrillation,", draft=True)
    deliver(eng, "Patients developed atrial fibrillation, but no other symptoms.")
    assert visible(events)[-1] == "患者出现心房颤动，但无其他症状。"
    assert eng._mt.calls[0][2][0].mandatory
    assert not eng._mt.calls[1][2]


def test_required_term_miss_is_not_read_before_verification():
    eng, events = engine("bad wording here", "bad wording here", "Good term here.")
    eng._glossary = Glossary([Term("术语", "Good term", mandatory=True)])
    deliver(eng, "这个术语", draft=True)
    assert not visible(events)
    deliver(eng, "这个术语。")
    assert visible(events)[-1] == "Good term here."
    assert all("bad" not in t for t in visible(events))


@pytest.mark.parametrize("a,b", [("15%", "150%"), ("3.5", "35"), ("10", "-10"), ("can", "cannot"),
                                  ("已经批准", "未批准"), ("300", "3000")])
def test_changed_fact_is_not_an_extension(a, b):
    assert ip.delta(a, b) is None


def test_correct_local_number_then_continue():
    eng, events = engine("Sales rose by 50%,", "15%", "led by exports.")
    deliver(eng, "销售增长50%，", draft=True)
    deliver(eng, "销售增长15%，主要来自出口。")
    assert [c[0] for c in eng._mt.calls] == ["销售增长50%，", "15%", "主要来自出口。"]
    assert visible(events)[-1] == "Sales rose by 50%, 【Correction · 15%】 led by exports."


def test_interrupted_stream_keeps_prefix_for_recovery():
    def fail(progress):
        progress("We have decided to postpone")
        raise TranslationError("offline disconnect")

    eng, events = engine(fail, "to postpone the vote.")
    deliver(eng, "我们决定推迟", draft=True)
    deliver(eng, "我们决定推迟投票。")
    assert eng._mt.calls[-1][1].fragment == "We have decided"
    assert events[-1].text == "We have decided to postpone the vote."


def test_continuation_request_separates_text_and_history():
    cfg = AppConfig()
    cfg.deepseek.api_key = "fake"
    tr = build(cfg)
    step = ip.Continuation([("old", "旧")], "The rate", "比率")
    try:
        req = tr.prepare_request("rose", step, terms=[TermHint("rose", "上升", True)])
        system, user = req["payload"]["messages"]
        assert "顺句" in system["content"]
        data = json.loads(user["content"])
        assert data["text"] == "rose" and data["locked"] == ["The rate", "比率"]
        assert data["required"] == ["rose → 上升"]
        assert req["payload"]["thinking"]["type"] == "disabled"
    finally:
        tr.close()


def test_stable_boundaries_protect_terms_and_numbers():
    b = ip.Boundaries(Glossary([Term("heart failure", "心力衰竭")]), "en", "zh", "")
    for s in ["In patients with severe heart failure and", "In patients with severe heart failure"]:
        assert not b.stable(s, s, 4).endswith("heart")
    assert b.stable("", "今年上半年，", 4) == "今年上半年，"
    assert b.stable("", "我们将投入3.5", 4) == ""
    assert b.stable("", "They spoke to Dr.", 4) == ""


def test_start_drain_and_new_session():
    eng, events = engine("This quarter,", "sales grew.")
    eng._asr = SimpleNamespace(close=lambda: None)
    eng._provisional_on = True
    done = threading.Event()

    def emit(ev):
        events.append(ev)
        if ev.kind == "draft_translation":
            done.set()

    eng._on_event = emit
    eng.start(capture=False)
    try:
        assert eng._live_caption_done and eng._interpreter
        eng._emit(Event("partial", 1, "这个季度，", meta={"vid": 1}))
        assert done.wait(2)
        text = "这个季度，销售增长了。"
        rev = eng._book.get(1).apply_source(text)
        eng._emit(Event("final", 1, text, meta={"vid": 2, "rev": rev}))
        eng._enqueue_mt(1, text, rev, 1)
    finally:
        eng.stop()
    assert visible(events)[-1] == "This quarter, sales grew."


def test_two_windows_keep_words_and_group_boundaries():
    from PySide6.QtWidgets import QApplication
    from echobridge.ui.panel import ControlPanel
    from echobridge.ui.overlay import Overlay
    app = QApplication.instance() or QApplication([])
    eng, _ = engine()
    views = ControlPanel(eng.cfg), Overlay(eng.cfg)
    first = "Sales rose by 50%."
    try:
        for v in views:
            v.apply_event(Event("partial", 1, "销售增长50%。", meta={"vid": 1}))
            v.apply_event(Event("draft_translation", 1, first, meta={"seq": 1, "spoken_breaks": ()}))
            v._flush_dirty()
            v.apply_event(Event("final", 1, "销售增长15%。出口增长。", meta={"vid": 2, "rev": 1}))
            v._flush_dirty()
            assert v._dst_raw[1][0] == first
            full = first + " 【Correction · 15%】 Exports rose."
            v.apply_event(Event("translation", 1, full, meta={"seq": 3, "rev": 1,
                          "spoken_breaks": ((8, len(first)),)}))
            v.apply_event(Event("translation", 1, "rewrite", meta={"seq": 4, "rev": 1, "spoken_breaks": ()}))
            v._flush_dirty()
            app.processEvents()
            assert v._dst_raw[1][0] == full
            assert len(v._blocks[1]) == 2
            assert v._blocks[1][0].dst.text().strip() == first
    finally:
        for v in views:
            v.close()


def test_spacing_filler_and_punctuation_do_not_trigger_new_calls():
    assert ip.delta("A robust result", "A robustresult, for everyone.") == "for everyone."
    assert ip.delta("我们认为", "嗯，我们认为，增长放缓。") == "增长放缓。"
    assert ip.delta("I can", "I cannot approve it.") is None
    assert ip.delta("增长15%", "增长150%") is None


def test_condition_and_qualifier_are_not_cut_early():
    b = ip.Boundaries(None, "en", "zh", "")
    assert b.stable("Whether we speak", "Whether we speak for ourselves or", 4) == ""
    assert b.stable("数据增加了", "数据增加了20万，", 4) == ""
    assert b.stable("本周的销量", "本周的销量是200台左右，", 4).endswith("左右，")


def test_unconfirmed_stop_can_become_comma_before_it_is_painted():
    eng, events = engine("In this market.", "Because demand is rising,")
    deliver(eng, "在这个市场里。", draft=True)
    assert visible(events)[-1] == "In this market"
    deliver(eng, "在这个市场里，因为需求在增长，")
    assert visible(events)[-1] == "In this market, because demand is rising,"


def test_preferred_term_only_gets_promoted_after_use():
    s = ip.Session(ip.Boundaries(None, "en", "zh", ""))
    h = TermHint("review", "复核", False)
    s.remember([h], "审查")
    assert not s.preferred([h])[0].mandatory
    s.remember([h], "开始复核")
    assert s.preferred([h])[0].mandatory


def test_echo_suppression_and_stale_stream():
    def slow(progress):
        eng._interpreter.latest[1] = (2, "成本降了两成。")
        progress("Costs are rising")
        return "Costs are rising."

    eng, events = engine(slow, "Costs fell by 20%.")
    deliver(eng, "成本增加了", draft=True)
    assert not visible(events)
    deliver(eng, "成本降了两成。")
    assert visible(events)[-1] == "Costs fell by 20%."
    assert ip.without_echo("We expect growth", "We expect", "") == "growth"


def test_deepseek_settings_roundtrip():
    from PySide6.QtWidgets import QApplication
    from echobridge.ui.settings import SettingsDialog
    app = QApplication.instance() or QApplication([])
    cfg = AppConfig()
    dialog = SettingsDialog(cfg)
    try:
        dialog._mt_editor = "deepseek"
        dialog._refresh_visibility()
        assert not dialog.meeting_terms.isHidden()
        assert dialog.chk_interpreter.isChecked()
        dialog.ed_terms.setText("terms.csv")
        dialog.ed_domain.setText("energy")
        dialog.chk_interpreter.setChecked(False)
        assert not dialog.meeting_terms.isEnabled()
        dialog._collect(cfg)
        assert not cfg.deepseek.interpreter
        assert cfg.deepseek.glossary_domain == "energy"
        assert cfg.deepseek.glossary_path == "terms.csv"
        assert not cfg.mt.glossary_enabled
    finally:
        dialog.close()
        app.processEvents()
