"""安装包脱敏：打包前的配置必须一个凭证都不剩。

v0.3.5 首版安装包把开发机的整份 config.json 打了进去，公开后等于公开九家云服务的密钥。
这个测试盯住两件事：已知凭证字段全部清空、模型路径之类的非凭证字段不被误伤。
"""

from __future__ import annotations

import json

from echobridge.config import CREDENTIAL_FIELDS, clear_credentials


def test_clear_credentials_blanks_every_known_field():
    raw = {
        "baidu": {"app_id": "123", "api_key": "k" * 20, "secret_key": "s" * 32},
        "azure": {"api_key": "a" * 84, "endpoint": "https://example.test"},
        "google": {"service_account_file": "secrets/x.json", "access_token": ""},
        "local_inference": {"llama_bin": "llama-bin/llama-server.exe"},
        "update": {"check_on_start": True},
    }
    cleared = clear_credentials(raw)

    assert "baidu.api_key" in cleared and "google.service_account_file" in cleared
    for section, key in CREDENTIAL_FIELDS:
        block = raw.get(section)
        if isinstance(block, dict) and key in block:
            assert block[key] == "", f"{section}.{key} 没被清空"
    # 非凭证字段保持原样
    assert raw["azure"]["endpoint"] == "https://example.test"
    assert raw["local_inference"]["llama_bin"] == "llama-bin/llama-server.exe"
    assert raw["update"]["check_on_start"] is True
    # 返回的只有字段名，绝不带值
    assert all("k" * 10 not in name for name in cleared)


def test_clear_credentials_is_idempotent_and_survives_missing_sections():
    raw = {"baidu": {"api_key": "abc"}, "aliyun": "not-a-dict"}
    assert clear_credentials(raw) == ["baidu.api_key"]
    assert clear_credentials(raw) == []
    json.dumps(raw)  # 清完仍是可序列化的普通结构
