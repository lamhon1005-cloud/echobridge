"""整链路冒烟：真实 ASR + 真实事件 + Qt 跨线程投递，最后看面板里有没有字。

    QT_QPA_PLATFORM=offscreen python tools/smoke_ui.py samples/speech_zh.mp3
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

from echobridge.audio.util import load_wav  # noqa: E402
from echobridge.config import AppConfig  # noqa: E402
from echobridge.ui.app import Application  # noqa: E402


def main() -> int:
    wav_path = sys.argv[1] if len(sys.argv) > 1 else "samples/speech_zh.mp3"
    cfg = AppConfig.load()
    cfg.mt.provider = "passthrough"

    ui = Application(cfg)
    ui.panel.show()
    ui.overlay.show()
    ui.engine.prepare()
    ui.engine.start(capture=False)

    audio = load_wav(wav_path)
    n = cfg.audio.block_frames
    t0 = time.perf_counter()
    for i in range(0, audio.size, n):
        ui.engine.push(audio[i : i + n])
        target = t0 + (i + n) / 16000
        while time.perf_counter() < target:
            ui.app.processEvents()
            time.sleep(0.002)
    ui.engine.push(__import__("numpy").zeros(16000, dtype="float32"))
    deadline = time.time() + 4
    while time.time() < deadline:
        ui.app.processEvents()
        time.sleep(0.01)
    ui.engine.stop()
    ui.app.processEvents()

    blocks = list(ui.panel._flat)
    print(f"面板字幕块数: {len(blocks)}")
    for i, w in enumerate(blocks, 1):
        print(f"  #{i} seg={w.seg_id} 原:{w.src.text()}")
        print(f"      译:{w.dst.text()}")
    print("悬浮窗块数:", len(ui.overlay._flat))
    ok = len(blocks) > 0 and len(ui.overlay._flat) > 0
    print("结果:", "通过" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
