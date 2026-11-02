"""离屏渲染两个窗口，产出验收截图（不需要真实显示器）。

    QT_QPA_PLATFORM=offscreen python tools/shot_ui.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# 离屏插件用的是基础字体库，必须显式指向系统字体目录，否则中文全是方块
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from echobridge.config import AppConfig  # noqa: E402
from echobridge.events import Event  # noqa: E402
from echobridge.ui.fonts import apply_ui_font  # noqa: E402
from echobridge.ui.overlay import Overlay  # noqa: E402
from echobridge.ui.panel import ControlPanel  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "docs"

SCRIPT = [
    (1, "各位同事，今天上午我们讨论三件事。", "Good morning everyone. We have three items to cover today."),
    (2, "第一，第三季度的安全检查结果。", "First, the safety inspection results for Q3."),
    (3, "第二，隐患整改的完成率还不到八成。", "Second, the rectification completion rate is still below 80%."),
]


def main() -> int:
    app = QApplication(sys.argv)
    print("字体:", apply_ui_font(app))
    cfg = AppConfig.load()

    panel = ControlPanel(cfg)
    panel.resize(520, 760)
    panel.set_running(True)
    for seg_id, src, dst in SCRIPT:
        panel.apply_event(Event("partial", seg_id, src))
        panel.apply_event(Event("translation", seg_id, dst))
    panel.apply_event(Event("metric", meta={"首字_ms": 574.0, "落句_ms": 660.0, "翻译_ms": 386.0, "可见_ms": 1046.0}))
    panel.show()
    app.processEvents()
    panel.grab().save(str(OUT / "shot_panel.png"))

    overlay = Overlay(cfg)
    overlay.setFixedWidth(1080)
    for seg_id, src, dst in SCRIPT:
        overlay.apply_event(Event("partial", seg_id, src))
        overlay.apply_event(Event("draft_translation" if seg_id == 3 else "translation", seg_id, dst))
    overlay.show()
    app.processEvents()

    shot = overlay.grab().toImage()
    # 合成到一块深色底上，模拟叠在会议画面上的实际观感
    canvas = QImage(shot.size(), QImage.Format.Format_ARGB32)
    canvas.fill(QColor("#0b1220"))
    p = QPainter(canvas)
    g = QLinearGradient(0, 0, canvas.width(), canvas.height())
    g.setColorAt(0.0, QColor("#131c2b"))
    g.setColorAt(1.0, QColor("#1d2a3d"))
    p.fillRect(canvas.rect(), g)
    p.drawImage(QPoint(0, 0), shot)
    p.end()
    canvas.save(str(OUT / "shot_overlay.png"))

    print("saved:", OUT / "shot_panel.png", OUT / "shot_overlay.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
