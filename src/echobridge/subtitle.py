"""字幕行的状态与规则 —— 纯逻辑，不碰 Qt、不碰线程。

这一版把 iTour 1.4.2.1 逆向出来的四条硬规则固化下来（详见
`docs/改动记录_字幕重构_20261101.md`）：

1. **句末只认白名单**。iTour 用 `char.IsPunctuation` 判句末，结果中文的
   `、：；…` 全被当成句子结束——顿号也会切行。这里只认 `。！？!?…` 和
   不受缩写干扰的英文句点；逗号、顿号、冒号、分号一律不算。

2. **一行有单调递增的 `rev`**。原文每被改写一次就 +1。下游（界面、导出、
   历史）拿着 rev 就能丢掉乱序到达的旧消息，不需要自己再猜。

3. **译文带 `src_rev`**。它记录"这条译文翻的是第几版原文"。比该行已接受的
   译文更旧的，一律丢弃——iTour 用 `lastDateTime` 做同一件事，我们换成显式版本号，
   不依赖墙钟，也不怕同毫秒。

4. **行只能封口一次**。`sealed` 之后：草稿译文不再接受，原文仍可被云端修正，
   终稿译文只要不比已接受的旧就还能覆盖。这样"字幕被迟到的草稿改回灰字"
   和"整句翻译回来后又被半句翻译盖掉"两个毛病同时消失。

界面只消费事件，不复制这些判断；判断只在本模块里写一遍。
"""

from __future__ import annotations

import os
import re
import sys
import time
from dataclasses import dataclass, field

#: `EB_TRACE_ROWS=1` 时把行装配的每一次判定打到 stderr。
#: 只在排查"为什么又换行了"时开，正常跑不受影响。
_TRACE = bool(os.environ.get("EB_TRACE_ROWS"))


def _trace(msg: str) -> None:
    if _TRACE:
        print(f"[rows] {msg}", file=sys.stderr, flush=True)

# ---------------------------------------------------------------- 文本规则

_CJK = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")

_PUNCT_ONLY = re.compile(r"^[\s\.,!?;:'\"，。！？；：、“”‘’\-—…·]+$")

#: 句末标点白名单。**故意不含** `,` `，` `、` `：` `；` `:` `;`
SENT_END = "。！？!?…"

#: 只有这么短的一段话不值得单独成句（"好。""Yes." 仍然算）
PUNCT_MIN_CHARS = 8

#: 英文缩写不能当句尾：否则 "Mr. Smith went home" 会被切在 "Mr." 后面
ABBREV = {
    "mr", "mrs", "ms", "dr", "prof", "st", "vs", "etc", "no", "inc", "ltd",
    "co", "jr", "sr", "fig", "al", "approx", "u.s", "e.g", "i.e",
}

#: 句末标点后面可能跟的收尾符号（引号、括号）——判断时要能穿透
_TAIL = "\"'”’」』）)]】》"


def is_meaningful(text: str) -> bool:
    """有实际内容（不是纯标点/空白）。"""
    t = (text or "").strip()
    return bool(t) and not _PUNCT_ONLY.match(t)


def stable_prefix(text: str) -> str:
    """取「已稳定」的前缀：末尾 1–2 个字符还可能被模型改写，暂时不送翻译。"""
    t = (text or "").strip()
    if len(t) <= 2:
        return ""
    if _CJK.search(t[-2:]):
        return t[:-2].strip() if len(t) > 4 else ""
    parts = t.split()
    return " ".join(parts[:-1]) if len(parts) > 2 else ""


def _last_word_before(text: str, dot: int) -> str:
    """英文句点前面那个"词"（用于缩写判断）。"""
    j = dot - 1
    while j >= 0 and (text[j].isalpha() or text[j] == "."):
        j -= 1
    return text[j + 1 : dot].lower()


def _dot_is_sentence(text: str, i: int) -> bool:
    """英文句点算不算句末。

    两条都要满足：不是缩写（Mr. / U.S.），并且后面紧跟空白或结尾
    （否则 1.5、v2.0、IP 地址、"a.b" 都会被当成句子结束）。
    """
    if _last_word_before(text, i) in ABBREV:
        return False
    nxt = text[i + 1] if i + 1 < len(text) else ""
    return (not nxt) or nxt.isspace()


def punct_end_index(text: str) -> int:
    """文本里最后一个**真正的**句末标点的位置（含标点）。没有返回 0。"""
    t = (text or "").rstrip()
    for i in range(len(t) - 1, -1, -1):
        ch = t[i]
        if ch == ".":
            if not _dot_is_sentence(t, i):
                continue
            return i + 1
        if ch in SENT_END:
            return i + 1
    return 0


def ends_with_sentence(text: str) -> bool:
    """这句话是不是刚收口（末尾就是句末标点，允许后面跟引号括号）。"""
    t = (text or "").rstrip().rstrip(_TAIL)
    if not t:
        return False
    if t[-1] == ".":
        return _dot_is_sentence(t, len(t) - 1)
    return t[-1] in SENT_END


def cut_at_sentence(text: str) -> str:
    """只交付到最后一个句末标点，剩下的留给下一段。

    本身就以标点结尾的（正常情况）原样返回，一个字都不切。
    """
    t = (text or "").rstrip()
    if not t or ends_with_sentence(t):
        return t
    cut = punct_end_index(t)
    return t[:cut].strip() if cut else t


#: **行末标点**：遇到就在那里切一行（iTour 的做法）。
#:
#: 逗号**不切**——那是句子内部的停顿，切了会碎成"各位同事，/今天上午我们…"。
#: 顿号、分号、冒号 iTour 也切（`char.IsPunctuation` 一视同仁），块小一点、
#: 读起来反而舒服：一句 60 字的长句（辩论里常见）会被拆成三四个短块，
#: 而不是一整屏。没有标点模型时，这是唯一能拿到的"语义边界"。
PHRASE_BREAK = "。！？!?…、；：;:"


def phrase_breaks(text: str) -> list[str]:
    """按行末标点切段（标点留在段尾）。最后没切完的尾巴也返回，放在最后。

    和 `textflow.split_sentences` 的区别：**不看句末白名单，看标点**。
    没有标点模型辅助时，句号/问号/顿号/冒号都是可用的边界；
    严格按句号切（"一句一块"）做不到——服务端整句给标点时，一句就是 60 字。

    用在落句：**一段一行、一段一译**。段一旦切出来就不再改，
    观众看到的是"确定的字定下来，接着长下一个字"。
    """
    out: list[str] = []
    start = 0
    for i, ch in enumerate(text or ""):
        if ch in PHRASE_BREAK:
            piece = text[start : i + 1].strip()
            if piece:
                out.append(piece)
            start = i + 1
    tail = (text or "")[start:].strip()
    if tail:
        out.append(tail)
    return out


#: 比较前缀时忽略的字符（标点 + 空白）。云端会在停顿处**插一个句号**，
#: 下一包再把那个句号吃掉继续往后写——逐字符比较永远对不上。
_IGNORE = set(" \t\r\n\u3000.,!?;:'\"()[]{}<>，。！？；：、…—–-·“”‘’「」『』（）【】《》")


def _skeleton(text: str) -> str:
    """去掉标点与空白后的文本（只用于比较，不用于显示）。"""
    return "".join(ch.lower() for ch in (text or "") if ch not in _IGNORE)


def _shared_prefix(head: str, text: str) -> int:
    """`text` 从第几个字符开始是 `head` 之后的新内容（忽略标点/空白/大小写）。

    对不上返回 0。返回 `len(text)` 说明 text 就是 head 本身（没有新内容）。
    """
    h = _skeleton(head)
    if not h:
        return 0
    k = 0
    for i, ch in enumerate(text or ""):
        if ch in _IGNORE:
            continue
        if k >= len(h) or ch.lower() != h[k]:
            return 0
        k += 1
        if k == len(h):
            return i + 1
    return 0


def strip_head(head: str, text: str) -> str:
    """去掉「上一段已经交付过」的前缀。

    云端一个 utterance 往往比本地一段长：切段之后它给的 final 是整段全文，
    不剥掉已交付的部分，新段就会从这句话的开头重来一遍。

    比较时**忽略标点与空白**：云端会在停顿处插句号，下一包又把句号吃掉
    （`... and getting.` → `... and getting to.`）。原来按字面比前缀，
    这一下就永远匹配不上，整段原文被当成新内容重发——
    屏幕上就是"同一句话每停顿一次多一行、每行都带前面全文"。

    只在**确知重复**（前缀相同、或尾部有 ≥6 字重叠）时剥离；
    用户真的重复说同一句时不满足条件，不会被误删。
    """
    if not head or not text:
        return text
    if text.startswith(head):
        return text[len(head) :].lstrip("".join(_IGNORE))
    n = _shared_prefix(head, text)
    if n:
        return text[n:].lstrip("".join(_IGNORE))
    # 云端只留下了前一段的尾巴：按尾部重叠剥（不忽略标点，这里要保守）
    for n in range(min(len(head), len(text)) - 1, 5, -1):
        if text.startswith(head[-n:]):
            return text[n:].strip()
    return text


def extends(prev: str, text: str) -> bool:
    """`text` 是不是 `prev` 的续写（同一句话又长了）。

    这是判断"该不该另起一行"的唯一依据：只看文本，不看段号。
    段号是本地 VAD 切出来的，云端根本不认；它只会在同一个 utterance 里
    不停地给全文，段号每周转一次就被当成新句，才会疯狂分行。
    """
    a, b = _skeleton(prev), _skeleton(text)
    return bool(a) and len(b) > len(a) and b.startswith(a)


# ---------------------------------------------------------------- 真句末 / 假句末
#
# 云端流式识别会在 **VAD 停顿处补一个句号**——不管那句话说完没有。
# 火山给的是 `result_type=single`，一个 utterance 一条结果，段尾一律带标点：
#
#     "…It's a privilege to be the White House press."   ← 假的，后面还有 secretary
#     "…ask the president of the United States questions, that's an."  ← 假的，后面是 invitation
#     "…many of you in this room who don't have the."     ← 假的，后面是 privilege
#
# 拿这个句号当句末收口，屏幕上就是每行断在半句、下一行从 "secretary." 这种
# 小写残片开头——iTour 的漂亮效果正是因为它只在**真句末**换行。
#
# 判据一：句子不会停在冠词/介词/连词/助动词上。这是事前判据，收到即用。
#: 英文里后面一定还跟着话的词。
#:
#: **名单只放「几乎不可能收句」的词**。误判成"没说完"的代价是把两句话粘成一块
#: （"It's a privilege to be here. Thank you." 会变成一块），比漏判更难看；
#: 漏判有兜底——下一段以小写开头时会被并回来（`starts_new_sentence`）。
#: 所以 `here` / `there` / `more` / `only` 这些能自然收句的，一个都不放。
_OPEN_EN = {
    "a", "an", "the", "of", "to", "in", "on", "at", "for", "with", "by", "from",
    "into", "onto", "upon", "over", "under", "through", "between", "during",
    "about", "after", "before", "against", "per", "via", "than", "as",
    "and", "or", "but", "nor", "so", "yet", "because", "although", "though",
    "while", "when", "where", "whether", "if", "that", "which", "who", "whom",
    "whose", "what", "how", "why",
    "this", "these", "those", "my", "your", "his", "her", "its", "our", "their",
    "is", "am", "are", "was", "were", "be", "been", "being",
    "do", "does", "did", "have", "has", "had",
    "will", "would", "shall", "should", "can", "could", "may", "might", "must",
    "not", "no", "very", "just",
}

#: 中文里后面一定还跟着话的字。**故意保守**：`了` `是` `在` 都能正常收句
#: （"他走了。""就是这样。""他在。"），判成未完会把两句并成一行。
_OPEN_CJK = set("的和与及或而但因把被从对之于其这那个些着们更最")

_WORD_TAIL = re.compile(r"([A-Za-z][A-Za-z'’\-]*)$")
_CJK_TAIL = re.compile(r"([\u4e00-\u9fff])$")

#: 判断「这段是不是从句子开头起」时要跳过的前导符号
_LEAD_SKIP = set(" \t\r\n\u3000\"'“”‘’「」『』（）()[]【】《》")

#: 句子状态三态
STRONG = "strong"   # 真句末：下一段一定是新句子
SOFT = "soft"       # 有句号，但停在不能收尾的词上 —— 云端补的假句末
NONE = "none"       # 根本没有句末标点


def tail_word(text: str) -> str:
    """句末标点前面那个词（小写；中文取最后一个字）。判不了返回空串。

    先把尾部的标点和收尾引号一起剥掉再取词：`…that's an.` → `an`，
    `…"done."` → `done`。用 `\\W*$` 让正则自己吃掉尾部符号是不行的——
    `re.search` 会从最左边起匹配，`…that's an.` 会返回 `that's`。
    """
    t = (text or "").rstrip().rstrip(_TAIL).rstrip()
    t = t.rstrip(".。！？!?…,，、").rstrip().rstrip(_TAIL).rstrip()
    if not t:
        return ""
    m = _WORD_TAIL.search(t)
    if m:
        return m.group(1).lower()
    m = _CJK_TAIL.search(t)
    return m.group(1) if m else ""


def open_tail(text: str) -> bool:
    """这句话是不是**还没说完**（结尾那个标点不算数）。"""
    t = (text or "").strip()
    if not t or not ends_with_sentence(t):
        return True
    w = tail_word(t)
    if not w:
        # 结尾是数字或纯标点（"第 3." / "……"）——判不了，当未完更安全：
        # 并进上一行最多让一行变长，判错成句末就是屏幕上多一个半句。
        return True
    return w in _OPEN_EN or w in _OPEN_CJK


def sentence_state(text: str) -> str:
    """STRONG / SOFT / NONE —— 只有 STRONG 才允许换行、才允许封口。"""
    t = (text or "").strip()
    if not t or not ends_with_sentence(t):
        return NONE
    return SOFT if open_tail(t) else STRONG


def starts_new_sentence(text: str) -> bool:
    """这段文本是不是从「句子开头」起的。

    英文句首永远大写。小写开头只有一个解释：上一句在句中被切开了
    （云端在停顿处补了句号、或者本地 VAD 硬切了段）。这条判据比任何
    长度/时长阈值都准——iTour 的每行首字母大写不是排版，是结果。

    中文没有大小写，一律当句首（中文句子的续接靠 `open_tail` 的尾字判）。
    """
    for ch in (text or ""):
        if ch in _LEAD_SKIP:
            continue
        if ch.isascii():
            return (not ch.isalpha()) or ch.isupper()
        return True
    return True


def trim_fake_end(text: str) -> str:
    """去掉尾部那个「云端在停顿处补的」标点（只在确知是假句末时调用）。"""
    t = (text or "").rstrip()
    if not t:
        return t
    if t[-1] in "。！？!?….":
        return t[:-1].rstrip()
    return t


# ---------------------------------------------------------------- 行状态


@dataclass
class Line:
    """一条字幕行（一个 seg_id 的全部可见状态）。

    只做"该不该接受"的判断，不负责发事件——发事件是引擎的事。
    """

    seg_id: int
    source: str = ""
    translation: str = ""
    rev: int = 0            # 原文版本，每次改写 +1
    mt_rev: int = -1        # 已接受译文对应的原文版本
    sealed: bool = False    # 已封口（云端不会再续写了）
    draft: bool = False     # 当前译文是不是草稿
    placeholder: bool = False  # 原文是"先用 partial 顶上"的占位
    #: 事件序号：同一行每发一次变更 +1，界面据此丢弃乱序
    seq: int = 0
    history: list[tuple[int, str]] = field(default_factory=list)

    # -- 原文 ---------------------------------------------------------
    def apply_source(self, text: str, *, placeholder: bool = False) -> bool:
        """受理一版新的原文。文本没变就返回 False（不制造无意义的重排）。"""
        t = (text or "").strip()
        if not t or t == self.source:
            return False
        self.source = t
        self.placeholder = placeholder
        self.rev += 1
        self.seq += 1
        # 原文又长了 = 之前那次封口作废。同一句在云端可能跨好几段，
        # 早先按"最后一片之后静默 1.5 秒"封的口，后面还会被续写。
        if self.sealed:
            self.sealed = False
        # 只留最近 4 版，够定位"这句为什么变了"，也不会无限长
        self.history.append((self.rev, t))
        if len(self.history) > 4:
            del self.history[0]
        return True

    # -- 译文 ---------------------------------------------------------
    def apply_translation(self, text: str, src_rev: int, *, draft: bool) -> bool:
        """受理一条译文。

        拒绝的三种情况，每一种都对应一个真实事故：
        * 已封口后到的草稿 —— 整句译文都定了，半句翻译再回来只会把黑字改回灰字；
        * 已有终稿，来的还是草稿 —— 同上，发生在封口之前；
        * `src_rev` 比已接受的译文更旧 —— 慢接口下两条译文乱序回来，
          旧的那条会把新的盖掉（iTour 用 lastDateTime 挡，这里用版本号）。
        """
        t = (text or "").strip()
        if not t:
            return False
        if draft and self.sealed:
            return False
        if draft and self.translation and not self.draft:
            return False
        if src_rev < self.mt_rev:
            return False
        if t == self.translation and draft == self.draft:
            return False
        self.translation = t
        self.draft = draft
        self.mt_rev = max(self.mt_rev, src_rev)
        self.seq += 1
        return True

    # -- 封口 ---------------------------------------------------------
    def seal(self) -> bool:
        """封口。只能成功一次——重复封口不产生事件。"""
        if self.sealed:
            return False
        self.sealed = True
        self.seq += 1
        return True

    # -- 查询 ---------------------------------------------------------
    @property
    def terminal(self) -> bool:
        """对观众来说这一行还会不会再变。"""
        return self.sealed and bool(self.translation) and not self.draft


class LineBook:
    """按 seg_id 管理若干行，顺手做容量回收。

    引擎里所有 dict 型缓存（_pub_src/_pub_dst）合并到这里，避免三份状态
    各自过期、互相对不上。
    """

    def __init__(self, capacity: int = 240) -> None:
        self._lines: dict[int, Line] = {}
        self.capacity = max(32, int(capacity))

    def get(self, seg_id: int) -> Line:
        line = self._lines.get(seg_id)
        if line is None:
            line = Line(seg_id)
            self._lines[seg_id] = line
        return line

    def find(self, seg_id: int) -> Line | None:
        return self._lines.get(seg_id)

    def prune(self, alive_ids: set[int]) -> list[int]:
        """回收：不在 alive 里、且已封口的行优先丢；否则按 id 从小到大丢。"""
        if len(self._lines) <= self.capacity:
            return []
        dropped: list[int] = []
        sealed = [k for k, v in self._lines.items() if v.sealed and k not in alive_ids]
        for k in sorted(sealed):
            if len(self._lines) <= self.capacity // 2:
                break
            self._lines.pop(k, None)
            dropped.append(k)
        if len(self._lines) > self.capacity // 2:
            for k in sorted(self._lines):
                if len(self._lines) <= self.capacity // 2:
                    break
                if k in alive_ids:
                    continue
                self._lines.pop(k, None)
                dropped.append(k)
        return dropped

    def __len__(self) -> int:
        return len(self._lines)


# ---------------------------------------------------------------- 行装配


def _join(prefix: str, text: str, *, soft_end: bool = False) -> str:
    """把一段新文本接到行前缀后面。

    云端在"本地切段、云端没切"时会把整段又给一遍，所以先按前缀/尾巴重叠剥一次；
    两段都是拉丁字母时补一个空格（`strip_head` 只动文本，不负责排版）。

    `soft_end=True` 表示已经确认这是**同一句话的后半截**：上一行末尾那个句号
    是云端在停顿处补的，拼之前要把它去掉，否则屏幕上出现
    "…White House press. secretary." 这种句中被句号劈开的写法。
    """
    if not prefix:
        return text
    if not text:
        return prefix
    t = strip_head(prefix, text)
    if not t:
        return prefix
    p = trim_fake_end(prefix) if soft_end else prefix
    if p and p[-1].isascii() and t[0].isascii():
        if p[-1].isspace() or t[0].isspace():
            return p + t
        return p + " " + t
    return p + t


@dataclass
class Row:
    """一行字幕 = 一段连续的句子流，可以由多个 VAD 段拼成。"""

    id: int
    seg_id: int = 0
    base: str = ""        # 建行时云端全文的前缀（累积型引擎要据此剥掉已显示部分）
    full: str = ""        # 这一行当前完整的显示文本
    closed: bool = False  # 已经收口（暂时不再变长）
    hard: bool = False    # 收口原因是长度/时长：后续续写只能另起一行
    t0: float = 0.0
    rev: int = 0
    #: 当前活跃段是从这一行的第几个字符接上来的。0 表示整行都是这一段。
    #:
    #: 这一行可能由 3 个 VAD 段拼成："Let me … press." + "secretary. Nobody …"。
    #: 第二段还在说的时候，识别器对**这一段**会给很多版结果（partial 再到 final）。
    #: 没有这个游标，同段分支就会拿"本段的全文"整行覆盖，
    #: 前面两段的文字当场消失——屏幕上表现为块数忽多忽少、旧块残留、同一句重复。
    tail_from: int = 0


class RowAssembler:
    """把「VAD 段」拼成「句」，行为对齐 iTour 的 650/651/652。

    关键：**行的归属只看文本，不看段号、也不看长度**。

    段号是本地 VAD 切的，云端完全不认它——同一个 utterance 里，云端每一包
    都给"这句话到目前为止的全文"，而本地可能已经切了七八段。原来拿段号
    判行，每切一段就多一行，每行还都带着前面全文（前缀剥离又因为云端
    回写的句号对不上而失效），屏幕上就是同一句话反复出现。

    现在按 iTour 的语义重新定：

    * 新文本是当前行的**续写** → 还是这一行，原地变长（哪怕上一版已收口）；
    * 新文本**不是从句首起的**（英文小写开头） → 上一句在句中被切开了，
      并回这一行，并把那个假句号吃掉；
    * 不是续写、且上一行没收口 → 接在后面（iTour 的 651 追加）；
    * 不是续写、且上一行已收口 → 这一行真的说完了，另起一行（650）。

    **收口只认真句末**。云端在 VAD 停顿处补的句号（"…press." / "…have the."
    / "…that's an."）不算，见 `sentence_state`。长度和时长只是防内存的兜底，
    阈值大到正常一句话绝不会碰到——按 120 字硬切，等于每 7 秒把句子劈成两半，
    屏幕上就是"每行都断在半句、下一行从小写单词开始"。
    """

    def __init__(
        self,
        max_chars: int = 800,
        max_s: float = 120.0,
        clock=time.monotonic,
        cased: bool = True,
        cjk: bool = False,
    ) -> None:
        # 一行 = 一段连续的句子流（界面再按句切块）。真句末才换行，
        # 所以这两个值只是**内存兜底**，正常讲话碰不到：
        # 一段通常 1–4 句、400 字符以内；800 字符已经是 8 句连读。
        self.max_chars = max(80, int(max_chars))
        self.max_s = max(10.0, float(max_s))
        #: 云端文本是否句首大写。百度这种全小写引擎把它关掉——
        #: "小写开头 = 句子被切断"这条判据对全小写文本永远成立，
        #: 开了会把每一段都并回一行（八百字一行）。关掉之后分行只看收口。
        self.cased = bool(cased)
        #: 源语言是中文/日文/韩文。这类语言没有大小写，也**不吃** `open_tail`
        #: 的尾字判据（见 `_cjk_ended`），句界只看 `。！？…`。
        self.cjk = bool(cjk)
        self._clock = clock
        self._row: Row | None = None
        self._seg_row: dict[int, int] = {}
        #: 硬收口时云端给过的全文。累积型识别器下一包还是这句的全文，
        #: 新行必须从这之后开始，否则换行会把整段重抄一遍。
        self._cut: str = ""

    # -- 内部 ---------------------------------------------------------
    def _view(self, row: Row, text: str) -> str:
        """云端全文 → 这一行该显示的部分（剥掉建行前已经显示过的前缀）。"""
        return (strip_head(row.base, text) or text) if row.base else text

    def _ensure(self, seg_id: int, text: str, final: bool = False) -> Row:
        now = self._clock()
        row = self._row
        if row is None:
            row = self._row = Row(id=seg_id, seg_id=seg_id, full=text, t0=now)
            self._seg_row[seg_id] = row.id
            return row

        view = self._view(row, text)

        if seg_id == row.seg_id:
            # 同一段的多次结果。定稿是权威版本，哪怕比占位短也要收
            # （云端会把识别错的半句改短，不能拿"更长"当"更新"）；
            # 中途结果则只接受变长的，识别器缩回半截时不跟着抖。
            #
            # 但**硬收口之后不能再整行替换**：火山在同一段里继续给全文，
            # 原来这里直接把 row.full 换成更长的一版，已经封口的行又长出一截，
            # 下一段再从这截的后面接——屏幕上就是 "…press." 之后冒出一行
            # "secretary."，同一个词出现两次。
            if row.hard and not extends(row.full, view):
                return self._start_new(seg_id, text, now)
            if row.tail_from:
                # 这一行是「前面几段 + 本段」拼出来的。`view` 只是**本段**的结果，
                # 拿它整行覆盖会把前面几段吞掉：屏幕上块数忽多忽少、旧块留在原地、
                # 同一句话出现三四遍。只替换游标之后那一段。
                head = row.full[: row.tail_from]
                old_tail = row.full[row.tail_from :]
                if final or len(_skeleton(view)) >= len(_skeleton(old_tail)):
                    row.full = _join(head, view, soft_end=True) if head else view
                return row
            if final or len(_skeleton(view)) >= len(_skeleton(row.full)):
                row.full = view
            return row

        # 迟到的旧版本（比这一行已有的还短）：直接忽略。
        # 云端补发的 final 经常晚于下一段的 partial 到达，不挡就会把旧文本
        # 当成新内容接在行尾，屏幕上同一句出现两遍。
        if extends(view, row.full):
            return row

        # **内容一个字没变的重复下发**。VAD 在一句话中间切了两段（停顿只有 0.3 秒），
        # 而云端那段还没产出新 final：第二段拿 seg.text 占位，文本正好是上一行的原文。
        # `extends` 只认"更长"，长度相等就判 False，于是被当成新句子另起一行——
        # 屏幕上就是同一段话从头再出现一遍（03 截图里那 3 组块）。
        if _skeleton(view) == _skeleton(row.full):
            row.seg_id = seg_id
            row.tail_from = 0
            self._seg_row[seg_id] = row.id
            _trace(f"seg{seg_id} 与 row{row.id} 内容相同，并回（不换行）")
            return row

        # --- 换段了：先看文本是不是同一句话还在长 ---
        _cont = extends(row.full, view)
        if _TRACE:
            _a, _b = _skeleton(row.full), _skeleton(view)
            _trace(
                f"seg{seg_id} 换段判定: extends={_cont} "
                f"| prev({len(_a)})={_a[:40]!r} | view({len(_b)})={_b[:40]!r} "
                f"| view.startswith(prev)={_b.startswith(_a)} "
                f"| closed={row.closed} hard={row.hard} base={row.base[:20]!r}"
            )
        if _cont and not (row.closed and row.hard):
            row.seg_id = seg_id
            row.full = view
            row.tail_from = 0
            row.closed = False
            self._seg_row[seg_id] = row.id
            return row

        # 上一行是**硬收口**（长度/时长兜底，不是句末）：这一行已经不再接受续写，
        # 后面的都归新行。必须排在下面"小写开头并回"之前——硬收口场景下
        # `view` 往往还是整段累积全文（小写开头），并回去就永远分不了行。
        if row.closed and row.hard:
            return self._start_new(seg_id, text, now)

        # **这一段的开头不是句首**（英文小写开头）——上一句在句中被切开了：
        # 要么云端在停顿处补了假句号，要么本地 VAD 在句中硬切了段。
        # 并回上一行，顺手把那个假句号吃掉，屏幕上不会出现
        # "…White House press." / "secretary." 这种半句行。
        #
        # 全小写引擎（百度）**必须跳过这一段**：它的每段都是小写开头，
        # 这条判据永远成立，会把三十秒的话并成一行。它的句界由
        # "停顿 + 本地补的句号"给出，交给下面的收口分支。
        if self.cased and not starts_new_sentence(view):
            sv, sf = _skeleton(view), _skeleton(row.full)
            if sv and sf.endswith(sv):
                # 这一段**已经并进这一行了**：云端把同一段又发了一遍（换了个 seg_id）。
                # 再并一次就是整段重复——"…hundreds of outlets … don't have the."
                # 后面再接一遍 "invitation that is given. And there are hundreds…"。
                row.seg_id = seg_id
                self._seg_row[seg_id] = row.id
                _trace(f"seg{seg_id} 是 row{row.id} 已并入的尾部，跳过")
                return row
            row.tail_from = len(row.full)
            row.seg_id = seg_id
            row.full = _join(row.full, view, soft_end=True)
            row.closed = False
            row.hard = False
            self._seg_row[seg_id] = row.id
            return row

        if not row.closed:
            # 上一行还没收口：接上去（iTour 的 651）
            row.tail_from = len(row.full)
            row.seg_id = seg_id
            row.full = _join(row.full, view)
            self._seg_row[seg_id] = row.id
            _trace(f"seg{seg_id} 追加到 row{row.id}（未收口）")
            return row

        _trace(
            f"seg{seg_id} 换新行（row{row.id} 已收口 closed={row.closed} hard={row.hard} "
            f"结尾={row.full[-24:]!r} 新文本开头={view[:24]!r}）"
        )
        return self._start_new(seg_id, text, now)

    def _start_new(self, seg_id: int, text: str, now: float) -> Row:
        """另起一行，只保留增量（云端可能把整段又给一遍）。"""
        base = self._cut if (self._cut and extends(self._cut, text)) else ""
        if not base:
            self._cut = ""
        fresh = (strip_head(base, text) if base else text) or text
        row = self._row = Row(id=seg_id, seg_id=seg_id, base=base, full=fresh, t0=now)
        self._seg_row[seg_id] = row.id
        return row

    @staticmethod
    def _cjk_ended(text: str) -> bool:
        """中文句末：`。！？…` 就是句号，不看在它前面的是哪个字。

        `open_tail` 的 `_OPEN_CJK` 是给"英文式续写"判断用的。中文句子
        "这是需要得到邀请的。" 停在"的"上，按 `_OPEN_CJK` 会被判成没说完，
        于是和下一句并成一行——界面按句切块没错，但**译文是整行翻的**：
        中文三句一行、英文译文两句，`align_blocks` 严格对齐失败，退回顺序分配，
        从某一块开始整体错位（第 5 块吃两句译文、第 8 块空白）。

        界面层早就为这件事放开了（`textflow._sentences` 只对英文句点查
        `open_tail`，中文 `。` 一律切），行层现在跟它一致：一句一行、一句一译。
        """
        t = (text or "").rstrip().rstrip(_TAIL).rstrip()
        return bool(t) and t[-1] in "。！？…"

    def _close_state(self, row: Row, full: str) -> tuple[bool, bool]:
        """返回（是否收口，是否硬收口）。

        **只有真句末才收口**（`sentence_state == STRONG`）。云端在 VAD 停顿处
        补的句号不算：那句号后面的词（press / an / the …）说明话还没说完，
        按它收口就是把一句话劈成两行。

        长度/时长只是防内存的兜底，阈值放到正常一句话绝不会碰到的程度。
        真正的上限由使用方把握：一行越长，界面滚动越慢，但**绝不因此切句**。

        中文例外：`。！？…` 直接收口（`_cjk_ended`）。中文没有大小写，
        "尾字还在句子里"这条判据对中文不适用——"…的。" 是完整句。
        """
        if sentence_state(full) == STRONG:
            return True, False
        if self.cjk and self._cjk_ended(full):
            return True, False
        if len(full) >= self.max_chars:
            return True, True
        if row.t0 and (self._clock() - row.t0) >= self.max_s:
            return True, True
        return False, False

    # -- 对外 ---------------------------------------------------------
    def preview(self, seg_id: int, text: str) -> tuple[int, str]:
        """这一段的中间结果落在哪一行、整行现在长什么样。"""
        row = self._ensure(seg_id, text)
        return row.id, row.full

    def commit(self, seg_id: int, text: str, *, cut: bool = False) -> tuple[int, str, bool]:
        """这一段定稿了。返回（行号，整行文本，这一行是否收口）。

        `cut=True` 表示这一刀是**本地硬切**（到 `max_segment_s` 了），不是云端
        说完了一句。对这种引擎（百度/Azure/Google，`SubtitlePolicy.cut_is_boundary`）
        没有句号可依，本地这一刀就是唯一的句界：必须当场封行，否则下一段
        会接着往这一行里长，六刀并成一块、屏幕上"一句话"占满整屏。

        封行时还要把 `_cut` 记下来：累积型识别器下一包还是整段全文，
        新行得从这之后开始，不能把整段重抄一遍。
        """
        row = self._ensure(seg_id, text, final=True)
        row.rev += 1
        closed, hard = self._close_state(row, row.full)
        # 已经硬切过的行不许退回"可续写"：迟到定稿会再 commit 一次（同一个 seg），
        # 那时 `_close_state` 可能判它没说完；一退回去，下一段就会并进这一行，
        # 硬切白做了。
        if row.hard or cut:
            closed, hard = True, True
        row.closed, row.hard = closed, hard
        if hard:
            # 记下云端这一版全文：下一行要从此之后开始，不能重抄
            self._cut = text
        return row.id, row.full, closed

    def close(self) -> None:
        """外部要求收口（例如长时间没新段、或用户停止）。"""
        if self._row is not None:
            self._row.closed = True

    def row_of(self, seg_id: int) -> int | None:
        return self._seg_row.get(seg_id)

    @property
    def current(self) -> Row | None:
        return self._row
