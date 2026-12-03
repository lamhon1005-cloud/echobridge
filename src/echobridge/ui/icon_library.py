"""EchoBridge 单色 SVG，由 Qt 按控件状态选择图标。"""

from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QByteArray, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

from .theme import ACCENT, TEXT, TEXT_SUB

_NAMES = {}
_DIRECTORY = Path(__file__).with_name("icons")


@lru_cache(maxsize=128)
def ui_icon(name: str, color: str = TEXT, *, checked: bool = False,
            disabled: str = TEXT_SUB) -> QIcon:
    source = (_DIRECTORY / f"{name}.svg").read_bytes()
    variants = [(color, QIcon.Mode.Normal, QIcon.State.Off),
                (disabled, QIcon.Mode.Disabled, QIcon.State.Off)]
    if checked:
        variants.extend([(ACCENT, QIcon.Mode.Normal, QIcon.State.On),
                         (disabled, QIcon.Mode.Disabled, QIcon.State.On)])
    icon = QIcon()
    for tint, mode, state in variants:
        renderer = QSvgRenderer(QByteArray(source.replace(b"currentColor", tint.encode("ascii"))))
        for size in (16, 20, 24, 32, 48, 64):
            pixmap = QPixmap(size, size)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            renderer.render(painter)
            painter.end()
            icon.addPixmap(pixmap, mode, state)
    _NAMES[icon.cacheKey()] = name
    return icon


def themed_button_icons(window, foreground, on_accent):
    from PySide6.QtWidgets import QPushButton

    for button in window.findChildren(QPushButton):
        name = _NAMES.get(button.icon().cacheKey())
        if name:
            color = on_accent if button.objectName() in ("danger","primary") else foreground
            button.setIcon(ui_icon(name,color))
