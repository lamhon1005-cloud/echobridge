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
#: 指标口径版本。2026-11-07 起：a_on 只认帧时钟；绘制按版本（rev/指纹）配对；
#: R1/R2 只作事件诊断；字幕改写率改由**实际绘制**的相邻版本统计。
#: v1.6：原文事件与绘制共享 `vid`（A→B→A 不再串到后一次绘制）；
#: 跨轮分组补 预填量 / 有效 VAD / 冷暖；调用失败与容量拒收分列（`failed` 为两者之和）。
#: v1.7：多块字幕在需要新绘制的块到齐时确认版本；P95 按生效条件指纹分池。
METRIC_VERSION = "stage1-v1.7"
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


def condition_fingerprint(conditions: dict) -> str:
    """对运行条件做规范化，JSON 落盘再读回仍得到同一个指纹。"""
    data = json.dumps(conditions, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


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
    series: Sequence[tuple[float, str]],
    min_chars: int = 6,
    hold_ms: float = 300.0,
    final_text: str | None = None,
    t_end: float | None = None,
) -> int:
    """兼容入口：只要下标，不要口径。新代码请用 `stable_point()`。"""
    return stable_point(
        series,
        min_chars=min_chars,
        hold_ms=hold_ms,
        final_text=final_text,
        t_end=t_end,
    )[0]


def stable_point(
    series: Sequence[tuple[float, str]],
    min_chars: int = 6,
    hold_ms: float = 300.0,
    final_text: str | None = None,
    t_end: float | None = None,
) -> tuple[int, str]:
    """稳定点：返回 `(下标, 口径)`，找不到返回 `(-1, "none")`。

    口径只有两种，**必须分开报**，不能混成一个"稳定"：

    * `"window"`：其后 `hold_ms` 内的所有 partial 都以它为前缀（完整观测）。
    * `"final_prefix"`：这一行在 `hold_ms` 内就结束了（`t_end - t_i < hold`），
      没有后续 partial 可看，退化为"它是同句**真** final 的前缀"。
      任务卡 §3.3 允许这个退化，但前提是 final 必须是**真 final**（占位不算）。

    为什么不能只保留 window：短句（<300ms 就说完）永远拿不到稳定点，
    指标分母被系统性地压小，等于把"短句不算"当成"短句很稳"。
    为什么不能只保留 final_prefix：长句会被"整句都是 final 前缀"轻易满足，
    稳定点被推到句尾，`L2` 看起来极快——那是拿结果反推起点。

    第 3 条（至少一个后续事件）只在 window 口径下要求；`final_prefix` 的
    证据就是 final 本身。

    **观察窗口必须真的覆盖 300ms**：只有"两条 partial 相隔 100ms、行就结束了"
    不能算 `window`——那 200ms 根本没人看过。旧实现只要"有 1 条后续事件"就放行，
    短句因此被记成"完整观测"，而它的真 final 改写了前缀也照样通过。
    """
    n = len(series)
    hold = hold_ms / 1000.0
    # 观察终点：优先用真实句尾（`t_end`）；调用方没给就退到"最后一条事件"，
    # 并把它当成这一行的结束——否则无法判断"是行结束了，还是只是暂时没新事件"。
    end = t_end if t_end is not None else (series[-1][0] if series else None)
    for i in range(n):
        t_i, s_i = series[i]
        key = norm_key(s_i)
        if len(key) < min_chars:
            continue
        stable = True
        for j in range(i + 1, n):
            dt = series[j][0] - t_i
            if dt > hold:
                break
            if not norm_key(series[j][1]).startswith(key):
                stable = False
                break
        if not stable:
            continue
        # 至少一条后续事件（任务卡 §3.3 第 3 条）：没有后续就无从证明没被改写
        if i + 1 >= n:
            continue
        # **必须真的观察满 hold**：短句两条 partial 相隔 100ms 就结束，
        # 剩下 200ms 没人看过，不能算 window。行结束（end）也计入观察时长。
        if end is None or (end - t_i) < hold:
            continue
        return i, "window"
    # 提前结束：这一行在 hold 内就结束了，用**同句真 final** 验证前缀。
    # final 必须真的以它为前缀；final 改写了前缀 → 这个候选根本不稳，不能兜底。
    if final_text and end is not None:
        ref = norm_key(final_text)
        for i in range(n):
            t_i, s_i = series[i]
            key = norm_key(s_i)
            if len(key) < min_chars:
                continue
            if (end - t_i) > hold:
                continue
            # 期间发生过改写：后续任何一条 partial 不以它为前缀，说明观众看到的
            # 文字中途被换过。真 final 后来恢复旧前缀也不能倒推"一直稳定"。
            if any(
                not norm_key(series[j][1]).startswith(key)
                for j in range(i + 1, n)
            ):
                continue
            if ref.startswith(key):
                return i, "final_prefix"
    return -1, "none"


#: 相邻两个**已显示**版本的关系。`append` 与 `reorder` 单列，
#: 不并进"改写"——否则英文右端追加一个词也会被算成改写。
DISPLAY_OPS = ("append", "reorder", "rewrite", "same")


def _display_units(text: str) -> list[str]:
    """比较单位：中文按字，英文按词。混排时只要出现汉字就按字算。"""
    if any("\u4e00" <= ch <= "\u9fff" for ch in text):
        return [ch for ch in text if not ch.isspace()]
    return text.split()


def display_op(prev: str, cur: str) -> str:
    """相邻两版显示文本的关系。

    * `same`：归一化后相同（重复绘制，不计入可比次数）；
    * `append`：新版是旧版的前缀扩展（正常出字，**不算改写**）；
    * `reorder`：字/词多重集相同、顺序不同（纯重排，单列）；
    * `rewrite`：既不是扩展也不是重排——这才是"字幕被改写"。
    """
    a, b = norm_key(prev), norm_key(cur)
    if a == b:
        return "same"
    if not a:
        return "append"
    if b.startswith(a):
        return "append"
    if sorted(_display_units(a)) == sorted(_display_units(b)):
        return "reorder"
    return "rewrite"


def paint_key(rec: dict) -> tuple[str, int]:
    """绘制记录的版本身份：`(which, v)`。现场与离线去重共用同一份。"""
    return str(rec.get("which") or ""), int(rec.get("v") or 0)


def paint_keep_earliest(slot: dict, rec: dict) -> None:
    """同一 `(which, v)` 只保留**最早**一次绘制。

    重绘（滚动/改字号）不能把显示变更的分母灌大；现场 `_route` 与离线
    `rescore.collect` 都走这一份。
    """
    key = paint_key(rec)
    old = slot.get(key)
    if old is None or float(rec.get("t") or 0) < float(old.get("t") or 0):
        slot[key] = rec


def paint_ops(paints, which: str) -> list[str]:
    """按版本号排序取绘制 `op`。

    `paints` 是 `{(which, v): rec}`（新格式）或旧产物/旧测试的列表；
    两端由 `displayed_rewrite_counts` 统一算改写/追加/重排。
    """
    if isinstance(paints, dict):
        items = sorted(
            ((int(v), rec) for (w, v), rec in paints.items() if w == which),
            key=lambda x: x[0],
        )
        return [rec.get("op") for _v, rec in items]
    items = [
        (int(rec.get("v") or 0), rec)
        for rec in (paints or [])
        if isinstance(rec, dict) and str(rec.get("which") or "") == which
    ]
    items.sort(key=lambda x: x[0])
    return [rec.get("op") for _v, rec in items]


def displayed_rewrite_counts(ops: Sequence[str]) -> dict[str, int]:
    """`(改写, 可比, 追加, 重排)`：分子分母一起报，不换算成"改写率"当结论。

    `compared` = 相邻**不同**版本之间的转换次数；重复绘制（`same`）先剔除，
    否则同一版被重绘 10 次会把分母灌大、把改写率压小。
    """
    seq = [o for o in ops if o and o != "same"]
    compared = max(0, len(seq) - 1)
    return {
        "rewrites": sum(1 for o in seq if o == "rewrite"),
        "compared": compared,
        "appends": sum(1 for o in seq if o == "append"),
        "reorders": sum(1 for o in seq if o == "reorder"),
    }


def p95_ready(n: int, rounds: int = 1, min_n: int = 20, min_rounds: int = 2) -> bool:
    """P95 是否可用来判定（任务卡 §3.4 + A 的裁定）。

    两道门槛同时满足：单组有效样本 ≥20 **且** 同条件 ≥2 轮。
    不满足时只报 P50，并标 `样本不足`——不允许拿 1–4 行算 P95 当结论。
    """
    return int(n) >= int(min_n) and int(rounds) >= int(min_rounds)


def _key_text(key) -> str:
    if isinstance(key, (tuple, list)):
        return ":".join("" if k is None else str(k) for k in key)
    return str(key)


def pool_p95(
    per_round: Sequence[Sequence[float]], min_n: int = 20, min_rounds: int = 2
) -> dict:
    """跨轮汇总 P95：只有**同口径、同条件、通过校验**的轮次才进池。

    `per_round` 每项是一轮里该指标的原始样本值；空轮不计入 `rounds`。
    判定门槛（A 的裁定）：`n ≥ min_n` **且** 实际贡献样本的轮次 ≥ `min_rounds`。
    单轮摘要不得调用它来主张"P95 可用"——那是跨轮的事。
    """
    rounds = [list(v) for v in per_round if v]
    vals = [float(x) for v in rounds for x in v]
    return {
        "n": len(vals),
        "rounds": len(rounds),
        "p50": pct(vals, 50) if vals else None,
        "p95": pct(vals, 95) if vals else None,
        "p95_usable": len(vals) >= int(min_n) and len(rounds) >= int(min_rounds),
    }


def reconcile_mt(
    submitted: Sequence,
    published: Sequence,
    superseded: Sequence,
    rejected: Sequence,
    duplicates: Sequence = (),
    dropped: Sequence = (),
    call_failed: Sequence = (),
) -> dict:
    """定稿逐条对账：按 `(run, row, rev)` 一个个核，**不是只比总数**。

    只比总数会漏掉"一条失踪 + 一条被拒收"这种互补错误——数字平了，事实没平。
    所以四个端点各自保留**键列表**（重复保留），再逐键判：

    * `missing`：已提交，但既没发布也没被取代/拒收（失踪）；
    * `duplicate`：同一键有多次结案（重复结案）；
    * `unknown`：有结案记录，却从没提交过（凭空出现，或自带译文引擎混入）；
    * `resubmitted`：同一键被提交多次（同一版本排了两条）。

    `duplicates`（同文去重）与 `dropped`（版本过期）是**正常终态**：
    它们不产生新译文，但作业确实结案了，不能算失踪。
    `call_failed`（调用异常/空输出）与 `rejected`（容量拒收）都算失败，
    但**分列统计**：前者是服务/代码问题，后者是背压问题，混在一起会误导归因。
    四类异常任一非空 → `ok=False`，满队轮不得据此验收。
    `rejected` 一律计入 `failed`：满队丢定稿是失败，不是"被取代"。
    `submitted` 为空时 `applicable=False`（自带译文引擎没有独立 MT 队列）。
    """
    from collections import Counter

    S = Counter(submitted)
    P = Counter(published)
    SP = Counter(superseded)
    RJ = Counter(rejected)
    DUP = Counter(duplicates)
    DRP = Counter(dropped)
    CF = Counter(call_failed)
    keys = set(S) | set(P) | set(SP) | set(RJ) | set(DUP) | set(DRP) | set(CF)

    missing: list = []
    duplicate: list = []
    unknown: list = []
    resubmitted: list = []
    for k in keys:
        s = S.get(k, 0)
        term = (
            P.get(k, 0) + SP.get(k, 0) + RJ.get(k, 0)
            + DUP.get(k, 0) + DRP.get(k, 0) + CF.get(k, 0)
        )
        if s and not term:
            missing.append(k)
        if term > 1:
            duplicate.append(k)
        if term and not s:
            unknown.append(k)
        if s > 1:
            resubmitted.append(k)

    def _sample(items: list) -> list[str]:
        return [_key_text(k) for k in sorted(items, key=_key_text)[:8]]

    ok = bool(S) and not (missing or duplicate or unknown or resubmitted)
    return {
        "applicable": bool(S),
        "submitted": len(S),
        "published": sum(P.values()),
        "superseded": sum(SP.values()),
        "rejected": sum(RJ.values()),
        "call_failed": sum(CF.values()),
        "duplicates": sum(DUP.values()),
        "dropped_stale": sum(DRP.values()),
        "failed": sum(RJ.values()) + sum(CF.values()),
        "missing": len(missing),
        "duplicate": len(duplicate),
        "unknown": len(unknown),
        "resubmitted": len(resubmitted),
        "unexplained": len(missing) + len(duplicate) + len(unknown) + len(resubmitted),
        "missing_sample": _sample(missing),
        "duplicate_sample": _sample(duplicate),
        "unknown_sample": _sample(unknown),
        "resubmitted_sample": _sample(resubmitted),
        "ok": ok,
    }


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

    同一 `rev` 可能既有占位 final、又有真 final：**优先真 final**——
    占位是"先顶上"的版本，它的句尾属于被切出来的那一段，不是这句话说完的位置。
    """
    if rev is None:
        return None
    hit = None
    hit_exact = None
    for i, f in enumerate(finals):
        try:
            if f[3].get("rev") != rev:
                continue
            placeholder = bool(f[3].get("placeholder"))
        except Exception:
            continue
        hit = i
        if not placeholder:
            hit_exact = i
    return hit_exact if hit_exact is not None else hit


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


#: 真定稿延迟类指标。**撤掉的行不进这三个分母**（现场与离线共用）。
DELIVERY_KEYS = ("L3_final_ms", "L3p_placeholder_ms", "L3_minus_engine_ms")


def l3_eligible(row: dict) -> bool:
    """L3 类指标的**分母成员资格**：有过 final（含占位）且没有被撤行。

    * 占位还没等到真定稿：进分母、记缺测——否则"该交付却没有"会被分母掩盖；
    * 撤行：真定稿证明这一行整行都不算数，从分母里去掉。

    现场 `bench_e2e.summarize` 与离线 `rescore` 必须调这一份，避免两条路径
    对"撤行算不算适用"各自解释。
    """
    return int(row.get("n_final") or 0) > 0 and not row.get("retracted")


def pct(values: Sequence[float], q: float) -> float | None:
    """线性插值分位数（与任务卡 §3.4 一致）。空序列返回 None。"""
    if not values:
        return None
    return float(np.percentile(np.asarray(values, dtype=float), q, method="linear"))
