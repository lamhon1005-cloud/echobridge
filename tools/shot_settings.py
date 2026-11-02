"""离屏渲染设置面板，用于验收界面。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

from PySide6.QtWidgets import QApplication  # noqa: E402

from echobridge.config import AppConfig  # noqa: E402
from echobridge.ui.fonts import apply_ui_font  # noqa: E402
from echobridge.ui.settings import SettingsDialog  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "docs"


def main() -> int:
    app = QApplication(sys.argv)
    apply_ui_font(app)
    cfg = AppConfig.load()
    # 演示态：把两种云端都选上，展示凭据与设备区块
    cfg.asr.provider = "aliyun"
    cfg.mt.provider = "baidu"
    cfg.mt.source_lang = "zh"
    cfg.mt.target_lang = "en"
    cfg.baidu.app_id = "12345678"
    cfg.baidu.api_key = "demo-api-key-abcdefg"
    cfg.baidu.secret_key = "demo-secret-key-hijklmn"
    cfg.mt.api_key = "sk-demo-demo-demo"
    cfg.azure.endpoint = "https://echobridge-demo.cognitiveservices.azure.com"
    cfg.azure.region = "swedencentral"
    cfg.aliyun.access_key_id = "LTAI5tDemoKeyId"
    cfg.aliyun.access_key_secret = "demo-secret-value"
    cfg.aliyun.app_key = "aBcDeFgHiJkLmNoP"
    cfg.aliyun.area = "cn-shanghai"
    cfg.aliyun.vocabulary_id = "vocab-a1b2c3"
    cfg.azure.api_key = "0123456789abcdef0123456789abcdef"
    cfg.azure.deployment = "mai-transcribe-2"
    cfg.azure.phrases = ["格力电器", "隐患整改", "GB 50016"]
    cfg.fanyi.app_id = "2025010100"
    cfg.fanyi.secret_key = "demo-fanyi-secret"

    dlg = SettingsDialog(cfg)
    dlg.resize(700, 1240)
    dlg.show()
    app.processEvents()
    dlg.grab().save(str(OUT / "shot_settings.png"))
    print("saved:", OUT / "shot_settings.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
