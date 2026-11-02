"""流式识别抽象。换供应商只改这一层，管线与 UI 不感知。"""

from __future__ import annotations

from typing import Protocol

import numpy as np


def join_text(parts: list[str]) -> str:
    """把云端切开的片段拼回一句：中文不加空格，拉丁文之间加一个空格。

    Azure 和 Google 都会把一段连续讲话切成好几个 utterance，每个 final 只带
    自己那一片。拼接时不能一律 "".join（英文会粘成一串），也不能一律空格
    （中文会裂开）——所以按样本里的汉字占比选分隔符。
    """
    items = [p.strip() for p in parts if p and p.strip()]
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    sample = "".join(items)[:20]
    cjk = sum(1 for ch in sample if "\u4e00" <= ch <= "\u9fff")
    sep = "" if cjk >= len(sample) * 0.5 else " "
    return sep.join(items)


def merge_overlap(head: str, tail: str) -> str:
    """拼接两段识别结果，重合部分只留一份。

    同一次说话里，定稿往往以中间结果为前缀（甚至包含整段），直接相加就重复一遍。
    各家都踩过同一个坑：
      - 百度长句会切出前后重叠的两条 FIN_TEXT（"重点工作安排。"整段落在上一句尾巴里）
      - 火山把同一段话既标 definite 又留在 pending 里，起始时间还不同
      - Azure 的定稿天然包含它自己的中间结果
    所以这是「拼接」而不是「相加」：能对上重叠就用长的，对不上才追加。
    """
    if not tail:
        return head
    if not head:
        return tail
    if tail in head:
        return head
    if tail.startswith(head):
        return tail
    for n in range(min(len(head), len(tail)), 0, -1):
        if head.endswith(tail[:n]):
            return head + tail[n:]
    return head + tail


def _needs_gap(a: str, b: str) -> bool:
    """两个片段之间要不要补一个空格。

    只有「拉丁字符撞拉丁字符」才补：中文、标点后面接中文都不该出现空格。
    这是 Google/Azure 那个 `record.It is a privilege` 的根治点——
    云端一片片的 final 自己不带前导空格，直接相加就把句号后面黏死了，
    界面按句切块时认不出句末（英文句点后面必须跟空白），整段就成一块。
    """
    if not a or not b:
        return False
    return a.isascii() and b.isascii() and (not a.isspace()) and (not b.isspace())


def append_piece(head: str, tail: str) -> str:
    """把云端新给的一片**接**到已有文本后面：先去重叠，再补分隔符。

    和 `merge_overlap` 的差别有两点，都对字幕很关键：

    1. `merge_overlap` 是纯字符串相加，`record.` + `It is` 会变成
       `record.It is`——界面按句切块时认不出句末（英文句点后面必须跟空白），
       整段就成一块。这里在接缝上补一个空格。
    2. 不用 `tail in head` 判"重复"：partial 往往只有两三个字
       （"第三"），而它可能在前面出现过（"第三季度"），一判就把新内容整条丢掉。
       只认「tail 正好是 head 的结尾」和「≥3 字的尾部重叠」两种真重复。
    """
    h = (head or "").rstrip()
    t = (tail or "").strip()
    if not h:
        return t
    if not t:
        return head
    if t.startswith(h):        # 累积型：新片带着全文
        return t
    if h.endswith(t):          # 同一片又发了一遍
        return h
    n = 0
    for k in range(min(len(h), len(t), 120), 2, -1):
        if h.endswith(t[:k]):
            n = k
            break
    if n:
        rest = t[n:]
        if not rest:
            return h
        return h + (" " if _needs_gap(h[-1], rest[0]) else "") + rest
    return h + (" " if _needs_gap(h[-1], t[0]) else "") + t


#: 句末标点（与 subtitle.SENT_END 同义，这里不 import 以免 asr 层反向依赖）
_END_PUNCT = "。！？!?….;；"


def end_piece(text: str) -> str:
    """给一片**已经定稿**的云端结果补一个句末标点（已经有就不动）。

    Azure 的 `recognized` 是"这一句说完了"，但 SDK 不给标点（
    `SpeechServiceResponse_RequestPunctuation` 设了也不报错、就是不生效）。
    几片定稿用空格拼起来，界面上就是一整段没有句号的长文——
    只能整段当一个块。在每片的接缝上补一个句号，界面就能按句切块，
    引擎的 `_punct_end()` 也才能在句末落句。

    **只给定稿用，partial 绝不补**：半句补了句号，界面当场从中间切两块。
    """
    t = (text or "").rstrip()
    if not t:
        return t
    if t[-1] in _END_PUNCT:
        return t
    # 结尾是收尾符号（引号/括号）时往前看一格
    tail = t.rstrip("\"'”’」』）)]】》")
    if tail and tail[-1] in _END_PUNCT:
        return t
    return t + ("。" if not t[-1].isascii() else ".")


class OnlineAsr(Protocol):
    """增量识别器：accept 一帧就返回当前假设（可能为空）。"""

    name: str

    def reset(self) -> None: ...

    def accept(self, samples: np.ndarray) -> str: ...

    def result(self) -> str: ...

    @property
    def last_decode_ms(self) -> float: ...


class NullAsr:
    """哑识别器：只跑 VAD 与断句，用来隔离测管线的调度开销。"""

    name = "null"

    def __init__(self) -> None:
        self._last = 0.0

    def reset(self) -> None:
        pass

    def accept(self, samples: np.ndarray) -> str:
        return ""

    def result(self) -> str:
        return ""

    @property
    def last_decode_ms(self) -> float:
        return self._last


def build(cfg, on_error=None) -> NullAsr:
    return NullAsr()
