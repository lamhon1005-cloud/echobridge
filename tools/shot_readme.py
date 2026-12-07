"""首页（README）用的截图：主面板、悬浮字幕条、设置页两页。

**只用出厂默认配置**（`AppConfig()`），绝不 `AppConfig.load()`——首页图会公开，
开发机 config.json 里的任何一项凭证都不能出现在画面里。演示文字是写死的会议示例。

    QT_QPA_PLATFORM=offscreen python tools/shot_readme.py
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# 离屏插件用的是基础字体库，必须显式指向系统字体目录，否则中文全是方块
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from echobridge.config import AppConfig  # noqa: E402
from echobridge.events import Event  # noqa: E402
from echobridge.ui.fonts import apply_ui_font  # noqa: E402
from echobridge.ui.overlay import Overlay  # noqa: E402
from echobridge.ui.panel import ControlPanel  # noqa: E402
from echobridge.ui.settings import SettingsDialog  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "docs"

SCRIPT = [
    (1, "各位同事，今天上午我们讨论三件事。", "Good morning everyone. We have three items to cover today."),
    (2, "第一，第三季度的安全检查结果。", "First, the safety inspection results for Q3."),
    (3, "第二，隐患整改的完成率还不到八成。", "Second, the rectification completion rate is still below 80%."),
]


def demo_config() -> AppConfig:
    """出厂默认 + 演示用的语言方向。凭证一律留空。"""
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.mt.source_lang = "zh"
    cfg.mt.target_lang = "en"
    # 悬浮条固定显示两段（上一句 + 当前句）：段数写死，高度给够两段的硬目标
    cfg.ui.overlay_rows = 2
    cfg.ui.overlay_height = 215
    return cfg


def on_dark(widget) -> QImage:
    """把半透明的悬浮条合成到深色底上，模拟叠在会议画面上的观感。"""
    shot = widget.grab().toImage()
    canvas = QImage(shot.size(), QImage.Format.Format_ARGB32)
    canvas.fill(QColor("#0b1220"))
    painter = QPainter(canvas)
    gradient = QLinearGradient(0, 0, canvas.width(), canvas.height())
    gradient.setColorAt(0.0, QColor("#131c2b"))
    gradient.setColorAt(1.0, QColor("#1d2a3d"))
    painter.fillRect(canvas.rect(), gradient)
    painter.drawImage(QPoint(0, 0), shot)
    painter.end()
    return canvas


def main() -> int:
    app = QApplication(sys.argv)
    print("字体:", apply_ui_font(app))

    panel = ControlPanel(demo_config())
    panel.resize(1040, 720)
    panel.set_running(True)
    for seg_id, src, dst in SCRIPT:
        panel.apply_event(Event("partial", seg_id, src))
        panel.apply_event(Event("translation", seg_id, dst))
    panel.apply_event(Event("metric", meta={"首字_ms": 574.0, "落句_ms": 660.0,
                                            "翻译_ms": 386.0, "可见_ms": 1046.0}))
    panel.show()
    app.processEvents()
    panel.grab().save(str(OUT / "shot_panel.png"))
    panel.hide()

    overlay = Overlay(demo_config())
    overlay.setFixedWidth(1080)
    for seg_id, src, dst in SCRIPT:
        overlay.apply_event(Event("partial", seg_id, src))
        overlay.apply_event(Event("translation", seg_id, dst))
    overlay.show()
    app.processEvents()
    on_dark(overlay).save(str(OUT / "shot_overlay.png"))
    overlay.hide()

    for page, name in (("credentials", "shot_settings.png"), ("overlay", "shot_settings_overlay.png")):
        dlg = SettingsDialog(demo_config())
        dlg.resize(980, 680)
        dlg.show()
        app.processEvents()
        item = dlg._nav_items.get((page, ""))
        if item is not None:
            dlg.navigation.setCurrentItem(item)
            app.processEvents()
        dlg.grab().save(str(OUT / name))
        dlg.hide()
        dlg.deleteLater()

    print("saved:", ", ".join(p.name for p in sorted(OUT.glob("shot_*.png"))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
