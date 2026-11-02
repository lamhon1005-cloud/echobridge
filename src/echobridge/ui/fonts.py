"""字体选择。

Windows 上优先「微软雅黑 UI」；离屏渲染或精简运行环境里可能只装了 等线/黑体，
按顺序挑第一个真实存在的，避免整屏豆腐块。
"""

from __future__ import annotations

from PySide6.QtGui import QFont, QFontDatabase
from PySide6.QtWidgets import QApplication

CANDIDATES = (
    "Microsoft YaHei UI",
    "Microsoft YaHei",
    "DengXian",
    "SimHei",
    "PingFang SC",
    "Noto Sans CJK SC",
    "Source Han Sans SC",
)


def pick_family(app: QApplication) -> str:
    fams = set(QFontDatabase.families())
    for name in CANDIDATES:
        if name in fams:
            return name
    return app.font().family()


def apply_ui_font(app: QApplication, size: int = 10) -> str:
    family = pick_family(app)
    f = QFont(family, size)
    f.setHintingPreference(QFont.HintingPreference.PreferDefaultHinting)
    app.setFont(f)
    return family
