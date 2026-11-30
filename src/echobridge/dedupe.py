"""落句水位（交付进度）的判定候选：精确锚点优先，模糊候选兜底。

文本锚点只用于只读观测和离线重放。运行时的受控剥离需要阿里回包证明
同一段音频已交付，独立于本模块的文本判据。

为什么不用"整段文本精确前缀"
--------------------------
`subtitle.strip_head()` 拿**整段已交付文本**去比前缀，云端只要改写其中
一个字，`_shared_prefix()` 就返回 0（它刻意保守：宁可返回 0 也不返回半个
词的切点），于是整段被当成新内容重新落句。实测阿里中文连续讲话时
23 行里有 6 行是这么重复出来的。

这里换一个锚点：**只需要认出"最后一段已交付短语"结束在哪**。前面几段被
云端怎么改写都不影响这个边界。

两条判据，按优先级
------------------
1. `exact`：全文找精确锚点，仅报告通过前缀校验的单一切点。
2. `fuzzy`：精确找不到才做有预算的编辑距离对齐，要求通过校验的切点唯一。

拿不准就不切——多重复一行看得见，少一个字看不出来。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from difflib import SequenceMatcher

from .subtitle import _IGNORE, _skeleton

#: 判定实现版本。每条 shadow 记录都带上它——不然"证据是哪一版算的"说不清
#: （本轮就踩过：采集时的 #6 是旧判据的 unsafe_prefix，重放后变成精确唯一）。
VERSION = "2026-11-08"

#: 锚点最短长度（骨架字符）。太短（"对吧。"）会在正文里到处命中。
ANCHOR_MIN_CHARS = 6
#: 模糊匹配容差 = min(上限, 锚点长度 × 该比例)。
TOL_RATIO = 0.12
TOL_MAX = 3
#: 内容保全闸门：锚点**前面**那截必须像「已交付的其余部分」。
#: 低于这个相似度就不切——那是"云端把已交付内容拼到了新内容后面"，
#: 按锚点切会把真正的新内容当残留删掉。
PREFIX_RATIO = 0.7
#: "只重复了尾巴"这条判据要求前缀至少这么长（骨架字符）。
#: 短于它的前缀分不清"新说的半句"还是"上一段的尾巴"——一律不切。
TAIL_MIN_CHARS = 8
#: 开头守卫的 shingle 长度：锚点前那截的**开头**必须能在已交付文本里找到，
#: 否则开头那几个字就是新说的话（哪怕只有两三个字），不能跟着一起删。
GUARD_SHINGLE = 10
#: 句末标点：切点落在它之前时往后吃掉，别把句号留在新内容的开头。
_SENT_TAIL = "。！？!?…"
#: 记录里最多留几个候选（再多也读不过来）。
MAX_CANDIDATES = 6
#: 限制在线旁路的输入和最坏比较量。预算耗尽时整次判定放弃，不能把部分扫描报成唯一。
MAX_MATCH_CHARS = 4096
MATCH_WORK_BUDGET = 250_000


@dataclass
class Candidate:
    """一个候选切点。`start` 是锚点在 text 里的**字符**起点。"""

    start: int
    dist: int
    exact: bool


@dataclass
class Plan:
    """一次判定。`cut=None` 表示"不切"。"""

    kind: str
    cut: int | None = None
    anchor: str = ""
    candidates: list[Candidate] = field(default_factory=list)
    #: 锚点在全文中是否只出现一次。False 但 kind 仍是 `*_ok` 时，
    #: 说明"只有一处能当边界、别处是说话人自己重复"——切点仍然可信，
    #: 但不能在报告里写成"唯一"。
    unique: bool = True
    #: 锚点在全文里**实际出现几次**（不受 `MAX_CANDIDATES` 截断）。
    #: 只为核查"判定是不是建立在被砍断的列表上"而存在。
    hits: int = 0

    @property
    def ambiguous(self) -> bool:
        return self.kind in ("exact_ambiguous", "fuzzy_ambiguous")


def _shingles(skel: str, k: int = GUARD_SHINGLE) -> set[str]:
    """骨架串的 k 字滑窗集合（只用于"这段开头是不是已经交付过"）。"""
    if len(skel) <= k:
        return {skel} if skel else set()
    return {skel[i : i + k] for i in range(len(skel) - k + 1)}


def _skeleton_index(text: str) -> tuple[str, list[int]]:
    """返回 (骨架串, 骨架第 k 个字在原文里的下标)。"""
    chars: list[str] = []
    idx: list[int] = []
    for i, ch in enumerate(text):
        if ch in _IGNORE:
            continue
        chars.append(ch.lower())
        idx.append(i)
    return "".join(chars), idx


def _align(skel: str, s: str, p: int, tol: int) -> tuple[int, tuple[int, ...]] | None:
    """把锚点骨架 `skel` 对齐到 `s[p:]`，返回 (编辑距离, **所有**同分结束位置)。

    半全局：锚点必须被完整消费，文本侧允许多吞（云端插字/换字）。
    距离超过 `tol` 直接返回 None。

    **不再"同分时多吞"**：多吞一个字与少吞一个字，如果编辑距离相同（例如
    "删掉旧末字"与"把旧末字换成新输入的第一个字"），两种切点会删掉**不同的
    正文字符**。这时返回全部同分位置，由调用方判为歧义并放弃切割——
    宁可留着重复，也不能把"不"这种新内容的开头吃掉。
    """
    m = len(skel)
    n = min(len(s) - p, m + tol)
    if n < m - tol:
        return None
    prev = list(range(n + 1))
    for i in range(1, m + 1):
        cur = [i] + [0] * n
        for j in range(1, n + 1):
            cost = 0 if skel[i - 1] == s[p + j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
        prev = cur
    best_d = 10**9
    ends: list[int] = []
    for j in range(max(1, m - tol), n + 1):
        d = prev[j]
        if d < best_d:
            best_d, ends = d, [j]
        elif d == best_d:
            ends.append(j)
    if best_d > tol:
        return None
    return best_d, tuple(ends)


def plan(delivered: list[str], text: str, *, allow_fuzzy: bool = True) -> Plan:
    """算出「这段文本里，已交付部分结束在哪」。纯函数，无副作用。

    `allow_fuzzy=False` 只跑精确锚点——用来回答"只靠精确锚点够不够"，
    不改任何默认行为。
    """
    if not delivered or not text:
        return Plan("no_watermark", 0)
    if len(text) + sum(len(part or "") for part in delivered) > MAX_MATCH_CHARS:
        return Plan("budget_exceeded", unique=False)
    anchor = (delivered[-1] or "").strip()
    skel = _skeleton(anchor)
    if len(skel) < ANCHOR_MIN_CHARS:
        return Plan("too_short", None, anchor)

    s, idx = _skeleton_index(text)
    head = _skeleton("".join(delivered[:-1]))
    head_shingles = _shingles(head)
    matches_head = len(head) <= GUARD_SHINGLE or s[:GUARD_SHINGLE] in head_shingles
    length_slack = max(4, int(len(head) * 0.2))
    max_prefix = len(head) + length_slack if head else 0
    work_left = MATCH_WORK_BUDGET

    def alike(old: str, new: str) -> bool:
        nonlocal work_left
        work_left -= len(old) * len(new)
        return work_left >= 0 and SequenceMatcher(None, old, new).ratio() >= PREFIX_RATIO

    def possible(p: int) -> bool:
        if not p:
            return True
        if p > max_prefix or (p >= GUARD_SHINGLE and not matches_head):
            return False
        return p >= TAIL_MIN_CHARS or abs(p - len(head)) <= length_slack

    def usable(p: int) -> bool:
        """锚点前面那截，像不像「已交付内容」？

        云端有时重发整段，有时**只重发上一段的尾巴**（更早的几句它不再给了）。
        两种都算数，所以两种形状都认：

        ① 尾部形状：前缀不短于 `TAIL_MIN_CHARS`、不长于 head，且与 head 的**尾巴**像；
        ② 整体形状：长度与 head 相当（±20%），且整体相似度够。

        另外还有一条**开头守卫**：前缀的头 `GUARD_SHINGLE` 个字必须能在 head 里找到。
        长度容差挡不住"刚说的两三个字 + 已交付全文"——两三个字落在 ±20% 里，
        整体相似度照样很高，于是那两三个字被当残留删掉。开头 shingle 对不上就拒绝。

        `head` 为空（只交付过一句）：**锚点必须就在开头**。只交付过一句时，
        那句话就是全文；它出现在文本中间，说明前面还有新说的话——切了就是误删。
        （这条以前是"放行"，于是"新句子 + 上一句"会把新句子整句删掉。）
        """
        if not p:
            return True
        got = s[:p]
        if TAIL_MIN_CHARS <= p <= len(head):
            if alike(head[-p:], got):
                return True
        return abs(p - len(head)) <= length_slack and alike(head, got)

    # ---- 1. 精确：**全文统计，不截断** ----
    # 两处截断都去过：
    #   ① 以前只在 `已交付长度 × 1.5` 的窗口里找 → 窗外第二处看不见；
    #   ② 以前收满 `MAX_CANDIDATES + 1` 条就 break → 命中数、`kept`、`unique`
    #      全都建立在一个被砍断的列表上。
    # 现在全文扫到底，`MAX_CANDIDATES` 只用来限制**报告里列几个候选**，不参与判定。
    # 判定的输入是 `hits` 全量，`hits` 的条数单独记进 `Plan.hits` 供核查。
    hits: list[int] = []
    at = s.find(skel)
    while at >= 0:
        hits.append(at)
        at = s.find(skel, at + 1)
    kept = []
    for h in hits:
        if possible(h) and usable(h):
            kept.append(h)
        if work_left < 0:
            return Plan("budget_exceeded", anchor=anchor, unique=False)
    if len(kept) == 1:
        return Plan(
            "exact_ok",
            _cut_after(idx, text, kept[0] + len(skel)),
            anchor,
            [Candidate(idx[h], 0, True) for h in hits[:MAX_CANDIDATES]],
            unique=len(hits) == 1,
            hits=len(hits),
        )
    if len(kept) > 1:
        return Plan(
            "exact_ambiguous",
            None,
            anchor,
            [Candidate(idx[h], 0, True) for h in kept[:MAX_CANDIDATES]],
            unique=False,
            hits=len(hits),
        )
    if hits:
        # 找到了锚点，但前面的内容不像已交付文本（迟到拼接）——宁可不切
        return Plan(
            "unsafe_prefix", None, anchor, [Candidate(idx[h], 0, True) for h in hits[:3]], unique=False
        )

    # ---- 2. 模糊：改了几个字 ----
    if not allow_fuzzy:
        return Plan("none", None, anchor)
    tol = max(1, min(TOL_MAX, int(len(skel) * TOL_RATIO)))
    raw: list[tuple[int, int, tuple[int, ...]]] = []   # (骨架起点, 距离, 同分结束位置)
    # 先筛不可能是已交付前缀的位置，再计算编辑距离。超预算整次放弃。
    for p in range(min(max_prefix, len(s) - len(skel)) + 1):
        if not possible(p):
            continue
        work_left -= len(skel) * min(len(s) - p, len(skel) + tol)
        if work_left < 0:
            return Plan("budget_exceeded", anchor=anchor, unique=False)
        got = _align(skel, s, p, tol)
        if got is not None and usable(p):
            raw.append((p, got[0], got[1]))
        if work_left < 0:
            return Plan("budget_exceeded", anchor=anchor, unique=False)
    # 相邻的 p 会一起命中同一个锚点（对齐从不同位置都能对齐上）。
    # 按"间隔小于锚点长度的三分之一"聚成一簇，每簇只留最优的那个。
    span = max(2, len(skel) // 3)
    groups: list[list[tuple[int, int, tuple[int, ...]]]] = []
    for item in raw:
        if groups and item[0] - groups[-1][-1][0] <= span:
            groups[-1].append(item)
        else:
            groups.append([item])
    # **起点合并成一簇，不等于切点唯一**。簇内要攒齐：
    #   ① 全部"最小距离"的起点（不只是 `min()` 挑出来的那一个）；
    #   ② 每个起点的**全部**同分结束位置（见 `_align`）；
    # 再统一换成原文绝对切点去重。去重后只剩一个才接受。
    clusters = [_cluster_cuts(g, idx, text) for g in groups]
    flat = [c for g in groups for c in g]            # 报告用：簇内全部候选
    if any(len(cuts) > 1 for cuts in clusters):
        return Plan(
            "fuzzy_end_ambiguous",
            None,
            anchor,
            [Candidate(idx[p], d, False) for p, d, _e in flat][:MAX_CANDIDATES],
            unique=False,
        )
    if len(clusters) == 1:
        cut = next(iter(clusters[0]))
        p0, d0, _ends = min(groups[0], key=lambda x: x[1])
        return Plan("fuzzy_ok", cut, anchor, [Candidate(idx[p0], d0, False)])
    if len(clusters) > 1:
        return Plan(
            "fuzzy_ambiguous",
            None,
            anchor,
            [Candidate(idx[p], d, False) for p, d, _e in flat][:MAX_CANDIDATES],
            unique=False,
        )
    return Plan("none", None, anchor)


def _cluster_cuts(group: list[tuple[int, int, tuple[int, ...]]], idx: list[int], text: str) -> set[int]:
    """把一簇里**全部最优候选**的结束位置换成原文绝对切点，去重。

    只取 `min(distance)` 的那一个起点是不够的：同一簇里另一个起点同样达到
    最小距离、但指向不同切点时，按任何一个切都会删掉不同的正文字符。
    反过来，两个起点算出来的**绝对切点相同**，那就只是一个切点，可以接受。
    """
    best = min(d for _p, d, _e in group)
    return {
        _cut_after(idx, text, p + e)
        for p, d, ends in group
        if d == best
        for e in ends
    }


def _cut_after(idx: list[int], text: str, skel_end: int) -> int:
    """骨架切点 → 字符切点，并把紧随其后的句末标点/空白一起吃掉。"""
    skel_end = min(skel_end, len(idx))
    if skel_end <= 0:
        return 0
    cut = idx[skel_end - 1] + 1
    while cut < len(text) and (text[cut] in _SENT_TAIL or text[cut].isspace()):
        cut += 1
    return cut


# ------------------------------------------------------------------ 只读观测
#: 只读观测开关。只有 `tools/run_provider.py --shadow-dedupe=<path>` 会打开。
SHADOW = False

#: **受控剥离**开关。默认 False——关着就等于本模块不存在。
#: 只有显式打开、且实际识别器是阿里 NLS 才生效。切点取自已交付回包的字符边界。
STRIP = False


class Shadow:
    """把每次判定的结果写进旁路 JSONL，**不改变任何输出**。"""

    def __init__(self, provider: str = "aliyun") -> None:
        self.provider = provider
        self.n = 0

    def observe(self, delivered: list[str], text: str, current: str) -> None:
        from . import bench

        if not SHADOW or not bench.ENABLED:
            return
        self.n += 1
        p = plan(delivered, text)
        cut = p.cut
        extra: dict = {}
        if bench.ALLOW_TEXT:
            # 只有显式授权（--shadow-dedupe 自己会置 True）才落原文，
            # 目的是事后能用**同一串序列**离线重放，不必再连一次云端。
            extra["phrases"] = list(delivered)
            extra["text"] = text
        # 剥/留**两套都记，且口径写死在这里**：
        #   strip = 被丢掉的字数；keep = 留下来当新内容下发的字数。
        # 上一版把 `len(text)-cut` 记成 strip（其实那是 keep），
        # 报告里"剥 130 / 剥 137"其实是"留 130 / 留 137"，看反了。
        cur_strip = len(text) - len(current)
        bench.note(
            "dedupe_shadow",
            version=VERSION,
            n=self.n,
            provider=self.provider,
            text_only=True,
            verdict=p.kind,
            unique=p.unique,
            delivered_chars=len("".join(delivered)),
            text_chars=len(text),
            current_strip=cur_strip,
            current_keep=len(current),
            would_strip=cut,
            would_keep=(len(text) - cut) if cut is not None else None,
            anchor_chars=len(_skeleton(p.anchor)),
            candidates=[{"at": c.start, "dist": c.dist, "exact": c.exact} for c in p.candidates],
            retained=(text[cut: cut + 80] if cut is not None else ""),
            would_be_empty=(cut is not None and cut >= len(text)),
            **extra,
        )
