"""Item 2 rework tests: remove unjustified MT rejections & retries while preserving
real date/quantity/polarity/term/protocol-completion guards.
"""
from __future__ import annotations

import json
import pathlib
import time
from types import SimpleNamespace

import pytest

from echobridge.config import MtConfig
from echobridge.mt import facts
from echobridge.mt.base import TranslationError
from echobridge.mt.fast_interpreting import FastRowState, validate_final_candidate
from echobridge.mt.glossary import TermHint
from echobridge.mt.llm import LlmTranslator


ACCEPT_DIR = pathlib.Path(r"F:\Agentwork\itour rea\_artifacts\evidence\subfix-accept-20261229-1442")


def test_saved_four_real_cloud_false_rejections_pass_first_candidate():
    diag_path = ACCEPT_DIR / "diagnostic-B.json"
    if not diag_path.is_file():
        pytest.skip("accepted diagnostic-B.json not present")
    items = [x for x in json.loads(diag_path.read_text(encoding="utf-8")) if x["tag"] != "synthetic"]
    assert len(items) == 9
    for item in items:
        lang = "en" if "zh" in item["tag"] else "zh"
        st = FastRowState(committed_source="", committed_target=item["pre"])
        res = validate_final_candidate(
            st, item["src"], item["tail"], (), target_lang=lang, stream_complete=True, finish_reason="stop"
        )
        assert res.ok is True, f"{item['tag']} row={item['row']}: {res.reject_reason}"


@pytest.mark.parametrize(
    "src,dst,lang,expect_ok",
    [
        # Same month/date restatement or refinement -> allowed to merge naturally
        ("6月份，大概6月中旬我们开会。", "We will meet around mid-June.", "en", True),
        ("我们计划在三月，也就是三月上旬发布。", "We plan to launch in early March.", "en", True),
        ("我们在6月份、6月15日讨论了方案。", "We discussed the plan on June 15.", "en", True),
        ("In 2025, specifically August 2025, sales rose.", "2025年8月销售额上涨。", "zh", True),
        # Counterexamples: distinct dates dropped or wrong month/day/year MUST still reject
        ("6月15日和7月20日各有一场会议。", "There is a meeting on June 15.", "en", False),
        ("6月10日和6月20日要提交材料。", "Materials are due on June 10.", "en", False),
        ("6月中旬我们开会。", "We will meet in mid-July.", "en", False),
        ("6月15日我们开会。", "We will meet on June 15 and July 15.", "en", False),
        ("6月15日我们开会。", "We will meet in June.", "en", False),
    ],
)
def test_date_restatement_and_refinement_vs_distinct_and_wrong_dates(src, dst, lang, expect_ok):
    res = validate_final_candidate(FastRowState(), src, dst, (), target_lang=lang)
    assert res.ok is expect_ok, f"{src!r} -> {dst!r}: ok={res.ok} reason={res.reject_reason!r}"


@pytest.mark.parametrize(
    "src,dst,lang,expect_ok",
    [
        # Weekdays bidirectional across multiple days of week
        ("The workshop will begin on Friday. Please bring the blue folder.", "研讨会将于周五开始。请带上蓝色文件夹。", "zh", True),
        ("研讨会周五开始，请带好蓝色文件夹。", "The seminar starts on Friday, please bring the blue folder.", "en", True),
        ("Please submit the draft by Wednesday.", "请在周三前提交初稿。", "zh", True),
        ("我们下星期四开会，礼拜二发议程。", "We meet next Thursday and send the agenda on Tuesday.", "en", True),
        ("每周一到周六开放。", "Open every Monday through Saturday.", "en", True),
        # Real amount/percent/count alongside weekday MUST pass when faithful and reject when altered
        ("周五预算为4800万美元，增长5%。", "Friday's budget is 48 million dollars, up 5%.", "en", True),
        ("周五预算为4800万美元，增长5%。", "Friday's budget is 42 million dollars, up 5%.", "en", False),
        ("Friday's revenue rose by 3.5 percent with 2 teams.", "周五营收增长了3.5%，共有两支团队。", "zh", True),
        ("Friday's revenue rose by 3.5 percent with 2 teams.", "周五营收增长了8.5%，共有两支团队。", "zh", False),
        ("本周一共花了50元。", "We spent 50 yuan in total this week.", "en", True),
        ("本周一共花了50元。", "We spent 80 yuan in total this week.", "en", False),
        # 4 weeks duration must NOT be swallowed as Monday
        ("四周内完成交付。", "Complete delivery within 4 weeks.", "en", True),
        ("四周内完成交付。", "Complete delivery within 6 weeks.", "en", False),
    ],
)
def test_weekdays_do_not_leak_numbers_while_real_quantities_remain_guarded(src, dst, lang, expect_ok):
    res = validate_final_candidate(FastRowState(), src, dst, (), target_lang=lang)
    assert res.ok is expect_ok, f"{src!r} -> {dst!r}: ok={res.ok} reason={res.reject_reason!r}"


@pytest.mark.parametrize(
    "src,dst,lang,expect_ok",
    [
        # Single-sided negation without explicit anchor-polarity conflict -> pass
        ("This stress is unrelieved.", "这些压力无法缓解。", "zh", True),
        ("Physical inactivity and long periods of unrelieved stress.", "缺乏身体活动和长期无法缓解的压力。", "zh", True),
        ("He remained silent throughout.", "他自始至终没有说话。", "zh", True),
        ("The window is opaque.", "这扇窗户不透明。", "zh", True),
        ("Her memory went blank.", "她记不起来了。", "zh", True),
        # Counterexamples: explicit polarity flip / scope swap / dropped negation / mandatory term still reject
        ("We signed the contract.", "我们没有签合同。", "zh", False),
        ("The order was approved.", "订单未获批准。", "zh", False),
        ("We did not sign the contract.", "我们签了合同。", "zh", False),
        ("Tokyo approved the proposal, but Paris did not.", "东京没有批准提案，但巴黎批准了。", "zh", False),
    ],
)
def test_negation_requires_correspondence_evidence(src, dst, lang, expect_ok):
    res = validate_final_candidate(FastRowState(), src, dst, (), target_lang=lang)
    assert res.ok is expect_ok, f"{src!r} -> {dst!r}: ok={res.ok} reason={res.reject_reason!r}"


def test_single_validation_pass_no_duplicate_negation_check(monkeypatch):
    orig = facts.check_negation_alignment
    calls = 0

    def spy(*a, **kw):
        nonlocal calls
        calls += 1
        return orig(*a, **kw)

    monkeypatch.setattr(facts, "check_negation_alignment", spy)
    res = validate_final_candidate(
        FastRowState(),
        "In 2027, revenue rose by 15 percent to 200 million dollars.",
        "2027年，营收增长了15%，达到2亿美元。",
        (),
        target_lang="zh",
    )
    assert res.ok is True
    assert calls == 1, f"expected 1 check_negation_alignment call, got {calls}"


def test_non_streaming_llm_rejects_finish_reason_length():
    class _FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"finish_reason": "length", "message": {"content": "半截译文"}}]}

    class _FakeClient:
        def __init__(self, **kw):
            pass

        def post(self, endpoint, json):
            return _FakeResp()

    cfg = MtConfig(api_key="test", base_url="http://example.invalid", model="m", source_lang="en", target_lang="zh")
    tr = LlmTranslator(cfg, client_factory=_FakeClient)
    with pytest.raises(TranslationError, match="length"):
        tr.translate("A long source sentence.")


def test_non_streaming_llm_accepts_finish_reason_stop():
    class _FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"finish_reason": "stop", "message": {"content": "完整译文。"}}]}

    class _FakeClient:
        def __init__(self, **kw):
            pass

        def post(self, endpoint, json):
            return _FakeResp()

    cfg = MtConfig(api_key="test", base_url="http://example.invalid", model="m", source_lang="en", target_lang="zh")
    tr = LlmTranslator(cfg, client_factory=_FakeClient)
    assert tr.translate("A complete sentence.") == "完整译文。"


def test_mandatory_term_and_incomplete_stream_still_blocked():
    res_inc = validate_final_candidate(
        FastRowState(), "Hello world.", "你好。", (), target_lang="zh", stream_complete=False, finish_reason="length"
    )
    assert res_inc.ok is False and "incomplete_stream" in res_inc.reject_reason
    req = [TermHint("China", "中国", True, ("China",))]
    res_term = validate_final_candidate(FastRowState(), "Watch China closely.", "密切关注内地。", req, target_lang="zh")
    assert res_term.ok is False and res_term.reject_reason == "missing_mandatory_terms"
