"""文本锚点：用**真实 `align_blocks` 输出**验证原文 ↔ 展示位置的映射。

为什么不拿手写字符串测：`textflow` 会往块里插换行、吞掉行首行尾空白，
真实块长这样——`"第一句讲安\\n全检查。"`。按块字符串长度直接累加会整体错位一个字，
那正是上一版的问题。所以这里的每一组块都从 `align_blocks` 现算。
"""

from __future__ import annotations

import pytest

from echobridge.ui import anchor as A
from echobridge.ui.textflow import align_blocks


def measure(s: str) -> int:
    """等宽度量：一个字符 12px。宽度靠 `width` 控制，结果可复现。"""
    return len(s) * 12


def blocks_of(text: str, width: int = 60, max_sentences: int = 1,
              max_lines: int = 6) -> list[str]:
    src, _dst = align_blocks(text, "", measure, measure, width, max_lines, max_sentences)
    return src


# ------------------------------------------------------------ 映射的基本性质
def test_char_map_covers_every_display_char():
    raw = "第一句讲安全检查。第二句讲整改进度。"
    blocks = blocks_of(raw)
    assert blocks, "align_blocks 没给块"
    assert any("\n" in b for b in blocks), "这段应该被折过行"

    mapped = A.char_map(raw, blocks)
    assert mapped is not None
    assert len(mapped) == sum(len(b) for b in blocks)

    shown = [c for b in blocks for c in b]
    for ch, idx in zip(shown, mapped):
        if idx < 0:
            assert ch == "\n"          # 只有插入的换行允许没有原文位置
        else:
            assert raw[idx] == ch


def test_display_positions_roundtrip_through_anchor():
    raw = "第一句讲安全检查。第二句讲整改进度。"
    blocks = blocks_of(raw)
    mapped = A.char_map(raw, blocks)
    assert mapped is not None

    for pos, idx in enumerate(mapped):
        if idx < 0:
            continue
        block_idx, offset = A.locate(raw, blocks, idx)
        assert A.display_index(blocks, block_idx, offset) == pos
        assert A.anchor_from_visible(raw, blocks, block_idx, offset) == idx


def test_english_wrapped_lines_skip_the_space_at_line_start():
    raw = "There are hundreds of outlets on this campus and they open every single day."
    blocks = blocks_of(raw, width=120, max_sentences=0)
    assert len(blocks) >= 2

    mapped = A.char_map(raw, blocks)
    assert mapped is not None
    # 每个块的首字都必须落在**非空白**的原文位置上（行首空白被 textflow 吞掉了）
    for i, b in enumerate(blocks):
        first = A.anchor_from_visible(raw, blocks, i, 0)
        assert first is not None
        assert raw[first] == b[0]
        assert not raw[first].isspace()


def test_newline_inside_block_does_not_consume_a_raw_char():
    """A 给的最小反例：`abcdef` 显示成 `['ab\\ncd', 'ef']`。

    按块字符串长度累加会把 `e` 算成原文下标 5；实际是 4。
    """
    raw = "abcdef"
    blocks = ["ab\ncd", "ef"]
    assert A.anchor_from_visible(raw, blocks, 1, 0) == 4
    assert A.locate(raw, blocks, 4) == (1, 0)
    # 换行本身不能当锚点
    assert A.anchor_from_visible(raw, blocks, 0, 2) is None


def test_anchor_survives_block_split_using_real_blocks():
    """同一段文字按不同宽度分块，旧锚点仍落在同一个字上。

    按句分块时宽度只影响块内换行、块数不变；这里用按行分块（`max_sentences=0`），
    宽度真的会改变块数——正是"块被重新划分，按块号锚会锚错"的那种场景。
    """
    full = "第一句讲安全检查。第二句讲整改进度。第三句讲下月安排。第四句讲值班表。"
    wide = blocks_of(full, width=240, max_sentences=0, max_lines=2)
    narrow = blocks_of(full, width=72, max_sentences=0, max_lines=2)
    assert len(narrow) > len(wide), (wide, narrow)

    anchor = A.anchor_from_visible(full, wide, 0, 4)      # "安"
    assert anchor == 4
    block_idx, offset = A.locate(full, narrow, anchor)
    assert narrow[block_idx][offset] == "安"


def test_blocks_from_other_text_are_rejected():
    """块和原文对不上时返回失效，绝不猜一个近似位置。"""
    assert A.char_map("第一句讲安全。", ["完全不同的内容。"]) is None
    assert A.locate("第一句讲安全。", ["完全不同的内容。"], 3) is None
    assert A.anchor_from_visible("第一句讲安全。", ["完全不同的内容。"], 0, 0) is None


def test_truncated_blocks_are_rejected():
    """块只显示了前半截（例如还在流式增长），也不是可信映射。"""
    assert A.char_map("第一句讲安全检查。", ["第一句讲安"]) is None


# ------------------------------------------------------------ 有效性
def test_survived_rejects_replaced_anchor_char():
    """`abc → abX`：前缀一样，但第 2 个字已经不是 `c` 了。"""
    assert A.survived("abc", "abX", 2) is False
    assert A.survived("abc", "abc", 2) is True


def test_survived_rejects_deleted_anchor_char():
    assert A.survived("第一句讲安全。", "第一句讲安。", 5) is False
    assert A.survived("第一句讲安全。", "第一句讲安全。后面还有", 5) is True


def test_survived_bounds_are_inclusive_of_text_length():
    """`0 ≤ anchor < len(text)`，越界一律失效。"""
    assert A.survived("abc", "abcd", 3) is False        # anchor == len(old)
    assert A.survived("abc", "abc", -1) is False
    assert A.survived("abc", "abc", None) is False
    assert A.survived("", "", 0) is False


def test_empty_text_has_no_anchor():
    assert A.char_map("", []) == []
    assert A.anchor_from_visible("", [], 0, 0) is None
    assert A.locate("", [], 0) is None
    assert A.survived("", "", 0) is False


def test_prefix_only_check_would_have_passed_this_case():
    """只比前缀的旧实现在这里会误判为有效：前缀没变，但锚点那个字被换了。"""
    old = "第一句讲安全。第二句讲进度。"
    new = "头一句讲安全。第二句讲进度。"
    assert new.startswith(old[:0])          # 前缀检查会放过
    assert A.survived(old, new, 4) is False


@pytest.mark.parametrize("bad", [None, -1, 10**6])
def test_locate_rejects_out_of_range(bad):
    assert A.locate("第一句。", ["第一句。"], bad) is None
