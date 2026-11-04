"""文本锚点：把"用户正在读的那个字"从旧的块布局映射到新的块布局。

为什么不能按 `(段, 块号)` 锚：块号是**展示槽位**，一句变长后会被重新划分——
同一句从 1 块变 2 块，块 1 就不见了；按槽位锚会锚到别的文字上。

为什么也不能直接累加块字符串长度：`textflow` 会往块里插换行、并吞掉行首行尾的空白。
原文 `abcdef` 可能显示成 `["ab\ncd", "ef"]`——直接累加会把 `e` 算成原文第 5 个字，
实际是第 4 个。差一个字的后果是"补偿到相邻那行"，比不补偿更糟。

所以这里维护一张**展示字符 → 原文下标**的表（`char_map`），逐字对齐；
对不上就整段判失效（`None`），调用方不补偿。**锚不住就不动**，宁可不做。

本模块只做映射，不碰像素。
"""

from __future__ import annotations


def char_map(raw: str, blocks: list[str]) -> list[int] | None:
    """展示字符（把各块拼起来，含块间换行）→ 原文下标的映射。

    `-1` 表示这个展示字符在原文里没有对应位置（`textflow` 插进来的换行）。
    对不上就返回 `None`——说明这些块并不是这段原文的展示形态（比如块是别处的），
    此时任何"按字符序号"的换算都是错的。

    对齐规则只有两条，正好覆盖 `textflow` 的实际行为：
    * 展示层插入 `\\n`：不消耗原文；
    * 展示层吞掉行首/行尾空白：跳过原文里的空白继续比。
    """
    mapped: list[int] = []
    i = 0
    n = len(raw)
    for block in blocks:
        for ch in block:
            if ch == "\n":
                mapped.append(-1)
                continue
            if i < n and raw[i] == ch:
                mapped.append(i)
                i += 1
                continue
            # 展示层吞掉了空白：跳过原文里的空白再比一次
            j = i
            while j < n and raw[j].isspace():
                j += 1
            if j < n and raw[j] == ch:
                mapped.append(j)
                i = j + 1
                continue
            return None
    # 展示层应当覆盖到原文末尾（余下的只能是空白）
    if any(not c.isspace() for c in raw[i:]):
        return None
    return mapped


def display_index(blocks: list[str], block_idx: int, offset_in_block: int = 0) -> int | None:
    """(块号, 块内偏移) → 展示流的整体下标。

    **块之间没有分隔字符**——它们是各自独立的控件，`char_map` 也只按块内字符累加，
    这里再补一个 `+1` 就会整体错位一个字（试过，块首的锚点会落到第二个字上）。
    """
    if not (0 <= block_idx < len(blocks)):
        return None
    if offset_in_block < 0 or offset_in_block >= len(blocks[block_idx]):
        return None
    return sum(len(b) for b in blocks[:block_idx]) + offset_in_block


def anchor_from_visible(
    raw: str, blocks: list[str], block_idx: int, offset_in_block: int = 0
) -> int | None:
    """从"当前可见块 + 块内偏移"取一个锚点字符在**原文**里的下标。"""
    pos = display_index(blocks, block_idx, offset_in_block)
    if pos is None:
        return None
    mapped = char_map(raw, blocks)
    if mapped is None or pos >= len(mapped):
        return None
    idx = mapped[pos]
    # 落在插入的换行上 → 这个位置没有对应的原文，锚不住
    return idx if idx >= 0 else None


def locate(raw: str, blocks: list[str], anchor: int | None) -> tuple[int, int] | None:
    """把锚点映射回新布局：`(块号, 块内偏移)`。锚不住返回 None。"""
    if anchor is None or not (0 <= anchor < len(raw)):
        return None
    mapped = char_map(raw, blocks)
    if mapped is None:
        return None
    if anchor not in mapped:
        return None                      # 这个字在新布局里没有显示出来
    pos = mapped.index(anchor)
    start = 0
    for i, b in enumerate(blocks):
        if pos < start + len(b):
            return i, pos - start
        start += len(b)
    return None


def survived(old_text: str, new_text: str, anchor: int | None) -> bool:
    """锚点是否还有效：锚点之前没被改写，**并且锚点那个字本身还在原位**。

    只比前缀是不够的：`"abc" → "abX"` 的前缀 `"ab"` 一模一样，
    但第 2 个字已经从 `c` 变成 `X`，按序号锚会锚到别的字上。
    """
    if anchor is None or anchor < 0:
        return False
    if anchor >= len(old_text) or anchor >= len(new_text):
        return False
    if not new_text.startswith(old_text[:anchor]):
        return False
    return new_text[anchor] == old_text[anchor]
