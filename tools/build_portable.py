"""Build a Windows x64 portable ZIP from the project's installed dependencies."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from importlib.metadata import distribution
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).resolve().parents[1]
EXCLUDED = {
    "__pycache__", "test", "tests", "idlelib", "tkinter", "turtledemo",
    "venv", "ensurepip", "site-packages",
}
QT_MODULES = {"QtCore", "QtGui", "QtWidgets", "QtSvg"}
QT_PLATFORM_PLUGINS = {"qwindows.dll", "qoffscreen.dll"}


def copy_files(source: Path, target: Path) -> None:
    for path in source.rglob("*"):
        rel = path.relative_to(source)
        if path.is_file() and not EXCLUDED.intersection(rel.parts) and path.suffix != ".pyc":
            copy(path, target / rel)


def copy(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)


def runtime_file(package: str, rel: Path) -> bool:
    if EXCLUDED.intersection(rel.parts) or rel.suffix in {".pyc", ".pyi", ".lib"}:
        return False
    if package != "pyside6-essentials" or rel.parts[0] != "PySide6":
        return True
    if len(rel.parts) == 2:
        if rel.suffix == ".pyd":
            return rel.stem in QT_MODULES
        if rel.name.startswith("Qt6") and rel.suffix == ".dll":
            return rel.stem.replace("Qt6", "Qt", 1) in QT_MODULES
        return rel.suffix in {".dll", ".py"} and rel.name not in {"opengl32sw.dll", "pyside6qml.abi3.dll"}
    return rel.parts[1:3] == ("plugins", "platforms") and rel.name in QT_PLATFORM_PLUGINS


def copy_dependencies(target: Path) -> None:
    pending = [
        Requirement(line) for raw in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if (line := raw.partition("#")[0].strip())
    ]
    seen = set()
    while pending:
        req = pending.pop()
        if req.marker and not req.marker.evaluate():
            continue
        package = canonicalize_name(req.name)
        if package in seen:
            continue
        seen.add(package)
        dist = distribution(req.name)
        if dist.version not in req.specifier or not dist.files:
            raise RuntimeError(f"Install {req} into the build environment first")
        for entry in dist.files:
            rel = Path(entry)
            if rel.is_absolute() or ".." in rel.parts or not runtime_file(package, rel):
                continue
            source = Path(dist.locate_file(entry))
            if source.is_file():
                copy(source, target / rel)
        pending.extend(Requirement(item) for item in dist.requires or ())


def copy_python(runtime: Path) -> None:
    base = Path(sys.base_prefix)
    version = f"python{sys.version_info.major}{sys.version_info.minor}"
    for name in ("python.exe", "pythonw.exe", "python3.dll", f"{version}.dll", "LICENSE.txt"):
        copy(base / name, runtime / name)
    for dll in base.glob("vcruntime*.dll"):
        copy(dll, runtime / dll.name)
    copy_files(base / "DLLs", runtime / "DLLs")
    copy_files(base / "Lib", runtime / "Lib")
    (runtime / f"{version}._pth").write_text(
        ".\nDLLs\nLib\nLib\\site-packages\n..\\src\n", encoding="ascii"
    )


def build(output: Path) -> None:
    if sys.platform != "win32" or sys.maxsize <= 2**32:
        raise RuntimeError("Build with the project's 64-bit Windows Python environment")
    csc = Path(os.environ["WINDIR"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="eb-", dir=output.parent) as temp:
        app = Path(temp) / "EchoBridge"
        runtime = app / "runtime"
        copy_python(runtime)
        copy_dependencies(runtime / "Lib/site-packages")
        copy_files(ROOT / "src/echobridge", app / "src/echobridge")
        subprocess.run(
            [str(csc), "/nologo", "/target:winexe", "/platform:x64", "/codepage:65001",
             f"/win32icon:{ROOT / 'src/echobridge/ui/echobridge.ico'}",
             "/reference:System.Windows.Forms.dll", f"/out:{app / 'EchoBridge.exe'}",
             str(ROOT / "tools/EchoBridgeLauncher.cs")], check=True,
        )
        (app / "使用说明.txt").write_text(
            "EchoBridge · Windows x64 便携版\n\n"
            "完整解压，再双击 EchoBridge.exe。设置和日志保存在这个文件夹。\n"
            "首次使用云端识别或翻译时，在「设置」中选择服务并填写自己的凭证。\n"
            "本地识别需要单独放入模型，可在「设置 → 语音识别」中指定模型文件夹。\n"
            "从源码版迁移时，可自行复制 config.json。相对路径指向的模型或服务账号文件也需迁移。\n",
            encoding="utf-8-sig",
        )
        with ZipFile(output, "x", compression=ZIP_DEFLATED) as archive:
            for path in sorted(app.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(app.parent))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Path for the new ZIP file")
    args = parser.parse_args()
    build(args.output.resolve())


if __name__ == "__main__":
    main()
