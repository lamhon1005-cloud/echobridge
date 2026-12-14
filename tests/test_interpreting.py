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


def test_number_revised_before_next_request_without_rewriting_words():
    def next_clause(progress):
        assert events[-1].text == "Sales rose by 15%,"
        assert events[-1].meta["spoken_numbers"][:2] == ("Sales rose by 50%,", "Sales rose by 15%,")
        return "led by exports."

    eng, events = engine("Sales rose by 50%,", next_clause)
    deliver(eng, "销售增长50%，", draft=True)
    deliver(eng, "销售增长15%，主要来自出口。")
    assert [c[0] for c in eng._mt.calls] == ["销售增长50%，", "主要来自出口。"]
    assert events[-1].text == "Sales rose by 15%, led by exports."
    assert eng._context[-1][0] == "销售增长15%，主要来自出口。"


def test_number_only_revision_does_not_require_another_translation():
    eng, events = engine("The index was at 38")
    deliver(eng, "指数为38", draft=True)
    deliver(eng, "指数为3800")
    assert len(eng._mt.calls) == 1
    assert events[-1].text == "The index was at 3800"


def test_asr_number_patch_is_immediate_and_preserves_display_groups():
    from echobridge.ui.caption import SpokenCaptions
    prior = "US spending was 7.5%. "
    t = "美国支出为7.5%。"
    src = prior + "Orders rose."
    dst = t + "订单上升。"
    before = ((len(prior), len(t)),)
    state = ip.Spoken(src, dst, before)
    session = ip.Session(ip.Boundaries(None, "en", "zh", ""), rows={1: state})
    event = Event("partial", 1, "US spending was 70%. Orders fell.")
    session.number_preview(1, event.text, False, event.meta)
    views = SpokenCaptions({1: before})
    raw = {1: (dst, True)}
    views.sync_numbers(event, raw)
    assert raw[1] == ("美国支出为70%。订单上升。", True)
    assert views[1] == ((len(prior)-1, len(t)-1),)
    assert views.groups(1, src.replace("7.5", "70"), raw[1][0])[1] == ["美国支出为70%。", "订单上升。"]
    assert state.target == dst
    assert session.display_source(1, src, event.text, True, "", False) == src.replace("7.5", "70")
    malformed = Event("partial", 1, event.text, meta={"spoken_numbers": (raw[1][0], "美国支出为70%。订单下降。", ())})
    views.sync_numbers(malformed, raw)
    assert raw[1][0].endswith("订单上升。")


def test_numeric_alignment_protects_units_identifiers_repetitions_and_pending_digits():
    from echobridge.mt import numbers
    assert numbers.verify_translation("销售额下降了15.5%", "Sales fell by 51.5%") == "Sales fell by 15.5%"
    assert numbers.verify_translation("1 hour", "60分钟") == "60分钟"
    assert numbers.verify_translation("3 billion", "30亿") == "30亿"
    assert numbers.verify_translation("Model A38", "型号 A39") == "型号 A39"
    assert numbers.verify_translation("15% and 50%", "50%与15%") == "50%与15%"
    old = ip.Spoken("指数从3300到3800，大概500点，约500点。", "From 3,300 to 3,800, about 500 points, around 500 points.")
    new = numbers.revised(old, "指数从4300到3800，大概500点，约500点。", final=True)
    assert new.target == old.target.replace("3,300", "4,300")
    high_precision = numbers.revised(old, old.source.replace("3300", "4300.9876"), final=True)
    assert high_precision.target == old.target.replace("3,300", "4,300.9876")
    assert numbers.revised(old, "指数从4", final=False) is old
    dup = ip.Spoken("Prices 50 and 50", "价格50")
    assert numbers.revised(dup, "Prices 15 and 50", final=True).target == "价格50"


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
            full = first + " Exports rose."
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
    assert not b.stable("本周的销量", "本周的销量是200台左右，", 4)
    assert b.stable("本周的销量是200台左右", "本周的销量是200台左右，", 4).endswith("左右，")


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
        assert not dialog.chk_asr_terms.isChecked()
        dialog.chk_asr_terms.setChecked(True)
        dialog.ed_terms.setText("terms.csv")
        dialog.ed_domain.setText("energy")
        dialog.chk_interpreter.setChecked(False)
        assert not dialog.meeting_terms.isEnabled()
        dialog._collect(cfg)
        assert cfg.deepseek.asr_terms
        assert not cfg.deepseek.interpreter
        assert cfg.deepseek.glossary_domain == "energy"
        assert cfg.deepseek.glossary_path == "terms.csv"
        assert not cfg.mt.glossary_enabled
    finally:
        dialog.close()
        app.processEvents()


def test_abbreviation_is_not_a_second_definition():
    session = ip.Session(ip.Boundaries(None, "en", "zh", ""))
    hint = TermHint("gross domestic product", "国内生产总值", True, ("GDP",))
    terms = session.preferred([hint], "also called GDP,", "国内生产总值，")
    assert terms[0].target == "GDP"
    session.remember(terms, "又称GDP")
    state = ip.Spoken("Gross domestic product, also called GDP,", "国内生产总值，又称GDP，")
    revised = "Gross domestic product, also called is a measure of output."
    assert ip.delta(session.align(state, revised).source, revised) == "is a measure of output."
    changed = "Gross domestic product, also called GNP, is a measure."
    assert ip.delta(session.align(state, changed).source, changed) is None


def test_definitions_and_mixed_script_term_boundaries():
    assert Term("B类", "Class B").found_in("B类500人")
    assert not Term("API", "接口").found_in("CAPITAL")
    assert not ip.includes_term("CAD", "decade")
    assert ip.includes_term("CAD", "又称CAD。")


def test_revised_filler_and_real_repeated_clause():
    assert ip.unspoken_tail("但是请注意。", "不过请注意。请注意。") == "请注意。"
    assert ip.unspoken_tail("We made a decision.", "We, um, made a decision.") == ""


def test_hold_uncertain_interim_row_overlap_only():
    assert ip.overlap_prefix("最后请代表发言。", "请代表发言。下一项是")
    assert ip.overlap_prefix("接下来介绍新材", "材料的特点。")
    assert not ip.overlap_prefix("今年业绩良好。", "明年继续努力。")
    assert not ip.overlap_prefix("是的。", "是的，没错。")


def test_prepositional_complement_waits_for_its_object():
    b = ip.Boundaries(None, "en", "zh", "")
    assert not b.stable("The leading supplier of energy", "The leading supplier of energy in", 4)
    assert not b.stable("Our work helps people access", "Our work helps people access the", 4)


def test_common_noun_plural_but_not_product_codes():
    assert ip.includes_term("portfolio manager", "two portfolio managers")
    assert not ip.includes_term("ABC", "ABCs")
    assert not ip.includes_term("Model X", "Model XS")


def test_cross_row_one_character_completion_is_not_a_second_word():
    assert ip.broken_word("这里有什么价", "值？我们继续。")
    assert ip.without_echo("Value? Let's continue.", "What is the value", "",
                           carry=True, split_word=True) == "Let's continue."
    assert ip.without_echo("Value? Let's continue.", "What is the value", "",
                           carry=True) == "Value? Let's continue."


def test_replaced_last_word_does_not_swallow_next_clause():
    assert ip.unspoken_tail("They were up", "They were down. Exports fell.") == "Exports fell."
    assert ip.unspoken_tail("They were up", "They were down and prices fell") == "and prices fell"


def test_leave_unfinished_connectors_with_the_next_phrase():
    b = ip.Boundaries(None, "zh", "en", "")
    prev = "已售500台左右，那么呢，我们"
    assert b.stable(prev, prev + "还有", 4) == "已售500台左右，"
    assert not b.stable("所以呢，我我呃，", "所以呢，我我呃，刚才", 4)


def test_release_confirmed_stop_before_next_request():
    def observe(_progress):
        assert visible(events)[-1] == "That is clear."
        return "Let us go on."

    eng, events = engine("That is clear.", observe)
    deliver(eng, "这一点很清楚。", draft=True)
    assert visible(events)[-1] == "That is clear"
    deliver(eng, "这一点很清楚。我们继续。")
    assert visible(events)[-1] == "That is clear. Let us go on."


def test_earlier_revision_cannot_swallow_a_stream_in_progress():
    final = "不过请注意，成本没有下降。下一项。"

    def interrupted(progress):
        progress("Costs have not fallen yet")
        eng._interpreter.latest[1] = (3, final)
        return "Costs have not fallen."

    eng, events = engine("But please note,", interrupted, "Next item.")
    deliver(eng, "但是请注意，", draft=True)
    deliver(eng, "但是请注意，成本没有下降。", draft=True)
    assert visible(events)[-1].endswith("Costs have not fallen")
    deliver(eng, final)
    assert visible(events)[-1] == "But please note, Costs have not fallen. Next item."


def test_spoken_handoff_waits_for_final_then_releases(monkeypatch):
    from echobridge.ui import overlay
    clock = [100.]
    monkeypatch.setattr(overlay, "monotonic", lambda: clock[0])
    old = SimpleNamespace(seg_id=1, caption=("一", False, "One", False), final_painted_at=90.)
    new = SimpleNamespace(seg_id=2, caption=("二", True, "…", True))
    v = SimpleNamespace(_spoken={1: ()}, _flat=[old, new], _dst_raw={1: ("One", True)},
                        isVisible=lambda: True, _history_hold=None, _fitting_rows=lambda r: r[-1:],
                        _history_timer=SimpleNamespace(start=lambda ms: None, stop=lambda: None))
    handoff = overlay.Overlay._spoken_handoff
    assert handoff(v, [new]) == [old]
    clock[0] += 1
    old.final_painted_at = None
    v._dst_raw[1] = ("One more", False)
    assert handoff(v, [new]) == [old]
    old.final_painted_at = clock[0]
    clock[0] += 2
    assert handoff(v, [new]) == [new]
    new.caption = ("二", False, "Two", False)
    assert handoff(v, [new]) is None


def test_half_clause_english_release_and_term_protection():
    b = ip.Boundaries(None, "en", "zh", "")
    assert b.stable("Can you explain this", "Can you explain this decision?", 4).endswith("?")
    phrase = "Many people at the same conference"
    assert b.stable(phrase, phrase + " said they agreed", 4) == phrase
    b = ip.Boundaries(Glossary([Term("conference said", "术语")]), "en", "zh", "")
    assert not b.stable(phrase, phrase + " said they agreed", 4).endswith("conference")


def test_english_revision_does_not_wait_for_a_row_final():
    eng, events = engine("我们在会场见了面。", "之后又聊了几次。", src="en")
    deliver(eng, "We met at the venue.", draft=True)
    deliver(eng, "We, um, met at the venue. We spoke several times later.", draft=True)
    assert visible(events)[-1].endswith("之后又聊了几次")
    assert eng._mt.calls[-1][0] == "We spoke several times later."


def test_no_tail_edit_even_for_a_one_word_revision():
    from echobridge.ui.caption import SpokenCaptions
    eng, events = engine("今天讨论市场。", "需求很高", "而供应有限。", src="en")
    deliver(eng, "Today we discuss markets.", draft=True)
    deliver(eng, "Today we discuss markets. Demand is high", draft=True)
    deliver(eng, "Today we discuss markets. Demand is strong and supply is limited.", draft=True)
    assert visible(events)[-1] == "今天讨论市场。需求很高而供应有限"
    assert eng._mt.calls[-1][0] == "and supply is limited."
    captions = SpokenCaptions()
    captions[1] = ()
    rewrite = Event("draft_translation", 1, "修改", meta={"spoken_breaks": (), "spoken_tail": (0, "原文")})
    assert not captions.accept(rewrite, "原文")
    assert ip.unspoken_tail("The price is 30 today", "The price is 40 today and orders rose.") == "and orders rose."


def test_scattered_changes_are_local_and_exclude_unspoken_tail():
    old = "The first estimate was wrong. The team kept working throughout the summer. Demand grew sharply."
    new = "The first estimate was right. The team kept working throughout the summer. Demand fell sharply. Next slide."
    assert ip.unspoken_tail(old, new) == "Next slide."
    eng, events = engine("今天报告结果。", "下一页。", src="en")
    deliver(eng, old, draft=True)
    deliver(eng, new)
    assert visible(events)[-1] == "今天报告结果。下一页。"
    assert [c[0] for c in eng._mt.calls] == [old, "Next slide."]


def test_percentage_subject_and_unfinished_quantifiers_wait():
    b = ip.Boundaries(None, "en", "zh", "")
    for prefix, following in [("Roughly 25% of the total", " is"),
                              ("We still have a little", " bit"),
                              ("This is important for any", " business")]:
        assert b.stable(prefix, prefix + following, 4) != prefix


def test_revised_chinese_lead_in_can_continue_before_final():
    eng, events = engine("Please note,", "sales rose.")
    deliver(eng, "但是请大家注意，", draft=True)
    deliver(eng, "不过请大家注意，销售额上升。", draft=True)
    assert visible(events)[-1] == "Please note, sales rose"
    assert eng._mt.calls[-1][0] == "销售额上升。"
    assert ip.unspoken_tail("但是请大家注意", "不过请大家注意销售额上升") == "销售额上升"
    assert not ip.anchored_extension("请大家注意", "请大家注意请大家注意下一项")


def test_no_editorial_labels_or_retraction_in_spoken_text():
    eng, events = engine("我们读到这里。", "更正：请继续。", src="en")
    deliver(eng, "Orders rose.", draft=True)
    deliver(eng, "Orders fell. Please continue.")
    assert visible(events)[-1] == "我们读到这里。请继续。"
    assert ip.speech_only("Correction: The amount is 50.") == "The amount is 50."
    assert ip.speech_only("A market correction.") == "A market correction."
    eng, events = engine("Demand grew again.")
    deliver(eng, "需求再次增长", draft=True)
    deliver(eng, "需求再次")
    assert "withdrew" not in visible(events)[-1]


def test_gemini_revised_last_word_does_not_block_the_following_clauses():
    eng, events = engine("We discussed the west zone,", "orders have grown.", "Let's continue.")
    old = "我们刚才谈到西区，"
    new = "我们刚才谈到 C 区, 订单增加了。"
    deliver(eng, old, draft=True)
    assert eng._interpreter.display_source(1, old, new, False, new, True) == old + "订单增加了。"
    deliver(eng, new, draft=True)
    assert visible(events)[-1] == "We discussed the west zone, orders have grown"
    deliver(eng, new + "请继续。")
    assert [c[0] for c in eng._mt.calls] == [old, "订单增加了。", "请继续。"]
    assert eng._interpreter.rows[1].heard == old + "订单增加了。请继续。"


@pytest.mark.parametrize("before,after", [
    ("今天我们讨论西区，", "今天我们讨论 C 区的情况。"),
    ("今天我们讨论西区", "今天我们讨论 C 区, 还有东区。"),
    ("项目总预算是 30 万，", "项目总预算是 40 万，成本很高。"),
    ("项目总预算是三万，", "项目总预算是四万，成本很高。"),
    ("请看西区，", "请看 C 区, 再讨论西区。"),
    ("今天我们讨论西区，", "大家开始讨论西区，今天我们讨论西区。"),
])
def test_revised_word_alignment_requires_common_prefix_and_matching_break(before, after):
    assert ip.revised_clause_span(before, after) is None


def test_revised_end_preserves_actual_repeat_in_following_sentence():
    text = "我们讨论 C 区, 再讨论西区。"
    _, start = ip.revised_clause_span("我们讨论西区，", text)
    assert text[start:] == "再讨论西区。"


def test_omitted_negative_is_retried_before_it_can_be_read():
    eng, events = engine("Will costs rise?", "The problem will not disappear. Will costs rise?")
    deliver(eng, "问题不会消失，会不会涨价？")
    assert eng._mt.calls[-1][1].retry_negative
    assert all("not" in t for t in visible(events))
    assert not ip.negative_statement("会不会增长？有没有风险？是不是明天？")
    assert ip.negative_statement("成本并没有下降，能不能继续？")


def test_zh_boundary_before_new_question_and_after_range():
    b = ip.Boundaries(None, "zh", "en", "")
    lead = "风险不是自动消失的，"
    assert b.stable(lead, lead + "会不会增加", 4) == lead
    assert not b.stable(lead, lead + "相关数据", 4)
    base = "本次销售额的回落"
    assert b.stable(base + "大概", base + "大概有三成", 4) == base


def test_gemini_replay_releases_new_speech_before_final():
    eng, events = engine("We will start with prices.", "Sales are next.")
    eng._interpreter.last_final = (1, "感谢发言人介绍。")
    deliver(eng, "发言人介绍。我们先谈价格。", row=2, draft=True)
    deliver(eng, "我们先谈价格。下面谈销量。", row=2)
    assert [c[0] for c in eng._mt.calls] == ["我们先谈价格。", "下面谈销量。"]
    assert visible(events)[-1] == "We will start with prices. Sales are next."

def test_tag_question_cannot_release_speculative_one_character_predicate():
    b = ip.Boundaries(None, "zh", "en", "")
    t = "我们整体的表现非常好，对吧"
    assert "非常好" not in b.stable(t, t + "？", 4)

def test_hints_and_source_lock_are_directional_and_keep_technical_terms_whole():
    glossary = Glossary([Term("heart failure", "心衰", "en", "zh", domain="clinical", mandatory=True),
                         Term("GDP", "国内生产总值", "en", "zh", domain="markets"),
                         Term("经济", "economy", "zh", "en")])
    original = ["WHO"]
    assert ip.recognition_terms(glossary, "en", "zh", "clinical", original) == ["WHO", "heart failure"]
    assert original == ["WHO"]
    b = ip.Boundaries(glossary, "en", "zh", "clinical")
    assert b.preview("We treat heart", "We treat heart failure") == "We treat"
    assert b.preview("We treat heart failure", "We treat heart failure today") == "We treat heart failure"
    assert ip.term_text("今日 A 股") == "今日A股"
    s = ip.Session(b)
    s.rows[1] = ip.Spoken("Prices rose.", "价格上涨。")
    assert s.display_source(1, "", "Prices fell. Costs rose.", True, "", False) == "Prices rose. Costs rose."


def test_standalone_mandatory_term_uses_the_approved_entry_once():
    term = Term("annual return", "年回报率", "en", "zh", mandatory=True)
    eng, events = engine("在上升。", src="en")
    eng._glossary = Glossary([term])
    deliver(eng, "Annual return,", draft=True)
    deliver(eng, "Annual return, is rising.")
    assert visible(events)[-1] == "年回报率，在上升。"
    assert [c[0] for c in eng._mt.calls] == ["is rising."]
    hint = TermHint("annual return", "年回报率", False, ("annual return",))
    assert not ip.fixed_translation("annual return", [hint], "zh")


def test_gemini_chinese_can_show_first_packet_but_holds_partial_terms():
    b = ip.Boundaries(Glossary([Term("供应链管理", "supply chain management")]), "zh", "en", "")
    s = ip.Session(b)
    assert s.display_source(1, "", "今天讨论", False, "", True) == "今天讨论"
    assert s.display_source(1, "今天讨论", "今天讨论供应链", False, "", True) == "今天讨论"
    assert s.display_source(1, "今天讨论供应链", "今天讨论供应链管理", False, "", True) == "今天讨论供应链管理"
    assert not s.display_source(2, "", "其他引擎", False, "", False)
    assert not s.display_source(3, "", "123", False, "", True)


def test_gemini_display_offsets_use_the_first_reading_after_spacing_and_revisions():
    from echobridge.ui.caption import SpokenCaptions
    eng, events = engine("First,", "check the data.", "What is the difference?", "Please continue.")
    deliver(eng, "首先,", draft=True)
    deliver(eng, "首先, 核对数据。", draft=True)
    deliver(eng, "首先, 核对数据。 差距有多大?", draft=True)
    final = "首先要核对数据。差距有多大? 请继续。"
    shown = eng._interpreter.display_source(1, "", final, True, "", True)
    deliver(eng, final)
    target = visible(events)[-1]
    src, dst = SpokenCaptions({1: events[-1].meta["spoken_breaks"]}).groups(1, shown, target)
    assert src == ["首先,核对数据。", "差距有多大?", "请继续。"]
    assert dst == ["First, check the data.", "What is the difference?", "Please continue."]


def test_gemini_revised_prefix_does_not_move_period_to_the_next_block():
    eng, events = engine("Demand remains strong.", "Supply is limited.")
    deliver(eng, "总体需求仍然旺盛。", draft=True)
    deliver(eng, "整体需求仍然旺盛。供应有限。")
    target = visible(events)[-1]
    _, b = events[-1].meta["spoken_breaks"][0]
    assert target[:b] == "Demand remains strong."
    assert target[b:].strip() == "Supply is limited."


def test_chinese_word_boundaries_protect_clause_and_pixel_cuts(monkeypatch):
    from echobridge.asr import zh_boundary
    from echobridge.ui.textflow import wrap_lines
    b = ip.Boundaries(None, "zh", "en", "")
    text = "这是我们之所以坚持"
    monkeypatch.setattr(zh_boundary, "word_boundaries", lambda _: {2, 4, 7, 9})
    assert b.stable(text, text + "的原因", 4) != "这是我们之"
    measure = lambda s: len(s) * 10
    assert wrap_lines(text, measure, 50, han_words=True) == ["这是我们", "之所以坚持"]
    assert wrap_lines(text, measure, 50, balance_tail=False)[0] == "这是我们之"
    sentence = "我们需要详细了解实际的供应链管理情况。"
    monkeypatch.setattr(zh_boundary, "word_boundaries", lambda _: {2, 4, 6, 8, 10, 11, 14, 16, 18, 19})
    assert wrap_lines(sentence, measure, 160, han_words=True)[-1] == "管理情况。"
    assert wrap_lines(sentence[:-1]+",", measure, 160, han_words=True, balance_tail=False)[-1] == "管理情况,"
    monkeypatch.setattr(zh_boundary, "word_boundaries", lambda _: None)
    assert "".join(wrap_lines(text, measure, 50, han_words=True)) == text


def test_han_short_tail_prefers_nearby_clause_when_dictionary_splits_compounds(monkeypatch):
    from echobridge.asr import zh_boundary
    from echobridge.ui.textflow import wrap_lines
    monkeypatch.setattr(zh_boundary, "word_boundaries", lambda text: set(range(1, len(text)+1)))
    measure = lambda s: len(s) * 10
    for mark in ("，", ", "):
        first = "今天我们讨论供电" + mark
        tail = "请厂方发言。"
        for balance in (True, False):
            assert wrap_lines(first + tail, measure, measure(first) + 20, balance_tail=balance,
                              han_words=True) == [first.rstrip(), tail]
    assert wrap_lines("今天总营收是4,300万元。", measure, 110, han_words=True)[0].endswith("4,300")
    assert wrap_lines("注意，今天我们讨论供电问题。", measure, 110, han_words=True)[0] != "注意，"


def test_gemini_shorter_replacement_recovers_before_final_but_not_on_rollback():
    s = ip.Session(ip.Boundaries(None, "zh", "en", ""))
    bad = "很长但是和上下文无关的识别假设"
    assert s.display_source(1, "", bad, False, "", True) == bad
    assert s.display_source(1, bad, bad[:5], False, "", True) == bad
    assert s.display_source(1, bad[:5], "今天开会", False, "", True) == bad
    assert s.display_source(1, "今天开会", "今天开会。", False, "", True) == "今天开会。"


def test_gemini_punctuated_replayed_character_requires_a_broken_word(monkeypatch):
    from echobridge.asr import zh_boundary
    monkeypatch.setattr(zh_boundary, "word_boundaries", lambda _: {2, 4, 6})
    assert ip.overlap_prefix("我们研究金融。", "融，下一项是什么？") == "融"
    assert not ip.overlap_prefix("我们研究金融。", "融资需求提高。")
    assert not ip.overlap_prefix("我们研究金融。", "金融，没错。")
    monkeypatch.setattr(zh_boundary, "word_boundaries", lambda _: {2, 4, 5, 6})
    assert not ip.overlap_prefix("我们研究金融。", "融，下一项是什么？")


def test_gemini_replayed_lead_in_does_not_split_final_noun_after_comma():
    eng, events = engine("Here is our focus.", "Quality.")
    eng._interpreter.last_final = (1, "下面进入第二阶段。")
    deliver(eng, "进入第二阶段。今天的重点只有一个。", row=2, draft=True)
    deliver(eng, "今天的重点只有一个, 质量。", row=2)
    assert [item[0] for item in eng._mt.calls] == ["今天的重点只有一个。", "质量。"]
    assert events[-1].meta["spoken_breaks"] == ()


def test_gemini_short_closing_phrase_stays_on_long_previous_block():
    state = ip.Spoken("还需要考虑一个因素。", "A" * 122, period=".")
    assert not state.layout("还需要考虑一个因素, 成本。", reading_zh=True)
    assert state.layout("还需要考虑一个因素, 大家可以猜一猜。", reading_zh=True)


@pytest.mark.parametrize("word", ["了", "嘛", "吧"])
def test_gemini_revised_stop_cannot_strand_a_particle(word):
    eng, events = engine("The door opened.", "Please come in.")
    old = "这扇大门已经打开。"
    new = "那扇大门已经打开" + word + "，请大家进来。"
    deliver(eng, old, draft=True)
    shown = eng._interpreter.display_source(1, old, new, True, "", True)
    deliver(eng, new)
    assert shown == eng._interpreter.rows[1].heard == old[:-1] + word + "，请大家进来。"
    assert not events[-1].meta["spoken_breaks"]
    assert ip.join_reading(old, "啊，真的？", old + "啊，真的？") == old + "啊，真的？"


def test_short_replay_needs_initial_packet_and_matching_previous_end():
    s = ip.Session(ip.Boundaries(None, "zh", "en", ""))
    s.last_final = (1, "首先介绍一下预算。")
    assert not s.display_source(2, "", "预算。", False, "", True)
    assert s.display_source(2, "预算。", "预算, 下一项是成本。", False, "", True) == "下一项是成本。"
    assert s.replay_prefix(2, "预算, 下一项是成本。") == "预算"
    assert not s.replay_prefix(2, "预算非常充足。")
    assert s.display_source(2, "", "预算。", True, "", True) == "预算。"
    s.last_final = (2, "预算。")
    assert s.display_source(3, "", "预算。", False, "", True) == "预算。"


def test_repeated_stem_inside_interim_word_is_not_a_second_copy(monkeypatch):
    from echobridge.asr import zh_boundary
    monkeypatch.setattr(zh_boundary, "word_boundaries", lambda _: {3, 4})
    assert ip.join_turn("今天召开研讨", "研讨会。", draft=True) == "今天召开研讨会。"
    assert ip.join_turn("今天召开研讨", "研讨会。", draft=False) == "今天召开研讨研讨会。"
    monkeypatch.setattr(zh_boundary, "word_boundaries", lambda _: {2, 4})
    assert ip.join_turn("一个", "一个来", draft=True) == "一个一个来"
    assert ip.join_turn("今年要增加就业", "就业机会。", draft=True) == "今年要增加就业机会。"
    assert ip.join_turn("今年要增加就业", "就业机会。", draft=False) == "今年要增加就业就业机会。"
    assert ip.join_turn("大家可以一个", "一个来。", draft=True) == "大家可以一个一个来。"


@pytest.mark.parametrize("src,old,tail", [
    ("en", "Our local volunteers", "Our local volunteers work together"),
    ("zh", "这座城市的居民", "这座城市的居民正在参加"),
])
def test_pause_can_advance_a_trial_but_not_force_its_publication(src, old, tail):
    cfg = AppConfig().interim
    session = ip.Session(ip.Boundaries(None, src, "zh" if src == "en" else "en", ""))
    session.observe(1, 1, old, 1., cfg, True)
    assert session.offer(1, old, tail, 1.6, cfg) is None
    session.pause_until = 1.8
    trial = session.offer(1, old, tail, 1.6, cfg)
    assert trial and trial.pause and trial.options[-1] == old
    assert not session.sent and not session.rows
    session.tried[1] = (1.6, old)
    assert session.offer(1, old, tail, 3., cfg) is None
    assert not session.offer(1, old, tail, 4., SimpleNamespace(enabled=False))


@pytest.mark.parametrize("old,now,zh", [
    ("我们并不支持", "我们并不支持这项计划", True),
    ("预算上限300", "预算上限300万元", True),
    ("We have never approved", "We have never approved that", False),
    ("Unless you have permission", "Unless you have permission from", False),
    ("The northern region", "The southern region grew", False),
    ("The result was", "The result was not clear", False),
])
def test_no_speculative_risk_or_repaired_prefix(old, now, zh):
    assert not ip.early_options(old, now, zh, 4, {})
    assert not ip.early_options("Our local volunteers", "Our local volunteers work", False, 4,
                                {"local": [["local", "volunteers"]]})


def _try_english(eng):
    text = "Our local volunteers collect"
    offer = ip.Offer("", ("Our local volunteers", text), " supplies", "fast", False)
    eng._interpreter.latest[1] = (1, text + offer.lookahead)
    eng._execute_mt((1, text, True, 4.9, 0, 1, None, offer), False)


def test_trial_can_consume_only_part_and_leave_the_rest_for_final():
    eng, events = engine("A|本地志愿者", "收集物资。", src="en")
    _try_english(eng)
    assert visible(events) == ["本地志愿者"]
    assert eng._interpreter.rows[1].source == "Our local volunteers"
    deliver(eng, "Our local volunteers collect supplies.")
    assert eng._mt.calls[-1][0] == "collect supplies."
    assert visible(events)[-1] == "本地志愿者收集物资。"


@pytest.mark.parametrize("reply", ["0", "A|", "F|测试", "A|12个人", "A|一二|三", "A|English", "译文"])
def test_unconfirmed_trial_keeps_the_full_source_for_final(reply):
    eng, events = engine(reply, "当地志愿者收集物资。", src="en")
    _try_english(eng)
    assert not visible(events)
    deliver(eng, "Our local volunteers collect supplies.")
    assert eng._mt.calls[-1][0] == "Our local volunteers collect supplies."


def test_trial_never_emits_partial_protocol_or_stale_guess():
    def revised(progress):
        progress("A|当地志愿者")
        assert not visible(events)
        eng._interpreter.latest[1] = (2, "Our local businesses collect supplies.")
        return "A|当地志愿者"

    eng, events = engine(revised, "当地企业收集物资。", src="en")
    _try_english(eng)
    assert not visible(events)
    deliver(eng, "Our local businesses collect supplies.")
    assert visible(events)[-1] == "当地企业收集物资。"


def test_trial_requires_a_new_constituent_after_the_cut():
    for old, tail, zh in [
        ("我们工程技术", "人员参加培训", True),
        ("我曾做过行政", "助理的工作", True),
        ("They use cloud", " storage for backups", False),
        ("We found a beautiful", " garden nearby", False),
        ("They expect to celebrate", " 30 years", False),
    ]:
        assert not ip.early_options(old, old + tail, zh, 4, {})
    assert ip.early_options("Our neighbors will ask about", "Our neighbors will ask about the plan",
                            False, 4, {}) == ("Our neighbors will ask about",)


def test_changed_last_hanzi_during_stream_does_not_block_new_clause():
    eng, events = engine("Sales rose again,")
    old = "这个项目来自西安。"
    state = ip.Spoken("", "", pending=old, fragment="This project",
                      completion="This project is from Xi'an.")
    eng._interpreter.rows[1] = state
    deliver(eng, "这个项目来自西宁。销量再次增加，", draft=True)
    assert eng._mt.calls[-1][0] == "销量再次增加，"
    assert visible(events)[-1] == "This project is from Xi'an. Sales rose again,"


def test_do_not_release_single_english_word_or_partial_time_modifier():
    b = ip.Boundaries(None, "zh", "en", "")
    assert not b.stable("这是去年秋", "这是去年秋天的节目", 4).endswith("去年")
    assert not ip.readable("invited guests", ip.Continuation([], "", ""))
    assert ip.before_predicate("many visitors", "said it was lovely")
    assert not ip.before_predicate("many visitors,", "said it was lovely")


def test_changed_right_context_or_timeout_does_not_spend_words():
    def changed(progress):
        eng._interpreter.latest[1] = (2, "Our local volunteers collect donations.")
        return "A|本地志愿者"

    def timeout(progress):
        raise TranslationError("timeout")

    for response in (changed, timeout):
        eng, events = engine(response, "志愿者们筹集捐款。", src="en")
        _try_english(eng)
        assert not visible(events)
        deliver(eng, "Our local volunteers collect donations.")
        assert eng._mt.calls[-1][0] == "Our local volunteers collect donations."


def test_offer_payload_uses_labeled_options_and_no_model_thinking():
    cfg = AppConfig()
    cfg.deepseek.api_key = "fake"
    tr = build(cfg)
    try:
        step = ip.Continuation([], "", "", offer=ip.Offer(
            "", ("Our local volunteers",), "are", "normal", True))
        req = tr.prepare_request("Our local volunteers", step)
        data = json.loads(req["payload"]["messages"][1]["content"])
        assert data["options"] == {"A": "Our local volunteers"}
        assert data["pause"] and data["lookahead"] == "are"
        assert req["payload"]["thinking"]["type"] == "disabled"
    finally:
        tr.close()


def test_repaired_unpunctuated_tail_needs_the_original_right_context():
    eng, events = engine("the local library,", "and create more jobs.")
    old = "当地居民决定翻修"
    state = ip.Spoken(old, "Residents decided to renovate", following=tuple("当地的图"))
    eng._interpreter.rows[1] = state
    new = "当地居民决定重建当地的图书馆，"
    shown = eng._interpreter.display_source(1, old, new, False, new, True)
    assert shown == old + "当地的图书馆，"
    deliver(eng, new, draft=True)
    assert eng._mt.calls[-1][0] == "当地的图书馆，"
    deliver(eng, new + "并创造更多岗位。")
    assert visible(events)[-1] == "Residents decided to renovate the local library, and create more jobs."
    assert state.repaired_span("当地居民决定重建新的图书馆，") is None
    assert state.repaired_span("当地居民决定不建当地的图书馆，") is None
    assert state.repaired_span("当地居民决定重建5当地的图书馆，") is None
    assert state.repaired_span("其他居民决定重建当地的图书馆，") is None
    assert state.repaired_span("当地居民决定重建当地") is None


def test_short_opening_still_requires_confirmation_and_no_pending_term():
    cfg = AppConfig().interim
    se = ip.Session(ip.Boundaries(None, "zh", "en", ""))
    se.onset[1] = 1.
    assert se.offer(1, "谢谢，", "谢谢。", 1.7, cfg).options == ("谢谢。",)
    assert not se.offer(1, "谢谢，", "大家。", 1.7, cfg)
    assert not se.offer(1, "五万！", "五万！", 1.7, cfg)
    assert not se.offer(1, "然后，", "然后。", 1.7, cfg)
    se.boundaries = ip.Boundaries(Glossary([Term("阶段目标", "milestone")]), "zh", "en", "")
    assert not se.offer(1, "阶段。", "阶段。", 1.7, cfg)


def test_quoted_names_are_kept_whole_in_candidates_and_continuations():
    for name in ("《远方的朋友》", "“城里的孩子”", "「古老的城墙」"):
        assert ip.delta("大家喜欢。", "大家喜欢。" + name + "正在演出") == name + "正在演出"
        options = ip.early_options(name, name + "正在演出", True, 4, {})
        assert options == (name,)
        assert not ip.early_options(name[:-1], name[:-1] + "正在演出", True, 4, {})


def test_long_spoken_prefix_cannot_confirm_a_new_short_ending():
    s = ip.Session(ip.Boundaries(None, "zh", "en", ""))
    cfg = AppConfig().interim
    start = "现在请介绍下一位嘉宾。"
    s.sent[1] = (0., start)
    s.latest[1] = (1, start + "他")
    assert not s.observe(1, 2, start + "他姓张。", 1., cfg, True)
    assert s.observe(1, 3, start + "他姓张。我们", 1.5, cfg, True) == start + "他姓张。"


def test_determiner_variation_can_preserve_a_lead_in_but_not_a_changed_verb():
    piece = "We should ask about"
    choice = ip.Offer("", (piece,), "a", "normal", False)
    assert choice.matches(piece, piece + " those opportunities")
    assert not choice.matches(piece, "We should forget about those opportunities")
    assert not choice.matches(piece, piece + " whether")
    assert not choice.matches(piece, piece)
    ordinary = ip.Offer("", ("Our neighbors agree",), "that", "normal", False)
    assert not ordinary.matches("Our neighbors agree", "Our neighbors agree we need more time")


@pytest.mark.parametrize("newer", [False, True])
def test_withdrawn_then_reconfirmed_draft_is_not_permanently_skipped(newer):
    sentence = "When does the next train leave?"
    def withdraw(progress):
        se.latest[1] = (2, "When does the next")
        if newer:
            se.sent[1] = (5.1, sentence)
        return "下一趟列车什么时候发车？"

    eng, events = engine(withdraw, "下一趟列车什么时候发车？", src="en")
    se = eng._interpreter
    se.sent[1] = (4.9, sentence)
    deliver(eng, sentence, draft=True)
    assert not visible(events)
    if newer:
        assert se.sent[1] == (5.1, sentence)
    else:
        cfg = eng.cfg.interim
        assert se.observe(1, 3, sentence, 6., cfg, True) == sentence
        deliver(eng, sentence, draft=True)
        assert visible(events)[-1] == "下一趟列车什么时候发车？"


def test_relative_clause_waits_for_its_object_not_the_whole_sentence():
    b = ip.Boundaries(None, "en", "zh", "")
    for lead, tail in [
        ("We met an engineer who designed", " our public library"),
        ("She showed us a machine that's transformed", " the industry"),
        ("We cannot accept an offer", " that carries extra fees"),
    ]:
        assert b.stable(lead, lead + tail, 4) != lead
        assert lead not in ip.early_options(lead, lead + tail, False, 4, {})
    full = "We met an engineer who designed our public library,"
    assert b.stable(full, full + " and we", 4) == full
    assert not ip.needs_english_complement("The scientists have introduced a new technique", "and we")


def test_two_windows_keep_source_ownership_when_mt_break_arrives_late():
    from PySide6.QtWidgets import QApplication
    from echobridge.ui.overlay import Overlay
    from echobridge.ui.panel import ControlPanel
    app = QApplication.instance() or QApplication([])
    eng, _ = engine()
    views = ControlPanel(eng.cfg), Overlay(eng.cfg)
    head = "十多年前我奔波在临床第一线，"
    full_src = head + "抢救了很多病人。"
    t_head = "Over ten years ago I worked on the clinical front line,"
    t_full = t_head + " saving many patients."
    try:
        for v in views:
            v.apply_event(Event("partial", 1, head, meta={"vid": 1, "spoken_source": head}))
            v.apply_event(Event("partial", 1, full_src, meta={"vid": 2, "spoken_source": full_src}))
            v._flush_dirty()
            if hasattr(v, "_flush_layout"):
                v._flush_layout()
            assert len(v._blocks[1]) == 1
            # 译文带回落入已有组内部的切点，不能把已显示的后半句抽到下一块
            v.apply_event(Event("draft_translation", 1, t_full, meta={
                "seq": 1, "cover_text": full_src, "spoken_breaks": ((len(head), len(t_head)),),
            }))
            v._flush_dirty()
            if hasattr(v, "_flush_layout"):
                v._flush_layout()
            app.processEvents()
            assert len(v._blocks[1]) == 1
            shown_src = v._blocks[1][0].src.text().replace("\n", "") if hasattr(v._blocks[1][0], "timestamp") else v._blocks[1][0].caption[0]
            shown_dst = v._blocks[1][0].dst.text().replace("\n", " ").strip() if hasattr(v._blocks[1][0], "timestamp") else v._blocks[1][0].caption[2]
            assert shown_src == full_src
            assert shown_dst == t_full
    finally:
        for v in views:
            v.close()


def test_gemini_multi_hanzi_tail_revision_does_not_freeze_source_or_draft_mt():
    # 复现 21:32 row=14（多字词修订）和 G-zhmed row=3（4 字短前缀改 1 字）：不能锁死后续字幕与草稿译文
    eng, events = engine("Fortunately we had medical staff, right,", "passersby gave him emergency care.")
    old = "幸好我们有医务人员，是吧，"
    new = "幸好我们有医生, 是吧, 路过把他给紧急救治了。"
    deliver(eng, old, draft=True)
    shown = eng._interpreter.display_source(1, old, new, False, new, True)
    assert "路过把他给紧急救治了。" in shown
    deliver(eng, new, draft=True)
    assert eng._mt.calls[-1][0] == "路过把他给紧急救治了。"
    assert "passersby gave him emergency care" in visible(events)[-1]

    # 4 字短前缀单字替换同样立即解冻，不卡死到 final
    eng2, events2 = engine("abandoned medicine,", "he turned to literature.")
    deliver(eng2, "弃医从医,", draft=True)
    new2 = "弃了从医, 他从事了文学。"
    assert "他从事了文学。" in eng2._interpreter.display_source(1, "弃医从医,", new2, False, new2, True)
    deliver(eng2, new2, draft=True)
    assert eng2._mt.calls[-1][0] == "他从事了文学。"

    # 严格保护数字与否定极性，以及错位/无标点场景
    assert ip.revised_tail_span("项目总预算是 30 万，", "项目总预算是 40 万，成本很高。") is None
    assert ip.revised_tail_span("项目总预算是三万，", "项目总预算是四万，成本很高。") is None
    assert ip.revised_tail_span("这个问题会解决，", "这个问题不会解决，后续很麻烦。") is None
    assert ip.revised_tail_span("今天我们讨论西区", "今天我们讨论 C 区, 还有东区。") is None
    assert ip.revised_tail_span("今天我们讨论西区，", "大家开始讨论西区，今天我们讨论西区。") is None
