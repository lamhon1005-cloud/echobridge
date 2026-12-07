"""凭证包：把本机全部云服务凭证导出成**一个**文件，对方在「设置 → 凭证包」里一键导入。

为什么要有这个：装完程序的人要填九家云服务的账号，一个个复制粘贴既慢又容易填错。
发一个包过去，导入即用——包里有口令保护，密钥不会明文躺在聊天记录里。

安全边界（每一条都是硬要求）：

1. **包里只有凭证**：`config.CREDENTIAL_FIELDS` 里的非空字段 + `secrets/` 下的服务账号文件。
   设备、字幕、模型路径等任何其他设置一律不进包，导出方的机器信息不会跟着走。
2. **默认口令加密**：AES-256-GCM，密钥由口令经 scrypt 派生；口令不写进包、不写进配置、
   不写日志。口令留空则导出明文包（调用方必须先让用户确认）。
3. **导入前必预览**：预览只给字段名与掩码（`ab******yz`），不给全文。
4. **包绝不入库、绝不打进安装包**：`.gitignore` 与 `tools/build_internal.py` 双重拦截。
5. **服务账号路径要重写**：包里存的是文件名，导入时落到对方机器的 `secrets\\`，
   再把 `google.service_account_file` 指过去——开发机的绝对路径拷过去必然失效。

这一层不碰 Qt，也不写配置：UI 负责选文件、要口令、做预览与确认。
"""

from __future__ import annotations

import base64
import io
import json
import os
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from .config import CREDENTIAL_FIELDS, HOME

#: 文件头魔数。改格式就换版本号，别改魔数——旧包还要能读。
MAGIC = b"EBPK1\n"
FORMAT = "echobridge-credential-pack"
FORMAT_VERSION = 1
#: 导出文件的扩展名。聊天软件不会拦它，也一眼看得出不是普通压缩包。
SUFFIX = ".ebcred"

#: scrypt 参数。n=2^14 在本机约 50–100ms，够拖慢暴力猜口令，又不至于卡界面。
_SCRYPT_N = 1 << 14
_SCRYPT_R = 8
_SCRYPT_P = 1
_KEY_LEN = 32

#: `google.service_account_file` 存的是**路径**，路径不进包：导出时把文件内容收进
#: `secrets/`，导入时按文件名落到对方机器再改写路径。
_PATH_FIELDS = frozenset({("google", "service_account_file")})


class PackError(RuntimeError):
    """凭证包链路上的可预期失败：不是包、口令不对、格式太新、内容损坏。"""


@dataclass(frozen=True)
class PackSummary:
    """一个包的概况。**不含任何值**，可以放心写进日志和界面。"""

    app_version: str
    exported_at: str
    fields: tuple[str, ...]          # ("baidu.app_id", …)
    secret_files: tuple[str, ...]    # ("service-account.json", …)
    service_account: str             # 导入后 `google.service_account_file` 该指向的文件名
    encrypted: bool


@dataclass
class CredentialPack:
    """读出来的包：摘要 + 可导入的内容。"""

    summary: PackSummary
    credentials: dict[str, dict[str, str]] = field(default_factory=dict)
    secrets: dict[str, bytes] = field(default_factory=dict)
    #: 包里出现、但本程序不认识的字段（老版本/新版本差异），只提示不导入。
    unknown: tuple[str, ...] = ()


# ------------------------------------------------------------------ 采集
def collect_credentials(raw: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    """从配置字典里挑出全部非空凭证，按分节分组。路径类字段不在其中。"""
    out: dict[str, dict[str, str]] = {}
    for section, key in CREDENTIAL_FIELDS:
        if (section, key) in _PATH_FIELDS:
            continue
        value = (raw.get(section) or {}).get(key)
        if isinstance(value, str) and value.strip():
            out.setdefault(section, {})[key] = value.strip()
    return out


def collect_secret_files(
    raw: Mapping[str, Any], secrets_dir: Path
) -> tuple[dict[str, bytes], str]:
    """收服务账号文件：`secrets/` 下的全部文件 + `google.service_account_file` 指向的那个。

    返回 `(文件名 → 内容, 服务账号文件名)`。第二个值只在真的拿到了内容时才有，
    否则导入方会被指到一个不存在的文件上。
    """
    out: dict[str, bytes] = {}
    if secrets_dir.is_dir():
        for path in sorted(secrets_dir.iterdir()):
            if path.is_file():
                out[path.name] = path.read_bytes()
    account = ""
    pointed = str((raw.get("google") or {}).get("service_account_file") or "").strip()
    if pointed:
        source = Path(pointed)
        if source.is_file():
            account = source.name
            out.setdefault(account, source.read_bytes())
    return out, account


def mask(value: str) -> str:
    """预览用掩码：只留头尾各两位，中间固定六颗星（不泄漏真实长度）。"""
    text = (value or "").strip()
    if len(text) <= 4:
        return "*" * len(text)
    return f"{text[:2]}{'*' * 6}{text[-2:]}"


def default_name(now: datetime | None = None) -> str:
    stamp = (now or datetime.now()).strftime("%Y%m%d")
    return f"EchoBridge-credentials-{stamp}{SUFFIX}"


# ------------------------------------------------------------------ 容器
def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: str) -> bytes:
    try:
        return base64.b64decode(text.encode("ascii"), validate=True)
    except Exception as exc:  # 头被截断/改坏
        raise PackError("凭证包文件头已损坏") from exc


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    try:
        from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    except ImportError as exc:  # 装不全依赖时也要能导出明文包
        raise PackError("缺少 cryptography 库，无法使用口令加密") from exc
    kdf = Scrypt(salt=salt, length=_KEY_LEN, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P)
    return kdf.derive(passphrase.encode("utf-8"))


def _wrap(body: bytes, header: dict[str, Any], passphrase: str) -> bytes:
    """把 zip 字节封成最终文件：魔数 + 头长度 + 头 JSON + 正文（明文或密文）。"""
    if passphrase:
        salt, nonce = os.urandom(16), os.urandom(12)
        head = {
            **header,
            "encrypted": True,
            "kdf": {"name": "scrypt", "n": _SCRYPT_N, "r": _SCRYPT_R, "p": _SCRYPT_P},
            "salt": _b64(salt),
            "nonce": _b64(nonce),
        }
        head_bytes = json.dumps(head, ensure_ascii=False, sort_keys=True).encode("utf-8")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        # 头本身作为 AAD：改了 salt/nonce/参数就解不出来
        cipher = AESGCM(_derive_key(passphrase, salt)).encrypt(nonce, body, head_bytes)
        return MAGIC + len(head_bytes).to_bytes(4, "big") + head_bytes + cipher
    head_bytes = json.dumps({**header, "encrypted": False}, ensure_ascii=False,
                            sort_keys=True).encode("utf-8")
    return MAGIC + len(head_bytes).to_bytes(4, "big") + head_bytes + body


def _split(data: bytes) -> tuple[dict[str, Any], bytes, bytes]:
    """拆出 `(头, 头字节, 正文)`。明文 zip（没有魔数）也认，方便手工解压后再打包。"""
    if data[:2] == b"PK":
        return {"encrypted": False, "legacy_zip": True}, b"", data
    if not data.startswith(MAGIC):
        raise PackError("这不是 EchoBridge 凭证包")
    offset = len(MAGIC)
    if len(data) < offset + 4:
        raise PackError("凭证包文件头已损坏")
    size = int.from_bytes(data[offset:offset + 4], "big")
    offset += 4
    head_bytes = data[offset:offset + size]
    if len(head_bytes) != size:
        raise PackError("凭证包文件头已损坏")
    try:
        header = json.loads(head_bytes.decode("utf-8"))
    except Exception as exc:
        raise PackError("凭证包文件头已损坏") from exc
    return header, head_bytes, data[offset + size:]


def peek(path: str | os.PathLike[str]) -> dict[str, Any]:
    """只看文件头：用来判断「要不要问口令」，不解密、不读内容。"""
    header, _, _ = _split(Path(path).read_bytes())
    return header


# ------------------------------------------------------------------ 导出
def export_pack(
    raw: Mapping[str, Any],
    dest: str | os.PathLike[str],
    passphrase: str = "",
    *,
    secrets_dir: Path | None = None,
    app_version: str = "",
) -> PackSummary:
    """把 `raw`（`AppConfig.to_dict()` 或 config.json 原文）里的凭证导出到 `dest`。

    `passphrase` 留空 = 明文包。返回的摘要不含任何值。
    """
    source = Path(secrets_dir) if secrets_dir is not None else HOME / "secrets"
    credentials = collect_credentials(raw)
    secrets, account = collect_secret_files(raw, source)
    exported_at = datetime.now().isoformat(timespec="seconds")
    fields = sorted(f"{s}.{k}" for s, block in credentials.items() for k in block)
    manifest = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "app_version": app_version,
        "exported_at": exported_at,
        "fields": fields,
        "secret_files": sorted(secrets),
        "service_account_file": account,
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        archive.writestr("credentials.json", json.dumps(credentials, ensure_ascii=False, indent=2))
        for name, blob in secrets.items():
            archive.writestr(f"secrets/{name}", blob)
    target = Path(dest)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(_wrap(buffer.getvalue(), {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "app_version": app_version,
        "exported_at": exported_at,
    }, passphrase))
    return PackSummary(
        app_version=app_version,
        exported_at=exported_at,
        fields=tuple(fields),
        secret_files=tuple(sorted(secrets)),
        service_account=account,
        encrypted=bool(passphrase),
    )


# ------------------------------------------------------------------ 导入
def read_pack(path: str | os.PathLike[str], passphrase: str = "") -> CredentialPack:
    """读一个包。口令不对、格式太新、内容损坏都抛 `PackError`，不返回半成品。"""
    header, head_bytes, body = _split(Path(path).read_bytes())
    if header.get("format") not in (FORMAT, None):
        raise PackError("这不是 EchoBridge 凭证包")
    if int(header.get("format_version") or FORMAT_VERSION) > FORMAT_VERSION:
        raise PackError("这个凭证包的格式比本程序新，请先升级 EchoBridge 再导入")
    if header.get("encrypted"):
        if not passphrase:
            raise PackError("这个凭证包有口令保护，请输入口令")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        try:
            key = _derive_key(passphrase, _unb64(header["salt"]))
            body = AESGCM(key).decrypt(_unb64(header["nonce"]), body, head_bytes)
        except PackError:
            raise
        except Exception as exc:
            # 口令错、文件被改、参数对不上——对用户来说都是同一件事
            raise PackError("口令不对，或凭证包已损坏") from exc
    try:
        archive = zipfile.ZipFile(io.BytesIO(body))
    except zipfile.BadZipFile as exc:
        raise PackError("凭证包内容已损坏") from exc
    with archive:
        names = set(archive.namelist())
        manifest: dict[str, Any] = {}
        if "manifest.json" in names:
            try:
                manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            except Exception as exc:
                raise PackError("凭证包清单已损坏") from exc
            if manifest.get("format") not in (FORMAT, None):
                raise PackError("这不是 EchoBridge 凭证包")
            if int(manifest.get("format_version") or FORMAT_VERSION) > FORMAT_VERSION:
                raise PackError("这个凭证包的格式比本程序新，请先升级 EchoBridge 再导入")
        raw_credentials: dict[str, Any] = {}
        if "credentials.json" in names:
            try:
                raw_credentials = json.loads(archive.read("credentials.json").decode("utf-8"))
            except Exception as exc:
                raise PackError("凭证包内容已损坏") from exc
        known = {f"{s}.{k}": (s, k) for s, k in CREDENTIAL_FIELDS}
        credentials: dict[str, dict[str, str]] = {}
        unknown: list[str] = []
        for section, block in (raw_credentials or {}).items():
            if not isinstance(block, dict):
                continue
            for key, value in block.items():
                name = f"{section}.{key}"
                # 路径类字段一律不导入：包里存的是文件内容，路径由 apply_pack 重写
                if name not in known or (section, key) in _PATH_FIELDS:
                    unknown.append(name)
                    continue
                if isinstance(value, str) and value.strip():
                    credentials.setdefault(section, {})[key] = value.strip()
        secrets: dict[str, bytes] = {}
        for name in sorted(names):
            if not name.startswith("secrets/") or name.endswith("/"):
                continue
            safe = Path(name).name  # 挡住 ../ 越界写
            if safe and safe not in (".", ".."):
                secrets[safe] = archive.read(name)
    account = str(manifest.get("service_account_file") or "").strip()
    if account:
        account = Path(account).name
    if account and account not in secrets:
        account = ""
    summary = PackSummary(
        app_version=str(manifest.get("app_version") or header.get("app_version") or ""),
        exported_at=str(manifest.get("exported_at") or header.get("exported_at") or ""),
        fields=tuple(sorted(f"{s}.{k}" for s, block in credentials.items() for k in block)),
        secret_files=tuple(sorted(secrets)),
        service_account=account,
        encrypted=bool(header.get("encrypted")),
    )
    return CredentialPack(summary=summary, credentials=credentials, secrets=secrets,
                          unknown=tuple(sorted(set(unknown))))


def apply_pack(
    pack: CredentialPack,
    cfg: Any,
    *,
    secrets_dir: Path | None = None,
) -> list[str]:
    """把包写进 `cfg`（`AppConfig` 实例）并落盘服务账号文件，返回实际写入的字段名。

    **只写凭证字段**，其他设置一个字都不动；同名凭证一律覆盖（发包的目的就是统一）。
    不负责 `cfg.save()`——调用方自己保存，好让 UI 决定要不要先备份、要不要提示重启。
    """
    target = Path(secrets_dir) if secrets_dir is not None else HOME / "secrets"
    applied: list[str] = []
    for section, block in pack.credentials.items():
        node = getattr(cfg, section, None)
        if node is None:
            continue
        for key, value in block.items():
            if hasattr(node, key):
                setattr(node, key, value)
                applied.append(f"{section}.{key}")
    if pack.secrets:
        target.mkdir(parents=True, exist_ok=True)
        for name, blob in pack.secrets.items():
            (target / name).write_bytes(blob)
    if pack.summary.service_account:
        path = target / pack.summary.service_account
        if path.exists():
            cfg.google.service_account_file = str(path)
            applied.append("google.service_account_file")
    return applied
