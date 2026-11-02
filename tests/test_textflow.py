"""字幕流按行分块的测试（纯排版，不涉及识别/翻译）。

这块逻辑的意义：一段话在模型那边是一条（翻译也只翻一次），
但界面上按「每块最多 N 行」摊开，回看时不用在一屏里数句子。
所以这里最要紧的两条契约是：
  1. 任何一块的行数都不超过设定值；
  2. 拆完再拼回去，一个字都不能少、也不能重复。
"""

from __future__ import annotations

from echobridge.ui.textflow import split_blocks, wrap_lines


def _pm(text: str) -> int:
    """等宽假字体：每个字符 10px。"""
    return len(text) * 10


def test_wrap_lines_breaks_cjk_by_width():
    text = "各位同事，今天上午我们讨论三件事。"
    lines = wrap_lines(text, _pm, 100)
    assert lines == [
        "各位同事，今天上午我",   # 10 字
        "们讨论三件事。",
    ]
    assert all(_pm(ln) <= 100 for ln in lines)
    assert "".join(lines) == text


def test_wrap_lines_keeps_latin_words_whole():
    lines = wrap_lines("Hello world foo", _pm, 60)
    assert lines == ["Hello", "world", "foo"]
    assert all(_pm(ln) <= 60 for ln in lines)


def test_wrap_lines_hard_splits_a_word_wider_than_a_line():
    lines = wrap_lines("abcdefghij", _pm, 40)
    assert lines == ["abcd", "efgh", "ij"]


def test_split_blocks_caps_each_block_at_max_lines():
    text = "各位同事，今天上午我们讨论三件事。" * 6     # 108 字
    blocks = split_blocks(text, _pm, 100, 2)            # 每行 10 字 → 每块 20 字
    assert all(b.count("\n") <= 1 for b in blocks)
    assert len(blocks) == 6                              # 5×20 + 8
    assert "".join(b.replace("\n", "") for b in blocks) == text


def test_split_blocks_one_line_setting():
    blocks = split_blocks("一二三四五六七八九十", _pm, 50, 1)
    assert blocks == ["一二三四五", "六七八九十"]


def test_split_blocks_respects_existing_newlines():
    blocks = split_blocks("第一行\n第二行\n第三行", _pm, 1000, 2)
    assert blocks == ["第一行\n第二行", "第三行"]


def test_split_blocks_empty_text():
    assert split_blocks("", _pm, 100, 2) == []
    assert split_blocks("   ", _pm, 100, 2) == [""]


def test_no_line_starts_with_punctuation():
    """行尾正好占满时，句号不能被挤到下一行独自占一行。"""
    from echobridge.ui.textflow import wrap_lines

    text = "一二三四五六七八九十。"
    lines = wrap_lines(text, _pm, 100)
    assert not any(ln[0] in "，。、；：！？" for ln in lines)
    assert "".join(lines) == text

    text = "一二三四五六七八九十，接下来是第二句。"
    lines = wrap_lines(text, _pm, 100)
    assert not any(ln[0] in "，。、；：！？" for ln in lines)
    assert "".join(lines).replace(" ", "") == text


# ------------------------------------------------------------------ 按句分块（主界面字幕流）
from echobridge.ui.textflow import align_blocks, split_by_sentences, split_sentences


def test_split_sentences_keeps_punctuation_and_abbreviations():
    text = "Marketing is about value. Mr. Smith said U.S. policy changed. 就这样。"
    sents = split_sentences(text)
    assert sents[0].strip() == "Marketing is about value."
    assert "Mr. Smith" in sents[1]              # 缩写不当句末
    assert "U.S. policy" in sents[1]
    assert sents[-1].strip() == "就这样。"


def test_blocks_group_three_english_sentences():
    text = (
        "Marketing is about value. This is a very complicated world. "
        "We are not going to get people to remember much about us. "
        "No company. And so we have to be clear."
    )
    blocks = split_by_sentences(text, _pm, 400, max_sentences=3, sentence_lines=6)
    assert len(blocks) == 2
    assert blocks[0].count(".") == 3
    assert "No company." in blocks[1]


def test_blocks_group_two_chinese_sentences():
    text = "第一句。第二句。第三句。第四句。第五句。"
    blocks = split_by_sentences(text, _pm, 400, max_sentences=2, sentence_lines=6)
    assert [b.count("。") for b in blocks] == [2, 2, 1]


def test_unterminated_tail_grows_in_its_own_block():
    """前两句封块后，没说完的第三句只能自己长——它不能被算进上一块。"""
    text = "第一句。第二句。第三"
    blocks = split_by_sentences(text, _pm, 400, max_sentences=2, sentence_lines=6)
    assert blocks[0] == "第一句。第二句。"
    assert blocks[1] == "第三"

    # 第三句说完了：它和后面的第四句一起进下一块，前一块不动
    grown = "第一句。第二句。第三句。第四句"
    assert split_by_sentences(grown, _pm, 400, 2, 6)[:2] == blocks[:1] + ["第三句。第四句"]


def test_long_single_sentence_is_capped_by_lines():
    """没有标点的一长句：仍按单句行数拆，不能变成一整屏的块。"""
    text = "各" * 100                            # 等宽字体下每行 40 字
    blocks = split_by_sentences(text, _pm, 400, max_sentences=2, sentence_lines=2)
    assert len(blocks) >= 2
    assert all(b.count("\n") <= 1 for b in blocks)


def test_align_blocks_distributes_translation_by_source_height():
    src = "One. Two. Three. Four."
    dst = "一。二。三。四。五。六。七。八。"
    s, d = align_blocks(src, dst, _pm, _pm, 400, 2, max_sentences=2)
    assert len(s) == len(d) == 2
    assert "".join(d).replace("\n", "") == dst   # 译文一行不少，也不重复


def test_sealed_blocks_stay_stable_while_text_grows():
    """实时流：文本只会往后长，**已经封口的块**不能跟着变（最后一块可以长）。"""
    base = "第一句。第二句。第三句。"
    grown = base + "第四句还没说完"
    a1 = split_by_sentences(base, _pm, 400, 2, 6)
    a2 = split_by_sentences(grown, _pm, 400, 2, 6)
    assert a2[0] == a1[0]                       # 第一块已封口，不动
    assert a2[1].startswith("第三句。")          # 第二句块只是在长
