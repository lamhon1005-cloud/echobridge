"""多句连续冒烟：验证去掉 _rearm 之后，第二句起还能不能正常出字。

这是本轮改造最需要盯的场景。README 原来写着"SDK 在第一次 final 之后就不再
吐 recognizing，第二句起连原文都没有，所以每句收完要 stop/start 一次"。
实测否决了这个归因，于是删掉了重启。删掉之后必须证明：

  1. 每一句都有原文（不是只有第一句）；
  2. 句与句之间不串（offset 归属正确，迟到 final 不会贴到下一句）；
  3. 没有被切成两句的半句残留。

用法：
    python tools/smoke_multiturn.py --lang en --turns 3
    python tools/smoke_multiturn.py --lang zh --turns 3 --gap 1.4
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parents[1]
# ECHOBRIDGE_SRC 可以让同一份脚本跑在备份代码上，用来做改造前后的对照
sys.path.insert(0, os.environ.get("ECHOBRIDGE_SRC") or str(HERE / "src"))

from echobridge.audio.util import load_wav  # noqa: E402
from echobridge.config import AppConfig  # noqa: E402
from echobridge.drain import stop_and_wait
from echobridge.engine import Engine  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lang", default="en", choices=["en", "zh"])
    ap.add_argument("--turns", type=int, default=3)
    ap.add_argument("--gap", type=float, default=1.5, help="句间静音秒数")
    ap.add_argument("--tail", type=float, default=3.0, help="尾部静音秒数")
    args = ap.parse_args()

    cfg = AppConfig.load()
    cfg.audio.source = "loopback"  # 不用设备，全靠 push
    if args.lang == "zh":
        cfg.azure.language = "zh"
        cfg.mt.target_lang = "en"
        wav = "samples/speech_zh.mp3"
    else:
        cfg.azure.language = "en"
        cfg.mt.target_lang = "zh"
        wav = "samples/speech_en.mp3"

    one = load_wav(str(HERE / wav), cfg.audio.samplerate)
    gap = np.zeros(int(cfg.audio.samplerate * args.gap), dtype=np.float32)
    tail = np.zeros(int(cfg.audio.samplerate * args.tail), dtype=np.float32)
    audio = np.concatenate([one] + [gap, one] * (args.turns - 1) + [tail])
    print(f"{wav} × {args.turns}  总时长 {audio.size / cfg.audio.samplerate:.1f}s\n")

    events = []
    eng = Engine(cfg, events.append)
    eng.prepare()
    eng.start(capture=False)

    t0 = time.perf_counter()
    sr = cfg.audio.samplerate
    n = cfg.audio.block_frames
    fed = 0
    for i in range(0, audio.size, n):
        block = audio[i:i + n]
        if block.size < n:
            block = np.pad(block, (0, n - block.size))
        eng.push(block)
        fed += n
        target = t0 + fed / sr
        while True:
            remain = target - time.perf_counter()
            if remain <= 0:
                break
            time.sleep(min(0.005, remain))
    print(f"灌音完成 {time.perf_counter() - t0:.1f}s，等待自然落句…")
    time.sleep(args.tail + 1.5)
    stop_and_wait(eng)

    finals = [e for e in events if e.kind == "final"]
    real = [e for e in finals if not e.meta.get("placeholder")]
    placeholder = [e for e in finals if e.meta.get("placeholder")]
    trans = {e.seg_id: e.text for e in events if e.kind == "translation"}

    print("\n---- 落句 ----")
    for e in real:
        mark = "★" if e.seg_id and trans.get(e.seg_id) else " "
        # 绝对时刻：同一段音频、同一台机器，这个数才能横向比
        print(f" {mark} #{e.seg_id} @{e.t - t0:6.2f}s {e.text}")
        if trans.get(e.seg_id):
            print(f"       译 {trans[e.seg_id]}")

    seg_ids = sorted({e.seg_id for e in real})
    print("\n---- 判定 ----")
    print(f" 句数 {len(seg_ids)}（期望 {args.turns}）  占位 {len(placeholder)} 条")
    ok = True
    if len(seg_ids) != args.turns:
        print(f" ✗ 句数不符：{seg_ids}")
        ok = False
    # 每句原文应当明显长于一个词，太短说明被截断
    for e in real:
        if len((e.text or "").strip()) < 8:
            print(f" ✗ #{e.seg_id} 过短，疑似截断：{e.text!r}")
            ok = False
    if placeholder:
        print(f" ! 有 {len(placeholder)} 条占位被真 final 改写（正常，但越少越好）")
    metrics = [e.meta for e in events if e.kind == "metric"]
    for key in ("首字_ms", "落句_ms", "定稿_ms", "改写_ms", "可见_ms"):
        vals = sorted(m[key] for m in metrics if key in m)
        if vals:
            mid = vals[len(vals) // 2]
            print(f" {key:8s} p50={mid:7.1f}  max={max(vals):7.1f}  n={len(vals)}")
    print("\n" + ("全部通过" if ok else "有问题，见上"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
