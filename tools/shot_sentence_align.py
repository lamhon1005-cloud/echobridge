"""离屏渲染「一句话一行」的效果图 —— 02 截图那个场景的修复验收。

    QT_QPA_PLATFORM=offscreen PYTHONPATH=src .venv/Scripts/python.exe tools/shot_sentence_align.py
    ... --legacy      # 复现改前的样子（每段一行、断在半句），做对比用

输入是 02 截图里火山的四段原文，一字未改。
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
from echobridge.subtitle import RowAssembler  # noqa: E402
from echobridge.ui.fonts import apply_ui_font  # noqa: E402
from echobridge.ui.panel import ControlPanel  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "docs"

SEGS = [
    "Let me just set the record straight. It is a privilege to cover this White House. "
    "It's a privilege to be the White House press.",
    "secretary. Nobody has the right to go into the Oval Office and ask the president "
    "of the United States questions, that's an.",
    "invitation that is given. And there are hundreds of outlets on this campus, "
    "many of you in this room who don't have the.",
    "privilege of being part of that pool.",
]

ZH = (
    "让我澄清一下。我很荣幸能报道白宫。能成为白宫新闻秘书是一种荣幸。"
    "没有人有权进入椭圆形办公室向美国总统提问，这是一种被给予的邀请。"
    "这个校园里有数百个媒体机构，在座的许多人没有每天成为这个群体一部分的特权。"
)


def main() -> int:
    legacy = "--legacy" in sys.argv
    app = QApplication(sys.argv)
    print("字体:", apply_ui_font(app))
    cfg = AppConfig.load()
    cfg.asr.language = "en"

    panel = ControlPanel(cfg)
    panel.resize(780, 820)
    panel.set_running(True)
    panel.show()
    app.processEvents()

    if legacy:
        # 改前：一段一行，行号就是段号（复现 02 截图）。译文不铺，
        # 这张图要看的只是「英文断在哪里」。
        for i, t in enumerate(SEGS, 1):
            panel.apply_event(Event("final", i, t))
        app.processEvents()
        out = OUT / "shot_sentence_align_before.png"
    else:
        rows = RowAssembler()
        for i, t in enumerate(SEGS, 1):
            row_id, full, _closed = rows.commit(i, t)
            panel.apply_event(Event("final", row_id, full))
            if i == len(SEGS):
                panel.apply_event(Event("translation", row_id, ZH))
        app.processEvents()
        out = OUT / "shot_sentence_align_after.png"

    blocks = [b for items in panel._blocks.values() for b in items]
    print("块数:", len(blocks))
    for i, b in enumerate(blocks, 1):
        print(f"--- 块 {i} ---")
        print("原文:", b.src.text().replace("\n", " / "))
        print("译文:", b.dst.text().replace("\n", " / "))

    panel.grab().save(str(out))
    print("saved:", out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
