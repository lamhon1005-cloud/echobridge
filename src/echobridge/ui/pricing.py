"""在识别选项右侧显示费用提示图标，保留 Qt 原生行选择和悬停行为。"""

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QStyledItemDelegate, QStyleOptionViewItem

from .icon_library import ui_icon


class PricingDelegate(QStyledItemDelegate):
    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if index.data(Qt.ItemDataRole.AccessibleDescriptionRole):
            color = option.palette.color(QPalette.ColorRole.Text).name()
            option.icon = ui_icon("pricing-info", color)
            option.features |= QStyleOptionViewItem.ViewItemFeature.HasDecoration
            option.decorationSize = QSize(16, 16)
            option.decorationPosition = QStyleOptionViewItem.Position.Right
