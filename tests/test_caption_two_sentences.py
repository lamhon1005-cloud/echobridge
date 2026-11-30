"""英文本两句一块：断句频率减半（`caption_unit_sentences`）。

一句一块时，英文讲者语速快、停顿不规律，云端又在停顿处补句号：
上一句刚上屏就被下一句顶走，块与块之间接不上上下文；识别器一改写句界，
译文还得整块重发（"译文一直回退"）。两句一块之后，第二句是在第一句的
上下文里翻的，改动只落在本组内。

中文保持一句一块：中文句子短、句界本来就可靠，两句一块白吃一行高度。
"""

from __future__ import annotations

from echobridge.config import AppConfig
from echobridge.subtitle import caption_unit_sentences, group_pairs, live_caption_units
from echobridge.ui.caption import local_caption_groups
from echobridge.ui.textflow import align_sentences, display_units, split_sentences


def _cfg(lang: str, mode: str = "interp") -> AppConfig:
    cfg = AppConfig()
    cfg.mode = mode
    cfg.mt.source_lang = lang
    return cfg


# ---------------------------------------------------------------- 一块几句

def test_english_carries_two_sentences_chinese_keeps_one():
    assert caption_unit_sentences(_cfg("en")) == 2
    assert caption_unit_sentences(_cfg("zh")) == 1
    # 探针/回放/老用例没有配置对象：按老口径（一句一块），不静默变成两块。
    assert caption_unit_sentences(None) == 1


def test_english_units_pair_sentences():
    text = (
        "The treatment reached the market. Patients asked about the dosage. "
        "The label was updated."
    )
    assert live_caption_units(text, _cfg("en")) == [
        "The treatment reached the market. Patients asked about the dosage.",
        "The label was updated.",
    ]


def test_chinese_units_stay_one_sentence_each():
    assert live_caption_units("第一句。第二句。第三句。", _cfg("zh")) == [
        "第一句。", "第二句。", "第三句。",
    ]


def test_unfinished_second_sentence_does_not_move_the_group():
    """正在说的第二句**收口时组不变**——块数 2→1 会让屏幕跳一下。

    第二句还没说完就单开一块、说完再并回第一句，等于每句都要重排一次；
    这里它一开始就挂在第一句的组尾。
    """
    open_tail_text = "It is a privilege. Nobody has the right"
    assert live_caption_units(open_tail_text, _cfg("en")) == [open_tail_text]
    assert live_caption_units(open_tail_text + ".", _cfg("en")) == [open_tail_text + "."]


# ---------------------------------------------------------------- 对齐

def test_alignment_carries_two_sentences_into_one_block():
    sources = ["A one. B two.", "C three."]
    assert align_sentences(sources, "甲一。乙二。丙三。", strict=True) == ["甲一。乙二。", "丙三。"]


def test_alignment_keeps_every_translated_sentence_when_counts_disagree():
    """译文句数对不上时，宁可挤在一块里，也不能空掉一块。"""
    sources = ["A one. B two.", "C three."]
    out = align_sentences(sources, "甲一。乙二丙三。", strict=True)
    assert len(out) == len(sources)
    assert "".join(out) == "甲一。乙二丙三。"


# ---------------------------------------------------------------- 显示单位

def test_display_units_pair_english_sentences():
    assert display_units("A one. B two. C three.", _cfg("en")) == [
        "A one. B two.", " C three.",
    ]
    assert display_units("第一句。第二句。第三句。", _cfg("zh")) == split_sentences(
        "第一句。第二句。第三句。"
    )


def test_local_mt_groups_english_display_without_touching_translation():
    """本地 MT 的块边界原来就是逐句的 `split_sentences`：这里只并显示，不动翻译。"""
    src = "The valve stays open. Close the east gate."
    units, targets, draft = local_caption_groups(src, "", "", False, None, cfg=_cfg("en"))
    assert units == [src]
    assert targets == [] and draft is False

    zh = "阀门保持开启。关上东门。"
    units, _, _ = local_caption_groups(zh, "", "", False, None, cfg=_cfg("zh"))
    assert units == ["阀门保持开启。", "关上东门。"]


def test_group_pairs_keeps_source_and_translation_in_step():
    sources = ["A one.", "B two.", "C three."]
    targets = ["甲一。", "乙二。", "丙三。"]
    assert group_pairs(sources, targets, 2) == (
        ["A one. B two.", "C three."],
        ["甲一。乙二。", "丙三。"],
    )
    # 译文还没回来：原文照排，译文保持空表（调用方按长度判"有没有译文"）。
    assert group_pairs(sources, [], 2) == (["A one. B two.", "C three."], [])


# ---------------------------------------------------------------- 不借上一句的译文

def _measure(n_chars_per_line: int = 20):
    """按固定字宽量宽：只关心分块，不关心真实字体。"""
    return lambda s: len(s) * 10


def test_draft_shorter_than_blocks_does_not_borrow_the_previous_sentence():
    """草稿还在流、句数不够时：只往前发，后面的块留空。

    实测英医学素材：行还在长，`dst` 只有前两句的译文，按比例切会把第二句
    切一半挂到第三块上——屏幕上就是「这句原文 + 上一句的译文」，
    而悬浮字幕条那边是 `…`，两个视图当场不一致（0.2–1.4 秒）。
    """
    from echobridge.ui.textflow import _align_sentence_text

    chunks = ["S1.", "S2.", "S3."]
    assert _align_sentence_text(chunks, [1, 1, 1], "甲一。乙二。", partial=True) == [
        "甲一。", "乙二。", "",
    ]
    # 终稿同形状是"模型合句"：按比例摊开，别空一块（老行为）。
    out = _align_sentence_text(chunks, [1, 1, 1], "甲一。乙二。", partial=False)
    assert len(out) == 3 and "".join(out) == "甲一。乙二。" and all(out)


def test_align_blocks_leaves_blocks_beyond_the_covered_text_empty():
    """译文只翻到 `covered` 为止：超出的块留空，与字幕条的 `…` 同口径。"""
    from echobridge.ui.textflow import align_blocks

    src = "A one. B two. C three. D four."
    dst = "甲一。乙二。"
    covered = "A one. B two."
    chunks, targets = align_blocks(src, dst, _measure(), _measure(), 400, 3,
                                   max_sentences=2, covered=covered, partial=False)
    assert [c.strip() for c in chunks] == ["A one. B two.", "C three. D four."]
    assert targets[0].strip() == "甲一。乙二。"
    assert targets[1] == ""


def test_grouping_preserves_repetition_and_repeated_prefixes():
    cfg = _cfg("en")
    for source in ("Stay here. Stay here.", "The gate is open. The gate is open today."):
        assert display_units(source, cfg) == live_caption_units(source, cfg) == [source]
    assert group_pairs(["Stay here.", "Stay here."], ["留在这里。", "留在这里。"], 2) == (
        ["Stay here. Stay here."], ["留在这里。留在这里。"]
    )
