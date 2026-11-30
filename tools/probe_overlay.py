"""离屏复现字幕显示过程：逐帧抓图，看字幕到底在什么时候消失。

用法：
    python tools/probe_overlay.py --lang zh --turns 2
不依赖麦克风，直接回放 samples 里的音频；overlay 走 offscreen 渲染。
"""

from __future__ import annotations

import argparse
import os
import queue
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from echobridge.audio.util import load_wav  # noqa: E402
from echobridge.config import AppConfig  # noqa: E402
from echobridge.drain import stop_and_wait
from echobridge.engine import Engine  # noqa: E402
from echobridge.events import Event  # noqa: E402
from echobridge.ui.overlay import Overlay  # noqa: E402


def describe(ov: Overlay) -> str:
    parts = []
    for seg_id in ov.order:
        row = ov.rows.get(seg_id)
        if row is None:
            parts.append(f"#{seg_id}=缺行")
            continue
        parts.append(
            f"#{seg_id}[s{len(row.src.text())}|d{len(row.dst.text())}"
            f"|sV{int(row.src.isVisible())}|rV{int(row.isVisible())}]"
        )
    geo = ov.geometry()
    return f"行{len(ov.rows)} y={geo.y()} h={geo.height()} " + " ".join(parts)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lang", default="zh")
    ap.add_argument("--turns", type=int, default=2)
    ap.add_argument("--gap", type=float, default=1.6)
    ap.add_argument("--mode", default="", choices=["", "asr", "interp"])
    ap.add_argument("--provider", default="", help="覆盖 asr.provider")
    ap.add_argument("--out", default="logs/probe")
    ap.add_argument("--snap", type=float, default=0.5, help="抓图间隔（秒）")
    args = ap.parse_args()

    out = HERE / args.out
    out.mkdir(parents=True, exist_ok=True)

    cfg = AppConfig.load()
    if args.lang == "zh":
        cfg.azure.language, cfg.mt.source_lang, cfg.mt.target_lang = "zh", "zh", "en"
        cfg.volc.language, cfg.aliyun.language = "zh-CN", "zh"
        name = "speech_zh.mp3"
    else:
        cfg.azure.language, cfg.mt.source_lang, cfg.mt.target_lang = "en", "en", "zh"
        cfg.volc.language, cfg.aliyun.language = "en-US", "en"
        name = "speech_en.mp3"
    if args.mode:
        cfg.mode = args.mode
    if args.provider:
        cfg.asr.provider = args.provider
    cfg.ui.show_source = True
    print(f"模式 = {cfg.mode}  引擎 = {cfg.asr.provider}  语种 = {cfg.azure.language}->{cfg.mt.target_lang}")

    app = QApplication([])
    ov = Overlay(cfg)
    ov.show()
    app.processEvents()

    evq: queue.Queue[Event] = queue.Queue()
    eng = Engine(cfg, evq.put)
    eng.prepare()

    x = load_wav(str(HERE / "samples" / name), 16000)
    silence = np.zeros(int(16000 * args.gap), dtype=np.float32)
    audio = np.concatenate([x, silence] * args.turns)

    eng.start(capture=False)
    blk = cfg.audio.block_frames
    t0 = time.perf_counter()
    last_snap = 0.0
    frames = 0
    log: list[Event | str] = []

    for i in range(0, audio.size, blk):
        eng.push(audio[i : i + blk])
        wall = (i + blk) / 16000.0
        target = t0 + wall
        while (r := target - time.perf_counter()) > 0:
            time.sleep(min(0.004, r))
        while True:
            try:
                ev = evq.get_nowait()
            except queue.Empty:
                break
            ov.apply_event(ev)
            if ev.kind in ("partial", "final", "translation", "draft_translation"):
                log.append(
                    f"{time.perf_counter()-t0:6.2f}s {ev.kind:16s} #{ev.seg_id} "
                    f"{len(ev.text):3d}字 | {describe(ov)}"
                )
        app.processEvents()
        now = time.perf_counter() - t0
        if now - last_snap >= args.snap:
            last_snap = now
            ov.grab().save(str(out / f"f{frames:04d}_{now:.1f}s.png"))
            log.append(f"{now:6.2f}s [抓图] {describe(ov)}")
            frames += 1

    time.sleep(2.5)
    app.processEvents()
    while True:
        try:
            ov.apply_event(evq.get_nowait())
        except queue.Empty:
            break
    app.processEvents()
    log.append(f"{time.perf_counter()-t0:6.2f}s [收尾] {describe(ov)}")
    ov.grab().save(str(out / "final.png"))
    stop_and_wait(eng)

    text = "\n".join(x_ if isinstance(x_, str) else f"[{x_.kind}]" for x_ in log)
    (out / "trace.txt").write_text(text, encoding="utf-8")
    print("\n".join(text.splitlines()[-45:]))
    print(f"\n共 {frames} 张图 -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
