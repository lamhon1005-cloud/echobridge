"""Build the internal Windows installer using the current workstation profile."""
import argparse
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from build_portable import ROOT, copy, copy_dependencies, copy_files, copy_python
import os
import sys

sys.path.insert(0, str(ROOT / "src"))
from echobridge import __version__
from echobridge.asr.local import LlamaServerAsr
from echobridge.config import AppConfig, CREDENTIAL_FIELDS, clear_credentials
from echobridge.llama_runtime import server_bin

REVISIONS = {
    "AtomicChat/Rumble-2-Flash-GGUF": "d036f2af3cd5229375714d7f1749792cce3c6a88",
    "ggml-org/Qwen3-ASR-1.7B-GGUF": "3b2c29585c2180452ccb14d3b6b58127f352400d",
    "tencent/Hy-MT3-1.8B-GGUF": "02969629feae5b30a9c084179517a5de188f8862",
    "tencent/Hy-MT3-7B-GGUF": "4447cb3fa166b0a9b7219fe942a7fa979ac46423",
}


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def secret_leftovers(node, prefix: str = "") -> list[str]:
    """打包前的兜底扫描：配置里还留着任何像凭证的字符串就拒绝出包。

    字段清单（`config.CREDENTIAL_FIELDS`）负责已知项，这里按名字兜住"以后新加的服务商"。
    只看名字含 key/secret/token/password 且值不短的字符串——路径、模型名不会误伤。
    """
    hits: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            name = f"{prefix}{key}"
            if isinstance(value, str) and len(value.strip()) >= 8 and any(
                word in key.lower() for word in ("key", "secret", "token", "password")
            ):
                hits.append(name)
            else:
                hits.extend(secret_leftovers(value, f"{name}."))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            hits.extend(secret_leftovers(value, f"{prefix}{index}."))
    return hits


#: 服务账号 JSON 里真正算凭证的字段。`type` / `project_id` / `token_uri` /
#: `auth_provider_x509_cert_url` 是通用标识与公开地址，Google 自己的库源码里就有，
#: 逐字节搜会满屏误报（第一次加上这道闸就被它们拦下了）。
SECRET_JSON_KEYS = ("private_key", "private_key_id", "client_email", "client_id")


def workstation_secrets() -> dict[str, bytes]:
    """开发机上的全部凭证**值**（只用来反向扫描，不打印、不落盘）。

    `secret_leftovers()` 只看字段名，挡不住"值被抄到别处"——比如写进文档、写进
    `local-profile.json`、写进某个模块的默认值。这里把值收集起来，出包后逐文件搜一遍。
    """
    values: dict[str, bytes] = {}
    raw = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    for section, key in CREDENTIAL_FIELDS:
        value = (raw.get(section) or {}).get(key)
        if isinstance(value, str) and len(value.strip()) >= 8:
            values[f"{section}.{key}"] = value.strip().encode("utf-8")
    secrets = ROOT / "secrets"
    if secrets.is_dir():
        for path in sorted(secrets.rglob("*")):
            if not path.is_file():
                continue
            try:
                node = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            for key in SECRET_JSON_KEYS:
                value = (node or {}).get(key)
                if isinstance(value, str) and len(value.strip()) >= 8:
                    values[f"{path.name}:{key}"] = value.strip().encode("utf-8")
    return values


def credential_hits(app, values: dict[str, bytes]) -> list[str]:
    """payload 里任何文件出现凭证值就报出来。

    `runtime/`（Python + 第三方依赖）只查 16 位以上的值：短数字串在二进制里撞车的
    概率不为零，而第三方代码本来也不该有我们的密钥。
    """
    hits: list[str] = []
    for path in sorted(app.rglob("*")):
        if not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        in_runtime = "runtime" in path.relative_to(app).parts
        for label, needle in values.items():
            if in_runtime and len(needle) < 16:
                continue
            if needle in data:
                hits.append(f"{path.relative_to(app)} ← {label}")
    return hits


def credential_pack_files(app) -> list[str]:
    """凭证包（导出给同事的加密包）绝不能进安装包。"""
    hits: list[str] = []
    for path in sorted(app.rglob("*")):
        if not path.is_file():
            continue
        name = path.name.lower()
        if name.endswith(".ebcred") or "凭证包" in path.name or (
            "credential" in name and name.endswith(".zip")
        ):
            hits.append(str(path.relative_to(app)))
    return hits


def prepare(app):
    cfg = AppConfig.load(ROOT / "config.json")
    data = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    runtime = app / "runtime"
    copy_python(runtime)
    copy_dependencies(runtime / "Lib/site-packages")
    copy_files(ROOT / "src/echobridge", app / "src/echobridge")
    copy(ROOT / "tools/ffmpeg.exe", app / "tools/ffmpeg.exe")
    executable = server_bin(cfg)
    for path in [executable, *executable.parent.glob("*.dll"), *executable.parent.glob("LICENSE*")]:
        copy(path, app / "llama-bin" / path.name)
    # 安装包会公开分发：**不**打包开发机的 Google 服务账号，凭证一律留空由用户自填。
    # 2026-12-05 事故：首版 v0.3.5 安装包把整份 config.json（含九家云服务密钥）打了进去。

    assets = []
    def add_asset(field, source, repo):
        size = source.stat().st_size
        download_size = 1348432160 if source.name == "Hy-MT3-1.8B-Q4_K_M.gguf" else size
        assets.append(dict(field=field, name=source.name, size=size, download_size=download_size,
                           url=f"https://huggingface.co/{repo}/resolve/{REVISIONS[repo]}/{source.name}"))

    for provider, repo in [("rumble2_flash", "AtomicChat/Rumble-2-Flash-GGUF"),
                           ("qwen3_asr", "ggml-org/Qwen3-ASR-1.7B-GGUF")]:
        model, proj, name, proj_name, legacy = LlamaServerAsr._GGUF[provider]
        for field, filename in [(model, name), (proj, proj_name)]:
            path = LlamaServerAsr._resolve(cfg, getattr(cfg.local_inference, field), filename, "")
            add_asset(field, path, repo)
            data["local_inference"][field] = ""
    for tag, filename in cfg.local_mt.files.items():
        source = Path(cfg.asr.local_model_root) / filename
        repo = "tencent/" + source.stem.rsplit("-Q", 1)[0] + "-GGUF"
        add_asset(tag, source, repo)
        data["local_mt"]["files"][tag] = source.name
    data["local_inference"]["llama_bin"] = "llama-bin/llama-server.exe"
    data["audio"]["device"] = None
    data["asr"]["local_model_root"] = "models"

    removed = clear_credentials(data)
    if removed:
        print(f"脱敏：清空 {len(removed)} 项凭证 — {', '.join(removed)}")
    leftovers = secret_leftovers(data)
    if leftovers:
        raise SystemExit(f"拒绝打包：配置里仍有疑似凭证 {leftovers}")

    write_json(app / "config.json", data)
    write_json(app / "local-profile.json", dict(assets=assets, local_mt=data["local_mt"],
                                               local_inference=data["local_inference"]))
    csc = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    subprocess.run([str(csc), "/nologo", "/target:winexe", "/platform:x64", "/codepage:65001",
                    f"/win32icon:{ROOT / 'src/echobridge/ui/echobridge.ico'}",
                    "/reference:System.Windows.Forms.dll", f"/out:{app / 'EchoBridge.exe'}",
                    str(ROOT / "tools/EchoBridgeLauncher.cs")], check=True)

    # 最后一道闸：payload 全部落盘之后，把开发机的凭证值逐文件搜一遍。
    # 字段名扫描挡不住"值被抄到别处"，2026-12-05 的事故就是这么漏出去的。
    packs = credential_pack_files(app)
    if packs:
        raise SystemExit(f"拒绝打包：payload 里有凭证包 {packs}")
    hits = credential_hits(app, workstation_secrets())
    if hits:
        raise SystemExit(f"拒绝打包：payload 里出现了开发机凭证 {hits}")
    print(f"复核：payload 内 {len(workstation_secrets())} 项凭证值零命中")
    return removed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    dest = args.output_dir.resolve()
    dest.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="eb-internal-", dir=dest) as temp:
        removed = prepare(Path(temp))
        subprocess.run([str(args.compiler.resolve()), "/Qp", f"/DAppVersion={__version__}",
                        f"/DPayload={temp}", f"/O{dest}", str(ROOT / "tools/internal.iss")], check=True)
    # 出包标记：发布脚本用 `--skip-build` 复用安装包时必须看到它，否则可能是旧版泄漏包
    asset = dest / f"EchoBridge-v{__version__}-Windows-x64-Internal-Setup.exe"
    write_json(asset.with_name(asset.name + ".json"), {
        "version": __version__,
        "sanitized": True,
        "credentials_cleared": removed,
    })
    print(f"完成：{asset.name}（已脱敏 {len(removed)} 项凭证）")
