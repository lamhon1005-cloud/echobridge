"""Shared display reading groups decoupled from MT spoken_breaks.

Both ControlPanel and Overlay feed the same event stream into SpokenCaptions.
Reading groups own source text from the very first ASR packet; later MT breaks
only update the translation alignment table and can never move already-shown
source words across groups.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import NamedTuple

from ..mt import interpreting as ip
from ..mt.numbers import numeric_only
from ..subtitle import ends_with_sentence
from .textflow import split_sentences

_ZH_CHAR = re.compile(r"[\u3400-\u9fff]")
_LATIN_WORD = re.compile(r"[A-Za-z]+(?:['’][A-Za-z]+)?")
_EDGE_PUNCT = " \t\r\n,，.。!！?？;；:：…—-、"
_SENT_END = re.compile(r"[。！？!?]$|(?<![A-Z])(?<!\bMr)(?<!\bMs)(?<!\bDr)(?<!\bSt)\.(?!\d)$")
_EN_ABBREV_END = re.compile(
    r"\b(?:Mr|Mrs|Ms|Dr|Prof|Jr|Sr|St|Inc|Corp|Ltd|Co|vs|etc|e\.g|i\.e|U\.S|U\.K|No)\.$",
    re.I,
)

# ------------------------------------------------------------------ 自然接续规则
# 通用中/英文句法与话轮衔接判据：仅依据句法结构，不依赖任何特定样本原话。

_ZH_TIME_TAIL = re.compile(
    r"(?:的时候|之时|以前|之前|以后|之后|以来|期间|当中|之中|里面|阶段|初期|后期|"
    r"年底|年初|当年|当时|那年|那天|那时候|今年|去年|明年|目前|现在|"
    r"[\d零一二三四五六七八九十百千万两]+(?:岁|年|月|日|号|天|周|季度|世纪)(?:的时候|左右|上下|前|后|初|末|底)?)$"
)
_ZH_COND_LEAD = re.compile(
    r"^(?:如果|假如|假设|要是|一旦|除非|只要|只有|无论|不论|不管|"
    r"虽然|尽管|即使|哪怕|因为|由于|既然|不仅|不但|既)"
)
_ZH_COND_TAIL = re.compile(r"(?:的话|来说|而言|来看|来讲|看来|方面)$")
_ZH_PAIR_NEXT = re.compile(
    r"^(?:就|才|那么|那|但是|可是|不过|然而|却|还是|仍然|仍|所以|因此|于是|而且|并且|也|还|则|而)"
)
_ZH_NUM_TAIL = re.compile(
    r"(?:大概|大约|超过|不到|约|将近|一共|总共|"
    r"[\d零一二三四五六七八九十百千万亿两几多]+(?:[.．]\d+)?)$"
)
_ZH_UNIT_NEXT = re.compile(
    r"^(?:[万亿千百个位名家件次条项种岁年月日天小时分秒元块美元人民币%‰]|左右|上下|以上|以下|多|余|来)"
)
_ZH_TITLE_TAIL = re.compile(
    r"(?:医生|大夫|教授|主任|院长|老师|博士|先生|女士|总裁|董事|董事长|经理|主席|部长|"
    r"专家|院士|研究员|工程师|顾问|律师|记者|主管|总监|负责人|合伙人|代表)$"
)
_ZH_TITLE_NEXT = re.compile(
    r"^(?:医生|大夫|教授|主任|院长|老师|博士|先生|女士|总裁|董事|董事长|经理|主席|部长|"
    r"专家|院士|研究员|工程师|顾问|律师|记者|担任|负责|说道|表示|认为|指出)"
)
_ZH_PARTICLE_NEXT = re.compile(r"^[了着过的得地吗呢吧啊呀嘛啦，,、]")
_ZH_STANDALONE_SHORT = re.compile(
    r"^(?:对|是的|没错|好的|好|行|可以|谢谢|谢谢大家|感谢|感谢大家|明白|了解|没问题|当然|确实|不错|很好|欢迎|请问|你好|大家好)$"
)

_EN_AUX_NEG_TAIL = re.compile(
    r"(?:\b(?:is|are|was|were|am|be|been|being|do|does|did|have|has|had|"
    r"will|would|shall|should|can|could|may|might|must|not|never|no|"
    r"just|really|actually|still|also|only|even|to)|n['’]t)$",
    re.I,
)
_EN_PREP_DET_CONJ_TAIL = re.compile(
    r"\b(?:of|in|on|at|for|with|from|by|about|into|through|between|over|under|"
    r"after|before|during|without|within|against|among|across|behind|beyond|"
    r"toward|towards|upon|as|than|like|the|a|an|this|that|these|those|"
    r"my|your|his|her|its|our|their|some|any|every|each|such|"
    r"and|or|but|so|if|unless|because|although|though|while|when|where|whether|until|since)$",
    re.I,
)
_EN_REL_COMP_NEXT = re.compile(
    r"^(?:that|which|who|whom|whose|where|when|because|although|though|while|"
    r"unless|until|than|as|if|whether|to|of|for|with|in|on|at|from|by|and|or|but|so)\b"
)
_EN_UNIT_NEXT = re.compile(
    r"^(?:percent|%|million|billion|thousand|hundred|years?|months?|weeks?|days?|hours?|"
    r"minutes?|seconds?|dollars?|euros?|pounds?|points?|bps|mg|ml|kg|patients?|people|times?)\b",
    re.I,
)
_EN_STANDALONE_SHORT = re.compile(
    r"^(?:yes|no|yeah|yep|nope|right|sure|okay|ok|thanks|thank you|exactly|indeed|correct|welcome|hello|hi|good)$",
    re.I,
)
_EN_NUM_TAIL = re.compile(r"\d+(?:[.,]\d+)?%?$")


class GroupView(NamedTuple):
    group_id: tuple[int, int, int]
    source: str
    target: str
    covered_groups: tuple[int, ...] = ()


@dataclass
class ReadingGroup:
    group_id: tuple[int, int, int]
    text: str
    confirmed_len: int = 0
    revision_reason: str = ""


@dataclass
class SpokenRowState:
    session_id: int
    row: int
    groups: list[ReadingGroup] = field(default_factory=list)
    source_text: str = ""
    raw_source: str = ""
    final_seen: bool = False
    retracted_tail: str = ""
    revision_log: list[tuple[str, str]] = field(default_factory=list)
    # 译文对齐状态（仅更新译文映射，绝不回切 groups 中的原文）
    target_text: str = ""
    target_draft: bool = True
    mt_breaks: tuple[tuple[int, int], ...] = ()
    mt_cover: str = ""
    mt_heard: str = ""
    group_targets: list[str] = field(default_factory=list)
    span_coverage: dict[int, tuple[int, ...]] = field(default_factory=dict)
    locked_group_targets: dict[int, str] = field(default_factory=dict)
    cumulative_prefixes: dict[int, str] = field(default_factory=dict)
    unassigned_target: str = ""
    aligned_spans: list[tuple[int, int, int, int]] = field(default_factory=list)
    # 按译文切点位置缓存首次解析出的首读原文偏移，避免后续 cover_text 改写导致旧切点漂移
    resolved_breaks_cache: dict[int, int] = field(default_factory=dict)


def _has_sentence_stop(text: str) -> bool:
    s = (text or "").rstrip()
    if not s:
        return False
    if _EN_ABBREV_END.search(s):
        return False
    if re.search(r"\d\.$", s):
        return False
    return bool(ends_with_sentence(s) or _SENT_END.search(s))


def _last_clause(text: str) -> str:
    parts = [p.strip() for p in re.split(r"[。！？!?\.]+", text.strip()) if p.strip()]
    return parts[-1] if parts else text.strip()


def _should_continue_zh(prev_text: str, addition: str) -> bool:
    """判断中译英场景下新增文字是否应顺接在前一组后（返回 True 表示不换组）。"""
    prev = prev_text.rstrip()
    add = addition.lstrip()
    if not prev or not add:
        return True
    if not _has_sentence_stop(prev):
        return True
    # 问句后接新内容：明确问答边界，允许另起一组
    if prev.endswith(("？", "?")):
        if _ZH_PARTICLE_NEXT.match(add):
            return True
        return False

    body = prev.rstrip("。！？!?… .")
    last_sent = _last_clause(prev)
    if _ZH_STANDALONE_SHORT.fullmatch(body):
        return False

    # 云端误补句号后紧跟助词或碎尾
    if _ZH_PARTICLE_NEXT.match(add):
        return True
    # 时间状语结尾（即使云端补了句号）
    if _ZH_TIME_TAIL.search(body) and len(last_sent) <= 20:
        return True
    # 条件/因果/转折前半句未完
    if _ZH_COND_LEAD.match(last_sent) and len(last_sent) <= 24:
        return True
    if _ZH_COND_TAIL.search(body) and len(last_sent) <= 24:
        return True
    if _ZH_PAIR_NEXT.match(add) and len(last_sent) <= 18:
        return True
    # 数量与单位/范围未完（已带完整单位的陈述句后接新主语允许分段）
    if _ZH_UNIT_NEXT.match(add):
        return True
    if _ZH_NUM_TAIL.search(body) and len(last_sent) <= 5:
        return True
    # 姓名与职务/称谓紧接
    if (_ZH_TITLE_TAIL.search(body) or _ZH_TITLE_NEXT.match(add)) and len(last_sent) <= 14:
        return True
    # 极短非独立回应（避免碎词独立成块）
    if len(ip.keys(body)) < 5:
        return True
    return False


def _should_continue_en(prev_text: str, addition: str) -> bool:
    """判断英译中场景下新增文字是否应顺接在前一组后（返回 True 表示不换组）。"""
    prev = prev_text.rstrip()
    add = addition.lstrip()
    if not prev or not add:
        return True
    if not _has_sentence_stop(prev):
        return True

    body = prev.rstrip(".!?… ")
    words = _LATIN_WORD.findall(body)
    # 助动词与否定、介词与宾语、限定词/连词悬空（无论后缀是否大写，专有名词大写不单独决定分段）
    if _EN_AUX_NEG_TAIL.search(body) or _EN_PREP_DET_CONJ_TAIL.search(body):
        return True
    # 数量与单位紧接
    if _EN_NUM_TAIL.search(body) and _EN_UNIT_NEXT.match(add):
        return True
    # 问句完整结束后（未命中上方悬空谓语/介词）允许另起一组回答
    if prev.endswith("?"):
        if re.match(r"^[a-z]", add) and len(words) <= 6:
            return True
        return False
    if _EN_STANDALONE_SHORT.fullmatch(body):
        return False
    # 小写开头或短关系从句紧接：作为辅助信号保持连读
    if re.match(r"^[a-z]", add):
        return True
    if _EN_REL_COMP_NEXT.match(add):
        return True
    # 极短非独立回应（1–2 词不单拆成孤块）
    if len(words) <= 2:
        return True
    return False


def should_start_new_group(prev_text: str, addition: str) -> bool:
    """只在首次追加新文字的边界决定是否换组，绝不按长度或回包次数硬切。"""
    prev = prev_text.rstrip()
    add = addition.lstrip()
    if not prev or not add:
        return False
    if _ZH_CHAR.search(prev) or _ZH_CHAR.search(add):
        return not _should_continue_zh(prev, add)
    return not _should_continue_en(prev, add)


def _join_groups(groups: list[ReadingGroup]) -> tuple[str, list[tuple[int, int]]]:
    """拼接各组首读原文并返回每组在拼接串中的 [start, end) 范围。"""
    parts = []
    spans: list[tuple[int, int]] = []
    pos = 0
    for g in groups:
        text = g.text
        if parts and text:
            prev = parts[-1]
            if (prev and not prev[-1].isspace() and not text[0].isspace()
                    and prev[-1].isascii() and text[0].isascii()
                    and text[0] not in ",.;:?!%)]}'"):
                parts.append(" ")
                pos += 1
        start = pos
        parts.append(text)
        pos += len(text)
        spans.append((start, pos))
    return "".join(parts), spans


def _split_leading_punct(rest: str) -> tuple[str, str]:
    """把紧跟在已有正文后面的纯标点归到当前组，文字归入新增部分。"""
    m = re.match(r"^([,，.。!！?？;；:：…]+)\s*(.*)$", rest, re.S)
    if m:
        return m.group(1), m.group(2)
    return "", rest


def _replace_trailing_punct(text: str, punct: str) -> str:
    base = text.rstrip(",，.。!！?？;；:：… ")
    return base + punct


def _apply_numeric_in_groups(groups: list[ReadingGroup], new_text: str) -> bool:
    """纯数字更正时原位更新受影响组的数字，不改变任何分组边界与归属。"""
    old_joined, spans = _join_groups(groups)
    if not numeric_only(old_joined, new_text):
        return False
    # 用 SequenceMatcher 找到新旧串的精确替换区间，按原组范围映射
    ops = SequenceMatcher(None, old_joined, new_text, autojunk=False).get_opcodes()
    new_pieces = ["" for _ in groups]
    for tag, i1, i2, j1, j2 in ops:
        if tag == "equal":
            for k, (s, e) in enumerate(spans):
                lo, hi = max(i1, s), min(i2, e)
                if lo < hi:
                    new_pieces[k] += old_joined[lo:hi]
        else:
            # 变更归属到包含 i1（或紧邻）的那个组
            target_k = len(groups) - 1
            for k, (s, e) in enumerate(spans):
                if s <= i1 < e or (i1 == e and k == len(groups) - 1):
                    target_k = k
                    break
            new_pieces[target_k] += new_text[j1:j2]
    if not all(p.strip() for p in new_pieces if True):
        # 只要非空组仍非空就更新
        pass
    for g, piece in zip(groups, new_pieces):
        if piece != g.text:
            g.text = piece.strip() if g.text == g.text.strip() else piece
            g.confirmed_len = min(g.confirmed_len, len(g.text))
            g.revision_reason = "asr_number"
    return True


def _split_incoming_clauses(text: str) -> list[str]:
    """将首次到达的文本按真实句末标点切为子段，避免单包跨句追加或长 final 粘连成一块。"""
    text = (text or "").strip()
    if not text:
        return []
    parts = [p.strip() for p in split_sentences(text) if p.strip()]
    return parts if len(parts) > 1 else [text]


def _map_prefix_to_display(
    prefix_text: str,
    display_text: str,
    *,
    min_pos: int = 0,
    max_pos: int | None = None,
) -> int | None:
    """将翻译层某个原文前缀安全校准到首读拼接原文上的字符偏移。"""
    prefix_text = (prefix_text or "").strip()
    if not prefix_text:
        return min_pos
    if not display_text:
        return None
    if min_pos == 0 and display_text.startswith(prefix_text):
        pos = len(prefix_text)
        return pos if (max_pos is None or pos <= max_pos) else None
    span = ip.covered(prefix_text, display_text)
    if span is not None:
        end, start = span
        between = display_text[end:start]
        pos = end + len(between.rstrip())
        if pos >= min_pos and (max_pos is None or pos <= max_pos):
            return pos
    # 若 display_text 本身是 prefix_text 的前缀（云端在尾部扩写）
    if min_pos == 0 and ip.covered(display_text, prefix_text) is not None:
        return len(display_text)
    # Token 级回退对齐：限制在 [0, limit] 局部范围内，绝不跳去匹配后文远处的重复词
    limit = len(display_text) if max_pos is None else min(len(display_text), max_pos)
    window = display_text[:limit]
    a = ip.keys(prefix_text)
    b = list(ip._units(window))
    if not a or not b:
        return None
    b_keys = [w for w, _, _ in b]
    sm = SequenceMatcher(None, a, b_keys, autojunk=False)
    blocks = [blk for blk in sm.get_matching_blocks() if blk.size > 0]
    if not blocks:
        return None
    matched = sum(blk.size for blk in blocks)
    last = blocks[-1]
    tail_slack = 2 if len(a) < 15 else min(6, max(2, len(a) // 10))
    if matched / len(a) < 0.6 or (len(a) - (last.a + last.size)) > tail_slack:
        return None
    end_idx = min(len(b) - 1, last.b + last.size - 1 + (len(a) - (last.a + last.size)))
    pos = b[end_idx][2]
    while pos < limit and display_text[pos] in ",，.。!！?？;；:：…":
        pos += 1
    return pos if pos >= min_pos else None


def _is_disp_boundary(display_text: str, pos: int) -> bool:
    if pos <= 0 or pos > len(display_text):
        return False
    if pos == len(display_text):
        return True
    prev_ch, next_ch = display_text[pos - 1], display_text[pos]
    if prev_ch in ",，.。!！?？;；:：… " or next_ch in " \t\n":
        return True
    return _ZH_CHAR.match(prev_ch) is not None and _ZH_CHAR.match(next_ch) is not None


def _resolve_break_offset(
    raw_a: int,
    raw_b: int,
    cover: str,
    heard: str,
    display_text: str,
    *,
    last_a: int = 0,
    cache: dict[int, int] | None = None,
) -> int | None:
    """校准单个 spoken_breaks 原文切点到首读原文 display_text 上的位置。"""
    if raw_a <= 0:
        return last_a
    # 1. 复用该译文切点首次解析时锁定的精确首读位置（防止后续 cover_text 改写拉偏旧切点）
    if cache and raw_b in cache:
        pos = cache[raw_b]
        if last_a <= pos <= len(display_text):
            return pos
    max_window = min(len(display_text), max(last_a, raw_a) + 32)
    # 2. 显式首读原文 heard 优先
    if heard and raw_a <= len(heard):
        mapped = _map_prefix_to_display(heard[:raw_a], display_text, min_pos=last_a, max_pos=max_window)
        if mapped is not None:
            return mapped
    # 3. 若 cover 存在且 raw_a 在 cover 边界上（英文常有空格/改写偏移），先用局部窗口映射到 display_text；
    #    若 raw_a 本身是 reading_zh 的 heard 偏移（display_text 在标点处而 cover 不在），直接采用 raw_a。
    disp_at_punct = (
        last_a <= raw_a <= len(display_text)
        and (raw_a == len(display_text) or display_text[raw_a - 1] in ",，.。!！?？;；:：…")
    )
    if cover and raw_a <= len(cover):
        cover_at_punct = (
            raw_a == len(cover)
            or cover[raw_a - 1] in ",，.。!！?？;；:：…"
            or (raw_a >= 2 and cover[raw_a - 1] == " " and cover[raw_a - 2] in ",，.。!！?？;；:：…")
        )
        if disp_at_punct and not cover_at_punct:
            return raw_a
        if cover_at_punct or cover[raw_a - 1] == " " or (raw_a < len(cover) and cover[raw_a] in " \t\n"):
            mapped = _map_prefix_to_display(cover[:raw_a], display_text, min_pos=last_a, max_pos=max_window)
            if mapped is not None:
                return mapped
    if disp_at_punct:
        return raw_a
    if last_a <= raw_a <= len(display_text) and _is_disp_boundary(display_text, raw_a):
        return raw_a
    return None


def _strip_locked_prefix(text: str, prefix: str) -> tuple[str, str] | None:
    """检查 text 是否以已显示译文 prefix（或其纯数字修订版）开头。"""
    if not prefix or not text:
        return None
    if text.startswith(prefix):
        rest = text[len(prefix):]
        # 避免切在英文单词中间
        if (rest and prefix[-1].isascii() and prefix[-1].isalnum()
                and rest[0].isascii() and rest[0].isalnum()):
            return None
        return prefix, rest.strip()
    # 允许纯数字修订导致的微小长度变化（例如 50% -> 15% 或 7.5% -> 70%）
    if len(text) >= max(1, len(prefix) - 4):
        p_tokens = list(re.finditer(r"\S+", prefix)) if prefix.isascii() else None
        if p_tokens:
            t_tokens = list(re.finditer(r"\S+", text))
            if len(t_tokens) >= len(p_tokens):
                cand = text[: t_tokens[len(p_tokens) - 1].end()]
                if numeric_only(prefix, cand):
                    return cand, text[len(cand):].strip()
        else:
            # 中文无空格：尝试按长度附近找 numeric_only 匹配的前缀
            for delta_len in range(-3, 4):
                end = len(prefix) + delta_len
                if 1 <= end <= len(text) and numeric_only(prefix, text[:end]):
                    return text[:end], text[end:].strip()
    return None


def _overlap_groups(u: int, v: int, spans: list[tuple[int, int]], display_text: str) -> list[int]:
    """返回原文区间 [u, v) 实质覆盖的阅读组索引列表，忽略 1–2 字的标点/空格边界偏移渗漏。"""
    raw_hits: list[tuple[int, int, int]] = []
    piece_eff = len(display_text[u:v].strip(" \t\r\n,，.。!！?？;；:：…"))
    for k, (s, e) in enumerate(spans):
        lo, hi = max(u, s), min(v, e)
        if lo < hi:
            ov = len(display_text[lo:hi].strip(" \t\r\n,，.。!！?？;；:：…"))
            if ov > 0:
                g_eff = max(1, len(display_text[s:e].strip(" \t\r\n,，.。!！?？;；:：…")))
                raw_hits.append((k, ov, g_eff))
    if len(raw_hits) > 1 and piece_eff > 0:
        filtered = [
            k for k, ov, g_eff in raw_hits
            if not (ov <= 2 and ov / piece_eff < 0.25 and ov / g_eff < 0.5)
        ]
        if filtered:
            return filtered
    if raw_hits:
        return [k for k, _, _ in raw_hits]
    if u < v:
        for k, (s, e) in enumerate(spans):
            if s <= u < e:
                return [k]
    return []


class ReadingGroupStore:
    """共享阅读分组引擎：供 SpokenCaptions 委派使用，保证双窗分组严格一致。"""

    def __init__(self) -> None:
        self.session_id: int = 1
        self.rows: dict[int, SpokenRowState] = {}

    def clear(self) -> None:
        self.rows.clear()
        self.session_id += 1

    def drop(self, row: int) -> None:
        self.rows.pop(row, None)

    def has_row(self, row: int) -> bool:
        return row in self.rows

    def note_source(self, row: int, shown: str, raw: str = "", *, final: bool = False) -> SpokenRowState | None:
        shown = (shown or "").strip()
        if not shown:
            return self.rows.get(row)
        state = self.rows.get(row)
        if state is None:
            clauses = _split_incoming_clauses(shown)
            first_clause = clauses[0]
            state = SpokenRowState(
                session_id=self.session_id,
                row=row,
                groups=[ReadingGroup((self.session_id, row, 0), first_clause, len(first_clause) if final else 0)],
                source_text=first_clause,
                raw_source=raw or shown,
                final_seen=final,
                group_targets=[""],
            )
            self.rows[row] = state
            for clause in clauses[1:]:
                self._append_single_clause(state, clause)
            state.source_text, _ = _join_groups(state.groups)
            if final:
                for g in state.groups:
                    g.confirmed_len = len(g.text)
            return state

        state.raw_source = raw or shown
        prev = state.source_text
        if shown == prev:
            if final:
                state.final_seen = True
                state.retracted_tail = ""
                for g in state.groups:
                    g.confirmed_len = len(g.text)
            return state

        groups = state.groups
        # 1. 纯数字修订（优先，保持所有组边界原位不动）
        if _apply_numeric_in_groups(groups, shown):
            state.source_text, _ = _join_groups(groups)
            if final:
                state.final_seen = True
                for g in groups:
                    g.confirmed_len = len(g.text)
            self._realign(state)
            return state

        # 2. 前缀追加（含后补/撤销未确认尾标点与空格修复）
        advance = self._prefix_advance(prev, shown)
        if advance is not None:
            punct_update, addition = advance
            last = groups[-1]
            if punct_update is not None:
                if punct_update or len(last.text) > last.confirmed_len:
                    last.text = _replace_trailing_punct(last.text, punct_update)
            if addition:
                self._append_addition(state, addition)
            state.source_text, _ = _join_groups(groups)
            if final:
                state.final_seen = True
                state.retracted_tail = ""
                for g in groups:
                    g.confirmed_len = len(g.text)
            self._realign(state)
            return state

        # 3. 识别缩短（shown 是 prev 的前缀）：区分临时撤回与确认删除
        back = self._prefix_advance(shown, prev)
        if back is not None:
            _, lost = back
            joined_now, spans = _join_groups(groups)
            last = groups[-1]
            last_start = spans[-1][0]
            confirmed_abs = last_start + last.confirmed_len
            if len(shown) >= confirmed_abs and len(shown) > last_start:
                # 仅缩短最后一组的未确认尾部：允许修订，单独记录原因
                new_tail = shown[last_start:].strip()
                if new_tail:
                    if not final:
                        state.retracted_tail = lost
                        last.revision_reason = "asr_tail_retract"
                        state.revision_log.append(("asr_tail_retract", lost))
                    else:
                        state.retracted_tail = ""
                        last.revision_reason = "asr_final_trim"
                        state.revision_log.append(("asr_final_trim", lost))
                    last.text = new_tail
                    if final:
                        last.confirmed_len = len(last.text)
                        state.final_seen = True
                    state.source_text, _ = _join_groups(groups)
                    self._realign(state)
            elif final:
                state.final_seen = True
            return state

        # 4. 旧组纯数字修订 + 新增后句（保持原组边界并在新增句界自然分组）
        if self._apply_numeric_prefix_plus_tail(state, shown, final=final):
            self._realign(state)
            return state

        # 5. 非前缀局部修订：先检查前一组们与本组已确认前缀是否稳定，仅修订最后一组未确认尾部
        joined_now, spans = _join_groups(groups)
        last = groups[-1]
        last_start = spans[-1][0]
        locked_prefix = joined_now[: last_start + last.confirmed_len]
        if locked_prefix:
            cov = self._locate_locked_end(locked_prefix, shown)
            if cov is not None:
                end, start = cov
                new_tail = shown[start:].strip()
                old_unconfirmed = last.text[last.confirmed_len:].strip()
                had_unconfirmed = bool(old_unconfirmed)
                # 只修订最后一组未确认尾部；原已显示过的尾部保留在本组，超出原尾部的新句正常分段
                kept = last.text[: last.confirmed_len]
                between = shown[end:start].rstrip()
                if kept and (between or len(last.text) > last.confirmed_len):
                    kept = _replace_trailing_punct(kept, between)
                last.text = kept
                last.revision_reason = "asr_tail_replace"
                state.revision_log.append(("asr_tail_replace", new_tail))
                state.retracted_tail = ""
                if new_tail:
                    if not last.text:
                        clauses = _split_incoming_clauses(new_tail)
                        last.text = clauses[0]
                        for clause in clauses[1:]:
                            self._append_single_clause(state, clause)
                    elif had_unconfirmed:
                        # 把与原未确认尾部重叠的句留在 last 组（0 迁移），后续新增句子按自然边界分段
                        clauses = _split_incoming_clauses(new_tail)
                        stay = ""
                        rest_clauses: list[str] = []
                        old_keys = len(ip.keys(old_unconfirmed))
                        for idx_c, clause in enumerate(clauses):
                            if idx_c == 0 or len(ip.keys(stay)) < old_keys:
                                stay = ip.join(stay, clause)
                            else:
                                rest_clauses.append(clause)
                        last.text = ip.join(last.text, stay)
                        for clause in rest_clauses:
                            self._append_single_clause(state, clause)
                    else:
                        self._append_addition(state, new_tail)
                state.source_text, _ = _join_groups(groups)
                if final:
                    state.final_seen = True
                    for g in groups:
                        g.confirmed_len = len(g.text)
                self._realign(state)
                return state
        elif len(groups) == 1 and last.confirmed_len == 0:
            # 第一组尚未确认任何字（例如首包误识后立即整句更正）
            clauses = _split_incoming_clauses(shown)
            last.text = clauses[0]
            last.revision_reason = "asr_tail_replace"
            state.revision_log.append(("asr_tail_replace", shown))
            state.retracted_tail = ""
            for clause in clauses[1:]:
                self._append_single_clause(state, clause)
            state.source_text, _ = _join_groups(groups)
            if final:
                for g in groups:
                    g.confirmed_len = len(g.text)
                state.final_seen = True
            self._realign(state)
            return state

        # 6. 早期组发生了非数字改写：保护早期已显示的首读文本不搬移、不重切，只提取真正新增的尾部
        if len(groups) >= 1:
            extra = ip.unspoken_tail(prev, shown)
            if extra:
                self._append_addition(state, extra)
                state.source_text, _ = _join_groups(groups)
            if final:
                state.final_seen = True
                for g in groups:
                    g.confirmed_len = len(g.text)
            self._realign(state)
        return state

    def _apply_numeric_prefix_plus_tail(self, state: SpokenRowState, shown: str, *, final: bool) -> bool:
        """处理 '销售增长50%。' -> '销售增长15%。出口增长。' 这类数字修订+新增句。"""
        prev = state.source_text
        if not prev or len(shown) <= len(prev) - 4:
            return False
        # 寻找与 prev 长度接近的句界/词界前缀
        candidates = []
        for delta_len in range(-4, 5):
            cut = len(prev) + delta_len
            if 1 <= cut <= len(shown):
                candidates.append(cut)
        for cut in candidates:
            head = shown[:cut]
            if numeric_only(prev, head):
                tail = shown[cut:].strip()
                if _apply_numeric_in_groups(state.groups, head):
                    if tail:
                        self._append_addition(state, tail)
                    state.source_text, _ = _join_groups(state.groups)
                    if final:
                        state.final_seen = True
                        for g in state.groups:
                            g.confirmed_len = len(g.text)
                    return True
        return False

    def _prefix_advance(self, prev: str, shown: str) -> tuple[str | None, str] | None:
        if not prev:
            return None, shown
        if shown.startswith(prev):
            rest = shown[len(prev):]
            if not rest:
                return None, ""
            punct, add = _split_leading_punct(rest)
            if punct:
                old_punct = prev[len(prev.rstrip(",，.。!！?？;；:：… ")):]
                return (old_punct + punct), add.strip()
            return None, rest.strip()
        span = ip.covered(prev, shown)
        if span is None:
            return None
        end, start = span
        between = shown[end:start].rstrip()
        add = shown[start:].strip()
        old_tail_punct = prev[len(prev.rstrip(",，.。!！?？;；:：… ")):].strip()
        if between:
            return between, add
        # 云端明确撤销了未确认尾标点（如 "这个。" -> "这个问题。"）：返回 "" 指示清除
        if old_tail_punct:
            return "", add
        return None, add

    def _locate_locked_end(self, locked_prefix: str, shown: str) -> tuple[int, int] | None:
        """定位已确认前缀在 shown 中的结束位置；早期组有首读差异时退回唯一尾锚匹配。"""
        cov = ip.covered(locked_prefix, shown)
        if cov is not None:
            return cov
        a = ip.keys(locked_prefix)
        b = list(ip._units(shown))
        if len(a) < 3 or len(b) < 3:
            return None
        b_keys = [w for w, _, _ in b]
        for n in range(min(len(a), 8), 2, -1):
            needle = a[-n:]
            hits = [i for i in range(len(b_keys) - n + 1) if b_keys[i : i + n] == needle]
            if len(hits) == 1:
                idx = hits[0] + n - 1
                end = b[idx][2]
                start = b[idx + 1][1] if idx + 1 < len(b) else len(shown)
                return end, start
        return None

    def _append_addition(self, state: SpokenRowState, addition: str) -> None:
        addition = addition.strip()
        if not addition:
            return
        for clause in _split_incoming_clauses(addition):
            self._append_single_clause(state, clause)

    def _append_single_clause(self, state: SpokenRowState, addition: str) -> None:
        addition = addition.strip()
        if not addition:
            return
        last = state.groups[-1]
        # 识别缩短后恢复：复用当前组归属，不新建组
        if state.retracted_tail:
            retracted = state.retracted_tail
            if addition.startswith(retracted[: min(len(retracted), len(addition))]) or retracted.startswith(addition):
                last.text = ip.join(last.text, addition)
                if len(addition) >= len(retracted):
                    state.retracted_tail = ""
                else:
                    state.retracted_tail = retracted[len(addition):]
                return
            state.retracted_tail = ""

        if should_start_new_group(last.text, addition):
            last.confirmed_len = len(last.text)
            gid = (state.session_id, state.row, len(state.groups))
            state.groups.append(ReadingGroup(gid, addition, 0))
            state.group_targets.append("")
        else:
            last.text = ip.join(last.text, addition)

    def sync_numbers(self, row: int, old_dst: str, new_dst: str, breaks: tuple) -> None:
        state = self.rows.get(row)
        if state is None:
            return
        if state.target_text == old_dst and numeric_only(old_dst, new_dst):
            state.target_text = new_dst
            state.mt_breaks = breaks
            # 同步更新已锁定的前缀锚点与单组译文中的数字
            prev_cum = ""
            for k in sorted(state.locked_group_targets):
                res = _strip_locked_prefix(new_dst, state.cumulative_prefixes.get(k, ""))
                if res is not None:
                    cum_new = res[0]
                    state.cumulative_prefixes[k] = cum_new
                    if not prev_cum:
                        state.locked_group_targets[k] = cum_new
                    elif cum_new.startswith(prev_cum):
                        state.locked_group_targets[k] = cum_new[len(prev_cum):].strip()
                    prev_cum = cum_new
            self._realign(state)

    def note_translation(
        self, row: int, target: str, breaks: tuple, cover: str = "", heard: str = "", *, draft: bool = True,
    ) -> None:
        state = self.rows.get(row)
        if state is None:
            return
        state.target_text = target
        state.target_draft = draft
        state.mt_breaks = tuple(breaks or ())
        if cover:
            state.mt_cover = cover
        if heard:
            state.mt_heard = heard
        self._realign(state)

    def _realign(self, state: SpokenRowState) -> None:
        """按 spoken_breaks 与 cover_text 对齐译文到已有阅读组，绝不改写阅读组原文归属。"""
        groups = state.groups
        n = len(groups)
        if n == 0:
            state.group_targets = []
            return
        target = (state.target_text or "").strip()
        if not target:
            state.group_targets = [""] * n
            state.span_coverage.clear()
            state.unassigned_target = ""
            state.aligned_spans.clear()
            return
        if n == 1:
            state.group_targets = [target]
            state.span_coverage = {0: (0,)}
            state.unassigned_target = ""
            state.aligned_spans = [(0, len(groups[0].text), 0, len(target))]
            if state.mt_cover:
                cov = _map_prefix_to_display(state.mt_cover, groups[0].text)
                if cov is not None:
                    groups[0].confirmed_len = max(groups[0].confirmed_len, min(len(groups[0].text), cov))
                if cov is not None and cov >= len(groups[0].text.rstrip(_EDGE_PUNCT)):
                    state.locked_group_targets[0] = target
                    state.cumulative_prefixes[0] = target
            else:
                groups[0].confirmed_len = len(groups[0].text)
                state.locked_group_targets[0] = target
                state.cumulative_prefixes[0] = target
            return

        display_text, spans = _join_groups(groups)
        total_len = len(display_text)

        # 1. 校验并校准翻译片段在首读原文上的区间（单条异常切点局部忽略，不拖垮整段后续对齐）
        valid_breaks: list[tuple[int, int]] = []
        last_a, last_b = 0, 0
        for raw_a, raw_b in state.mt_breaks:
            if not (0 < raw_b <= len(target)) or raw_b <= last_b:
                continue
            mapped_a = _resolve_break_offset(
                raw_a, raw_b, state.mt_cover, state.mt_heard, display_text,
                last_a=last_a,
                cache=state.resolved_breaks_cache,
            )
            if mapped_a is None or mapped_a < last_a:
                continue
            state.resolved_breaks_cache.setdefault(raw_b, mapped_a)
            valid_breaks.append((mapped_a, raw_b))
            last_a, last_b = mapped_a, raw_b

        cover_end: int | None
        if state.mt_cover:
            cover_end = _map_prefix_to_display(state.mt_cover, display_text)
            if cover_end is None and state.mt_heard:
                cover_end = _map_prefix_to_display(state.mt_heard, display_text)
        elif state.mt_heard:
            cover_end = _map_prefix_to_display(state.mt_heard, display_text)
        else:
            cover_end = total_len

        if cover_end is None:
            if not state.target_draft:
                cover_end = total_len
            else:
                self._apply_uncertain_fallback(state, target)
                return
        elif not state.target_draft and state.mt_cover and state.mt_cover == state.raw_source:
            cover_end = max(cover_end, total_len)

        # 过滤超出当前 cover_end 的异常切点，避免旧切点倒挂
        valid_breaks = [(a, b) for a, b in valid_breaks if a <= cover_end]

        assert cover_end is not None
        # 构建翻译片段 (src_start, src_end, dst_start, dst_end, dst_piece)
        mt_pieces: list[tuple[int, int, int, int, str]] = []
        s_prev = d_prev = 0
        for a, b in valid_breaks:
            piece = target[d_prev:b].strip()
            if piece:
                mt_pieces.append((s_prev, a, d_prev, b, piece))
            s_prev, d_prev = a, b
        tail_piece = target[d_prev:].strip()
        if tail_piece:
            mt_pieces.append((s_prev, max(s_prev, cover_end), d_prev, len(target), tail_piece))

        # 2. 将每个翻译片段映射到阅读组
        #    若片段跨越多组，先尝试用已锁定历史前缀锚点拆分（避免旧组译文突然搬到新组）；
        #    若确实无法区分，则完整挂在覆盖范围末组显示一次（绝不按字符比例硬切）。
        out = [""] * n
        coverage: dict[int, tuple[int, ...]] = {}
        aligned_spans: list[tuple[int, int, int, int]] = []
        cum_dst = ""

        for u, v, d0, d1, piece in mt_pieces:
            aligned_spans.append((u, v, d0, d1))
            hit = _overlap_groups(u, v, spans, display_text)
            if not hit:
                # 兜底落到包含 u 的最后一个有效组
                k_fallback = max(0, min(n - 1, sum(1 for s, _ in spans if s <= u) - 1))
                out[k_fallback] = ip.join(out[k_fallback], piece)
                cum_dst = ip.join(cum_dst, piece)
                continue
            if len(hit) == 1:
                k = hit[0]
                out[k] = ip.join(out[k], piece)
                coverage[k] = tuple(sorted(set(coverage.get(k, ())) | {k}))
                cum_dst = ip.join(cum_dst, piece)
                continue

            # 跨多组片段：
            # (a) 若跨越的阅读组由真实句末标点隔开，且译文按真实句末标点句数严格匹配，按自然句界精确分配（不按比例硬切）
            dst_sents = [s.strip() for s in split_sentences(piece) if s.strip()]
            src_counts = [max(1, len([s for s in split_sentences(groups[g].text) if s.strip()])) for g in hit]
            all_ended = all(_has_sentence_stop(groups[g].text) for g in hit[:-1])
            if all_ended and len(dst_sents) >= len(hit):
                if len(dst_sents) == sum(src_counts):
                    cursor = 0
                    for g_idx, cnt in zip(hit, src_counts):
                        seg_txt = ""
                        for sent in dst_sents[cursor : cursor + cnt]:
                            seg_txt = ip.join(seg_txt, sent)
                        cursor += cnt
                        out[g_idx] = ip.join(out[g_idx], seg_txt)
                        coverage[g_idx] = tuple(sorted(set(coverage.get(g_idx, ())) | {g_idx}))
                        cum_dst = ip.join(cum_dst, seg_txt)
                    continue
                if len(dst_sents) == len(hit):
                    for g_idx, sent in zip(hit, dst_sents):
                        out[g_idx] = ip.join(out[g_idx], sent)
                        coverage[g_idx] = tuple(sorted(set(coverage.get(g_idx, ())) | {g_idx}))
                        cum_dst = ip.join(cum_dst, sent)
                    continue

            # (b) 否则尝试通过已知历史组前缀锚点逐级剥离已显示译文
            remaining_groups = list(hit)
            remaining_text = piece
            while len(remaining_groups) > 1 and remaining_text:
                split_done = False
                for pos in range(len(remaining_groups) - 1):
                    g_idx = remaining_groups[pos]
                    anchor = state.locked_group_targets.get(g_idx, "")
                    if not anchor:
                        continue
                    res = _strip_locked_prefix(remaining_text, anchor)
                    if res is not None:
                        kept, rest = res
                        out[g_idx] = ip.join(out[g_idx], kept)
                        coverage[g_idx] = tuple(sorted(set(coverage.get(g_idx, ())) | {g_idx}))
                        cum_dst = ip.join(cum_dst, kept)
                        remaining_groups = remaining_groups[pos + 1 :]
                        remaining_text = rest
                        split_done = True
                        break
                if not split_done:
                    break

            if remaining_text:
                # (c) 真正无法逐组分清的跨组整段译文：放在覆盖范围末组下完整显示一次，保留所覆盖组的关联
                last_k = remaining_groups[-1]
                out[last_k] = ip.join(out[last_k], remaining_text)
                coverage[last_k] = tuple(sorted(set(coverage.get(last_k, ())) | set(remaining_groups)))
                cum_dst = ip.join(cum_dst, remaining_text)

        state.group_targets = out
        state.span_coverage = coverage
        state.unassigned_target = ""
        state.aligned_spans = aligned_spans

        # 3. 更新稳定组的译文锚点与已确认原文范围，供后续追加/修订使用
        for k, (s, e) in enumerate(spans):
            if cover_end > s:
                covered_in_group = min(len(groups[k].text), max(0, cover_end - s))
                groups[k].confirmed_len = max(groups[k].confirmed_len, covered_in_group)
        running = ""
        for k in range(n):
            if out[k]:
                running = ip.join(running, out[k])
                # 仅当该组译文只属于本组（非跨组整体合并）且该组原文已被覆盖时锁定
                if coverage.get(k) == (k,) and cover_end >= spans[k][1] - 1:
                    state.locked_group_targets[k] = out[k]
                    state.cumulative_prefixes[k] = running

    def _apply_uncertain_fallback(self, state: SpokenRowState, target: str) -> None:
        """对齐不确定时保留已显示译文，新增内容挂在本段未分配区域，不重复、不硬切。"""
        n = len(state.groups)
        prev = list(state.group_targets[:n]) + [""] * max(0, n - len(state.group_targets))
        joined_prev = ""
        for t in prev:
            if t:
                joined_prev = ip.join(joined_prev, t)
        if not joined_prev:
            state.group_targets = [""] * n
            state.unassigned_target = target
            return
        res = _strip_locked_prefix(target, joined_prev)
        if res is not None:
            _, extra = res
            state.group_targets = prev
            state.unassigned_target = extra
        else:
            # 无法确认前后关系时保留已显示译文，不覆盖、不重复
            state.group_targets = prev

    def display(self, row: int, fallback_target: str = "") -> list[GroupView]:
        state = self.rows.get(row)
        if state is None:
            return []
        if fallback_target and fallback_target != state.target_text:
            # 仅在未收到 note_translation（如单测或数字同步后）时兜底同步
            if not state.target_text or fallback_target.startswith(state.target_text) or numeric_only(state.target_text, fallback_target):
                state.target_text = fallback_target
                self._realign(state)
        n = len(state.groups)
        targets = list(state.group_targets[:n]) + [""] * max(0, n - len(state.group_targets))
        if state.unassigned_target and n > 0:
            targets[-1] = ip.join(targets[-1], state.unassigned_target)
        return [
            GroupView(
                g.group_id,
                g.text,
                targets[i],
                state.span_coverage.get(i, (i,) if targets[i] else ()),
            )
            for i, g in enumerate(state.groups)
        ]
