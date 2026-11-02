"""离屏渲染「字幕流按句分块」的效果图，用来验收排版（不显示真实窗口）。

    QT_QPA_PLATFORM=offscreen PYTHONPATH=src .venv/Scripts/python.exe tools/shot_blocks.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

from PySide6.QtWidgets import QApplication  # noqa: E402

from echobridge.config import AppConfig  # noqa: E402
from echobridge.events import Event  # noqa: E402
from echobridge.ui.fonts import apply_ui_font  # noqa: E402
from echobridge.ui.panel import ControlPanel  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "docs"

# 一段英文里塞 3 句 + 一段 2 句，看分块是否按 3 句/2 句切开
EN = (
    "Marketing is about value. This is a very complicated world, it's a very noisy world, "
    "and. We're not going to get a chance to get people to remember much about us. "
    "No company. And so we have to be really clear on what we want them to know about us."
)
ZH = (
    "营销讲的是价值。这是一个非常复杂的世界，也是一个非常嘈杂的世界。"
    "我们不会有机会让人们记住太多关于我们的事。"
    "没有任何公司。所以我们必须非常明确地表明，我们希望他们了解什么。"
)


def main() -> int:
    app = QApplication(sys.argv)
    print("字体:", apply_ui_font(app))
    cfg = AppConfig.load()
    cfg.asr.language = "en"

    panel = ControlPanel(cfg)
    panel.resize(980, 760)
    panel.set_running(True)
    panel.show()
    app.processEvents()          # 先让布局算完，_text_width() 才是真实宽度
    panel.apply_event(Event("final", 1, EN))
    panel.apply_event(Event("translation", 1, ZH))
    app.processEvents()

    blocks = panel._blocks.get(1, [])
    print("块数:", len(blocks))
    for i, b in enumerate(blocks, 1):
        print(f"--- 块 {i} ({b.src.text().count(chr(10)) + 1} 行) ---")
        print(b.src.text())
        print("译文:", b.dst.text())

    panel.grab().save(str(OUT / "shot_stream_blocks.png"))
    print("saved:", OUT / "shot_stream_blocks.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
