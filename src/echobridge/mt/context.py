"""独立 MT 的有限上下文：入队快照 + 会话/语言隔离。

为什么不再用全局 deque：

* deque 是**出队时**才读的——排在队列里的任务会看到它入队之后才出现的译文，
  于是"第 3 句"的上下文里出现"第 4 句"，指代和时态跟着乱。
* 同一行被云端改写多次时，每次终译都 append 一条，旧版和新版同时在窗口里，
  模型看到两句几乎一样、内容却不一样的"上文"。
* 换会话、换语种之后旧句子仍留在窗口里，等于把上一场或上一语言的内容喂进去。

这里的规则（都只读已受理的状态，不等 `sealed`）：

1. **候选**：只取**当前行之前**的行；该行要有原文、有**非草稿**译文、且译文覆盖
   当前原文版本（``mt_rev >= rev``）。译文没追上原文的行先不进上下文——半句配旧译文，
   比没有上下文更容易带错时态。
2. **一行一条**：按行号去重（行号天然唯一），只取该行当前最新的一组原文/译文。
3. **排除当前行与后文**：正在翻的这句不能当自己的上文；行号更大的行是"后文"，
   即使已经译完也不能进（重译旧行时尤其明显）。
4. **入队快照**：`snapshot()` 在入队那一刻调用，之后别的行再出译文也不会
   改写这次请求的上下文；快照连同 `scope` 一起进队列，出队时再核对一次。
5. **会话 / 语言隔离**：`ContextScope` 一变，整窗作废——本次返回空，并把**边界
   那一刻已存在的最大行号**记为 `floor`，只接受之后新出现的行。

`floor` 只能在**真实边界**上建立（开场 `begin()`、或首次发现作用域变化时），
不能根据"触发这次快照的当前行"反推：切换后如果先重译一条旧行，用当前行反推会把
水位压到旧行附近，后面新行就会把旧语言的行 2、3 当上文。

`limit=0` 表示不带上文（与 legacy 的 `maxlen>=1` 不同，这是显式关闭）。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Iterable, Sequence

#: 一行在上下文里的最小形态：(行号, 原文, 译文, 译文对应原文版本, 当前原文版本, 是否草稿)
Entry = tuple[int, str, str, int, int, bool]


@dataclass(frozen=True)
class ContextScope:
    """上下文的作用域：一场会话 + 一个语言方向。变了就整窗作废。"""

    session: int
    src_lang: str
    dst_lang: str


@dataclass(frozen=True)
class ContextSnapshot:
    """入队时定格的上下文；带作用域，出队时核对，失配就不用。

    `trimmed` = 本次因**字符预算**整条丢掉的上文条数（随这次快照返回，
    不读窗口级"最近一次"）。因 `context_turns` 上限没进来的候选不算在内。
    """

    scope: ContextScope
    pairs: tuple[tuple[str, str], ...] = ()
    trimmed: int = 0


@dataclass
class ContextWindow:
    """按作用域隔离的上下文窗口；只做选择，不发请求。

    `scope` 与 `floor` 是**一组**状态：只在同一把短锁内一起写、一起读。
    否则边界更新写到一半（scope 已是新语种、floor 还是 -1）时，
    另一路入队会读到"新作用域 + 旧水位"，把旧语言的行当成上文发出去。
    """

    limit: int = 2
    #: 上下文字符预算：原文 + 译文合计；0 = 不限。超限**从最旧的一条开始丢**，
    #: 绝不截断单条，也绝不碰待译正文。
    budget: int = 0
    scope: ContextScope | None = None
    #: 边界水位：作用域建立那一刻已存在的最大行号；候选必须严格大于它
    floor: int = -1
    resets: int = 0
    served: int = 0
    #: 最近一次快照里"译文没追上原文"而跳过的行数（诊断用）
    lagged: int = 0
    skipped_empty: int = 0
    _last: tuple[tuple[str, str], ...] = field(default_factory=tuple, repr=False)
    #: 短锁：只保护 scope/floor 的成对读写与几个计数器，不跨任何 IO/翻译调用
    _lock: threading.RLock = field(
        default_factory=threading.RLock, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        self.limit = max(0, int(self.limit))
        self.budget = max(0, int(self.budget))

    # -- 生命周期 -----------------------------------------------------
    def begin(self, scope: ContextScope, entries: Iterable[Entry]) -> None:
        """在**真实边界**（开场、确认换语种/换会话）建立作用域与水位。

        水位 = 此刻已存在的最大行号。之后本作用域内不再重设——即使先重译一条
        旧行，也不会把水位拉低，旧行永远不会变成新作用域的上文。
        `scope` 与 `floor` 必须在锁内一次发布（见类 docstring）。
        """
        rows: Sequence[Entry] = tuple(entries)
        floor = max((row[0] for row in rows), default=-1)
        with self._lock:
            if scope == self.scope:
                # 同一作用域的并发/重复建立：只允许抬高，不能把水位改低
                self.floor = max(self.floor, floor)
            else:
                self.scope = scope
                self.floor = floor
            self.resets += 1
            self._last = ()

    @property
    def state(self) -> tuple[ContextScope | None, int]:
        """成对读取 (scope, floor)；测试与诊断用，生产路径在 `snapshot()` 内读。"""
        with self._lock:
            return self.scope, self.floor

    @property
    def last(self) -> tuple[tuple[str, str], ...]:
        """最近一次快照实际返回的内容（只读，供测试与诊断）。"""
        with self._lock:
            return self._last

    # -- 取快照 -------------------------------------------------------
    def snapshot(
        self,
        scope: ContextScope,
        entries: Iterable[Entry],
        *,
        exclude: int | None = None,
    ) -> ContextSnapshot:
        """返回这次请求该带的上文与裁剪计数（旧 → 新），最多 `limit` 条。

        只取 `floor < 行号 < exclude` 的行：边界之前的旧货与当前行之后的后文
        都不进来。作用域变化时按"此刻已有的最大行号"建水位，返回
        `pairs=(), trimmed=0`。

        `trimmed` 是**本次调用**的局部结果，随快照一起入队——不能读"窗口最近一次"
        的计数：两路并发入队时后一次会覆盖前一次，切语种时还会继承上一个作用域的数。
        """
        rows: Sequence[Entry] = tuple(entries)
        with self._lock:
            current, floor = self.scope, self.floor
        if scope != current:
            self.begin(scope, rows)
            return ContextSnapshot(scope=scope)

        picked: list[tuple[int, str, str]] = []
        lagged = empty = 0
        for row_id, source, translation, mt_rev, rev, draft in rows:
            if row_id <= floor:
                continue
            if exclude is not None and row_id >= exclude:
                continue  # 当前行与"后文"都不能当上文
            src = (source or "").strip()
            dst = (translation or "").strip()
            if not src or not dst or draft:
                empty += 1
                continue
            if mt_rev < rev:
                lagged += 1
                continue
            picked.append((row_id, src, dst))

        picked.sort(key=lambda item: item[0])
        selected = picked[-self.limit :] if self.limit else []
        # 字符预算：只看"原文 + 译文"，超了从最旧的开始整条丢。
        # 单条就超预算也整条丢——**绝不截断**，更不碰待译正文。
        trimmed = 0
        chars = sum(len(src) + len(dst) for _, src, dst in selected)
        if self.budget > 0:
            while selected and chars > self.budget:
                _, src, dst = selected.pop(0)
                chars -= len(src) + len(dst)
                trimmed += 1

        chosen = tuple((src, dst) for _, src, dst in selected)
        with self._lock:
            self.lagged = lagged
            self.skipped_empty = empty
            self.served += 1
            self._last = chosen
        return ContextSnapshot(scope=scope, pairs=chosen, trimmed=trimmed)
