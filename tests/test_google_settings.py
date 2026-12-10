"""设置页 Google 模型与区域联动逻辑测试。"""

from __future__ import annotations

import os
from copy import deepcopy

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from echobridge.config import AppConfig
from echobridge.ui.google_options import compatible_location
from echobridge.ui.settings import SettingsDialog


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize(
    ("model", "current", "lang", "expected"),
    [
        ("chirp_3", "global", "zh", "us"),
        ("chirp_3", "us-central1", "zh", "us"),
        ("chirp_3", "eu", "zh", "eu"),
        ("chirp_3", "us", "zh", "us"),
        ("long", "us", "zh", "global"),
        ("long", "eu", "zh", "global"),
        ("long", "global", "zh", "global"),
        ("short", "global", "zh", "global"),
        ("short", "us", "zh", "us"),
        ("short", "eu", "zh", "global"),
        ("chirp_2", "us", "zh", "us-central1"),
        ("chirp_2", "global", "zh", "us-central1"),
        ("chirp_2", "us-central1", "zh", "us-central1"),
        ("telephony", "us", "en", "global"),
        ("telephony", "global", "en", "global"),
    ],
)
def test_compatible_location_rules(model, current, lang, expected):
    assert compatible_location(model, current, lang) == expected


def test_settings_auto_switches_google_area_on_model_change(qapp):
    cfg = AppConfig()
    cfg.mt.source_lang = "zh"
    cfg.google.model = "long"
    cfg.google.area = "global"

    dlg = SettingsDialog(cfg, None, on_update=lambda release: None)
    try:
        assert dlg.cmb_g_model.currentData() == "long"
        assert dlg.cmb_g_area.currentData() == "global"

        # long@global -> chirp_3：自动切到 us
        dlg._select(dlg.cmb_g_model, "chirp_3")
        assert dlg.cmb_g_area.currentData() == "us"
        assert "已自动将区域从 global 切到 us" in dlg.lab_google.text()

        # 手动把区域切到 eu，不应被拦住，且提示清空自动切换后缀
        dlg._select(dlg.cmb_g_area, "eu")
        assert dlg.cmb_g_area.currentData() == "eu"
        assert "已自动将区域" not in dlg.lab_google.text()

        # chirp_3@eu -> long：eu 对 long 未验证可用，自动切到 global
        dlg._select(dlg.cmb_g_model, "long")
        assert dlg.cmb_g_area.currentData() == "global"
        assert "已自动将区域从 eu 切到 global" in dlg.lab_google.text()

        # long@global -> short：global 已兼容 short，保持 global
        dlg._select(dlg.cmb_g_model, "short")
        assert dlg.cmb_g_area.currentData() == "global"
        assert "已自动将区域" not in dlg.lab_google.text()

        # short@global -> chirp_2：自动切到 us-central1
        dlg._select(dlg.cmb_g_model, "chirp_2")
        assert dlg.cmb_g_area.currentData() == "us-central1"
        assert "已自动将区域从 global 切到 us-central1" in dlg.lab_google.text()

        # _collect 采集到联动后的模型与区域
        draft = deepcopy(cfg)
        dlg._collect(draft)
        assert draft.google.model == "chirp_2"
        assert draft.google.area == "us-central1"
    finally:
        dlg.deleteLater()


def test_settings_fill_fields_preserves_existing_incompatible_config(qapp):
    """打开设置页时忠实回显 config.json 中的旧值，不在初始化阶段静默改写。"""
    cfg = AppConfig()
    cfg.mt.source_lang = "zh"
    cfg.google.model = "chirp_3"
    cfg.google.area = "global"

    dlg = SettingsDialog(cfg, None, on_update=lambda release: None)
    try:
        assert dlg.cmb_g_model.currentData() == "chirp_3"
        assert dlg.cmb_g_area.currentData() == "global"
        assert dlg.lab_google.text().startswith("✗")
    finally:
        dlg.deleteLater()
