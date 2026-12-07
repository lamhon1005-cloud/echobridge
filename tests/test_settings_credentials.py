"""设置页「凭证包」的接线：页面在不在、预览给不给全文、导入后再保存会不会把凭证抹掉。

只验接线，不弹真实对话框（导出/导入的对话框路径靠 `test_credential_pack.py` 覆盖）。
**绝不调 `_save()`**——那会覆盖本机真实的 config.json。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from copy import deepcopy

import pytest
from PySide6.QtWidgets import QApplication

from echobridge import credential_pack as cp
from echobridge.config import AppConfig
from echobridge.ui.settings import SettingsDialog


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_settings_lists_credentials_page(qapp):
    dlg = SettingsDialog(AppConfig(), None, on_update=lambda release: None)
    assert ("credentials", "") in dlg._nav_items
    assert dlg.ed_pack_pw.echoMode().name == "Password"
    dlg.deleteLater()


def test_preview_masks_every_value(qapp, tmp_path):
    cfg = AppConfig()
    cfg.baidu.app_id = "100000001"
    cfg.baidu.secret_key = "0123456789abcdef0123456789abcdef"
    cfg.volc.api_key = "v" * 36
    dest = tmp_path / "pack.ebcred"
    cp.export_pack(cfg.to_dict(), dest, "180523", secrets_dir=tmp_path / "none")

    dlg = SettingsDialog(AppConfig(), None, on_update=lambda release: None)
    text = dlg._pack_preview(cp.read_pack(dest, "180523"))
    dlg.deleteLater()

    assert "百度语音" in text and "火山引擎" in text
    assert "100000001" not in text
    assert "0123456789abcdef0123456789abcdef" not in text
    assert "v" * 36 not in text
    assert "覆盖" in text


def test_import_then_save_keeps_credentials(qapp, tmp_path):
    """导入后必须回填控件：否则接着点「保存并应用」会把空输入框写回配置。"""
    source = AppConfig()
    source.baidu.app_id = "100000001"
    source.baidu.api_key = "abcdefghijklmnopqrstuvwx"
    source.dashscope.api_key = "sk-" + "d" * 113
    source.google.service_account_file = ""
    dest = tmp_path / "pack.ebcred"
    cp.export_pack(source.to_dict(), dest, "180523", secrets_dir=tmp_path / "none")

    cfg = AppConfig()
    dlg = SettingsDialog(cfg, None, on_update=lambda release: None)
    applied = cp.apply_pack(cp.read_pack(dest, "180523"), cfg, secrets_dir=tmp_path / "out")
    dlg._sync_credential_widgets()

    # 模拟用户接着点「保存并应用」：_collect 从控件取值
    draft = deepcopy(cfg)
    dlg._collect(draft)
    dlg.deleteLater()

    assert "baidu.app_id" in applied
    assert draft.baidu.app_id == "100000001"
    assert draft.baidu.api_key == "abcdefghijklmnopqrstuvwx"
    assert draft.dashscope.api_key == "sk-" + "d" * 113
