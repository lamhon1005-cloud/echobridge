"""更新入口的界面接线：顶栏提示、设置页开关。

只验"接上了没有"，不验下载（下载是 `test_update.py` 的事，且要真网络）。
注意 `_collect()` 只写进传入的配置副本——这里绝不调 `_save()`，
否则会覆盖本机真实的 config.json。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from echobridge.config import AppConfig
from echobridge.ui.panel import ControlPanel
from echobridge.ui.settings import SettingsDialog


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_panel_hides_update_button_until_needed(qapp):
    panel = ControlPanel(AppConfig())
    panel.btn_update.hide()
    assert not panel.btn_update.isVisible()

    panel.offer_update("0.3.5")
    assert panel.btn_update.text() == "新版本 v0.3.5"

    panel.clear_update()
    assert not panel.btn_update.isVisible()
    panel.deleteLater()


def test_settings_lists_update_page_and_collects_toggle(qapp):
    cfg = AppConfig()
    cfg.update.check_on_start = True
    dlg = SettingsDialog(cfg, None, on_update=lambda release: None)
    assert ("update", "") in dlg._nav_items
    assert dlg.chk_auto_update.isChecked() is True

    dlg.chk_auto_update.setChecked(False)
    draft = AppConfig()
    dlg._collect(draft)
    assert draft.update.check_on_start is False
    # 原配置不能被改：界面上的改动要等「保存并应用」
    assert cfg.update.check_on_start is True
    dlg.deleteLater()
