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
import json
import platform
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

from echobridge import bench
from echobridge import capabilities as caps
from echobridge.audio.util import load_audio
from echobridge.config import CONFIG_PATH, AppConfig
from echobridge.engine import Engine

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "docs" / "quality" / "results"
MIN_READ_CHARS = 4          # 译文"可读"的最小长度（与字幕块最小行宽量级一致）
CLOCK_SAMPLE_MAX = 4000     # 时钟映射最多存多少个点；超出才等间隔抽稀（默认一块一点）

CSV_COLS = [
    "round", "row", "born_by", "segments", "dur_s", "a_on", "a_off",
    "L1_first_char_ms", "L2_stable_ms", "L3_final_ms", "L3p_placeholder_ms",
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
        self.paints: dict[int, list[tuple[float, str]]] = {}
        self.jobs: dict[int, list[dict]] = {}
        self.errors: list[str] = []
        self.first_event_t = 0.0
        self.last_event_t = 0.0
        self.text_events = 0          # partial/final/译文条数，用来判断"引擎真的出字了"

    def _row(self, rid: int) -> dict:
        return self.rows.setdefault(
            rid,
            {"partial": [], "final": [], "draft": [], "mt": [], "first": ""},
        )

    def __call__(self, ev) -> None:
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
        if ev.kind == "partial":
            g["partial"].append((t, ev.text))
            bench.note(
                "event", ev="partial", row=ev.seg_id, n=len(ev.text),
                h=bench.digest(ev.text), seg=ev.meta.get("seg"),
            )
        elif ev.kind == "final":
            ph = bool(ev.meta.get("placeholder"))
            g["final"].append((t, ev.text, ph, ev.meta))
            bench.note(
                "event", ev="final", row=ev.seg_id, n=len(ev.text),
                h=bench.digest(ev.text), ph=ph, dur_s=ev.meta.get("dur_s"),
                fin_ms=ev.meta.get("finalize_ms"), rev=ev.meta.get("rev"),
                closed=ev.meta.get("closed"),
            )
        elif ev.kind == "draft_translation":
            g["draft"].append((t, ev.text))
            bench.note("event", ev="draft", row=ev.seg_id, n=len(ev.text),
                       h=bench.digest(ev.text), rev=ev.meta.get("rev"))
        elif ev.kind == "translation":
            g["mt"].append((t, ev.text, ev.meta.get("rev")))
            bench.note("event", ev="mt", row=ev.seg_id, n=len(ev.text),
                       h=bench.digest(ev.text), rev=ev.meta.get("rev"))
        elif ev.kind == "sealed":
            bench.note("event", ev="sealed", row=ev.seg_id, n=len(ev.text))


def _route(rec: dict, col: Collector) -> None:
    """旁路记录（paint / mt / seg_clock）不走事件流，单独归位。"""
    kind = rec.get("kind")
    rid = rec.get("row")
    if kind == "paint":
        col.paints.setdefault(rid, []).append((rec["t"], rec.get("which", "")))
    elif kind == "mt":
        col.jobs.setdefault(rid, []).append(rec)
    elif kind == "seg_clock":
        on = rec.get("t_onset")
        off = rec.get("t_end")
        col.clocks.setdefault(rid, []).append(
            (bench.rel(on) if on else None, bench.rel(off) if off else None)
        )


# --------------------------------------------------------------------- 回放
def feed(eng: Engine, audio: np.ndarray, sr: int, block: int, pacing: str) -> int:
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
def _first(seq, pred=None):
    for x in seq:
        if pred is None or pred(x):
            return x
    return None


def _lag(t: float | None, base: float | None) -> float | None:
    if t is None or base is None:
        return None
    return round((t - base) * 1000, 1)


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

        clocks = col.clocks.get(rid, [])
        # `clocks` 与"真正发出去的 final 事件"一一对应（被 Line 拒掉的 final
        # 不会走到埋点那一步），所以按下标配对，不要一律取 `[-1]`：
        # 一行可能先来真 final、再来占位 final，取最后一条会把基准推到后面的段上。
        i_last = len(finals) - 1
        if clocks and i_last < len(clocks):
            a_off_last = _audio_pos(clocks[i_last][1], origin)
        elif clocks:
            a_off_last = _audio_pos(clocks[-1][1], origin)
        else:
            a_off_last = None
        a_on = _audio_pos(clocks[0][0], origin) if clocks else None

        exact = [f for f in finals if not f[2]]
        ph = [f for f in finals if f[2]]
        fin_ref = (exact or ph or [None])[0]
        # 交叉校验要跟"最后一条 final"配对：L3 用的是最后一条的时间，
        # 拿第一条的 `finalize_ms` 去比，差出来的就是中间那几秒，毫无意义。
        fin_last = (exact or ph or [None])[-1]
        meta_last = fin_last[3] if fin_last else {}
        dur_s = float((fin_ref[3] if fin_ref else {}).get("dur_s") or 0.0)

        # 首字/稳定：只对"首条事件是 partial"的行成立
        born_by = g["first"] or "?"
        measurable = born_by == "partial" and a_on is not None
        t_p1 = partials[0][0] if partials else None
        idx = bench.stable_index(partials) if partials else -1
        t_stable = partials[idx][0] if idx >= 0 else None
        # `L4` = 首个"可读译文"上屏：草稿和定稿一起看。只认草稿的话，
        # "草稿没上屏、直接来定稿"的引擎会被判成缺失——那量的是草稿策略，
        # 不是观众多久看到译文。
        read = bench.first_readable(
            [(t, txt, "draft") for t, txt in g["draft"]]
            + [(t, txt, "final") for t, txt, _r in g["mt"]],
            MIN_READ_CHARS,
        )
        # `L4` 的适用条件独立判定（实现在 `bench.l4_reason`，离线重算复用同一份）。
        # 分母只看"有没有自己的开口"；没有译文、译文太短是**适用但失败**，留在分母里。
        has_mt = bool(g["draft"] or g["mt"])
        l4_app = bench.l4_applicable(born_by, a_on)
        l4_reason = bench.l4_reason(born_by, a_on, has_mt, read is not None)
        l4_ok = l4_app and l4_reason == ""

        mono_on = bench.clock.at(a_on) if measurable else None
        mono_off = bench.clock.at(a_off_last) if a_off_last is not None else None
        # `L5` 用**精确 rev 配对**：译文事件带的 rev 就是它翻的那一版原文。
        # 配不上就记 None，不用"最近的更早版本"顶替——那会把基准挪到另一段音频上。
        mt_last = g["mt"][-1] if g["mt"] else None
        i_pair = bench.rev_index(finals, mt_last[2]) if mt_last else None
        paired = i_pair is not None and i_pair < len(clocks)
        a_off_mt = _audio_pos(clocks[i_pair][1], origin) if paired else None
        mono_off_mt = bench.clock.at(a_off_mt) if a_off_mt is not None else None

        t_fin = exact[-1][0] if exact else None
        t_ph = ph[0][0] if ph else None
        t_mt_final = g["mt"][-1][0] if g["mt"] else None

        paints = sorted(col.paints.get(rid, []))
        p_after_partial = _first(paints, lambda p: p[0] >= (t_p1 or 0)) if (paints and t_p1) else None
        p_after_mt = _first(paints, lambda p: p[0] >= (t_mt_final or 0)) if (paints and t_mt_final) else None

        ftxt = [f[1] for f in finals]
        r2_flags = bench.revision_flags(ftxt)

        row = {
            "round": round_id,
            "row": rid,
            "born_by": born_by,
            "segments": len(clocks),
            "dur_s": round(dur_s, 2),
            "a_on": round(a_on, 3) if a_on is not None else None,
            "a_off": round(a_off_last, 3) if a_off_last is not None else None,
            "L1_first_char_ms": _lag(t_p1, mono_on),
            "L2_stable_ms": _lag(t_stable, mono_on),
            "L3_final_ms": _lag(t_fin, mono_off),
            "L3p_placeholder_ms": _lag(t_ph, mono_off),
            "L4_mt_first_ms": _lag(read[0] if (l4_ok and read) else None, mono_on),
            "L4_kind": read[1] if (l4_ok and read) else None,
            "L4_applicable": l4_app,
            "L4_failed": bool(l4_app and not l4_ok),
            "L4_na_reason": l4_reason,
            "L5_mt_final_ms": _lag(t_mt_final, mono_off_mt),
            "mt_paired": bool(paired),
            "L6_paint_after_partial_ms": _lag(p_after_partial[0] if p_after_partial else None, t_p1),
            "L6_paint_after_mt_ms": _lag(p_after_mt[0] if p_after_mt else None, t_mt_final),
            "L3_minus_engine_ms": (
                round(_lag(t_fin, mono_off) - float(meta_last.get("finalize_ms") or 0.0), 1)
                if (t_fin is not None and mono_off is not None) else None
            ),
            "R1_prefix_stable": (
                round(bench.stability_rate(bench.revision_flags([p[1] for p in partials])), 3)
                if len(partials) > 1 else None
            ),
            "R1_rewritten": bench.revision_counts(bench.revision_flags([p[1] for p in partials]))[0]
            if len(partials) > 1 else None,
            "R1_compared": bench.revision_counts(bench.revision_flags([p[1] for p in partials]))[1]
            if len(partials) > 1 else None,
            "R2_final_rewrites": sum(1 for ok in r2_flags[1:] if not ok) if len(ftxt) > 1 else None,
            "n_partial": len(partials),
            "n_final": len(finals),
            "n_draft_mt": len(g["draft"]),
            "n_final_mt": len(g["mt"]),
            "src_len": len(fin_ref[1]) if fin_ref else 0,
            "dst_len": len(g["mt"][-1][1]) if g["mt"] else 0,
            "placeholder_only": bool(ph) and not exact,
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
) -> dict:
    keys = [
        "L1_first_char_ms", "L2_stable_ms", "L3_final_ms", "L3p_placeholder_ms",
        "L4_mt_first_ms", "L5_mt_final_ms",
        "L6_paint_after_partial_ms", "L6_paint_after_mt_ms",
        "L3_minus_engine_ms",
        "R1_prefix_stable", "R2_final_rewrites",
    ]
    # 每个指标的分母要写清楚：不是"所有行"，而是"这条指标定义上适用的行"。
    # 否则 n=1 的 P95 会被当成全量结论，或者 L1 拿"被切出来的行"凑数。
    elig = {
        "L1_first_char_ms": sum(1 for r in rows if r["born_by"] == "partial"),
        "L2_stable_ms": sum(1 for r in rows if r["born_by"] == "partial"),
        "L3_final_ms": sum(1 for r in rows if r["n_final"] > 0),
        "L3p_placeholder_ms": sum(1 for r in rows if r["n_final"] > 0),
        "L4_mt_first_ms": sum(1 for r in rows if r["L4_applicable"]),
        "L5_mt_final_ms": sum(1 for r in rows if r["n_final_mt"] > 0),
        "R1_prefix_stable": sum(1 for r in rows if r["n_partial"] > 1),
        "R2_final_rewrites": sum(1 for r in rows if r["n_final"] > 1),
        "L6_paint_after_partial_ms": sum(1 for r in rows if r["n_partial"] > 0),
        "L6_paint_after_mt_ms": sum(1 for r in rows if r["n_final_mt"] > 0),
        "L3_minus_engine_ms": sum(1 for r in rows if r["n_final"] > 0),
    }
    metrics: dict[str, dict] = {}
    for k in keys:
        vals = [r[k] for r in rows if r.get(k) is not None]
        if not vals:
            if k in elig and elig[k]:
                metrics[k] = {"n": 0, "eligible": elig[k], "failed": elig[k], "p50": None}
            continue
        metrics[k] = {
            "n": len(vals),
            "eligible": elig.get(k, len(vals)),
            "p50": round(bench.pct(vals, 50), 1),
            "p90": round(bench.pct(vals, 90), 1),
            "p95": round(bench.pct(vals, 95), 1),
            "max": round(max(vals), 1),
            "mean": round(statistics.fmean(vals), 1),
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
    }

    return {
        "rows": len(rows),
        "rows_measurable": sum(1 for r in rows if r["L1_first_char_ms"] is not None),
        "rows_born_by_final": sum(1 for r in rows if r["born_by"] != "partial"),
        "rows_with_draft_shown": sum(1 for r in rows if r["n_draft_mt"] > 0),
        "rows_with_final_mt_shown": sum(1 for r in rows if r["n_final_mt"] > 0),
        "rows_mt_unpaired": sum(1 for r in rows if r["n_final_mt"] > 0 and not r["mt_paired"]),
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
        "clock_ok": clock_ok,
        "clock_reason": reason,
        "clock_slope": round(bench.clock.slope(), 4),
        "clock_samples": len(bench.clock),
        "dropped_frames": dropped_frames,
        "lag_max_ms": round(lag_max_ms, 1),
        "errors": col.errors[:5],
        "metrics": metrics,
        "mt": mt,
    }


# --------------------------------------------------------------------- 单轮
def run_round(args, audio: np.ndarray, cfg: AppConfig, round_id: int, outdir: Path) -> dict:
    bench.clock.clear()
    clip = Path(args.audio)
    tag = args.tag or clip.stem.replace(" ", "_")
    base = f"{time.strftime('%Y%m%d_%H%M%S')}_{tag}_{args.provider}_{args.lang}-{args.dst}_r{round_id}"
    jsonl = outdir / f"{base}.jsonl"

    col = Collector()
    bench.bind(
        jsonl,
        provider=args.provider, mt=cfg.mt.provider, src=args.lang, dst=args.dst,
        clip=clip.name, clip_dur=round(audio.size / cfg.audio.samplerate, 2),
        sr=cfg.audio.samplerate, block_ms=cfg.audio.block_ms, pacing=args.pacing,
        vad_silence_ms=cfg.vad.min_silence_ms, max_segment_s=cfg.vad.max_segment_s,
        round=round_id, platform=f"{platform.system()} {platform.release()}",
        python=platform.python_version(), store_text=bench.ALLOW_TEXT,
    )
    bench.subscribe(lambda rec: _route(rec, col))

    eng = Engine(cfg, col)
    eng.prepare()
    eng.start(capture=False)
    frame_zero: float | None = None
    try:
        blocks = feed(eng, audio, cfg.audio.samplerate, cfg.audio.block_frames, args.pacing)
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
    finally:
        eng.stop()
        time.sleep(0.2)

    ok = bench.clock.realtime and (eng.dropped_frames == 0)
    reason = bench.clock.invalid_reason or ("dropped_frames" if eng.dropped_frames else "")
    rows = analyze(
        col, round_id, ok, frame_zero=bench.rel(frame_zero) if frame_zero is not None else None
    )
    summary = summarize(rows, ok, reason, col, eng.dropped_frames, eng.lag_ms_max)
    summary.update(
        provider=args.provider, mt_provider=cfg.mt.provider, src=args.lang, dst=args.dst,
        clip=clip.name, pacing=args.pacing, round=round_id,
    )
    # 注意顺序：**先写摘要、再关闭、关闭之后才取最终状态**。
    # 刷盘与关文件的失败只可能发生在这两步里，提前读状态会把坏日志报成"有效基准"。
    finish_round(summary, bench.note, bench.close, bench.status)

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


# --------------------------------------------------------------------- 入口
def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("audio")
    ap.add_argument("--provider", default="aliyun")
    ap.add_argument("--lang", default="zh", help="源语言 zh / en")
    ap.add_argument("--dst", default="en", help="目标语言；留空 = 只识别")
    ap.add_argument("--mt", default="", help="覆盖翻译引擎；留空用配置里的")
    ap.add_argument("--rounds", type=int, default=1)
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

    for i in range(1, args.rounds + 1):
        res = run_round(args, audio, cfg, i, outdir)
        s = res["summary"]
        print(f"\n=== 第 {i} 轮  rows={s['rows']} 可测={s['rows_measurable']} "
              f"clock_ok={s['clock_ok']} {s['clock_reason']}")
        if not s.get("evidence_ok", True):
            print(f"  ⚠ 观测失败：{s.get('log_error', '')}｜本轮日志不完整，不作为有效基准")
        for k, m in s["metrics"].items():
            print(f"  {k:<28} n={m['n']:<3} p50={m['p50']:>8}  p95={m['p95']:>8}")
        j = s["mt"]
        if j["jobs"]:
            print(f"  MT 作业 {j['jobs']}（草稿 {j['drafts']}）"
                  f" 排队 p50/p95 {j['wait_p50']}/{j['wait_p95']}ms"
                  f" 调用 p50/p95 {j['call_p50']}/{j['call_p95']}ms")
        print(f"  → {res['jsonl'].name}")

    print("\n注：L1/L2/L4 以本行开口为基准，L3/L5 以本行最后一句话尾为基准；"
          "L6 是绘制事件，不等于屏幕光子。")
    shutil.rmtree(tmpdir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
