"""基准观测：默认关闭的旁路埋点 + 音频位置↔单调时间映射。

为什么单独一个模块
------------------
`metrics.LatencyLog` 只存"算完的差值"，排查时无法回答"这 800ms 花在哪一段"；
而它把全文写进 CSV，也不适合长时间开着。这里走另一条路：**只写旁路 JSONL**，
进程内的事件契约（`events.Event`）一个键都不加。

三条硬约束（阶段 1 口径，负责人 2026-11-03 裁定）
------------------------------------------------
1. **关掉等于不存在**：`ENABLED=False` 时每次埋点只是一次 `if` 返回，
   不建文件、不建线程、不加锁、不改任何既有字段。
2. **保留合成钟**：`Engine.push()` 的 `_push_t` 继续按块推进，VAD 时序与断句逻辑
   一个字都不改。延迟测量另建 `ClockMap`：生产者逐块登记
   `(音频位置, perf_counter)`，之后"这个字是在第几秒音频上出现的"与
   "它什么时候被写进日志"通过映射对齐，两个时钟域不再互相相减。
3. **不落隐私**：事件默认只记长度、哈希、布尔；文本仅 `ALLOW_TEXT=True`
   （已授权样本）时落盘。

失效判据
--------
非实时灌入时映射斜率会塌到 0.01 量级（12s 音频 30ms 灌完）。`ClockMap.realtime`
据此判定；不实时的那一轮延迟指标整体作废，但文本质量统计照常可用。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from bisect import bisect_left
from pathlib import Path
from typing import Any, Sequence

import numpy as np

#: 总开关。只有基准脚本会打开它；GUI 正常运行时恒为 False。
ENABLED = False
#: 是否允许把识别/译文原文写进日志。默认关；仅对已授权测试音频打开。
ALLOW_TEXT = False

_t0 = time.perf_counter()
_session: "Session | None" = None
_subscribers: list = []
#: 最近一次会话的失败原因。会话关掉之后 `_session` 就没了，摘要还得能说清楚
#: "这一轮的日志为什么不能当证据"。
_last_error = ""


# --------------------------------------------------------------------- 会话
class Session:
    """一份 JSONL 观测记录。行级缓冲，关闭时统一刷盘。

    并发与故障隔离（2026-11-03 R2）
    ------------------------------
    * **会话级锁**：`write` / `flush` / `close` 共用一把 `threading.Lock`。
      识别线程、翻译线程、GUI 都会打点，不串行化就会出现记录交错或丢行。
    * **订阅者在锁外调用**：订阅者可能回头再打一条（重入），锁内调用会自锁。
    * **写失败不外抛**：写/刷盘/关闭任一失败 → 记下原因、停用本会话、清空缓冲，
      调用方（识别、final、MT）完全感知不到。基准摘要据此标"证据不完整"。
    """

    def __init__(self, path: str | Path, meta: dict[str, Any] | None = None) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._fh = self.path.open("w", encoding="utf-8")
        self._buf: list[str] = []
        self._pending = 0
        self.records = 0          # 累计写入条数（含已刷盘的），`session_end` 用它
        self.error = ""           # 非空 = 本会话已停用，值就是失败原因
        self._closed = False
        self.meta = dict(meta or {})
        self.write("session", **self.meta)

    # -- 内部（调用方必须已持锁）--
    def _fail_locked(self, exc: BaseException) -> None:
        if not self.error:
            self.error = f"{type(exc).__name__}: {exc}"
        self._buf.clear()
        self._pending = 0
        try:
            self._fh.close()
        except Exception:
            pass

    def _flush_locked(self) -> None:
        if not self._buf:
            return
        try:
            self._fh.write("\n".join(self._buf) + "\n")
            self._fh.flush()
        except Exception as exc:
            self._fail_locked(exc)
            return
        self._buf.clear()
        self._pending = 0

    # -- 对外 --
    def write(self, kind: str, **fields: Any) -> None:
        rec: dict[str, Any] = {"kind": kind, "t": round(now(), 3)}
        rec.update(fields)
        try:
            line = json.dumps(rec, ensure_ascii=False, default=str)
        except Exception:
            return                      # 不可序列化的字段直接丢，不惊动调用方
        with self._lock:
            if self._closed or self.error:
                return
            self._buf.append(line)
            self._pending += 1
            self.records += 1
            if self._pending >= 64:
                self._flush_locked()
        # 锁外回调：订阅者可能再打点，锁内调用会死锁
        for fn in list(_subscribers):
            try:
                fn(rec)
            except Exception:
                pass

    def flush(self) -> None:
        with self._lock:
            if self._closed or self.error:
                return
            self._flush_locked()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if not self.error:
                end = {"kind": "session_end", "t": round(now(), 3), "records": self.records}
                try:
                    self._buf.append(json.dumps(end, ensure_ascii=False))
                    self._pending += 1
                    self._flush_locked()
                except Exception as exc:
                    self._fail_locked(exc)
            try:
                self._fh.close()
            except Exception as exc:
                if not self.error:
                    self.error = f"{type(exc).__name__}: {exc}"


def bind(path: str | Path, **meta: Any) -> Session:
    """打开一份观测文件并重置时间原点。返回的 Session 由调用方负责 close。

    订阅者在 `bind()` 之后注册（每轮重新注册），这里清空上一轮的订阅，
    防止长进程跑多轮时旧收集器还被回调。
    """
    global _session, _t0, ENABLED, _last_error
    _subscribers.clear()
    _last_error = ""
    ENABLED = True
    _t0 = time.perf_counter()
    _session = Session(path, meta)
    return _session


def close() -> None:
    """关闭会话。**不抛异常**：调用方多半在 finally 里，不该被日志问题打断。"""
    global _session, ENABLED, _last_error
    s = _session
    if s is not None:
        s.close()
        if s.error:
            _last_error = s.error
    _session = None
    ENABLED = False


def status() -> dict:
    """观测状态。`error` 非空表示证据不完整，基准摘要必须据此标注。"""
    s = _session
    return {
        "enabled": bool(ENABLED),
        "ok": not (_last_error or (s.error if s else "")),
        "error": _last_error or (s.error if s else ""),
        "records": s.records if s else 0,
    }


def subscribe(fn) -> None:
    """旁路订阅（进程内，给基准脚本用）。关闭状态下不会触发。"""
    _subscribers.append(fn)


def now() -> float:
    """相对本次观测原点的单调时间（秒）。"""
    return time.perf_counter() - _t0


def rel(perf_counter_value: float) -> float:
    """把任意 `perf_counter()` 读数换算到本次观测的时间原点。"""
    return perf_counter_value - _t0


def write(kind: str, **fields: Any) -> None:
    # 关闭状态先返回：不碰会话、不取锁（硬约束 1）
    if not ENABLED:
        return
    s = _session
    if s is None:
        return
    s.write(kind, **fields)


def note(kind: str, **fields: Any) -> None:
    """热路径用的别名：语义与 `write` 相同，关闭时立刻返回。"""
    write(kind, **fields)


def digest(text: str) -> str:
    """文本指纹：用于人工比对"这条是不是上一条"，不暴露内容。"""
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:8]


# --------------------------------------------------------------------- 时钟映射
class ClockMap:
    """音频位置 → 单调时间（以及反向）的线性映射。

    生产者每送出一块音频登记一次：`add(音频秒)`。音频位置单调递增，
    单调时间由 `perf_counter` 保证单调。映射只在相邻登记点之间插值，
    不做任何平滑——平滑会把真实的抖动抹掉，而抖动正是要测的东西。
    """

    def __init__(self) -> None:
        self._pos: list[float] = []
        self._mono: list[float] = []

    def add(self, audio_pos: float, mono: float | None = None) -> None:
        if not ENABLED:
            return
        self._pos.append(float(audio_pos))
        self._mono.append(now() if mono is None else float(mono))

    def __len__(self) -> int:
        return len(self._pos)

    def clear(self) -> None:
        """换一轮/换一个样本时重置。观测原点由 `bind()` 重置。"""
        self._pos.clear()
        self._mono.clear()

    def at(self, audio_pos: float) -> float | None:
        """音频位置 → 单调时间。早于/晚于登记范围时夹到端点。"""
        if not self._pos:
            return None
        i = bisect_left(self._pos, audio_pos)
        if i <= 0:
            return self._mono[0]
        if i >= len(self._pos):
            return self._mono[-1]
        a0, a1 = self._pos[i - 1], self._pos[i]
        if a1 <= a0:
            return self._mono[i]
        w = (audio_pos - a0) / (a1 - a0)
        return self._mono[i - 1] + w * (self._mono[i] - self._mono[i - 1])

    def audio_at(self, mono: float) -> float | None:
        """单调时间 → 音频位置（`at` 的逆）。"""
        if not self._mono:
            return None
        i = bisect_left(self._mono, mono)
        if i <= 0:
            return self._pos[0]
        if i >= len(self._mono):
            return self._pos[-1]
        m0, m1 = self._mono[i - 1], self._mono[i]
        if m1 <= m0:
            return self._pos[i]
        w = (mono - m0) / (m1 - m0)
        return self._pos[i - 1] + w * (self._pos[i] - self._pos[i - 1])

    def slope(self) -> float:
        """Δ单调时间 / Δ音频时长。≈1 = 实时；≈0 = 灌得比实时快。"""
        if len(self._pos) < 2:
            return 0.0
        da = self._pos[-1] - self._pos[0]
        dm = self._mono[-1] - self._mono[0]
        return dm / da if da > 1e-9 else 0.0

    @property
    def audio_span(self) -> float:
        if len(self._pos) < 2:
            return 0.0
        return self._pos[-1] - self._pos[0]

    @property
    def realtime(self) -> bool:
        """斜率在 [0.8, 1.25] 且样本足够，才认为这轮延迟数字可用。"""
        return len(self._pos) >= 8 and 0.8 <= self.slope() <= 1.25

    @property
    def invalid_reason(self) -> str:
        if len(self._pos) < 8:
            return "clock_too_few_samples"
        s = self.slope()
        if s < 0.8:
            return f"fast_replay(slope={s:.3f})"
        if s > 1.25:
            return f"slow_replay(slope={s:.3f})"
        return ""

    def samples(self, every: int = 1) -> list[list[float]]:
        """导出映射样本，供离线重算复用。`every` 是抽稀步长（单位：块）。"""
        step = max(1, int(every))
        return [[round(self._pos[i], 6), round(self._mono[i], 6)]
                for i in range(0, len(self._pos), step)]


#: 全局映射。基准脚本逐块 `add()`；关闭时不记录（空列表，零开销）。
clock = ClockMap()


def map_audio(samples: Sequence[Sequence[float]], audio_pos: float) -> float | None:
    """用导出的映射样本把音频位置换回单调时间。

    离线重算必须走这里，而不是"起点 + 音频秒数"的恒等假设：实时回放的
    排程抖动会让两者在长音频上差出几十毫秒，正好落在我们量的量级上。
    """
    if not samples:
        return None
    xs = [float(s[0]) for s in samples]
    ys = [float(s[1]) for s in samples]
    return float(np.interp(float(audio_pos), xs, ys))


# --------------------------------------------------------------------- 文本分析
_TAIL_PUNCT = " \t\r\n.,!?;:，。！？；：、…\"'“”‘’（）()【】[]「」『』-—~～"


def norm_key(text: str) -> str:
    """归一化用于前缀比较：压空白、去尾部标点。

    云端会在停顿处补句号、下一包又吃掉，字面 `startswith` 永远匹配不上；
    这是 `subtitle._skeleton` 同一类问题的轻量版——这里只判"有没有被改写"，
    不需要那么严格，所以只去尾部标点。
    """
    return " ".join((text or "").split()).rstrip(_TAIL_PUNCT)


def stable_index(
    series: Sequence[tuple[float, str]], min_chars: int = 6, hold_ms: float = 300.0
) -> int:
    """找"可以开始读且之后没被改写"的第一条 partial。返回下标，找不到返回 -1。

    判据（任务卡 §3.3）：
      1. 归一化后 ≥ `min_chars` 字；
      2. 其后 `hold_ms` 内的所有 partial 都以它为前缀；
      3. 至少有一个后续事件（下一条超出窗口也算——那说明稳了更久）。

    第 3 条是防"最后一条 partial 恰好够长"被误判：没有任何后续就无从证明稳定。
    """
    n = len(series)
    hold = hold_ms / 1000.0
    for i in range(n):
        t_i, s_i = series[i]
        key = norm_key(s_i)
        if len(key) < min_chars:
            continue
        stable = True
        checked = 0
        for j in range(i + 1, n):
            if series[j][0] - t_i > hold:
                break
            checked += 1
            if not norm_key(series[j][1]).startswith(key):
                stable = False
                break
        if not stable:
            continue
        if checked or i + 1 < n:
            return i
    return -1


def revision_flags(texts: Sequence[str]) -> list[bool]:
    """逐条判「是不是上一条的前缀扩展」。`R1` 前缀稳定率的原始材料。

    第一条恒 False（没有上一条可比），统计时要排除，见 `stability_rate`。
    """
    out: list[bool] = []
    prev = ""
    for t in texts:
        cur = norm_key(t)
        out.append(bool(prev) and cur.startswith(prev))
        prev = cur
    return out


def stability_rate(flags: Sequence[bool]) -> float | None:
    """`R1` = 1 − 被改写次数 / 可比次数。样本为 0 时返回 None（不评）。"""
    tail = list(flags[1:])
    if not tail:
        return None
    return 1.0 - sum(1 for ok in tail if not ok) / len(tail)


def revision_counts(flags: Sequence[bool]) -> tuple[int, int]:
    """`(被改写条数, 可比条数)`。**分母要跟着分子一起报**，否则比例会误导：
    一行只有 2 条 partial 时，"改写率 50%" 其实只代表 1 次改写。"""
    tail = list(flags[1:])
    return sum(1 for ok in tail if not ok), len(tail)


def first_readable(events: Sequence[tuple], min_chars: int = 4) -> tuple[float, str] | None:
    """首个"可读译文"：`(时刻, 'draft'|'final')`，没有返回 None。

    `events` 是 `[(t, text, kind)]`，草稿与定稿一起排序取最早——
    只盯草稿会在"草稿没上屏、直接来定稿"的引擎上把 `L4` 判成缺失，
    那量的是草稿策略，不是"观众多久看到译文"。
    """
    for t, text, kind in sorted(events, key=lambda e: e[0]):
        if len((text or "").strip()) >= min_chars:
            return float(t), str(kind)
    return None


def rev_index(finals: Sequence, rev) -> int | None:
    """在 final 序列里找 `rev` **完全相同**的那一条，返回下标；没有返回 None。

    精确配对，不做"最近的更早版本"这种近似：近似会让 `L5` 的基准落到
    另一段音频上，量出来的延迟看起来更漂亮，但对应不上任何观众看到的瞬间。
    """
    if rev is None:
        return None
    hit = None
    for i, f in enumerate(finals):
        try:
            r = f[3].get("rev")
        except Exception:
            continue
        if r == rev:
            hit = i
    return hit


def l4_applicable(born_by: str, a_on: float | None) -> bool:
    """`L4` 的**分母成员资格**：这一行有没有自己的开口。

    分母只由"能不能算"决定，不由"算出来好不好看"决定——没有译文、或译文太短，
    属于"适用但没成功"，要留在分母里当失败计数，不能一脚踢出去。
    """
    return born_by == "partial" and a_on is not None


def l4_reason(born_by: str, a_on: float | None, has_mt: bool, readable: bool) -> str:
    """`L4` 的状态：空串 = 成功观测；否则是原因码。

    分两类，**不能混**：

    * **不适用**（不进分母）：`born_by_final`（被标点切出来的行，没有自己的开口）、
      `no_onset`（拿不到开口位置）；
    * **适用但失败**（留在分母里，算失败）：`no_translation`（没有任何译文事件）、
      `no_readable`（有译文，但没有一条达到可读长度）。

    把失败当成"不适用"会把分母缩小、让 L4 看起来更好——这是指标最容易骗人的地方。
    """
    if born_by != "partial":
        return "born_by_final"
    if a_on is None:
        return "no_onset"
    if not has_mt:
        return "no_translation"
    if not readable:
        return "no_readable"
    return ""


def l4_reason_is_failure(reason: str) -> bool:
    """该原因码是否属于"适用但失败"（仍计入分母）。"""
    return reason in ("no_translation", "no_readable")


def pct(values: Sequence[float], q: float) -> float | None:
    """线性插值分位数（与任务卡 §3.4 一致）。空序列返回 None。"""
    if not values:
        return None
    return float(np.percentile(np.asarray(values, dtype=float), q, method="linear"))
