"""阶段 2 只读水位探针：锚点判定与内容保全。

这些用例**不联网**，全部是纯函数 + 引擎内部的 `_diff_text` 输出比对。
红线只有一条：**拿不准就不切**——多重复一行看得见，少一个字看不出来。
"""

from __future__ import annotations

import types

from echobridge import dedupe
from echobridge.config import AppConfig
from echobridge.engine import Engine

P1 = "啊，我们都知道就是说A股它有每年都有很多交易的机会。"
P2 = "啊，所以呢我们说呃这个呃A股3800左右呢，我们会呃看到一个比较好的监察机会。"
P3 = "那这个这个主要还是讲的是交易交易型的机会吧。"


# ------------------------------------------------------------------ 精确锚点
def test_exact_unique_anchor_cuts_before_new_content():
    text = P1 + P2 + P3 + "那我们之前有了一波回调。"
    p = dedupe.plan([P1, P2, P3], text)
    assert p.kind == "exact_ok"
    assert text[p.cut :] == "那我们之前有了一波回调。"


def test_empty_increment_cuts_to_the_end():
    """本版没有新内容（text 就是已交付全文）——增量必须是空串，不是整段。"""
    text = P1 + P2 + P3
    p = dedupe.plan([P1, P2, P3], text)
    assert p.kind == "exact_ok"
    assert p.cut == len(text)
    assert text[p.cut :] == ""


def test_short_anchor_is_refused():
    """锚点太短（"好。"）会在正文里到处命中，宁可不切。"""
    p = dedupe.plan(["好。"], "好。后面还有一大段话。")
    assert p.kind == "too_short"
    assert p.cut is None


def test_real_repetition_cuts_at_first_and_keeps_the_repeat():
    """说话人把最后一句又说了一遍：边界在**第一处**，重复那句要原样留着。

    只交付过一句时，锚点必须就在开头（见 `usable` 的 `head` 为空分支）；
    第二处锚点前面是真新内容，按它切会把新内容删掉。
    """
    text = P3 + "对。" + P3
    p = dedupe.plan([P3], text)
    assert p.kind == "exact_ok"
    assert p.cut == len(P3) or text[p.cut:].startswith("对。")
    assert text[p.cut:].count(P3) == 1          # 重复那句还在
    assert p.unique is False                    # 但全文不是唯一出现


def test_real_repetition_with_long_history_never_loses_content():
    """历史很长时第二处锚点会被内容闸门挡掉，只可能切在第一处——不能丢字。"""
    text = P1 + P2 + P3 + "对。" + P3
    p = dedupe.plan([P1, P2, P3], text)
    if p.cut is not None:
        assert text[p.cut :].startswith("对。"), text[p.cut :]


# ------------------------------------------------------------------ 模糊候选
def test_fuzzy_unique_tolerates_middle_revision():
    """云端在句子**中间**少了一个字：末字没动，结束位置唯一，可以切。"""
    revised = P3.replace("主要还是", "主要是")
    text = P1 + P2 + revised + "尾巴。"
    p = dedupe.plan([P1, P2, P3], text)
    assert p.kind == "fuzzy_ok"
    assert text[p.cut :] == "尾巴。"
    assert p.candidates and p.candidates[0].dist >= 1


def test_last_char_revision_is_end_ambiguous():
    """末字被换掉：删除旧末字 与 用它替换新字 同为一编辑 → 不切。

    **与新保全规则的冲突（须知）**：旧实现按"同分多吞"会把新字一起吃掉，
    看起来更"干净"（末尾语气词不留），但代价是可能吞掉真内容。
    R1 之后一律判不确定，引擎退回原路径，重复留着。
    """
    revised = P3.replace("机会吧", "机会呀")
    text = P1 + P2 + revised + "尾巴。"
    p = dedupe.plan([P1, P2, P3], text)
    assert p.kind == "fuzzy_end_ambiguous"
    assert p.cut is None


def test_fuzzy_repeat_only_cuts_the_leading_one():
    """两处都只是"像"锚点：只认开头那处，后面那处当新内容留着。"""
    first = P3.replace("主要还是", "主要是")
    second = P3.replace("交易交易型", "交易型的")
    text = first + "。" + second
    p = dedupe.plan([P3], text)
    assert p.kind == "fuzzy_ok", p
    assert second in text[p.cut:]


# ------------------------------------------------------------------ 内容保全
def test_late_splice_does_not_strip_anything():
    """迟到 final 把更早的内容拼到新文本里：锚点根本不在，必须不切。"""
    delivered = [P1, P2, P3]
    text = "新的半句啊，我们都知道就是A股它有每年都有很多交易的机会。"
    p = dedupe.plan(delivered, text)
    assert p.cut is None, (p.kind, text[p.cut :] if p.cut else "")


def test_prefix_that_does_not_look_delivered_is_unsafe():
    """锚点前面是一大段全新内容 → 切了会把新内容当残留删掉，判 unsafe。"""
    filler = "这是一段完全无关的新内容，用来测试内容保全闸门到底有没有生效，长度要够长才能拉低相似度。"
    text = filler + P1 + P2 + P3
    p = dedupe.plan([P1, P2, P3], text)
    assert p.cut is None, (p.kind, text[p.cut :] if p.cut else "")
    assert p.kind in ("unsafe_prefix", "exact_ambiguous", "none")


def test_no_watermark_returns_zero():
    p = dedupe.plan([], "随便一段话。")
    assert p.kind == "no_watermark"
    assert p.cut == 0


# ------------------------------------------------------------------ 零影响
def test_shadow_never_changes_engine_output():
    """探针挂上之后，`_diff_text` 的返回值必须与不挂时逐字相同。"""
    from echobridge.asr.aliyun_nls import AliyunNlsAsr

    cfg = AppConfig()
    cfg.asr.provider = "aliyun"
    cfg.aliyun.app_key = cfg.aliyun.token = "offline-test"
    eng = Engine(cfg, lambda e: None)
    eng._asr = AliyunNlsAsr(cfg.asr, cfg.aliyun)
    eng._delivered = P1 + P2
    eng._delivered_phrases = [P1, P2]

    cases = [
        P1 + P2 + P3,
        P1 + P2.replace("监察", "建仓") + P3,
        "完全不同的新句子。",
    ]
    plain = []
    for t in cases:
        plain.append(eng._diff_text_now(t))

    eng._dedupe_shadow = dedupe.Shadow("aliyun")   # 只读实例；SHADOW=False 时 observe 直接返回
    dedupe.SHADOW = True
    try:
        with_shadow = [eng._diff_text(t) for t in cases]
    finally:
        dedupe.SHADOW = False
        eng._dedupe_shadow = None
    assert with_shadow == plain


def test_broken_shadow_never_breaks_the_engine():
    """探针自己抛异常时必须被吃掉，且此后自动停用（不能每句抛一次）。"""
    from echobridge.asr.aliyun_nls import AliyunNlsAsr

    cfg = AppConfig()
    cfg.asr.provider = "aliyun"
    cfg.aliyun.app_key = cfg.aliyun.token = "offline-test"
    eng = Engine(cfg, lambda e: None)
    eng._asr = AliyunNlsAsr(cfg.asr, cfg.aliyun)
    eng._delivered = P1

    class Boom:
        def observe(self, *a, **kw):
            raise RuntimeError("boom")

    eng._dedupe_shadow = Boom()
    assert eng._diff_text(P1 + P2) == P2      # 输出照旧
    assert eng._dedupe_shadow is None         # 自弃，不再重复抛


# ------------------------------------------------ 阶段 2 修补：两个漏洞
def test_short_new_prefix_is_never_deleted():
    """锚点前面是**刚说的一小句**（短于 8 字）时，分不清是新话还是旧尾巴 → 不切。

    没有这条闸门时，"机会。" + 已交付全文 会被当成"只重复了尾巴"，
    锚点前面那两个字就被当残留删掉。
    """
    text = "机会。" + P1 + P2
    p = dedupe.plan([P1, P2], text)
    assert p.cut is None, (p.kind, text[p.cut :])
    assert p.kind in ("unsafe_prefix", "none", "exact_ambiguous")


def test_truncated_search_no_longer_claims_unique():
    """第二处锚点落在旧搜索窗之外时，不能报"唯一"。

    旧实现只在 `1.5 × 已交付长度` 的窗口里数出现次数，窗口外的重复看不见，
    于是 `unique=True` 是假的。现在精确命中一律全文统计。
    """
    far = "中间隔了很长一段完全无关的话，用来把第二处锚点推出搜索窗之外，至少要够长。"
    text = P3 + far + P3
    p = dedupe.plan([P3], text)
    # 切点仍取开头那处（正确边界），但**不能**在报告里写成"唯一"
    assert p.unique is False
    assert len(p.candidates) >= 2
    assert text[p.cut:].endswith(P3)


def test_repeat_after_long_history_is_flagged_not_unique():
    """历史很长时，第二处锚点过不了内容闸门，但**不能**在报告里写成唯一。"""
    text = P1 + P2 + P3 + "对。" + P3
    p = dedupe.plan([P1, P2, P3], text)
    assert p.unique is False
    if p.cut is not None:
        assert text[p.cut :].startswith("对。")


# ------------------------------------------------ 连续状态重放（离线工具）
def _tool():
    import importlib.util
    from pathlib import Path

    p = Path(__file__).resolve().parents[1] / "tools" / "dedupe_shadow.py"
    spec = importlib.util.spec_from_file_location("_dedupe_shadow_tool", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _recs():
    """复刻真实那 6 条里最关键的三步：首投 / 改写重发 / 纯新内容。"""
    t1 = P1 + P2 + P3
    t2 = (
        P1
        + P2.replace("监察", "建仓的")
        + P3.replace("主要还是", "主要是")
        + "那我们之前有了一波回调。"
    )
    t3 = "对，500点左右。那么其实呢技术的空间打开了。"
    return [
        {"n": 1, "text": t1, "phrases": []},
        {"n": 2, "text": t2, "phrases": [P1, P2, P3]},
        {"n": 3, "text": t3, "phrases": [P1, P2, P3]},
    ]


def test_chain_replay_passes_and_emits_less_duplicate():
    """连续重放：新内容一句不丢、重复至少保留一次、下发字数不比现状多。"""
    tool = _tool()
    recs = _recs()
    assert tool._chain(recs) is True
    # 锚点判据在第二步只发新内容，现状会把整段重发一遍
    p = dedupe.plan([P1, P2, P3], recs[1]["text"])
    assert p.cut is not None
    assert p.cut > len(recs[1]["text"]) - 60      # 只留尾巴（新内容）
    assert recs[1]["text"][p.cut:].startswith("那我们之前")


def test_uncovered_flags_a_phrase_that_never_appeared():
    """检查器本身要能抓住"真丢句"，否则它只是永远说通过。"""
    tool = _tool()
    assert tool._uncovered("这是一句从来没有出现过的话。", ["前面完全不同的内容。"]) != []
    assert tool._uncovered(P2, [P1 + P2]) == []


def test_strip_and_keep_are_complementary():
    """剥 + 留 必须等于本版长度——上一版把两者算反过。"""
    tail = "那我们之前有了一波回调。"
    text = P1 + P2 + P3 + tail
    p = dedupe.plan([P1, P2, P3], text)
    assert p.cut is not None
    strip, keep = p.cut, len(text) - p.cut
    assert strip + keep == len(text)
    assert keep == len(tail)


def test_exact_scan_is_not_truncated_by_report_cap():
    """精确命中超过报告上限时，**判定输入**不能被砍断。

    反例：锚点在全文出现 9 次（> `MAX_CANDIDATES`=6）。旧实现在第 7 次就 break，
    `hits` 只有 7 条，`unique` / `kept` 全都建立在这个被砍断的列表上。
    现在 `Plan.hits` 记的是全文实际次数，`MAX_CANDIDATES` 只限制报告里列几条。
    """
    text = (P3 + "。") * 9
    p = dedupe.plan([P3], text)
    assert p.hits == 9, p.hits                 # 旧实现这里是 7
    assert len(p.candidates) == dedupe.MAX_CANDIDATES   # 报告仍然限量
    assert p.unique is False                   # 不是唯一
    assert text[p.cut:].startswith(P3)         # 仍切在第一处之后


# ------------------------------------------------ R1：模糊对齐的结束位置歧义
def test_align_reports_all_tied_end_positions():
    """`_align` 不再"同分取更长"，而是把同分结束位置全部报出来。"""
    anchor = "甲乙丙丁戊己庚辛"
    text = "甲乙丙丁戊己庚不保证收益。"
    s, _idx = dedupe._skeleton_index(text)
    got = dedupe._align(dedupe._skeleton(anchor), s, 0, 1)
    assert got is not None
    dist, ends = got
    assert dist == 1
    assert len(ends) >= 2, ends          # 删末字 / 换末字 同为一次编辑


def test_end_tie_with_negation_is_refused():
    """不得选取会吞掉"不"的切点。"""
    anchor = "甲乙丙丁戊己庚辛"
    text = "甲乙丙丁戊己庚不保证收益。"
    p = dedupe.plan([anchor], text)
    assert p.kind == "fuzzy_end_ambiguous", p
    assert p.cut is None


def test_end_tie_with_number_is_refused():
    """数字开头同型反例：吞掉"9"会把 9000 变成 000。"""
    anchor = "甲乙丙丁戊己庚8"
    text = "甲乙丙丁戊己庚9000万。"
    p = dedupe.plan([anchor], text)
    assert p.kind == "fuzzy_end_ambiguous", p
    assert p.cut is None


# ------------------------------------------------ R1 补充：同簇不同起点的切点
_HEAD24 = "头" * 24


def test_same_cluster_two_starts_different_cuts_is_refused():
    """同簇两个同分起点、各自结束位置唯一，但绝对切点不同 → 必须拒绝。

    旧实现只 `min()` 留一个起点（这里是 24），会切在 30；另一处起点 26
    同样是最小距离、同样只有一个结束位置，切点是 32。两者删掉的正文字符不同。
    """
    for anchor, tail in (("AAAAAA", "ABAAAABA"), ("AAAAAB", "ABAAABAB")):
        text = _HEAD24 + tail
        p = dedupe.plan([_HEAD24, anchor], text)
        assert p.kind == "fuzzy_end_ambiguous", (anchor, tail, p)
        assert p.cut is None


def test_cluster_cuts_accepts_same_absolute_cut():
    """不同起点算出来是同一个绝对切点 → 只是一个切点，可以接受。"""
    idx = list(range(30))
    text = "x" * 30
    assert dedupe._cluster_cuts([(0, 0, (10,)), (2, 0, (8,))], idx, text) == {10}


def test_cluster_cuts_rejects_different_absolute_cuts():
    idx = list(range(30))
    text = "x" * 30
    assert dedupe._cluster_cuts([(0, 0, (10,)), (2, 0, (9,))], idx, text) == {10, 11}


def test_fuzzy_align_skips_impossible_prefixes(monkeypatch):
    calls = []

    def no_match(anchor, text, start, tol):
        calls.append(start)
        return None

    monkeypatch.setattr(dedupe, "_align", no_match)
    result = dedupe.plan(["甲" * 360 + "。"], "乙" * 740 + "。")
    assert calls == [0]  # 单句水位时，任何非零起点的前缀都是未知正文
    assert result.cut is None


def test_matching_budget_exhaustion_refuses_the_whole_cut(monkeypatch):
    def unexpected_align(*args):
        raise AssertionError("不能启动超过预算的对齐")

    monkeypatch.setattr(dedupe, "_align", unexpected_align)
    result = dedupe.plan(["甲" * 600 + "。"], "乙" * 740 + "。")
    assert result.kind == "budget_exceeded"
    assert result.cut is None
    assert result.unique is False
