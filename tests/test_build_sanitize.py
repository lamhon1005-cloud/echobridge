"""安装包脱敏：打包前的配置必须一个凭证都不剩。

v0.3.5 首版安装包把开发机的整份 config.json 打了进去，公开后等于公开九家云服务的密钥。
这个测试盯住两件事：已知凭证字段全部清空、模型路径之类的非凭证字段不被误伤。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from echobridge.config import CREDENTIAL_FIELDS, clear_credentials


def test_clear_credentials_blanks_every_known_field():
    raw = {
        "baidu": {"app_id": "123", "api_key": "k" * 20, "secret_key": "s" * 32},
        "azure": {"api_key": "a" * 84, "endpoint": "https://example.test"},
        "aliyun": {"app_key_yue": "test-only"},
        "google": {"service_account_file": "secrets/x.json", "access_token": ""},
        "local_inference": {"llama_bin": "llama-bin/llama-server.exe"},
        "update": {"check_on_start": True},
    }
    cleared = clear_credentials(raw)

    assert "baidu.api_key" in cleared and "google.service_account_file" in cleared
    assert "aliyun.app_key_yue" in cleared and raw["aliyun"]["app_key_yue"] == ""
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


# ------------------------------------------------------------------ 出包后复核
def test_workstation_secrets_skips_generic_service_account_fields(tmp_path, monkeypatch):
    """服务账号 JSON 里只认真正的密钥字段。

    `type` / `project_id` / `token_uri` 这类通用串在 Google 自己的库源码里就有，
    逐字节搜会满屏误报（第一次加这道闸就是被它们拦下的）。
    """
    import build_internal as B

    (tmp_path / "secrets").mkdir()
    (tmp_path / "config.json").write_text(json.dumps({
        "baidu": {"api_key": "k" * 24, "app_id": "100000001"},
        "google": {"service_account_file": "secrets/sa.json"},
    }), encoding="utf-8")
    (tmp_path / "secrets" / "sa.json").write_text(json.dumps({
        "type": "service_account",
        "project_id": "demo-project",
        "token_uri": "https://oauth2.googleapis.com/token",
        "private_key": "-----BEGIN PRIVATE KEY-----\n" + "p" * 40,
        "client_email": "svc@demo-project.iam.gserviceaccount.com",
    }), encoding="utf-8")
    monkeypatch.setattr(B, "ROOT", tmp_path)

    values = B.workstation_secrets()
    assert "baidu.api_key" in values and "baidu.app_id" in values
    assert "google.service_account_file" in values
    assert "sa.json:private_key" in values and "sa.json:client_email" in values
    assert not [k for k in values if k.endswith((":type", ":project_id", ":token_uri"))]


def test_credential_hits_scans_payload_and_skips_short_values_in_runtime(tmp_path):
    import build_internal as B

    (tmp_path / "src").mkdir()
    (tmp_path / "runtime" / "Lib").mkdir(parents=True)
    (tmp_path / "src" / "mod.py").write_text("KEY = 'sk-" + "a" * 30 + "'\n", encoding="utf-8")
    (tmp_path / "runtime" / "Lib" / "lib.py").write_text("x = 100000001\n", encoding="utf-8")
    values = {
        "dashscope.api_key": ("sk-" + "a" * 30).encode(),
        "baidu.app_id": b"100000001",
    }

    hits = B.credential_hits(tmp_path, values)
    assert any("mod.py" in h and "dashscope.api_key" in h for h in hits)
    # 短值不进 runtime：第三方代码里撞车概率不为零，误报会让人不敢发版
    assert not [h for h in hits if "runtime" in h]


def test_credential_pack_files_are_refused(tmp_path):
    import build_internal as B

    (tmp_path / "pack.ebcred").write_bytes(b"x")
    (tmp_path / "EchoBridge-凭证包-20261207.zip").write_bytes(b"x")
    (tmp_path / "credentials-backup.zip").write_bytes(b"x")
    (tmp_path / "config.json").write_text("{}", encoding="utf-8")

    found = B.credential_pack_files(tmp_path)
    assert len(found) == 3
    assert "config.json" not in found
