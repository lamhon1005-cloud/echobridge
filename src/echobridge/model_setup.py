"""Post-install model discovery and reference-profile setup for the internal distribution."""
import argparse
import copy
import json
import os
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

from .config import HOME


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def matches(path, asset):
    try:
        if path.stat().st_size in (asset["size"], asset["download_size"]):
            with path.open("rb") as stream:
                return stream.read(4) == b"GGUF"
    except OSError:
        pass
    return False


def configure(home, extra_dirs=()):
    profile = read(home / "local-profile.json")
    config_path = home / "config.json"
    cfg = read(config_path)
    original = copy.deepcopy(cfg)
    old_mt = cfg.get("local_mt", {}).get("files", {})
    old_asr = cfg.get("local_inference", {})
    root = home / (cfg["asr"].get("local_model_root") or "models")
    roots = [*extra_dirs, root, home / "models", Path.home() / "Downloads"]
    if env_root := os.getenv("OLLAMA_MODELS"):
        roots.append(Path(env_root))
    # Also recognize the directory used by the original workstation when present.
    if Path(r"F:\ollama model").is_dir():
        roots.append(Path(r"F:\ollama model"))
    mt = copy.deepcopy(profile["local_mt"])
    local = dict(profile["local_inference"])
    cpu = (getattr(os, "process_cpu_count", os.cpu_count)() or 1)
    for params in [mt, *mt.get("profiles", {}).values()]:
        if params.get("threads", 0) > cpu:
            params["threads"] = cpu
    server = home / "llama-bin" / "llama-server.exe"
    if not server.is_file():
        raise FileNotFoundError(f"运行时缺失，请重新安装 EchoBridge。\n{server}")
    local["llama_bin"] = str(server)
    found = {}
    for asset in profile["assets"]:
        field, name = asset["field"], asset["name"]
        is_mt = field in mt["files"]
        old = old_mt.get(field) if is_mt else old_asr.get(field)
        candidates = [((root if is_mt else home) / old)] if old else []
        repo = asset["url"].split("/")[4]
        for folder in roots:
            candidates.extend((folder / name, folder / "llamacpp-ab" / name, folder / repo / name))
        path = next((p.resolve() for p in candidates if matches(p, asset)), None)
        found[field] = path
        if path:
            (mt["files"] if is_mt else local)[field] = str(path)
    cfg.update(local_mt=mt, local_inference=local)
    cfg["asr"]["local_model_root"] = str(root.resolve())
    if cfg != original:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=home, delete=False) as temp:
            json.dump(cfg, temp, ensure_ascii=False, indent=2)
        Path(temp.name).replace(config_path)
    return profile, found, mt, cpu


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    os.chdir(HOME)
    if args.apply:
        configure(HOME)
        return
    from html import escape
    from PySide6.QtWidgets import (QApplication, QDialog, QFileDialog, QHBoxLayout, QLabel,
                                   QMessageBox, QPushButton, QTextBrowser, QVBoxLayout)
    app = QApplication(sys.argv)
    dialog = QDialog()
    dialog.setWindowTitle("EchoBridge · 本地模型配置")
    dialog.resize(780, 570)
    box = QVBoxLayout(dialog)
    box.addWidget(QLabel("下载需要的 GGUF 文件到「下载」文件夹，然后点击重新检测。识别模型需要配套的 mmproj 文件。"))
    results = QTextBrowser()
    results.setOpenExternalLinks(True)
    box.addWidget(results)
    roots = []

    def refresh():
        try:
            profile, found, mt, cpu = configure(HOME, roots)
            lines = [f"<p>已应用本地配置 · {cpu} 个逻辑处理器 · 默认翻译 {escape(mt['model'])}"
                     f" · {mt['threads']} 线程 · 上下文 {mt['ctx']}</p>"]
            for asset in profile["assets"]:
                key = asset["field"]
                title = escape(asset["name"])
                suffix = "（默认翻译）" if key == mt["model"] else ""
                url = escape(asset["url"], quote=True)
                mirror = url.replace("https://huggingface.co/", "https://hf-mirror.com/")
                status = "已检测并配置 · " + escape(str(found[key])) if found[key] else (
                    f'待下载 · <a href="{url}">官方下载</a> · <a href="{mirror}">镜像下载</a>'
                    f' · {asset["download_size"] / 1e9:.2f} GB')
                lines.append(f"<p><b>{title}</b> {suffix}<br>{status}</p>")
            results.setHtml("".join(lines))
        except (OSError, KeyError, ValueError) as exc:
            QMessageBox.critical(dialog, "配置失败", str(exc))

    def browse():
        selected = QFileDialog.getExistingDirectory(dialog, "选择存放 GGUF 的目录")
        if selected:
            roots.insert(0, Path(selected))
            refresh()

    buttons = QHBoxLayout()
    for title, action in [("选择模型目录…", browse), ("重新检测并应用", refresh), ("完成", dialog.accept)]:
        button = QPushButton(title)
        button.clicked.connect(action)
        buttons.addWidget(button)
    box.addLayout(buttons)
    refresh()
    dialog.exec()


if __name__ == "__main__":
    main()
