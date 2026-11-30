"""Rumble + 本地 MT 组合的端到端时延基准（只读探测，不写 config.json）。

为什么单独一支：现有工具要么只测 ASR（`run_provider.py` 打全量事件流，肉眼数），
要么只测 MT（`bench_local_mt.py` 用固定例句）。调「本地识别 + 本地翻译」这条
纯 CPU 组合时，真正的瓶颈是**两个 llama-server 抢 4 个物理核**，只有把
「说完 → 出字 → 出译」拆开量，才知道该调哪一头。

    .venv\\Scripts\\python.exe tools/bench_pair.py "logs/bench/en60.wav" --lang=en
    .venv\\Scripts\\python.exe tools/bench_pair.py "logs/bench/zh75.wav" --lang=zh --mt-threads=2

指标口径（和 `engine.py` 一致，不另发明）：
- `asr_ms`    = final 事件里的 `finalize_ms`（句尾音频 → 字幕出现），
                本地整段解码的引擎，这一项就是"段长 + 解码"。
- `mt_ms`     = 同段 final → 第一条非草稿 translation 的墙钟差。
- `mt_first_ms` = 同段 final → 第一条草稿/终译（任一种）的墙钟差，即译文首次可见。
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from echobridge.audio.util import blocks, load_wav  # noqa: E402
from echobridge.config import AppConfig  # noqa: E402
from echobridge.drain import stop_and_wait  # noqa: E402
from echobridge.engine import Engine  # noqa: E402


def _stats(values: list[float]) -> dict:
    if not values:
        return {}
    ordered = sorted(values)
    pick = lambda q: ordered[min(len(ordered) - 1, int(q * len(ordered)))]  # noqa: E731
    return {
        "n": len(ordered),
        "mean": round(statistics.fmean(ordered), 1),
        "p50": round(pick(0.5), 1),
        "p90": round(pick(0.9), 1),
        "max": round(ordered[-1], 1),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("wav")
    ap.add_argument("--lang", default="en")
    ap.add_argument("--mt", default="llamacpp")
    ap.add_argument("--model", default="hy-mt3:1.8b")
    ap.add_argument("--fast", action="store_true", help="不限速灌入（测吞吐，不测时延）")
    ap.add_argument("--tag", default="", help="结果里带一个标签，方便排序比较")
    # 断句
    ap.add_argument("--vad-silence", type=int, help="中文断句阈值（vad.min_silence_ms）")
    ap.add_argument("--vad-silence-en", type=int, help="英文断句阈值（vad.min_silence_ms_en）")
    ap.add_argument("--max-seg", type=float, help="段上限（vad.max_segment_s）")
    ap.add_argument("--rumble-silence-en", type=int, help="local_inference.rumble_english_silence_ms")
    # 识别进程
    ap.add_argument("--asr-threads", type=int, help="识别 llama-server 线程数")
    # 翻译进程
    ap.add_argument("--mt-threads", type=int, help="翻译 llama-server 线程数")
    ap.add_argument("--mt-ctx", type=int)
    ap.add_argument("--mt-predict", type=int)
    ap.add_argument("--mt-turns", type=int)
    ap.add_argument("--mt-temp", type=float)
    ap.add_argument("--mt-topp", type=float)
    ap.add_argument("--mt-topk", type=int)
    ap.add_argument("--show", action="store_true", help="打印前几组原文→译文，人工看断句质量")
    ap.add_argument("--short-prompt", action="store_true",
                    help="把翻译提示压到最短（只留目标语言），用来量提示词长度值多少毫秒")
    args = ap.parse_args()

    cfg = AppConfig.load()
    cfg.mode = "asr" if args.mt == "passthrough" else "interp"
    cfg.asr.provider = "rumble2_flash"
    cfg.mt.provider = args.mt
    cfg.local_mt.model = args.model
    cfg.mt.source_lang = args.lang
    cfg.mt.target_lang = "zh" if args.lang == "en" else "en"
    cfg.azure.language = args.lang
    if args.vad_silence:
        cfg.vad.min_silence_ms = args.vad_silence
    if args.vad_silence_en:
        cfg.vad.min_silence_ms_en = args.vad_silence_en
    if args.max_seg:
        cfg.vad.max_segment_s = args.max_seg
    if args.rumble_silence_en:
        cfg.local_inference.rumble_english_silence_ms = args.rumble_silence_en
    if args.asr_threads is not None:
        cfg.local_inference.rumble_threads = args.asr_threads
    if args.mt_threads is not None:
        cfg.local_mt.threads = args.mt_threads
    if args.mt_ctx:
        cfg.local_mt.ctx = args.mt_ctx
    profile = cfg.local_mt.profiles.setdefault(args.model, {})
    if args.mt_predict:
        profile["num_predict"] = args.mt_predict
    if args.mt_temp is not None:
        profile["temperature"] = args.mt_temp
    if args.mt_topp is not None:
        profile["top_p"] = args.mt_topp
    if args.mt_topk is not None:
        profile["top_k"] = args.mt_topk
    if args.mt_turns is not None:
        cfg.mt.context_turns = args.mt_turns

    if args.short_prompt and cfg.mt.provider == "llamacpp":
        from echobridge.mt.llama import LlamaTranslator

        def _short(self, text, context=None, terms=None) -> str:
            return f"译成{self._target}：{text}"

        LlamaTranslator._prompt = _short

    audio = load_wav(args.wav, cfg.audio.samplerate)
    sr, total = cfg.audio.samplerate, audio.size / cfg.audio.samplerate
    events: list = []
    errors: list[str] = []

    def on_event(ev) -> None:
        events.append(ev)
        if ev.kind == "error":
            errors.append(ev.text)

    eng = Engine(cfg, on_event)
    t_prep = time.perf_counter()
    eng.prepare()
    prep_s = time.perf_counter() - t_prep
    eng.start(capture=False)

    t0 = time.perf_counter()
    if args.fast:
        for b in blocks(audio, cfg.audio.block_frames):
            eng.push(b)
        wall = time.perf_counter() - t0
    else:
        fed = 0
        for b in blocks(audio, cfg.audio.block_frames):
            eng.push(b)
            fed += b.size
            target = t0 + fed / sr
            # 必须睡到目标时刻，不能只睡一个 5ms 片：一块音频是 20ms，
            # 只睡 5ms 就等于 4 倍速灌入，量出来的全是积压（踩过）。
            while (remain := target - time.perf_counter()) > 0:
                time.sleep(min(0.005, remain))
        wall = time.perf_counter() - t0

    tail = max(1.6, (cfg.vad.min_silence_ms + 700) / 1000)
    eng.push(np.zeros(int(sr * tail), dtype="float32"))
    deadline = time.time() + 10
    while time.time() < deadline and eng._q.qsize() > 0:
        time.sleep(0.02)
    time.sleep(max(2.0, tail))
    stop_and_wait(eng, 30)
    t_end = time.perf_counter() - t0

    finals = [e for e in events if e.kind == "final" and not e.meta.get("placeholder")]
    seg_dur = [float(e.meta.get("dur_s") or 0) for e in finals]
    # 落句/翻译口径一律取 `metric` 事件（SegmentTiming.snapshot），
    # 和界面右下角显示的是同一套数——`final.meta.finalize_ms` 在本地识别上
    # 恒为 0（迟到定稿没有 end_t），拿它当 ASR 延迟会看到一片 0。
    lag = [float(e.meta.get("落句_ms")) for e in events
           if e.kind == "metric" and "落句_ms" in e.meta]
    tell = [float(e.meta.get("翻译_ms")) for e in events
            if e.kind == "metric" and "翻译_ms" in e.meta]
    vis = [float(e.meta.get("可见_ms")) for e in events
           if e.kind == "metric" and "可见_ms" in e.meta]

    first_seen: dict[int, float] = {}
    final_at: dict[int, float] = {}
    mt_ms: list[float] = []
    for ev in events:
        seg = ev.meta.get("seg")
        if ev.kind == "final" and not ev.meta.get("placeholder"):
            final_at.setdefault(seg, ev.t)
        elif ev.kind in ("translation", "draft_translation") and ev.text:
            first_seen.setdefault(seg, ev.t)
    for seg, t_final in final_at.items():
        if seg in first_seen and first_seen[seg] >= t_final:
            mt_ms.append((first_seen[seg] - t_final) * 1000)

    out = {
        "tag": args.tag,
        "wav": Path(args.wav).name,
        "lang": args.lang,
        "mt": args.mt,
        "model": args.model if args.mt != "passthrough" else "",
        "audio_s": round(total, 1),
        "realtime": not args.fast,
        "prep_s": round(prep_s, 2),
        "feed_s": round(wall, 1),
        "wall_s": round(t_end, 1),
        "finals": len(finals),
        "seg_s": _stats(seg_dur),
        "落句_ms": _stats(lag),
        "翻译_ms": _stats(tell),
        "可见_ms": _stats(vis),
        "first_visible_ms": _stats(mt_ms),
        "errors": errors[:4],
        # 前几条原文/译文：段长改了以后必须先看断点有没有劈开词，
        # 只看毫秒数会把"切得又快又碎"当成调优成功。
        "texts": [e.text[:70] for e in finals[:4]],
        "cfg": {
            "vad": cfg.vad.min_silence_ms,
            "vad_en": cfg.vad.min_silence_ms_en,
            "max_seg": cfg.vad.max_segment_s,
            "asr_threads": cfg.local_inference.rumble_threads,
            "mt_threads": cfg.local_mt.threads,
            "mt_ctx": cfg.local_mt.ctx,
            "turns": cfg.mt.context_turns,
        },
    }
    print(json.dumps(out, ensure_ascii=False), flush=True)

    if args.show:
        src = {e.meta.get("seg"): e.text for e in finals}
        dst: dict[int, str] = {}
        for ev in events:
            if ev.kind == "translation" and ev.text:
                dst[ev.meta.get("seg")] = ev.text
        for seg, text in list(src.items())[:6]:
            print(f"  #{seg} {text[:90]}")
            print(f"     → {dst.get(seg, '（无译文）')[:90]}")

    from echobridge import llama_runtime

    llama_runtime.shutdown_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
