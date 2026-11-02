"""测 ASR 的实时率（RTF）与单帧解码耗时。

RTF = 处理耗时 / 音频时长。>1 就是跟不上实时，同传无从谈起。
这个数字决定"本地识别"这条路线是否成立，必须在上云之前先量。
"""

from __future__ import annotations

import argparse
import statistics
import time
from pathlib import Path

import numpy as np

from echobridge.asr.sherpa_online import SherpaOnlineAsr
from echobridge.audio.util import load_wav
from echobridge.config import AppConfig


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("wav")
    ap.add_argument("--threads", type=int, default=None)
    ap.add_argument("--block-ms", type=int, default=20)
    args = ap.parse_args()

    cfg = AppConfig.load()
    if args.threads:
        cfg.asr.num_threads = args.threads
    asr = SherpaOnlineAsr(cfg.asr)

    wav = load_wav(args.wav)
    dur = wav.size / 16000
    n = int(16000 * args.block_ms / 1000)
    blocks = [wav[i : i + n] for i in range(0, wav.size, n)]

    t0 = time.perf_counter()
    asr.warmup()
    warm = (time.perf_counter() - t0) * 1000

    asr.reset()
    costs: list[float] = []
    t0 = time.perf_counter()
    for b in blocks:
        asr.accept(b)
        costs.append(asr.last_decode_ms)
    total = time.perf_counter() - t0

    p50 = statistics.median(costs)
    p95 = sorted(costs)[int(len(costs) * 0.95) - 1]
    print(f"音频      : {Path(args.wav).name}  {dur:.2f}s  ({len(blocks)} 帧 @{args.block_ms}ms)")
    print(f"线程      : {cfg.asr.num_threads}")
    print(f"预热      : {warm:.0f} ms")
    print(f"总耗时    : {total:.2f}s")
    print(f"RTF       : {total/dur:.3f}  (<1 才是实时)")
    print(f"单帧解码  : p50={p50:.1f}ms  p95={p95:.1f}ms  max={max(costs):.1f}ms")
    print(f"包络      : 每帧预算 {args.block_ms}ms，p95 占 {p95/args.block_ms*100:.0f}%")
    print(f"识别结果  : {asr.result()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
