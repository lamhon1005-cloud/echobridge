"""文本锚点：把"用户正在读的那个字"从旧的块布局映射到新的块布局。

为什么不能按 `(段, 块号)` 锚：块号是**展示槽位**，一句变长后会被重新划分——
同一句从 1 块变 2 块，块 1 就不见了；按槽位锚会锚到别的文字上。

这里的锚点是「**该段原文里的第 N 个字符**」。只要这段文字本身没被改写，
N 就是个稳定的坐标；块怎么重排都能重新定位到"包含第 N 个字的那个块"。
文字真被改写（第 N 个字没了）就返回 None——**锚不住就不补偿**，宁可不做。

本模块只做映射，不碰像素。像素级（第 N 个字在块里的第几行）由调用方用
`QFontMetrics` 补，这里给的是"落在哪一块、块内第几个字"。
"""

from __future__ import annotations


def block_offsets(blocks: list[str]) -> list[tuple[int, int]]:
    """每块在该段全文里的 `[start, end)` 区间。"""
    out: list[tuple[int, int]] = []
    pos = 0
    for b in blocks:
        out.append((pos, pos + len(b)))
        pos += len(b)
    return out


def locate(blocks: list[str], char_index: int) -> tuple[int, int] | None:
    """第 `char_index` 个字符落在哪一块、块内偏移多少。

    落在块边界上时归**后**一块（读者看到的是"这一块的第一个字"）。
    越界返回 None。
    """
    if char_index < 0:
        return None
    offsets = block_offsets(blocks)
    if not offsets or char_index >= offsets[-1][1]:
        return None
    for i, (start, end) in enumerate(offsets):
        if start <= char_index < end:
            return i, char_index - start
    return None


def anchor_from_visible(blocks: list[str], block_idx: int, offset_in_block: int = 0) -> int | None:
    """从"当前可见块 + 块内偏移"取一个锚点字符序号。"""
    offsets = block_offsets(blocks)
    if not (0 <= block_idx < len(offsets)):
        return None
    start, end = offsets[block_idx]
    if offset_in_block < 0 or start + offset_in_block >= end:
        return None
    return start + offset_in_block


def resolve(blocks: list[str], anchor: int | None) -> tuple[int, int] | None:
    """把锚点映射回新布局。锚点失效（文字被改短/删掉）返回 None。"""
    if anchor is None:
        return None
    return locate(blocks, anchor)


def survived(old_text: str, new_text: str, anchor: int | None) -> bool:
    """锚点前后的文字还在不在。

    只比对锚点**之前**那一段：之后的文字本来就会一直长。
    前面那段若被改写（哪怕只改一个字），按字符序号锚就会错位——此时不该补偿。
    """
    if anchor is None:
        return False
    return new_text.startswith(old_text[:anchor]) and len(new_text) >= anchor
