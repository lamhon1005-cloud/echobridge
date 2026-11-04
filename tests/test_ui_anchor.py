"""文本锚点的确定性验证：只验映射，不含像素与滚动补偿。"""

from __future__ import annotations

from echobridge.ui import anchor as A


def test_anchor_survives_block_split():
    """一句从 1 块切成 2 块：锚点在原文里的序号不变，落到新的块上。"""
    old = ["第一句。第二句。"]
    new = ["第一句。", "第二句。"]
    a = A.anchor_from_visible(old, 0, 4)          # "第二句" 的"第"
    assert a == 4
    assert A.resolve(new, a) == (1, 0)


def test_anchor_survives_block_merge():
    old = ["第一句。", "第二句。"]
    new = ["第一句。第二句。"]
    a = A.anchor_from_visible(old, 1, 1)          # "二" 在第二块里
    assert a == 5
    assert A.resolve(new, a) == (0, 5)


def test_rewrite_elsewhere_does_not_move_anchor():
    """改的是后面那句时，前面的锚点仍然有效。"""
    old = "第一句讲安全。第二句讲进度。"
    new = "第一句讲安全。第二句讲整改进度。"
    assert A.survived(old, new, 3) is True
    assert A.locate([new], 3) == (0, 3)


def test_anchor_dies_when_prefix_is_rewritten():
    """锚点之前的字被改写 → 按字符序号锚会错位，必须判失效。"""
    old = "第一句讲安全。第二句讲进度。"
    new = "头一句讲安全。第二句讲进度。"
    assert A.survived(old, new, 4) is False


def test_anchor_dies_when_text_shrinks_under_it():
    old = "第一句。第二句。"
    new = "第一句。"
    assert A.survived(old, new, 5) is False
    assert A.locate([new], 5) is None


def test_block_boundary_belongs_to_next_block():
    assert A.locate(["ab", "cd"], 1) == (0, 1)
    assert A.locate(["ab", "cd"], 2) == (1, 0)


def test_bad_indices_return_none():
    assert A.locate([], 0) is None
    assert A.locate(["abc"], 3) is None
    assert A.anchor_from_visible(["abc"], 1) is None
    assert A.anchor_from_visible(["abc"], 0, 5) is None
