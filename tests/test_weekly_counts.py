"""星期词不能抢占按周计量的数词。"""
import pytest

from echobridge.mt.fast_interpreting import FastRowState, validate_final_candidate


@pytest.mark.parametrize("zh,en", [
    ("我们每周五天营业。", "We are open five days a week."),
    ("每天工作八小时，每周五天。", "We work 8 hours a day, 5 days a week."),
    ("每周五名新员工参加培训。", "Five new employees attend training each week."),
    ("每周五班车。", "There are 5 buses per week."),
    ("每周五辆卡车到达。", "Five trucks arrive each week."),
    ("工厂每周五批货物。", "The factory ships 5 batches each week."),
    ("我们每个星期四天营业。", "We are open four days a week."),
    ("我们每礼拜三天营业。", "We are open three days a week."),
    ("每周五下午开会。", "We meet every Friday afternoon."),
    ("每周五开始报名。", "Registration opens every Friday."),
    ("每周五天气都很好。", "The weather is nice every Friday."),
])
@pytest.mark.parametrize("lang", ["zh", "en"])
def test_count_or_weekday(zh, en, lang):
    src, dst = (zh, en) if lang == "en" else (en, zh)
    result = validate_final_candidate(FastRowState(), src, dst, (), target_lang=lang)
    assert result.ok, result.reject_reason


@pytest.mark.parametrize("zh,en", [
    ("我们每周五天营业。", "We are open every week."),
    ("我们每周五天营业。", "We are open three days a week."),
    ("每周五辆卡车到达。", "Six trucks arrive each week."),
    ("每周五名新员工参加培训。", "New employees attend training each week."),
    ("每周五交付三辆卡车。", "We deliver four trucks every Friday."),
])
def test_missing_or_changed_quantity_remains_blocked(zh, en):
    assert not validate_final_candidate(FastRowState(), zh, en, (), target_lang="en").ok
    assert not validate_final_candidate(FastRowState(), en, zh, (), target_lang="zh").ok
