"""识别和翻译模型共用的费用图标和悬停提示。"""

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QStyledItemDelegate, QStyleOptionViewItem

from .icon_library import ui_icon


def set_model_item(combo, row, cap, label: str = ""):
    combo.setItemText(row, label or cap.choice_label())
    if cap.pricing:
        combo.setItemData(row, cap.pricing, Qt.ItemDataRole.AccessibleDescriptionRole)
        combo.setItemData(row, cap.pricing_tooltip(), Qt.ItemDataRole.ToolTipRole)


class PricingDelegate(QStyledItemDelegate):
    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if index.data(Qt.ItemDataRole.AccessibleDescriptionRole):
            color = option.palette.color(QPalette.ColorRole.Text).name()
            option.icon = ui_icon("pricing-info", color)
            option.features |= QStyleOptionViewItem.ViewItemFeature.HasDecoration
            option.decorationSize = QSize(16, 16)
            option.decorationPosition = QStyleOptionViewItem.Position.Right
