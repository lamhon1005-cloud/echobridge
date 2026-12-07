"""凭证包：导出 → 读回 → 导入 的往返，以及每一条安全边界。"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from echobridge import credential_pack as cp
from echobridge.config import AppConfig


def raw_config() -> dict:
    cfg = AppConfig()
    cfg.baidu.app_id = "100000001"
    cfg.baidu.api_key = "abcdefghijklmnopqrstuvwx"
    cfg.baidu.secret_key = "0123456789abcdef0123456789abcdef"
    cfg.fanyi.app_id = "20251234567890123"
    cfg.fanyi.secret_key = "fanyi-secret-key-0123456789"
    cfg.azure.api_key = "a" * 84
    cfg.aliyun.access_key_id = "LTAI5tXXXXXXXXXXXXXXXX"
    cfg.aliyun.access_key_secret = "s" * 30
    cfg.aliyun.app_key = "zh-app-key-000001"
    cfg.aliyun.token = "manual-token-abcdef"
    cfg.volc.api_key = "v" * 36
    cfg.google.access_token = ""
    cfg.dashscope.api_key = "sk-" + "d" * 113
    cfg.tencent.api_key = "sk-" + "t" * 48
    cfg.deepseek.api_key = "sk-" + "e" * 32
    cfg.mt.api_key = "legacy-llm-key-1234"
    # 这些**不是**凭证，绝不能进包
    cfg.audio.device = "秘密设备名"
    cfg.asr.local_model_root = "D:/models"
    cfg.ui.overlay_width = 987654321
    return cfg.to_dict()


@pytest.fixture()
def secrets_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "secrets"
    directory.mkdir()
    (directory / "account.json").write_text(
        json.dumps({"type": "service_account", "project_id": "p", "private_key": "-----BEGIN-----"}),
        encoding="utf-8",
    )
    return directory


# ------------------------------------------------------------------ 采集
def test_collect_only_credentials_and_no_paths():
    credentials = cp.collect_credentials(raw_config())
    assert set(credentials) == {"baidu", "fanyi", "azure", "aliyun", "volc",
                                "dashscope", "tencent", "deepseek", "mt"}
    assert "service_account_file" not in credentials.get("google", {})
    blob = json.dumps(credentials, ensure_ascii=False)
    assert "秘密设备名" not in blob and "D:/models" not in blob and "987654321" not in blob


def test_mask_hides_middle_and_length():
    assert cp.mask("abcdefghij") == "ab******ij"
    assert cp.mask("abc") == "***"
    assert cp.mask("") == ""


# ------------------------------------------------------------------ 往返
def test_roundtrip_with_passphrase(tmp_path: Path, secrets_dir: Path):
    raw = raw_config()
    raw["google"]["service_account_file"] = str(secrets_dir / "account.json")
    dest = tmp_path / "pack.ebcred"
    summary = cp.export_pack(raw, dest, "180523", secrets_dir=secrets_dir, app_version="0.3.6")

    assert summary.encrypted is True
    assert summary.service_account == "account.json"
    assert "baidu.app_id" in summary.fields
    # 包文件里不能出现任何明文凭证
    data = dest.read_bytes()
    for value in ("100000001", "abcdefghijklmnopqrstuvwx", "sk-" + "d" * 113,
                  "-----BEGIN-----", "manual-token-abcdef"):
        assert value.encode() not in data
    # 口令也不许进包
    assert b"180523" not in data

    assert cp.peek(dest)["encrypted"] is True
    pack = cp.read_pack(dest, "180523")
    assert pack.credentials["baidu"]["app_id"] == "100000001"
    assert pack.credentials["aliyun"]["token"] == "manual-token-abcdef"
    assert pack.secrets["account.json"].startswith(b'{"type"')
    assert pack.summary.app_version == "0.3.6"
    assert pack.unknown == ()


def test_wrong_passphrase_and_missing_passphrase(tmp_path: Path, secrets_dir: Path):
    dest = tmp_path / "pack.ebcred"
    cp.export_pack(raw_config(), dest, "180523", secrets_dir=secrets_dir)
    with pytest.raises(cp.PackError, match="口令"):
        cp.read_pack(dest, "000000")
    with pytest.raises(cp.PackError, match="口令"):
        cp.read_pack(dest, "")


def test_tampered_ciphertext_is_rejected(tmp_path: Path, secrets_dir: Path):
    dest = tmp_path / "pack.ebcred"
    cp.export_pack(raw_config(), dest, "180523", secrets_dir=secrets_dir)
    data = bytearray(dest.read_bytes())
    data[-1] ^= 0xFF
    dest.write_bytes(bytes(data))
    with pytest.raises(cp.PackError):
        cp.read_pack(dest, "180523")


def test_plaintext_pack_needs_no_passphrase(tmp_path: Path, secrets_dir: Path):
    dest = tmp_path / "plain.ebcred"
    summary = cp.export_pack(raw_config(), dest, "", secrets_dir=secrets_dir)
    assert summary.encrypted is False
    assert cp.peek(dest)["encrypted"] is False
    assert cp.read_pack(dest).credentials["baidu"]["app_id"] == "100000001"


def test_plain_zip_is_accepted(tmp_path: Path, secrets_dir: Path):
    """手工解压再打包的包也要能读（同事可能用别的工具转存）。"""
    dest = tmp_path / "pack.ebcred"
    cp.export_pack(raw_config(), dest, "", secrets_dir=secrets_dir)
    header, _, body = cp._split(dest.read_bytes())
    assert header["encrypted"] is False
    rezipped = tmp_path / "again.zip"
    with zipfile.ZipFile(io.BytesIO(body)) as src, zipfile.ZipFile(rezipped, "w") as out:
        for name in src.namelist():
            out.writestr(name, src.read(name))
    assert cp.read_pack(rezipped).credentials["baidu"]["app_id"] == "100000001"


def test_not_a_pack(tmp_path: Path):
    junk = tmp_path / "x.ebcred"
    junk.write_bytes(b"hello world")
    with pytest.raises(cp.PackError, match="不是"):
        cp.read_pack(junk, "1")


def test_newer_format_is_refused(tmp_path: Path, secrets_dir: Path):
    dest = tmp_path / "pack.ebcred"
    cp.export_pack(raw_config(), dest, "", secrets_dir=secrets_dir)
    header, _, body = cp._split(dest.read_bytes())
    header["format_version"] = cp.FORMAT_VERSION + 1
    head = json.dumps(header, ensure_ascii=False, sort_keys=True).encode("utf-8")
    dest.write_bytes(cp.MAGIC + len(head).to_bytes(4, "big") + head + body)
    with pytest.raises(cp.PackError, match="格式"):
        cp.read_pack(dest)


def test_unknown_fields_are_reported_not_imported(tmp_path: Path, secrets_dir: Path):
    dest = tmp_path / "pack.ebcred"
    cp.export_pack(raw_config(), dest, "", secrets_dir=secrets_dir)
    header, _, body = cp._split(dest.read_bytes())
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        names = {n: archive.read(n) for n in archive.namelist()}
    payload = json.loads(names["credentials.json"].decode("utf-8"))
    payload["baidu"]["brand_new_key"] = "x" * 20
    payload.setdefault("google", {})["service_account_file"] = "F:/dev/machine/secrets/account.json"
    names["credentials.json"] = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as out:
        for name, blob in names.items():
            out.writestr(name, blob)
    head = json.dumps(header, ensure_ascii=False, sort_keys=True).encode("utf-8")
    dest.write_bytes(cp.MAGIC + len(head).to_bytes(4, "big") + head + buffer.getvalue())

    pack = cp.read_pack(dest)
    assert "baidu.brand_new_key" in pack.unknown
    assert "google.service_account_file" in pack.unknown
    assert "brand_new_key" not in pack.credentials["baidu"]


def test_secret_path_traversal_is_neutralised(tmp_path: Path, secrets_dir: Path):
    dest = tmp_path / "pack.ebcred"
    cp.export_pack(raw_config(), dest, "", secrets_dir=secrets_dir)
    header, _, body = cp._split(dest.read_bytes())
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        names = {n: archive.read(n) for n in archive.namelist()}
    names["secrets/../../evil.json"] = b"boom"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as out:
        for name, blob in names.items():
            out.writestr(name, blob)
    head = json.dumps(header, ensure_ascii=False, sort_keys=True).encode("utf-8")
    dest.write_bytes(cp.MAGIC + len(head).to_bytes(4, "big") + head + buffer.getvalue())

    pack = cp.read_pack(dest)
    assert set(pack.secrets) == {"account.json", "evil.json"}  # 只留文件名
    target = tmp_path / "out"
    cfg = AppConfig()
    cp.apply_pack(pack, cfg, secrets_dir=target)
    assert (target / "evil.json").read_bytes() == b"boom"
    assert not (tmp_path / "evil.json").exists()


# ------------------------------------------------------------------ 导入
def test_apply_overwrites_and_rewrites_service_account_path(tmp_path: Path, secrets_dir: Path):
    raw = raw_config()
    raw["google"]["service_account_file"] = str(secrets_dir / "account.json")
    dest = tmp_path / "pack.ebcred"
    cp.export_pack(raw, dest, "180523", secrets_dir=secrets_dir)

    cfg = AppConfig()
    cfg.baidu.app_id = "999"
    cfg.ui.overlay_width = 999
    applied = cp.apply_pack(cp.read_pack(dest, "180523"), cfg, secrets_dir=tmp_path / "out")

    assert cfg.baidu.app_id == "100000001"          # 同名覆盖
    assert cfg.aliyun.token == "manual-token-abcdef"  # 设置页没有控件的字段也要写进去
    assert cfg.ui.overlay_width == 999               # 非凭证设置一个都不动
    assert cfg.google.service_account_file == str(tmp_path / "out" / "account.json")
    assert (tmp_path / "out" / "account.json").is_file()
    assert "google.service_account_file" in applied
    assert "baidu.app_id" in applied


def test_apply_writes_nothing_when_pack_is_empty(tmp_path: Path):
    cfg = AppConfig()
    pack = cp.CredentialPack(summary=cp.PackSummary("", "", (), (), "", False))
    assert cp.apply_pack(pack, cfg, secrets_dir=tmp_path / "out") == []
    assert not (tmp_path / "out").exists()
