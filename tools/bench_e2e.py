"""端到端基准：实时节奏回放一段音频，量「采集 → 识别 → 装行 → 翻译 → 绘制」。

为什么要新写一个
----------------
`bench_asr_only.py` 绕过 Engine（没有 VAD / 装行 / MT），`bench_pipeline.py`
满速灌入（合成钟与墙钟混算，`*_ms` 是负的）。这个脚本把两者接起来：
走完整 `Engine`，按**实时节奏**喂音频，并用 `bench.ClockMap` 建立
「音频位置 → 单调时间」映射。所有延迟都换算到**音频位置**再相减，
两个时钟域不再互相污染（口径 A）。

时间基准（口径 A / C）
--------------------
* `a_on` / `a_off` = 本行所属 VAD 段的开口/句尾**音频位置**，由引擎旁路日志
  里的帧时钟时间戳减去「音频位置 0 的单调时间」得到。不再用 `dur_s` 反推，
  也就不再和 `finalize_ms` 循环论证。
* `L1/L2/L4` 只对「首条事件是 partial」的行计算。被标点切出来的行
  （首条事件是 final）文字本来就已在上一行显示过，它的"首字延迟"没有意义。
* `L3/L5` 以该行**最后一个**段的句尾为基准；多段拼成的一行，等的就是最后一段。
* `L6` 是绘制事件（`QEvent.Paint`），**不等于屏幕光子**，单列不并入。

用法
----
    PYTHONPATH=src .venv/Scripts/python.exe tools/bench_e2e.py \
        "test video/eng-ch test.wav" --provider aliyun --lang en --dst zh --tag smoke

    # 只看文本形态、不要延迟（灌得飞快，延迟列会自动作废）
    ... --pacing fast

不变式
------
* **只读** `config.json`：配置副本落在临时目录，运行期任何 `save()` 都写副本。
* 默认不落文本；`--store-text` 才落（仅授权测试音频）。
* 不改 `Engine` 的任何行为：埋点关闭时，这个脚本与直接跑管线等价。
* 延迟只在 `ClockMap.realtime` 为真且 `dropped_frames == 0` 时输出；
  否则整轮标 `invalid_clock`，只保留文本质量统计。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import platform
import shutil
import statistics
import sys
import tempfile
import threading
import time
from dataclasses import asdict
from pathlib import Path

import numpy as np

from echobridge import bench
from echobridge import capabilities as caps
from echobridge.audio.util import load_audio
from echobridge.config import CONFIG_PATH, AppConfig
from echobridge.drain import stop_and_wait
from echobridge.engine import Engine

# L1 覆盖判定与离线复算 `tools/l1_recheck.py` 共用一份实现，避免两条路径分叉。
# 作为脚本直接跑时 tools/ 已在 sys.path；被 importlib 按绝对路径加载时补一次。
try:
    from l1_common import (
        FULL_FINALS, MTQ_CAP, coverage_verdict, round_admissible, seg_state as _seg_state_shared,
    )
    from l1_common import spans_of as _spans
except ImportError:  # pragma: no cover - 仅测试用动态加载时走这里
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from l1_common import (
        FULL_FINALS, MTQ_CAP, coverage_verdict, round_admissible, seg_state as _seg_state_shared,
    )
    from l1_common import spans_of as _spans

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "docs" / "quality" / "results"
MIN_READ_CHARS = 4          # 译文"可读"的最小长度（与字幕块最小行宽量级一致）
CLOCK_SAMPLE_MAX = 4000     # 时钟映射最多存多少个点；超出才等间隔抽稀（默认一块一点）

CSV_COLS = [
    "round", "row", "born_by", "segments", "dur_s", "a_on", "a_off",
    "L1_first_char_ms", "seg_ids", "seg_state", "l1_valid_seg",
    "L2_stable_ms", "L3_final_ms", "L3p_placeholder_ms",
    "L4_mt_first_ms", "L4_kind", "L4_applicable", "L4_failed", "L4_na_reason",
    "L5_mt_final_ms", "mt_paired",
    "L6_paint_after_partial_ms", "L6_paint_after_mt_ms", "L3_minus_engine_ms",
    "R1_prefix_stable", "R1_rewritten", "R1_compared", "R2_final_rewrites",
    "n_partial", "n_final", "n_draft_mt", "n_final_mt", "src_len", "dst_len",
    "placeholder_only", "clock_ok",
]


# --------------------------------------------------------------------- 配置
def load_isolated_config() -> tuple[AppConfig, Path]:
    """把真实配置复制到临时目录再加载。运行期一切写入都落在副本上。"""
    tmpdir = Path(tempfile.mkdtemp(prefix="eb_bench_"))
    dst = tmpdir / "config.json"
    if CONFIG_PATH.exists():
        shutil.copy2(CONFIG_PATH, dst)
    return AppConfig.load(dst), tmpdir


# --------------------------------------------------------------------- 事件收集
class Collector:
    """按行（row_id）攒事件。文本只在内存里，落盘只写长度与指纹。"""

    def __init__(self) -> None:
        self.rows: dict[int, dict] = {}
        self.clocks: dict[int, list[tuple[float, float | None]]] = {}
        #: `(which, 显示版本号) -> 该版本**最早**一次绘制记录`。
        #: 按版本去重：同一版被重绘（滚动/改字号）不能覆盖"它第一次出现"的时刻，
        #: 否则 L6 会取到更晚的绘制、把 GUI 开销算大。
        self.paints: dict[int, dict[tuple[str, int], dict]] = {}
        self.jobs: dict[int, list[dict]] = {}
        self.errors: list[str] = []
        #: 定稿逐条对账：每个端点保存 `(run, row, rev)` **键列表**（重复保留）。
        #: 只记总数会让"一条失踪 + 一条被拒收"互相抵消，账平了但事实没平。
        self.mt_ledger: dict[str, list[tuple]] = {
            "mt_submit": [], "mt_publish": [], "mt_superseded": [],
            "mt_reject": [], "mt_fail": [],
            # 正常终态：同文去重 / 版本过期；草稿失败只作诊断，不进定稿账本
            "mt_dup": [], "mt_drop_stale": [], "mt_draft_fail": [],
        }
        self.first_event_t = 0.0
        self.last_event_t = 0.0
        self.text_events = 0          # partial/final/译文条数，用来判断"引擎真的出字了"
        #: 识别器自带终译（`by=asr`）的发布台账。它没有 `mt_submit`，
        #: 不能混进外部 MT 的账本；单独记，用于来源统计与体验采样。
        self.asr_publishes: list[tuple] = []
        #: 撤行台账：行号、音频段、时刻、原因。撤掉的行不进 L3 分母；
        #: 实际绘制过的仍按绘制证据计入显示变更（见 `analyze`）。
        self.retracts: list[dict] = []
        self.retract_rows: set[int] = set()
        #: 收工后封存：迟到的 MT/事件记录不许再改账本，
        #: 否则 `col.jobs.values()` 边遍历边加键会报 dictionary changed size。
        self.frozen = False

    def _row(self, rid: int) -> dict:
        return self.rows.setdefault(
            rid,
            {
                "partial": [], "final": [], "draft": [], "mt": [], "first": "",
                #: 真实音频段号（`meta.seg`）。`segments` 只是 clocks/finals 的条数，
                #: 同一段发两次定稿会让它为 2，不能拿它判“跨段”。
                "psegs": [], "fsegs": [], "pvid": [],
            },
        )

    def __call__(self, ev) -> None:
        if self.frozen or ev.meta.get("stream_end"):
            return
        if ev.kind in ("status", "metric", "error"):
            if ev.kind == "error":
                self.errors.append(f"{ev.meta.get('scope', '')}:{ev.text}"[:120])
            return
        t = bench.rel(ev.t)
        if not self.first_event_t:
            self.first_event_t = t
        self.last_event_t = t
        g = self._row(ev.seg_id)
        if not g["first"]:
            g["first"] = ev.kind
        if ev.kind in ("partial", "final", "draft_translation", "translation"):
            self.text_events += 1
        seg = ev.meta.get("seg")
        if ev.kind == "partial":
            g["partial"].append((t, ev.text))
            # **保留位置**：缺段号也要占位，否则“首条 final 缺段号、后续有”会被
            # 当成同段匹配（A 的反例）。判有效性时按位比较。
            g["psegs"].append(seg if isinstance(seg, int) else None)
            g["pvid"].append(ev.meta.get("vid"))
            bench.note(
                "event", ev="partial", row=ev.seg_id, n=len(ev.text),
                h=bench.digest(ev.text), seg=ev.meta.get("seg"),
                vid=ev.meta.get("vid"),
            )
        elif ev.kind == "final":
            ph = bool(ev.meta.get("placeholder"))
            g["final"].append((t, ev.text, ph, ev.meta))
            g["fsegs"].append(seg if isinstance(seg, int) else None)
            bench.note(
                "event", ev="final", row=ev.seg_id, n=len(ev.text),
                h=bench.digest(ev.text), ph=ph, dur_s=ev.meta.get("dur_s"),
                fin_ms=ev.meta.get("finalize_ms"), rev=ev.meta.get("rev"),
                closed=ev.meta.get("closed"), seg=seg, vid=ev.meta.get("vid"),
            )
        elif ev.kind == "draft_translation":
            g["draft"].append((t, ev.text))
            bench.note("event", ev="draft", row=ev.seg_id, n=len(ev.text),
                       h=bench.digest(ev.text), rev=ev.meta.get("rev"))
        elif ev.kind == "translation":
            # 元组第 4 位是事件 seq：同一 rev 内 A→B→A 时，只有它能区分"这一次输出"。
            g["mt"].append((t, ev.text, ev.meta.get("rev"), ev.meta.get("seq")))
            # `seq` 必须落盘：绘制端有、事件端没有的话，离线复算就只剩
            # rev+指纹，同 rev 内 A→B→A 会串到旧绘制（实测 −900ms）。
            bench.note("event", ev="mt", row=ev.seg_id, n=len(ev.text),
                       h=bench.digest(ev.text), rev=ev.meta.get("rev"),
                       seq=ev.meta.get("seq"))
        elif ev.kind == "retract":
            # 撤行单列：行号、音频段、时刻、原因都要落盘。撤掉的行不算"该交付"，
            # 但已经画出来的那一版仍算显示变更（绘制证据在 `col.paints` 里）。
            self.retracts.append(
                {
                    "row": ev.seg_id,
                    "seg": ev.meta.get("seg"),
                    "t": t,
                    "reason": ev.meta.get("reason") or "",
                }
            )
            self.retract_rows.add(ev.seg_id)
            bench.note(
                "event", ev="retract", row=ev.seg_id, seg=ev.meta.get("seg"),
                reason=ev.meta.get("reason") or "", t=round(t, 3),
            )
        elif ev.kind == "sealed":
            bench.note("event", ev="sealed", row=ev.seg_id, n=len(ev.text))


def _route(rec: dict, col: Collector) -> None:
    """旁路记录（paint / mt / seg_clock）不走事件流，单独归位。"""
    if col.frozen:
        return
    kind = rec.get("kind")
    rid = rec.get("row")
    if kind == "paint":
        slot = col.paints.setdefault(rid, {})
        # 同版本重绘只留最早一次（与离线 `rescore.collect` 共用一份规则）
        bench.paint_keep_earliest(slot, rec)
    elif kind in col.mt_ledger:
        col.mt_ledger[kind].append(
            (rec.get("run"), rec.get("row"), rec.get("rev"))
        )
    elif kind == "asr_publish":
        # 自带终译单独记账：没有 submit，不参与外部 MT 对账。
        col.asr_publishes.append(
            (rec.get("run"), rec.get("row"), rec.get("rev"))
        )
    elif kind == "mt":
        col.jobs.setdefault(rid, []).append(rec)
    elif kind == "seg_clock":
        on = rec.get("t_onset")
        off = rec.get("t_end")
        col.clocks.setdefault(rid, []).append(
            (bench.rel(on) if on else None, bench.rel(off) if off else None)
        )


# --------------------------------------------------------------------- 回放
class AudioPos:
    """当前回放到的音频位置（秒）。压力替身与采样器都读它。

    不能用 `bench.now()`：那是墙钟相对量；压力窗要按**音频时间**定义，
    否则实时/快放两种节奏下窗口落点不同，压力不可复现。
    """

    __slots__ = ("pos",)

    def __init__(self) -> None:
        self.pos = 0.0


class StubMt:
    """确定性翻译替身：常态 `fast_ms`；压力窗内**阻塞到窗尾**再返回。

    为什么按窗阻塞而不是按请求序号加延迟：120s 素材约 0.37 条/s（间隔 2.7s），
    单条延迟要 >2.7s 才可能积压，爬到 12 条得等几十秒；按音频窗直接压住，
    积压条数与窗口长度一一对应，且与调度快慢无关。
    """

    name = "stub"
    supports_context = False
    glossary_mode = "none"

    def __init__(
        self,
        pos: AudioPos,
        fast_ms: float = 300.0,
        block: tuple[float | None, float | None] = (None, None),
        stop: threading.Event | None = None,
    ) -> None:
        self._pos = pos
        self._fast_ms = max(0.0, float(fast_ms))
        self._from, self._until = block
        self._stop = stop or threading.Event()
        self.calls = 0

    def warmup(self) -> None:
        pass

    def translate(self, text, context=None, *, terms=None) -> str:
        self.calls += 1
        if self._from is not None and self._until is not None:
            if self._from <= self._pos.pos < self._until:
                # 窗内：压住不返回，直到音频走过窗尾（或停止）
                while self._pos.pos < self._until and not self._stop.is_set():
                    time.sleep(0.02)
        if self._fast_ms:
            time.sleep(self._fast_ms / 1000.0)
        return "T:" + text


class PendingSampler(threading.Thread):
    """按固定间隔采样队列占用，用来证明「满队」与 L1 测量确实重叠。"""

    def __init__(self, eng: Engine, pos: AudioPos, stop: threading.Event, interval: float = 0.2) -> None:
        super().__init__(name="pending-sampler", daemon=True)
        self._eng = eng
        self._pos = pos
        self._stop = stop
        self._interval = interval
        self.samples: list[dict] = []

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                qsize = self._eng._mtq.qsize()
                pend = self._eng.pending
            except Exception:
                break
            self.samples.append(
                {
                    "audio_pos": round(self._pos.pos, 3),
                    "mtq": qsize,
                    "queued": pend.get("queued", 0),
                    "queued_finals": pend.get("queued_finals", 0),
                    "inflight": pend.get("inflight", 0),
                }
            )
            time.sleep(self._interval)


def _parse_window(text: str) -> tuple[float | None, float | None]:
    """`\"15-55\"` → (15.0, 55.0)；空串 → (None, None)。"""
    raw = (text or "").strip()
    if not raw:
        return (None, None)
    try:
        a, b = raw.split("-", 1)
        return (float(a), float(b))
    except Exception as e:
        raise SystemExit(f"--stub-block 需要形如 15-55 的音频秒区间：{e}")


def feed(eng: Engine, audio: np.ndarray, sr: int, block: int, pacing: str, pos: AudioPos | None = None) -> int:
    """按块喂音频。`realtime` 用绝对时刻排程，避免累积漂移。

    返回**推进了多少块**——合成钟每块前进一个 `block_ms`，最后一小块也一样，
    所以"块数 × block_ms"才是合成钟真正走过的时长，不等于音频时长。
    """
    t0 = time.perf_counter()
    blocks = 0
    for k in range(0, audio.size, block):
        if pacing == "realtime":
            dt = t0 + (k + block) / sr - time.perf_counter()
            if dt > 0:
                time.sleep(dt)
        bench.clock.add(k / sr)
        if pos is not None:
            pos.pos = k / sr
        eng.push(audio[k : k + block])
        blocks += 1
    return blocks


def wait_quiet(eng: Engine, col: Collector, quiet_s: float, max_s: float) -> None:
    """等队列排空 + 事件静默。最后一句要靠 `_maybe_end_on_gap` 才会落。

    静默阈值必须大于 VAD 的静音判定（最长 1.05s × 1.3），否则会在引擎还没收口时
    就 `stop()`，最后一句只剩下 partial。

    **不能只等静默**：快放模式下音频几毫秒灌完，云端还没回第一个字，
    "静默 3 秒"已经满足——于是拿着空结果收工。必须等到至少有一条文本事件，
    或者等满 `max_s`。
    """
    deadline = time.perf_counter() + max_s
    while time.perf_counter() < deadline:
        drained = eng._q.qsize() == 0
        quiet = (bench.now() - col.last_event_t) if col.last_event_t else 0.0
        if drained and col.text_events > 0 and quiet >= quiet_s:
            return
        time.sleep(0.05)


# --------------------------------------------------------------------- 分析
def _lag(t: float | None, base: float | None) -> float | None:
    if t is None or base is None:
        return None
    return round((t - base) * 1000, 1)


def _file_sha1(path: Path) -> str:
    """素材指纹：同名的两个 WAV 不一定是同一段音频，跨轮汇总只认指纹。"""
    h = hashlib.sha1()
    try:
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()[:16]


def _paint_records(raw) -> list[dict]:
    """把绘制记录归一成 dict 列表。

    新格式是 `{(which, v): rec}`；旧产物/旧测试给的是 `[(t, which)]`。
    旧格式没有版本身份，**一律按"配不上"处理**（`_paint_for` 返回 None），
    不能因为"它也是 src 的绘制"就拿来顶替——那正是要修掉的近似。
    """
    if not raw:
        return []
    if isinstance(raw, dict):
        return [r for r in raw.values() if isinstance(r, dict)]
    out: list[dict] = []
    for item in raw:
        if isinstance(item, dict):
            out.append(item)
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            out.append({"t": item[0], "which": item[1], "v": 0})
    return out


def _paint_for(
    paints: list[dict],
    which: str,
    *,
    rev: int | None = None,
    seq: int | None = None,
    vid: int | None = None,
    digest: str | None = None,
    kind: str | None = None,
) -> dict | None:
    """找**同一次输出**的绘制记录；配不上返回 None。

    `rev` + 文本指纹 `h` 一起认版：`rev` 定"翻的哪一版原文"，`h` 定"这一次输出"——
    同一 `rev` 被重译两次时，只有 `rev` 会配到前一次的输出。
    `kind` 分开同一 rev 的草稿与定稿：两者文本可能一字不差，只有类型能区分。
    **只在 rev 内匹配，绝不跨 rev 回退**：两版终译同文时，指纹会命中上一版绘制，
    L6 会变成"旧绘制 − 新译文"的负数（实测 −900ms）。
    **不做"时间上最近"的近似**：那会把 L6 配到下一版文字上。
    """
    cand = [p for p in paints if p.get("which") == which]
    if kind is not None:
        cand = [p for p in cand if p.get("tkind") == kind]
    if vid is not None:
        # 原文"第几次输出"：A→B→A 时首条 partial（vid=1）不能配到第三次
        # 的绘制（vid=3）。缺 vid 的旧记录同样记缺测。
        hit = [p for p in cand if p.get("vid") == vid]
        return min(hit, key=lambda p: float(p["t"])) if hit else None
    if rev is not None:
        # **同一次输出**：rev + seq + 文本指纹三者都要对上。
        # 任一端缺 `seq` → 无法证明是同一次输出，记缺测；绝不退回 rev+指纹：
        # 同 rev 内 A→B→A 时，第三次会命中第一次的绘制（实测 −1900ms）。
        if seq is None:
            return None
        hit = [
            p for p in cand
            if p.get("rev") == rev
            and p.get("seq") == seq
            and (digest is None or p.get("h") == digest)
        ]
        return min(hit, key=lambda p: float(p["t"])) if hit else None
    if digest:
        hit = [p for p in cand if p.get("h") == digest]
        if hit:
            return min(hit, key=lambda p: float(p["t"]))
    return None


def analyze(
    col: Collector, round_id: int, clock_ok: bool, frame_zero: float | None = None
) -> list[dict]:
    """把事件序列折成"每行一条"的指标。所有延迟都从音频位置换算。

    `frame_zero` 是本轮的**合成钟原点**（与日志里 `feed_done.frame_zero` 同一个数，
    这里是相对口径）。离线重算已经改用它恢复音频坐标，现场必须用同一个来源：
    `ClockMap.at(0.0)` 是"第一次登记映射"的时刻，与"第一次 push"之间有一段间隔，
    两者不保证相同。旧产物没有 `frame_zero` 时才退回 `ClockMap`。
    """
    origin = frame_zero if frame_zero is not None else bench.clock.at(0.0)
    out: list[dict] = []

    for rid, g in sorted(col.rows.items()):
        partials, finals = g["partial"], g["final"]
        if not partials and not finals:
            continue
        retracted = rid in getattr(col, "retract_rows", set())
        # 译文元组统一成 4 位（t, text, rev, seq）。旧产物/旧测试只给 3 位，
        # 缺的 seq 记 None——老记录不能参与"同一次输出"配对，只能记缺测。
        mt_items = [
            tuple(it) if len(it) >= 4 else (tuple(it) + (None,))
            for it in g["mt"]
        ]

        clocks = col.clocks.get(rid, [])
        # 真实音频段：partial/final 的 `meta.seg`。**不改 clocks**——L3/L5 还要按
        # final 与时钟逐条配对；`segments=len(clocks)` 只表示“定稿/时钟条数”，
        # 同一段发两次定稿也会变成 2，不能拿来判跨段（A 的反例）。
        psegs, fsegs = g.get("psegs", []), g.get("fsegs", [])
        seg_ids = sorted({x for x in (psegs + fsegs) if isinstance(x, int)})
        seg_state = _seg_state(psegs, fsegs)
        l1_valid_seg = seg_state == "single"
        # `clocks` 与"真正发出去的 final 事件"一一对应（被 Line 拒掉的 final
        # 不会走到埋点那一步），所以**按 final 的下标配对**。
        # 不能一律取 `[-1]`，也不能按"最后一条真 final"的时间去配"最后一条
        # final（可能是下一段的占位）"的句尾：那会把基准挪到另一段音频上。
        exact_idx = [i for i, f in enumerate(finals) if not f[2]]
        ph_idx = [i for i, f in enumerate(finals) if f[2]]
        i_fin = exact_idx[-1] if exact_idx else None
        i_ph = ph_idx[0] if ph_idx else None

        def _off(i: int | None) -> float | None:
            if i is None or origin is None or i >= len(clocks):
                return None
            return _audio_pos(clocks[i][1], origin)

        # L3 只认**这一条真 final 自己**的句尾；L3p 只认它自己的。
        a_off_fin = _off(i_fin)
        a_off_ph = _off(i_ph)
        # 行级参考（不是任何延迟指标的基准）
        a_off_last = _off(len(finals) - 1) if finals else None
        a_on = _audio_pos(clocks[0][0], origin) if clocks else None

        meta_last = finals[i_fin][3] if i_fin is not None else {}
        dur_s = float(meta_last.get("dur_s") or 0.0)

        # 首字/稳定：只对"首条事件是 partial"的行成立
        born_by = g["first"] or "?"
        measurable = born_by == "partial" and a_on is not None
        t_p1 = partials[0][0] if partials else None
        # 稳定点必须报**口径**：完整观察满 300ms（window）还是短句提前结束、
        # 退化为"同句真 final 的前缀"（final_prefix）。混成一个数会把
        # 短句分母压小、长句稳定点被推到句尾。
        # `col.clocks` 存的**已经是相对时间**（`_route` 里做过 `bench.rel`），
        # 这里不能再 `rel` 一次：二次换算会整体偏掉一个原点，短句判定全错。
        t_row_end = float(clocks[-1][1]) if (clocks and clocks[-1][1]) else None
        ref_final = finals[i_fin][1] if i_fin is not None else None
        idx, stable_kind = bench.stable_point(
            partials, final_text=ref_final, t_end=t_row_end
        )
        t_stable = partials[idx][0] if idx >= 0 else None
        # `L4` = 首个"可读译文"上屏：草稿和定稿一起看。只认草稿的话，
        # "草稿没上屏、直接来定稿"的引擎会被判成缺失——那量的是草稿策略，
        # 不是观众多久看到译文。
        read = bench.first_readable(
            [(t, txt, "draft") for t, txt in g["draft"]]
            + [(t, txt, "final") for t, txt, _r, _s in mt_items],
            MIN_READ_CHARS,
        )
        # `L4` 的适用条件独立判定（实现在 `bench.l4_reason`，离线重算复用同一份）。
        # 分母只看"有没有自己的开口"；没有译文、译文太短是**适用但失败**，留在分母里。
        has_mt = bool(g["draft"] or mt_items)
        l4_app = bench.l4_applicable(born_by, a_on)
        l4_reason = bench.l4_reason(born_by, a_on, has_mt, read is not None)
        l4_ok = l4_app and l4_reason == ""

        mono_on = bench.clock.at(a_on) if measurable else None
        # L3 与 L3p 各自用自己的句尾：真 final 的时间绝不去减占位那一段的终点。
        mono_off_fin = bench.clock.at(a_off_fin) if a_off_fin is not None else None
        mono_off_ph = bench.clock.at(a_off_ph) if a_off_ph is not None else None
        # `L5` 用**精确 rev 配对**：译文事件带的 rev 就是它翻的那一版原文。
        # 配不上就记 None，不用"最近的更早版本"顶替——那会把基准挪到另一段音频上。
        mt_last = mt_items[-1] if mt_items else None
        i_pair = bench.rev_index(finals, mt_last[2]) if mt_last else None
        paired = i_pair is not None and i_pair < len(clocks)
        a_off_mt = _audio_pos(clocks[i_pair][1], origin) if paired else None
        mono_off_mt = bench.clock.at(a_off_mt) if a_off_mt is not None else None

        t_fin = finals[i_fin][0] if i_fin is not None else None
        t_ph = finals[i_ph][0] if i_ph is not None else None
        t_mt_final = mt_items[-1][0] if mt_items else None

        # ---- 绘制配对：按**版本**，不按"时间上最近的一次 Paint" ----------
        # 旧写法 `p[0] >= t_p1` 取的是"首字之后第一次重绘"，那可能已经是第三版
        # 文字了：L6 于是变成"某个更晚版本的绘制时刻 − 首字时刻"，方向和量级都错。
        # 这里只认 `h`（全文指纹）或 `rev` 完全相同的绘制；配不上就留空并计数，
        # **不做时间近似**。
        paint_list = sorted(_paint_records(col.paints.get(rid)), key=lambda p: float(p["t"]))
        # 原文按**同一次输出**的 vid 配：指纹在 A→B→A 里会重复，不能当身份。
        first_vid = None
        if partials and g.get("pvid"):
            first_vid = g["pvid"][0]
        p_src = _paint_for(paint_list, "src", vid=first_vid)
        mt_rev = mt_items[-1][2] if mt_items else None
        mt_seq = mt_items[-1][3] if mt_items else None
        p_dst = _paint_for(
            paint_list, "dst",
            rev=mt_rev,
            seq=mt_seq,
            # 同一 rev 也可能被重译两次：指纹用来认"同一次输出"。
            digest=bench.digest(mt_items[-1][1]) if mt_items else None,
            # 同一 rev 的草稿绘制不能配给终译：草稿先上屏，时间更早，
            # 会把 L6 算小、看起来"译文很快"。
            kind="final",
        )

        # 首个可读译文对应的原文版本：只有定稿带 `rev`，草稿拿不到，
        # 拿不到就不算 L4 的句尾基准（记 `draft_no_rev`），不拿别的时间顶替。
        read_rev = None
        if read is not None and read[1] == "final":
            for _t, _txt, _r, _s in mt_items:
                if abs(_t - read[0]) < 1e-9:
                    read_rev = _r
                    break
        i_read = bench.rev_index(finals, read_rev) if read_rev is not None else None
        a_off_read = (
            _audio_pos(clocks[i_read][1], origin)
            if (i_read is not None and i_read < len(clocks)) else None
        )
        mono_off_read = bench.clock.at(a_off_read) if a_off_read is not None else None
        t_fin_read = (
            finals[i_read][0]
            if (i_read is not None and i_read < len(finals)) else None
        )

        # ---- 显示版本改写率：只认实际画出来的相邻版本 -------------------
        # `R1/R2` 数的是**事件**：同一版被重绘、或被 UI 挡掉的迟到草稿都会混进去。
        # 这里用的是绘制探针回传的 `op`（append/reorder/rewrite），逐行按版本号排序，
        # 才是"观众看到的字被改了几次"。
        # `R1/R2` 数的是**事件**：同一版被重绘、或被 UI 挡掉的迟到草稿都会混进去。
        # 这里用的是绘制探针回传的 `op`（append/reorder/rewrite），逐行按版本号排序，
        # 才是"观众看到的字被改了几次"。去重与取 op 都走 `bench` 的共用实现。
        src_ops = bench.paint_ops(col.paints.get(rid), "src")
        dst_ops = bench.paint_ops(col.paints.get(rid), "dst")
        disp_src = bench.displayed_rewrite_counts(src_ops)
        disp_dst = bench.displayed_rewrite_counts(dst_ops)

        ftxt_exact = [f[1] for f in finals if not f[2]]
        r2_flags = bench.revision_flags(ftxt_exact)

        row = {
            "round": round_id,
            "row": rid,
            "born_by": born_by,
            "segments": len(clocks),
            "seg_ids": len(seg_ids),
            "seg_state": seg_state,
            "l1_valid_seg": l1_valid_seg,
            "dur_s": round(dur_s, 2),
            "a_on": round(a_on, 3) if a_on is not None else None,
            "a_off": round(a_off_last, 3) if a_off_last is not None else None,
            "L1_first_char_ms": _lag(t_p1, mono_on),
            "L2_stable_ms": _lag(t_stable, mono_on),
            "L3_final_ms": _lag(t_fin, mono_off_fin),
            # 占位用自己的句尾：占位属于被切出来的那一段，不是这句话说完的位置。
            "L3p_placeholder_ms": _lag(t_ph, mono_off_ph),
            "L4_mt_first_ms": _lag(read[0] if (l4_ok and read) else None, mono_on),
            "L4_kind": read[1] if (l4_ok and read) else None,
            "L4_applicable": l4_app,
            "L4_failed": bool(l4_app and not l4_ok),
            "L4_na_reason": l4_reason,
            "L5_mt_final_ms": _lag(t_mt_final, mono_off_mt),
            "mt_paired": bool(paired),
            # 与 L3 **同基准**的译文延迟：基准是这个译文对应版本的句尾，
            # 不再拿"开口"的 L4 去减"句尾"的 L3（两个基准不同，差值无意义）。
            "L4_off_ms": _lag(read[0] if (l4_ok and read) else None, mono_off_read),
            "L4_off_reason": (
                "" if (l4_ok and read and mono_off_read is not None)
                else ("draft_no_rev" if (l4_ok and read) else l4_reason)
            ),
            # 同一 rev 上「译文可读 − final 到达」= MT 排队 + 调用，可直接与
            # `mt.wait_p50/call_p50` 对账；不需要再靠 L4−L3 猜。
            "mt_lag_same_rev_ms": _lag(read[0] if (l4_ok and read) else None, t_fin_read),
            "L6_paint_after_partial_ms": _lag(p_src["t"] if p_src else None, t_p1),
            "L6_paint_after_mt_ms": _lag(p_dst["t"] if p_dst else None, t_mt_final),
            "paint_src_paired": bool(p_src),
            "paint_dst_paired": bool(p_dst),
            "L3_minus_engine_ms": (
                round(_lag(t_fin, mono_off_fin) - float(meta_last.get("finalize_ms") or 0.0), 1)
                if (t_fin is not None and mono_off_fin is not None) else None
            ),
            "R1_prefix_stable": (
                round(bench.stability_rate(bench.revision_flags([p[1] for p in partials])), 3)
                if len(partials) > 1 else None
            ),
            "R1_rewritten": bench.revision_counts(bench.revision_flags([p[1] for p in partials]))[0]
            if len(partials) > 1 else None,
            "R1_compared": bench.revision_counts(bench.revision_flags([p[1] for p in partials]))[1]
            if len(partials) > 1 else None,
            "R2_final_rewrites": sum(1 for ok in r2_flags[1:] if not ok) if len(ftxt_exact) > 1 else None,
            # 占位 final 不是"改写过的新版本"，它只是先顶上的同一句；旧口径把它
            # 算进 R2，等于把"先占位后定稿"这一正常流程记成改写。
            "R2_placeholder_excluded": len(finals) - len(ftxt_exact),
            "stable_kind": stable_kind,
            # 显示版本改写：分子分母一起报；`append` 是正常出字，`reorder` 是纯重排。
            "display_src_rewrites": disp_src["rewrites"],
            "display_src_compared": disp_src["compared"],
            "display_src_appends": disp_src["appends"],
            "display_src_reorders": disp_src["reorders"],
            "display_dst_rewrites": disp_dst["rewrites"],
            "display_dst_compared": disp_dst["compared"],
            "display_dst_appends": disp_dst["appends"],
            "display_dst_reorders": disp_dst["reorders"],
            # 缺少绘制采样证据：显示变更记 0 不能当成"没改过"，要显式标缺测。
            # 现场与离线（`rescore`）用同一组字段名与判定。
            "display_src_seen": any(q.get("which") == "src" for q in paint_list),
            "display_dst_seen": any(q.get("which") == "dst" for q in paint_list),
            "display_missing": not paint_list,
            "n_partial": len(partials),
            "n_final": len(finals),
            "n_draft_mt": len(g["draft"]),
            "n_final_mt": len(mt_items),
            "src_len": (
                len(finals[i_fin][1]) if i_fin is not None
                else (len(finals[i_ph][1]) if i_ph is not None else 0)
            ),
            "dst_len": len(mt_items[-1][1]) if mt_items else 0,
            # 这一行只有占位、没有真 final（被标点切出来的行常见）
            "placeholder_only": i_fin is None and i_ph is not None,
            # 撤行：真定稿证明整行只是本段的错误预览。**不从 rows 里删**——
            # 已经画出来的版本仍要计入显示变更（display_* 直接求和），
            # 只从 L3 类延迟的分母里剔除（见 `bench.l3_eligible`）。
            "retracted": retracted,
            "retract_drawn": bool(retracted and col.paints.get(rid)),
            "clock_ok": clock_ok,
        }
        out.append(row)
        bench.note("row", **{k: v for k, v in row.items() if k != "round"})
    return out


def _audio_pos(frame_t: float | None, origin: float | None) -> float | None:
    """帧时钟时间戳 → 音频位置。`origin` 是音频位置 0 的单调时间。"""
    if frame_t is None or origin is None:
        return None
    return max(0.0, frame_t - origin)


def summarize(
    rows: list[dict],
    clock_ok: bool,
    reason: str,
    col: Collector,
    dropped_frames: int,
    lag_max_ms: float,
    rounds: int = 1,
) -> dict:
    keys = [
        "L1_first_char_ms", "L2_stable_ms", "L3_final_ms", "L3p_placeholder_ms",
        "L4_mt_first_ms", "L4_off_ms", "L5_mt_final_ms", "mt_lag_same_rev_ms",
        "L6_paint_after_partial_ms", "L6_paint_after_mt_ms",
        "L3_minus_engine_ms",
        "R1_prefix_stable", "R2_final_rewrites",
    ]
    # 每个指标的分母要写清楚：不是"所有行"，而是"这条指标定义上适用的行"。
    # 否则 n=1 的 P95 会被当成全量结论，或者 L1 拿"被切出来的行"凑数。
    elig = {
        "L1_first_char_ms": sum(1 for r in rows if r["born_by"] == "partial"),
        "L2_stable_ms": sum(1 for r in rows if r["born_by"] == "partial"),
        # L3 类分母走共用判据：占位未定稿仍算"该交付"（记缺测），
        # 撤掉的行整行不算数（见 `bench.l3_eligible`）。
        "L3_final_ms": sum(1 for r in rows if bench.l3_eligible(r)),
        "L3p_placeholder_ms": sum(1 for r in rows if bench.l3_eligible(r)),
        "L4_mt_first_ms": sum(1 for r in rows if r["L4_applicable"]),
        "L4_off_ms": sum(1 for r in rows if r["L4_applicable"]),
        "L5_mt_final_ms": sum(1 for r in rows if r["n_final_mt"] > 0),
        "mt_lag_same_rev_ms": sum(1 for r in rows if r["L4_applicable"]),
        "R1_prefix_stable": sum(1 for r in rows if r["n_partial"] > 1),
        "R2_final_rewrites": sum(1 for r in rows if r["n_final"] > 1),
        "L6_paint_after_partial_ms": sum(1 for r in rows if r["n_partial"] > 0),
        "L6_paint_after_mt_ms": sum(1 for r in rows if r["n_final_mt"] > 0),
        "L3_minus_engine_ms": sum(1 for r in rows if bench.l3_eligible(r)),
    }
    metrics: dict[str, dict] = {}
    for k in keys:
        # 撤行不进 L3 类延迟的**值**集合：分母已经剔除，分子也必须剔除，
        # 否则会出现 n > eligible 的假账。
        vals = [
            r[k] for r in rows
            if r.get(k) is not None
            and not (k in bench.DELIVERY_KEYS and r.get("retracted"))
        ]
        if not vals:
            if k in elig and elig[k]:
                metrics[k] = {"n": 0, "eligible": elig[k], "failed": elig[k], "p50": None}
            continue
        # P95 要过两道门槛才可用（A 的裁定）：单组有效样本 ≥20、同条件 ≥2 轮。
        # 不满足时照样给 p50 供描述，但 `p95_usable=false`，报告不得据此判定。
        metrics[k] = {
            "n": len(vals),
            "eligible": elig.get(k, len(vals)),
            "p50": round(bench.pct(vals, 50), 1),
            "p90": round(bench.pct(vals, 90), 1),
            "p95": round(bench.pct(vals, 95), 1),
            "max": round(max(vals), 1),
            "mean": round(statistics.fmean(vals), 1),
            # 单轮永远不判定 P95：即使填满 20 行，也只有一轮的样本。
            # 判定发生在跨轮汇总（`bench.pool_p95`），要求 ≥2 个实际贡献的
            # 有效轮次。这里保留 `p95` 数值仅供描述。
            "p95_usable": False,
            "p95_basis": "per_round",
        }
    # L4 的"适用但失败"必须显式：分母 − 成功观测 = 失败行数
    if "L4_mt_first_ms" in metrics:
        m = metrics["L4_mt_first_ms"]
        m["failed"] = m["eligible"] - m["n"]

    # 比率类指标同时报分子/分母：一行只有 2 条 partial 时，"改写率 50%"
    # 只代表 1 次改写，单看比例会严重误导。
    rw = sum(r["R1_rewritten"] or 0 for r in rows)
    cmp_ = sum(r["R1_compared"] or 0 for r in rows)
    if "R1_prefix_stable" in metrics:
        metrics["R1_prefix_stable"]["rewritten"] = rw
        metrics["R1_prefix_stable"]["compared"] = cmp_

    jobs = [j for lst in col.jobs.values() for j in lst]
    waits = [j["wait_ms"] for j in jobs if j.get("wait_ms") is not None]
    calls = [j["call_ms"] for j in jobs if j.get("call_ms") is not None]
    mt = {
        "jobs": len(jobs),
        "drafts": sum(1 for j in jobs if j.get("draft")),
        "errors": sum(1 for j in jobs if not j.get("ok")),
        "wait_p50": round(bench.pct(waits, 50), 1) if waits else None,
        "wait_p95": round(bench.pct(waits, 95), 1) if waits else None,
        "call_p50": round(bench.pct(calls, 50), 1) if calls else None,
        "call_p95": round(bench.pct(calls, 95), 1) if calls else None,
        # 满队验收的硬条件：按 `(run,row,rev)` 逐条对账，不看总数。
        # `rejected` 计入失败；`missing/duplicate/unknown/resubmitted` 任一非空即阻断。
        # 失败 = 队列拒收 + 调用失败（异常/空输出/空文本）。
        # 两者都必须算终态，否则"抛异常"会被对账当成失踪。
        "reconcile": bench.reconcile_mt(
            col.mt_ledger["mt_submit"],
            col.mt_ledger["mt_publish"],
            col.mt_ledger["mt_superseded"],
            col.mt_ledger["mt_reject"],
            duplicates=col.mt_ledger["mt_dup"],
            dropped=col.mt_ledger["mt_drop_stale"],
            # 调用失败与容量拒收分开报：`failed` 仍是两者之和。
            call_failed=col.mt_ledger["mt_fail"],
        ),
        # 草稿失败单列：它没有 submit，混进定稿账本会变成"未知结案"。
        "draft_failures": len(col.mt_ledger["mt_draft_fail"]),
        # 译文来源各记各的：外部 MT 与识别器自带终译不能混在一个账本里。
        "translation_sources": {
            "mt": len(col.mt_ledger["mt_publish"]),
            "asr": len(col.asr_publishes),
        },
    }

    def _pool(field_r: str, field_c: str) -> dict:
        rew = sum(int(r.get(field_r) or 0) for r in rows)
        cmp_ = sum(int(r.get(field_c) or 0) for r in rows)
        return {"rewrites": rew, "compared": cmp_}

    display = {
        "src": {
            **_pool("display_src_rewrites", "display_src_compared"),
            "appends": sum(int(r.get("display_src_appends") or 0) for r in rows),
            "reorders": sum(int(r.get("display_src_reorders") or 0) for r in rows),
            "rows_with_compared": sum(1 for r in rows if (r.get("display_src_compared") or 0) > 0),
        },
        "dst": {
            **_pool("display_dst_rewrites", "display_dst_compared"),
            "appends": sum(int(r.get("display_dst_appends") or 0) for r in rows),
            "reorders": sum(int(r.get("display_dst_reorders") or 0) for r in rows),
            "rows_with_compared": sum(1 for r in rows if (r.get("display_dst_compared") or 0) > 0),
        },
    }

    # 覆盖账：每个指标"应测（eligible）/ 有效（n）/ 缺测（failed）"必须一起报。
    # 缺测不是"不适用"——把两者混在一起，等于用分母掩盖失败。
    coverage = {
        k: {
            "eligible": v.get("eligible", 0),
            "valid": v.get("n", 0),
            "missing": max(0, int(v.get("eligible", 0)) - int(v.get("n", 0))),
        }
        for k, v in metrics.items()
    }
    coverage["L4_off_ms"] = coverage.get("L4_off_ms", {"eligible": 0, "valid": 0, "missing": 0})
    coverage["L4_off_ms"]["missing_reasons"] = {
        k: sum(1 for r in rows if r.get("L4_off_reason") == k)
        for k in ("draft_no_rev", "no_translation", "no_readable")
        if any(r.get("L4_off_reason") == k for r in rows)
    }

    return {
        "rows": len(rows),
        # 本轮口径：绘制按版本配对、a_on 只认帧时钟；旧产物是 stage1-v1.0，
        # 不能与新口径混在同一张表里比较（字段同名、含义已变）。
        "metric_version": bench.METRIC_VERSION,
        "a_on_source": "vad_frame",
        # 三条时间线必须分开报：引擎事件 → 对应版本的绘制 → 屏幕可见。
        # 本工具只到"绘制事件"；屏幕光子/录屏可见需要外部录屏，未测。
        "visible_time_source": "paint_event",
        "visible_time_measured": False,
        "capture_mode": "replay" if col.clocks else "unknown",
        "cold_start": rounds <= 1,
        "rounds_seen": rounds,
        "valid_rounds": rounds,
        "rows_measurable": sum(1 for r in rows if r["L1_first_char_ms"] is not None),
        "rows_born_by_final": sum(1 for r in rows if r["born_by"] != "partial"),
        "rows_with_draft_shown": sum(1 for r in rows if r["n_draft_mt"] > 0),
        "rows_with_final_mt_shown": sum(1 for r in rows if r["n_final_mt"] > 0),
        "rows_mt_unpaired": sum(1 for r in rows if r["n_final_mt"] > 0 and not r["mt_paired"]),
        # 绘制配对失败要显式计数：配对失败 ≠ 没有绘制，两种情况的含义完全不同。
        "rows_paint_src_unpaired": sum(
            1 for r in rows if r["n_partial"] > 0 and not r.get("paint_src_paired")
        ),
        "rows_paint_dst_unpaired": sum(
            1 for r in rows if r["n_final_mt"] > 0 and not r.get("paint_dst_paired")
        ),
        "stable_kinds": {
            k: sum(1 for r in rows if r.get("stable_kind") == k)
            for k in ("window", "final_prefix", "none")
        },
        # L4 的两类"没数"要分开：不适用（不进分母） vs 适用但失败（留在分母）
        "l4_not_applicable": {
            k: sum(1 for r in rows if r.get("L4_na_reason") == k)
            for k in ("born_by_final", "no_onset")
        },
        "l4_failed": {
            k: sum(1 for r in rows if r.get("L4_na_reason") == k)
            for k in ("no_translation", "no_readable")
        },
        "placeholder_only": sum(1 for r in rows if r["placeholder_only"]),
        # 撤行单列：行数、实际绘制过的行数、原因分布。不从 `display` 里扣除——
        # 已经画出来的版本（含被撤行）就是要计的真实显示变更。
        "rows_retracted": sum(1 for r in rows if r.get("retracted")),
        "retract_drawn": sum(1 for r in rows if r.get("retract_drawn")),
        # 没有绘制采样的行：显示变更记 0 是"缺测"，不是"没改"。
        "rows_display_missing": sum(1 for r in rows if r.get("display_missing")),
        "retract": {
            "n": len({r["row"] for r in col.retracts}),
            "events": len(col.retracts),
            "drawn": sum(1 for r in rows if r.get("retract_drawn")),
            "by_reason": {
                k: sum(1 for x in col.retracts if (x.get("reason") or "") == k)
                for k in sorted({x.get("reason") or "" for x in col.retracts})
            },
        },
        "clock_ok": clock_ok,
        "clock_reason": reason,
        "clock_slope": round(bench.clock.slope(), 4),
        "clock_samples": len(bench.clock),
        "dropped_frames": dropped_frames,
        "lag_max_ms": round(lag_max_ms, 1),
        "errors": col.errors[:5],
        "metrics": metrics,
        # R1/R2 是**事件诊断**，不代表观众看到的字改了几次；
        # 字幕改写率看 `display`（按同句实际绘制的相邻版本统计）。
        "diagnostic_scope": {"R1_prefix_stable": "event", "R2_final_rewrites": "event"},
        "display": display,
        "coverage": coverage,
        "mt": mt,
    }


def _drain_failure_summary(
    args, cfg: AppConfig, clip: Path, audio: np.ndarray, round_id: int, drain: dict
) -> dict:
    """超时轮的最小失败摘要：**不读 Collector**。

    迟到的事件/MT 记录可能已经越过 `frozen` 检查，正在往 `col.rows/jobs` 里写。
    这时再跑 `analyze/summarize`（要遍历这些字典）会直接抛
    `dictionary changed size during iteration`，连失败摘要都落不了盘。
    所以超时走独立分支：写死零行 + `drain_ok=false`，然后中止。
    """
    return {
        "round": round_id,
        "metric_version": bench.METRIC_VERSION,
        "capture_mode": f"replay_{args.pacing}",
        "prefill_finals": int(getattr(args, "prefill_finals", 0) or 0),
        "vad_silence_ms": int(cfg.vad.min_silence_ms),
        "cold_start": (round_id == 1),
        "provider": args.provider,
        "mt_provider": cfg.mt.provider,
        "src": args.lang,
        "dst": args.dst,
        "clip": clip.name,
        "clip_dur": round(float(audio.size) / cfg.audio.samplerate, 2),
        "clip_sha1": _file_sha1(clip),
        "pacing": args.pacing,
        "rows": 0,
        "rows_measurable": 0,
        "rows_born_by_final": 0,
        "clock_ok": False,
        "clock_reason": "drain_timeout",
        "metrics": {},
        "mt": {
            "jobs": 0,
            "drafts": 0,
            "wait_p50": 0,
            "wait_p95": 0,
            "call_p50": 0,
            "call_p95": 0,
        },
        "drain_ok": False,
        "drain_ms": drain["drain_ms"],
        "drain_budget_ms": drain["budget_ms"],
        "drain_timeout_ms": drain["drain_ms"],
        "queued_finals": drain["queued_finals"],
        "evidence_ok": False,
        "evidence_complete": False,
    }


# FULL_FINALS / MTQ_CAP / spans_of 见 `tools/l1_common.py`（与离线复算共用一份）。
#: 满队主统计窗（音频秒）：**冻结**，C/B 都按同一窗口选样。
#: 窗外的 L1 另外报，不混进主判定。
L1_MAIN_WINDOW = (0.0, 75.0)


def coverage_spans(sat: dict) -> list[list[float]] | None:
    """现场覆盖判定的**唯一输入**：只取原始采样端点。

    取整到 0.1s 的 `pending_saturated_spans` 只用于报告展示；拿它判定会把
    0.42s 的开口误算进 0.44s 才开始的积压。没有采样证据时返回 `None`，
    覆盖记 N/A，满队轮因此不会被纳入（严格 `is True`）。
    """
    return sat.get("pending_saturated_spans_raw")


def _single_seg_l1(
    rows: list[dict],
    window: tuple[float, float] = L1_MAIN_WINDOW,
    spans: list[list[float]] | None = None,
) -> dict:
    """单音频段行的 L1：全轮一份、主统计窗一份。

    “单段”按 **真实 `meta.seg`** 判（`seg_ids == 1` 且首个 partial 与首个 final 同段），
    不用 `segments=len(clocks)`——同一段发两次定稿会让它为 2（A 的反例）。
    跨段行仍进 `l1_all_*`，只是不进主判定；不能一律当伪影删掉。
    """
    lo, hi = window
    valid = [
        r for r in rows
        if r.get("l1_valid_seg") and r.get("L1_first_char_ms") is not None
    ]
    # `a_on or -1` 会把恰好 0.0s 开口的行当假值丢掉（A 的纠正）：显式判 None。
    in_win = [
        r for r in valid
        if r.get("a_on") is not None and lo <= r["a_on"] <= hi
    ]
    # 与离线复算共用 `coverage_verdict`：`a_on` 显式判 None（0.0s 可入样），
    # 端点用**原始采样值**（`pending_saturated_spans_raw`），三态严格区分。
    verdict = coverage_verdict((r.get("a_on") for r in in_win), spans)
    all_l1 = [r["L1_first_char_ms"] for r in rows if r.get("L1_first_char_ms") is not None]
    vals = [r["L1_first_char_ms"] for r in valid]
    win_vals = [r["L1_first_char_ms"] for r in in_win]

    def _p50(xs):
        return round(statistics.median(xs), 1) if xs else None

    def _p95(xs):
        return round(float(np.percentile(xs, 95, method="linear")), 1) if len(xs) >= 2 else None

    return {
        "l1_single_n": len(vals),
        "l1_single_p50": _p50(vals),
        "l1_single_p95": _p95(vals),
        "l1_win_n": len(win_vals),
        "l1_win_p50": _p50(win_vals),
        "l1_win_p95": _p95(win_vals),
        "l1_window": [lo, hi],
        "l1_all_n": len(all_l1),
        "l1_all_p50": _p50(all_l1),
        "l1_win_covered_n": verdict["win_covered_n"],
        "l1_win_outside_n": verdict["win_outside_n"],
        "win_coverage_ok": verdict["win_coverage_ok"],
        "full_round_admitted": verdict["full_round_admitted"],
        "l1_cross_seg_rows": sum(1 for r in rows if r.get("seg_state") == "cross"),
        "l1_unknown_seg_rows": sum(1 for r in rows if r.get("seg_state") == "unknown"),
        "l1_born_final": sum(1 for r in rows if r.get("born_by") == "final"),
    }


def _seg_state(psegs: list, fsegs: list) -> str:
    """判定一行属于「单段 / 跨段 / 段号不明」。

    **缺段号不算匹配**：一行里**任意** partial / final 缺段号，就不能证明同段，
    记 `unknown`，不进主样本。已出现 ≥2 个不同段号则先记 `cross`。
    与离线复算共用 `l1_common.seg_state`，避免同一行在两条路径上判出不同状态。
    """
    return _seg_state_shared(psegs, fsegs)


def _saturation_stats(samples: list[dict]) -> dict:
    """压力覆盖证据：`queued_finals≥8` 与 `_mtq==12` 分别记时段，不能混写。

    A 的纠正：76.7s 是 `queued_finals≥8`；真正 `_mtq` 满格只有 53.5s 左右。
    压力是否覆盖主统计窗，看这两个时段与 `l1_win_*` 是否重叠。
    """
    if not samples:
        return {}
    fins = _spans(samples, lambda s: s["queued_finals"] >= FULL_FINALS)
    full = _spans(samples, lambda s: s["mtq"] >= MTQ_CAP)
    return {
        "pending_sampled": len(samples),
        "mtq_peak": max(s["mtq"] for s in samples),
        "queued_finals_peak": max(s["queued_finals"] for s in samples),
        # 展示值取整，逐行覆盖判定只用 `*_raw` 的原始采样端点。
        "pending_saturated_spans": [[round(a, 1), round(b, 1)] for a, b in fins],
        "pending_saturated_spans_raw": fins,
        "pending_saturated_s": round(sum(b - a for a, b in fins), 1),
        "mtq_full_spans": [[round(a, 1), round(b, 1)] for a, b in full],
        "mtq_full_spans_raw": full,
        "mtq_full_s": round(sum(b - a for a, b in full), 1),
    }


def write_pending_csv(samples: list[dict], path: Path) -> None:
    cols = ["audio_pos", "mtq", "queued", "queued_finals", "inflight"]
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for smp in samples:
            w.writerow({k: smp.get(k) for k in cols})


# --------------------------------------------------------------------- 单轮
def _run_conditions(args, eng: Engine, round_id: int, stub: StubMt | None, env: dict) -> dict:
    """在 prepare 和替身切换之后冻结配置。只落安全字段和配置指纹。"""
    cfg = eng.cfg
    settings = cfg.to_dict()
    settings.pop("ui")
    credentials = (
        "api_key", "app_id", "secret_key", "access_token", "token",
        "access_key_id", "access_key_secret", "app_key", "app_key_en", "app_key_yue", "service_account_file",
    )
    for section in settings.values():
        if isinstance(section, dict):
            for key in credentials:
                section.pop(key, None)
    audio = {"samplerate": cfg.audio.samplerate, "block_ms": cfg.audio.block_ms}
    settings["audio"] = audio
    vad = {**settings["vad"], "max_segment_s": eng.max_segment_s}
    interim = {**settings["interim"], "enabled": eng._provisional_on and cfg.interim.enabled}
    if eng._glossary is not None:
        settings["glossary"] = asdict(eng._glossary)

    asr = eng.provider_name()
    asr_section = "azure" if asr.startswith("azure_") else asr
    asr_options = settings.get("dashscope" if asr == "qwen_translate" else asr_section, {})
    mt = getattr(eng._mt, "name", "")
    mt_section = {"baidu": "fanyi", "tencent_mt": "tencent", "llm": "mt"}.get(mt)
    mt_options = settings.get(mt_section, {})
    if mt == "baidu":
        settings["fanyi"]["mode"] = cfg.fanyi.effective_mode()

    return {
        "config_fingerprint": bench.condition_fingerprint(settings),
        "asr": {
            "provider": asr,
            "model": asr_options.get("model") or asr_options.get("deployment"),
            "region": asr_options.get("area") or asr_options.get("region"),
        },
        "mt": {"provider": mt, "model": mt_options.get("model")},
        "audio": audio,
        "vad": vad,
        "interim": interim,
        "capture_mode": f"replay_{args.pacing}",
        "cold_start": round_id == 1,
        "prefill_finals": int(getattr(args, "prefill_finals", 0) or 0),
        "stub": None if stub is None else {
            "fast_ms": stub._fast_ms, "block": [stub._from, stub._until],
        },
        "quiet_s": args.quiet_s,
        "max_wait_s": args.max_wait_s,
        "drain_timeout_s": args.drain_timeout,
        "env": env,
    }


def run_round(
    args, audio: np.ndarray, cfg: AppConfig, round_id: int, outdir: Path,
    valid_rounds_before: int = 0,
) -> dict:
    bench.clock.clear()
    clip = Path(args.audio)
    tag = args.tag or clip.stem.replace(" ", "_")
    base = f"{time.strftime('%Y%m%d_%H%M%S')}_{tag}_{args.provider}_{args.lang}-{args.dst}_r{round_id}"
    jsonl = outdir / f"{base}.jsonl"
    clip_sha1 = _file_sha1(clip)
    env = {
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "machine": platform.machine(),
        "host_fingerprint": bench.condition_fingerprint({"host": platform.node()}),
    }

    col = Collector()
    bench.bind(
        jsonl,
        provider=args.provider, mt=cfg.mt.provider, src=args.lang, dst=args.dst,
        clip=clip.name, clip_dur=round(audio.size / cfg.audio.samplerate, 2),
        sr=cfg.audio.samplerate, block_ms=cfg.audio.block_ms, pacing=args.pacing,
        vad_silence_ms=cfg.vad.min_silence_ms, max_segment_s=cfg.vad.max_segment_s,
        metric_version=bench.METRIC_VERSION, clip_sha1=clip_sha1,
        round=round_id, platform=f"{platform.system()} {platform.release()}",
        python=platform.python_version(), store_text=bench.ALLOW_TEXT,
    )
    bench.subscribe(lambda rec: _route(rec, col))

    eng = Engine(cfg, col)
    eng.prepare()
    pos = AudioPos()
    cutoff_s: float | None = None
    stub: StubMt | None = None
    stub_stop = threading.Event()
    if getattr(args, "mt_stub", False):
        stub = StubMt(
            pos,
            fast_ms=getattr(args, "stub_fast_ms", 300.0),
            block=_parse_window(getattr(args, "stub_block", "")),
            stop=stub_stop,
        )
        eng._mt = stub
        eng._provisional_on = False
    elif getattr(args, "no_draft", False):
        eng._provisional_on = False
    conditions = _run_conditions(args, eng, round_id, stub, env)
    condition_fields = {
        "run_conditions": conditions,
        "condition_id": bench.condition_fingerprint(conditions),
    }
    bench.note("run_conditions", **condition_fields)
    eng.start(capture=False)
    if getattr(args, "prefill_finals", 0):
        # 预填：让整段测量窗内 `_mtq` 都是满的。真实素材的云端分段常是 15–20s 一条，
        # 靠自然到达永远堆不到 8 条；预填把“满队”变成确定条件，且与音频无关。
        for i in range(int(args.prefill_finals)):
            eng._enqueue_mt(-1 - i, f"prefill final {i}", 1, -1 - i)
    sampler: PendingSampler | None = None
    sampler_stop = threading.Event()
    if getattr(args, "sample_pending", False):
        sampler = PendingSampler(eng, pos, sampler_stop)
        sampler.start()
    frame_zero: float | None = None
    try:
        blocks = feed(eng, audio, cfg.audio.samplerate, cfg.audio.block_frames, args.pacing, pos)
        # 诊断：合成钟与墙钟各自走到哪儿了。回放跑偏时，这条记录能立刻看出来，
        # 而不是等到 `fin_ms` 莫名其妙变成 0 才怀疑时钟。
        #
        # **合成钟零点**（`frame_zero`）：必须按"推进了多少块 × block_ms"反推，
        # 不能用 `frame_clock − 音频时长`——最后一块不足时引擎仍推进整块，
        # 两者差一个尾块（12ms / 15ms 就是这么来的）。这里记的是合成钟自己的原点，
        # 不是另取一个"差不多同时"的 perf_counter。
        advance = blocks * cfg.audio.block_ms / 1000.0
        frame_zero = eng._push_t - advance          # 合成钟原点（绝对）
        bench.note(
            "feed_done",
            frame_clock=round(eng._push_t, 4),
            frame_zero=round(frame_zero, 6),
            frame_blocks=blocks,
            block_ms=cfg.audio.block_ms,
            frame_advance_s=round(advance, 6),
            wall=round(time.perf_counter(), 4),
            audio_end=round(audio.size / cfg.audio.samplerate, 3),
            tail_block_ms=round((advance - audio.size / cfg.audio.samplerate) * 1000, 3),
            frame_lead_s=round(eng._push_t - time.perf_counter(), 3),
        )
        # 映射存盘：默认一块一点（20ms），超长音频才抽稀到 4000 点以内。
        # 离线重算用它在采样点之间线性插值——**不是"精确相等"**，
        # 误差上界是采样间隔内的时序抖动（≤ 一个块，20ms）。
        every = max(1, len(bench.clock) // CLOCK_SAMPLE_MAX)
        bench.note(
            "clock_map",
            every=every,
            slope=round(bench.clock.slope(), 4),
            samples=bench.clock.samples(every),
        )
        wait_quiet(eng, col, args.quiet_s, args.max_wait_s)
        # 截止点：会话关闭前的最后一刻。报告里要写"量到何时"，
        # 不能把"截止时还没出现"当成"永远不会出现"。
        cutoff_s = bench.now()
    finally:
        if sampler is not None:
            sampler_stop.set()
            sampler.join(1.0)
        stub_stop.set()
        drain = stop_and_wait(eng, args.drain_timeout)
        # 先封存证据再汇总：超时后迟到的 MT 记录仍在往 col 里写，
        # `col.jobs.values()` 遍历途中加键会直接抛异常，连失败摘要都写不出来。
        col.frozen = True
        time.sleep(0.2)

    if not drain["drain_ok"]:
        # 超时直接结案：先把失败摘要落盘，再中止（main 看到 drain_ok=false 不再开下一轮）
        summary = _drain_failure_summary(args, cfg, clip, audio, round_id, drain)
        summary.update(condition_fields)
        finish_round(summary, bench.note, bench.close, bench.status)
        summary["evidence_complete"] = False
        (outdir / f"{base}_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        write_csv([], outdir / f"{base}.csv")
        return {"summary": summary, "jsonl": jsonl, "csv": outdir / f"{base}.csv", "rows": []}

    ok = bench.clock.realtime and (eng.dropped_frames == 0) and drain["drain_ok"]
    reason = bench.clock.invalid_reason or ("dropped_frames" if eng.dropped_frames else "")
    if not drain["drain_ok"]:
        reason = "drain_timeout" if not reason else f"{reason}+drain_timeout"
    rows = analyze(
        col, round_id, ok, frame_zero=bench.rel(frame_zero) if frame_zero is not None else None
    )
    # `rounds` 传**同条件下真正通过校验的轮次**（含本轮），不是轮次序号：
    # 第 2 轮时钟无效时，有效轮次仍是 1，不能因为"跑到第 2 轮"就放行 P95。
    valid_rounds = valid_rounds_before + (1 if ok else 0)
    summary = summarize(
        rows, ok, reason, col, eng.dropped_frames, eng.lag_ms_max,
        rounds=valid_rounds,
    )
    summary.update(
        provider=args.provider, mt_provider=cfg.mt.provider, src=args.lang, dst=args.dst,
        clip=clip.name, clip_dur=round(float(audio.size) / cfg.audio.samplerate, 2),
        clip_sha1=clip_sha1,
        pacing=args.pacing, round=round_id,
        # 实际执行条件：预填会改变负载，VAD 阈值决定切段节奏，冷暖决定首轮。
        # 这三项不进分组，等于把"预填 12 条"和"常态"当成同条件。
        prefill_finals=conditions["prefill_finals"],
        vad_silence_ms=conditions["vad"]["min_silence_ms"],
        cold_start=conditions["cold_start"],
        # 回放注入 ≠ 真实采集：这个字段决定延迟数字能不能外推到日常使用。
        # 本工具只做回放，值恒为 `replay_*`；真实采集要另跑 GUI 侧。
        capture_mode=conditions["capture_mode"],
        a_on_source="vad_frame",
        env=conditions["env"],
        cutoff_s=None if cutoff_s is None else round(cutoff_s, 3),
        cutoff_rule=f"quiet>={args.quiet_s}s 或 max_wait={args.max_wait_s}s",
        drain_ok=bool(drain["drain_ok"]), drain_ms=drain["drain_ms"],
        drain_budget_ms=drain["budget_ms"],
        **condition_fields,
    )
    # 注意顺序：**先写摘要、再关闭、关闭之后才取最终状态**。
    # 刷盘与关文件的失败只可能发生在这两步里，提前读状态会把坏日志报成"有效基准"。
    sat = _saturation_stats(sampler.samples) if sampler is not None else {}
    summary.update(
        _single_seg_l1(
            rows,
            _parse_window(args.l1_window),
            coverage_spans(sat),
        )
    )
    # 运行条件必须**无条件**记录：替身档与真实服务档的延迟不可同池，
    # 之前只在采样打开时才写 `mt_stub`，导致替身轮被当成真实档合并。
    summary["mt_stub"] = stub is not None
    summary["stub_fast_ms"] = (
        getattr(args, "stub_fast_ms", None) if stub is not None else None
    )
    summary["stub_block"] = getattr(args, "stub_block", "") if stub is not None else ""
    summary["no_draft"] = not conditions["interim"]["enabled"]
    if sat:
        summary.update(sat)
        write_pending_csv(sampler.samples, outdir / f"{base}_pending.csv")
    if stub is not None:
        summary["stub_calls"] = stub.calls
    finish_round(summary, bench.note, bench.close, bench.status)
    summary["evidence_complete"] = bool(summary.get("evidence_ok", True)) and bool(
        drain["drain_ok"]
    )
    # 满队轮额外要求对账平：出现过 `_mtq` 满，就必须逐条说清每条定稿的归宿。
    # 账不平的轮次不能拿来做满队验收（哪怕 drain_ok=true）。
    rec = (summary.get("mt") or {}).get("reconcile") or {}
    if sat.get("mtq_peak", 0) >= MTQ_CAP and rec.get("applicable") and not rec.get("ok"):
        summary["evidence_complete"] = False
        summary["reconcile_reason"] = "full_queue_unreconciled"

    write_csv(rows, outdir / f"{base}.csv")
    (outdir / f"{base}_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return {"summary": summary, "jsonl": jsonl, "csv": outdir / f"{base}.csv", "rows": rows}


def finish_round(summary: dict, note, close, status) -> dict:
    """写入摘要 → 关闭日志 → **关闭之后**再取最终证据状态。

    `note` / `close` / `status` 由调用方注入（生产用 `bench` 的同名函数），
    这样"关闭时才失败"的路径可以被确定性地测到。
    JSONL 里那条 summary 是**关闭前**的快照，用 `summary_scope` 标明；
    真正的最终状态写进外部 `_summary.json`。
    """
    summary["summary_scope"] = "pre_close"
    note("summary", **summary)
    close()
    st = status()
    summary.pop("summary_scope", None)
    summary["evidence_ok"] = bool(st.get("ok"))
    summary["log_records"] = int(st.get("records") or 0)
    if st.get("error"):
        summary["log_error"] = st["error"]
    return summary


def write_csv(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLS, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def should_abort_rounds(summary: dict) -> bool:
    """该轮排空超时 -> 证据不完整，必须中止后续轮次。

    旧线程可能还在排空/写日志，此时开下一轮会把它的记录混进新轮。
    """
    return not bool(summary.get("drain_ok", True))


def should_admit_round(summary: dict, full_queue: bool = False) -> bool:
    """四格配对的轮次采纳：**关账后证据** + 覆盖前置（任务卡 §3.5-1b / §3.5-4）。

    - `evidence_complete is True` 是硬门槛：关账前快照（JSONL 里
      `summary_scope=pre_close` 那条）没有这个字段，超时/日志坏的轮次是 False，
      两种都不能拿来配对；
    - 满队轮只有 `win_coverage_ok is True` 才纳入；常态档覆盖记 N/A，不按满队卡。
    与 `should_abort_rounds` 分开：前者是"能否用这一轮"，后者是"要不要停跑"。
    """
    if summary.get("evidence_complete") is not True:
        return False
    if should_abort_rounds(summary):
        return False
    if not summary.get("clock_ok", True) or summary.get("dropped_frames", 0):
        return False
    if not summary.get("l1_win_n", 0):
        return False
    if full_queue and summary.get("queued_finals_peak", 0) < FULL_FINALS:
        return False
    return round_admissible(summary, full_queue)


def load_final_summary(path: Path) -> dict:
    """读取一轮**关账后**写出的 `*_summary.json`。

    JSONL 里的 summary 是 `summary_scope=pre_close` 的关闭前快照：
    `evidence_ok` / `log_records` / `evidence_complete` 都是 `close()` 之后才算的，
    快照里没有，所以不能拿它判纳入。
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("summary_scope"):
        raise ValueError(
            f"这是关账前快照（summary_scope={data['summary_scope']}），"
            "应读取同轮写出的 *_summary.json"
        )
    return data


def admit_round_file(summary_path: Path, full_queue: bool = False) -> tuple[bool, str]:
    """配对入口：从最终 `_summary.json` 判定该轮能否纳入。

    返回 `(admitted, reason)`；`reason` 只用于审计，不参与判定。
    两种反例都必须拒绝：关账前快照（无 `evidence_complete`）、
    `evidence_complete is not True`（超时或日志失败）。
    """
    try:
        summary = load_final_summary(summary_path)
    except (OSError, ValueError) as e:
        return False, f"summary 不可用: {e}"
    if summary.get("evidence_complete") is not True:
        return False, "evidence_complete 不是 True（证据不完整或未关账）"
    if not should_admit_round(summary, full_queue):
        return False, "未通过轮次采纳（时钟/丢帧/主窗 n/满队峰值/覆盖）"
    return True, ""


# --------------------------------------------------------------------- 入口
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("audio")
    ap.add_argument("--provider", default="aliyun")
    ap.add_argument("--lang", default="zh", help="源语言 zh / en")
    ap.add_argument("--dst", default="en", help="目标语言；留空 = 只识别")
    ap.add_argument("--mt", default="", help="覆盖翻译引擎；留空用配置里的")
    ap.add_argument("--rounds", type=int, default=1)
    ap.add_argument(
        "--drain-timeout",
        type=float,
        default=20.0,
        help="每轮停机总预算（秒）：从发起停止起覆盖 close/排空/收尾；超时该轮证据标不完整并中止后续轮次",
    )
    ap.add_argument(
        "--mt-stub",
        action="store_true",
        help="用确定性翻译替身替代真实 MT（Gate 0 / L1 对照用）",
    )
    ap.add_argument(
        "--stub-fast-ms",
        type=float,
        default=300.0,
        help="替身常态延迟（毫秒）",
    )
    ap.add_argument(
        "--stub-block",
        default="",
        help="压力窗（音频秒，形如 15-55）：窗内替身阻塞到窗尾，用于制造真实积压",
    )
    ap.add_argument(
        "--no-draft",
        action="store_true",
        help="关闭草稿翻译：压力脚本要按定稿序号/时序复现，草稿会抢占慢槽位",
    )
    ap.add_argument(
        "--l1-window",
        default="0-75",
        help="满队主统计窗（音频秒，形如 0-75）：C/B 必须同一窗口选样",
    )
    ap.add_argument(
        "--prefill-finals",
        type=int,
        default=0,
        help="压力档：启动后先塞 N 条合成定稿把 _mtq 占满（负 row 号，不进分析）",
    )
    ap.add_argument(
        "--sample-pending",
        action="store_true",
        help="按 0.2s 采样 _mtq/pending，证明满队与 L1 测量重叠",
    )
    ap.add_argument("--pacing", choices=("realtime", "fast"), default="realtime")
    ap.add_argument("--quiet-s", type=float, default=None,
                    help="事件静默多久算收工；默认实时 3s / 快放 8s")
    ap.add_argument("--max-wait-s", type=float, default=None)
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--tag", default="")
    ap.add_argument("--store-text", action="store_true", help="落原文/译文（授权样本才用）")
    args = ap.parse_args(argv)
    # 快放时云端要过几秒才回第一个字，静默阈值和上限都得放宽
    if args.quiet_s is None:
        args.quiet_s = 8.0 if args.pacing == "fast" else 3.0
    if args.max_wait_s is None:
        args.max_wait_s = 45.0 if args.pacing == "fast" else 30.0

    outdir = Path(args.out)
    outdir.mkdir(parents=True, exist_ok=True)
    if args.store_text:
        bench.ALLOW_TEXT = True

    clip = Path(args.audio)
    if not clip.exists():
        print(f"找不到音频：{clip}", file=sys.stderr)
        return 2
    cfg, tmpdir = load_isolated_config()
    audio = load_audio(clip, cfg.audio.samplerate)

    cfg.asr.provider = args.provider
    if args.mt:
        cfg.mt.provider = args.mt
    if args.dst and args.dst != args.lang:
        cfg.mode = "interp"
        caps.apply_to(cfg, args.provider, args.lang, args.dst)
    else:
        cfg.mode = "asr"
        caps.apply_to(cfg, args.provider, args.lang)

    print(f"音频 {clip.name}  {audio.size / cfg.audio.samplerate:.1f}s")
    print(
        f"引擎 {args.provider} · {args.lang}→{args.dst or '(只识别)'} · MT {cfg.mt.provider}"
        f" · VAD {cfg.vad.min_silence_ms}ms · 节奏 {args.pacing}"
    )
    print(f"隔离配置 {tmpdir}")

    # 有效轮次 = 时钟有效 + 排空成功。P95 只认这个数，不认"跑到第几轮"：
    # 第 2 轮时钟塌了，有效轮次还是 1，P95 不得放行。
    valid_rounds = 0
    for i in range(1, args.rounds + 1):
        res = run_round(args, audio, cfg, i, outdir, valid_rounds_before=valid_rounds)
        s = res["summary"]
        if s.get("clock_ok") and s.get("drain_ok"):
            valid_rounds += 1
        print(f"\n=== 第 {i} 轮  rows={s['rows']} 可测={s['rows_measurable']} "
              f"clock_ok={s['clock_ok']} {s['clock_reason']}")
        if not s.get("evidence_ok", True):
            print(f"  ⚠ 观测失败：{s.get('log_error', '')}｜本轮日志不完整，不作为有效基准")
        rec = (s.get("mt") or {}).get("reconcile") or {}
        if rec.get("applicable") and not rec.get("ok"):
            print(
                f"  ⚠ 定稿对账不平：提交 {rec['submitted']} = 发布 {rec['published']}"
                f" + 取代 {rec['superseded']} + 失败 {rec['rejected']}"
                f"，未解释 {rec['unexplained']}"
                f"（满队轮不得据此验收）"
            )
        for k, m in s["metrics"].items():
            # n=0 的指标（如 L3p/L6 没有样本）只写 p50、没有 p95 键。
            # 以前这里直接格式化 None，整轮跑完才在打印阶段崩掉，产物在、控制台报错。
            p50 = m.get("p50")
            p95 = m.get("p95")
            p50_s = "—" if p50 is None else f"{p50:>8}"
            # P95 未过门槛时打标记，避免被抄进报告当结论：
            # n<20 或只有 1 轮时，P95 只是"再多一个样本就会跳"的描述量。
            mark = "" if m.get("p95_usable") else "  [P95仅供描述·跨轮汇总才判定]"
            p95_s = "—" if p95 is None else f"{p95:>8}"
            print(f"  {k:<28} n={m['n']:<3} p50={p50_s}  p95={p95_s}{mark}")
        for which in ("src", "dst"):
            d = (s.get("display") or {}).get(which) or {}
            if d.get("compared"):
                print(
                    f"  显示改写[{which}] {d['rewrites']}/{d['compared']}"
                    f"（追加 {d['appends']} 重排 {d['reorders']}）"
                    f" 行数={d['rows_with_compared']}"
                )
        j = s["mt"]
        if j["jobs"]:
            print(f"  MT 作业 {j['jobs']}（草稿 {j['drafts']}）"
                  f" 排队 p50/p95 {j['wait_p50']}/{j['wait_p95']}ms"
                  f" 调用 p50/p95 {j['call_p50']}/{j['call_p95']}ms")
        print(f"  → {res['jsonl'].name}")
        if should_abort_rounds(s):
            print("  ⚠ drain_timeout：本轮证据不完整，后续轮次中止（避免旧线程写进下一轮）")
            break

    print("\n注：L1/L2/L4 以本行开口为基准；L3/L5 以本行最后一句话尾为基准；"
          "L4_off 与该译文对应版本的句尾同基准；L6 是绘制事件，不等于屏幕光子。")
    print("注：R1/R2 是事件诊断；字幕改写率看「显示改写」（同句实际绘制的相邻版本）。"
          "P95 仅在有效样本≥20 且同条件≥2 轮时可用。")
    shutil.rmtree(tmpdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
