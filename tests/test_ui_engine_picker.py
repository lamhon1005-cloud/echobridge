from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QHelpEvent
from PySide6.QtWidgets import QApplication, QStyle, QStyleOptionViewItem, QToolTip

from echobridge import capabilities as caps
from echobridge.config import AppConfig
from echobridge.ui.panel import ControlPanel
from echobridge.ui.settings import SettingsDialog


def test_engine_order_badges_and_pricing_on_hover():
    app = QApplication.instance() or QApplication([])
    cfg = AppConfig()
    cfg.asr.provider = "azure_speech"
    panel = ControlPanel(cfg)
    settings = SettingsDialog(cfg)
    combo = panel.cmb_engine

    def hover_price(view, index, cap):
        view.scrollTo(index)
        app.processEvents()
        option = QStyleOptionViewItem()
        view.initViewItemOption(option)
        option.rect = view.visualRect(index)
        view.itemDelegateForIndex(index).initStyleOption(option, index)
        assert not option.icon.isNull()
        assert option.decorationPosition == QStyleOptionViewItem.Position.Right
        icon = view.style().subElementRect(QStyle.SE_ItemViewItemDecoration, option, view)
        pos = icon.center()
        assert view.indexAt(pos) == index
        app.sendEvent(view.viewport(), QHelpEvent(QEvent.ToolTip, pos, view.viewport().mapToGlobal(pos)))
        assert cap.pricing and QToolTip.text() == cap.pricing_tooltip()
        QToolTip.hideText()

    try:
        panel.show()
        combo.showPopup()
        rows = [i for i in range(combo.count()) if combo.itemData(i)]
        keys = [combo.itemData(i) for i in rows]
        assert keys[:7] == ["gemini_transcribe", "azure_mai_sdk", "qwen_cloud_asr", "google",
                            "azure_translate", "azure_speech", "qwen_translate"]
        assert set(keys) == {cap.key for cap in caps.ASR_CAPS.values() if cap.ui}
        for pos, row in enumerate(rows):
            cap = caps.ASR_CAPS[keys[pos]]
            badge = "推荐" if pos < 4 else "免费" if pos < 6 else "测试免费"
            assert combo.itemText(row) == f"（{badge}）{cap.short}"
            hover_price(combo.view(), combo.model().index(row, 0), cap)
        combo.hidePopup()
        settings.show()
        for key in keys:
            route = (key, "") if key in caps.LOCAL_ASR else ("asr", key)
            item = settings._nav_items[route]
            item.parent().setExpanded(True)
            assert item.text(0) == combo.itemText(combo.findData(key))
            hover_price(settings.navigation, settings.navigation.indexFromItem(item), caps.ASR_CAPS[key])
        assert combo.currentData() == cfg.asr.provider == "azure_speech"
    finally:
        combo.hidePopup()
        settings.close()
        panel.close()
