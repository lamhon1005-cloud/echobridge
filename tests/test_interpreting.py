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
