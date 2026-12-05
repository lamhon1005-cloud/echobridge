"""客户端自更新：查 GitHub 最新发布 → 下载安装包 → 静默覆盖安装。

三条边界，都是"更新"这件事最容易出事的地方：

1. **只认正式发布**：读 `/releases/latest`，它天然跳过 draft 与 prerelease，
   版本按数字段比较（`v0.3.5` 与 `0.3.5` 等价）。不追 beta，也不看 tag 排序。
2. **下载后必校验**：GitHub 资产自带的 `digest`（`sha256:…`）对不上就删掉重来，
   **绝不执行**一个校验失败的安装包。源没给 digest 时照常安装，但把原因写进结果。
3. **安装走原地升级**：InnoSetup 用固定的 `AppId`，`/SILENT /CLOSEAPPLICATIONS`
   覆盖同一目录；`config.json` 与 `secrets\\` 由 `tools/internal.iss` 保留，
   升级后由安装脚本自己拉起新版本（见其中 `[Run]` 的 `WizardSilent and IsUpgrade`）。

这一层不碰 Qt，也不读配置——UI 只负责把进度画出来。
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from typing import Callable

#: 公开仓库的最新正式版。客户端每次只发一个 GET，未登录额度 60 次/小时，够用。
FEED_URL = "https://api.github.com/repos/lamhon1005-cloud/echobridge/releases/latest"
#: 安装包附件的命名以它结尾（`EchoBridge-v0.3.5-Windows-x64-Internal-Setup.exe`）。
ASSET_SUFFIX = "-Setup.exe"
#: 查询超时。更新检查是启动后的旁路任务，宁可放弃也不能拖住界面。
TIMEOUT_S = 8.0
#: 下载分块。1 MB 在弱网下进度条也不会一顿一顿。
CHUNK = 1 << 20


class UpdateError(RuntimeError):
    """更新链路上的可预期失败：源不可达、没有附件、校验不通过。"""


class UpdateCancelled(UpdateError):
    """用户点了取消。调用方按"什么也没发生"处理，不弹错误框。"""


@dataclass(frozen=True)
class Release:
    """一个可安装的发布。字段全部来自 GitHub 的 release JSON。"""

    version: str          # "0.3.5"
    tag: str              # "v0.3.5"
    notes: str            # 发布说明（Markdown 原文）
    page_url: str         # 浏览器里的发布页
    asset_name: str       # 安装包文件名
    asset_url: str        # 安装包直链（会 302 到 objects.githubusercontent.com）
    asset_size: int       # 字节；0 = 源没给
    sha256: str           # 空 = 源没给 digest，只能跳过校验


def version_key(text: str) -> tuple[int, ...]:
    """把 `v0.3.5` / `0.3.5-beta` / `EchoBridge 0.3.5` 都拆成数字元组。

    只取第一个版本号样式（`数字.数字[.数字…]`），后缀一律忽略：更新源里
    `release.tag_name` 是唯一可信的来源，别的字符都是人写的。
    """
    match = re.search(r"(\d+(?:\.\d+)+)", text or "")
    if not match:
        raise ValueError(f"读不出版本号：{text!r}")
    return tuple(int(part) for part in match.group(1).split("."))


def is_newer(latest: str, current: str) -> bool:
    """`latest` 是否比 `current` 新。位数不齐时按 0 补齐（0.3.5 == 0.3.5.0）。"""
    try:
        left, right = version_key(latest), version_key(current)
    except ValueError:
        return False
    width = max(len(left), len(right))
    return left + (0,) * (width - len(left)) > right + (0,) * (width - len(right))


def select_asset(assets: list[dict]) -> dict | None:
    """挑安装包。优先 `-Setup.exe`，其次任何以 `Setup.exe` 结尾的附件。

    便携包（zip）不是更新对象：解压目录没有固定安装位置，覆盖它等于换一份程序。
    """
    candidates = [a for a in assets if isinstance(a, dict) and str(a.get("name", "")).endswith(".exe")]
    for asset in candidates:
        if str(asset.get("name", "")).endswith(ASSET_SUFFIX):
            return asset
    for asset in candidates:
        if str(asset.get("name", "")).endswith("Setup.exe"):
            return asset
    return None


def release_from_json(payload: dict) -> Release:
    """从 GitHub 的 release JSON 构造 `Release`；缺安装包就算一次明确的失败。"""
    tag = str(payload.get("tag_name") or "").strip()
    if not tag:
        raise UpdateError("更新源返回的发布没有版本号（tag_name 为空）")
    try:
        version = ".".join(str(part) for part in version_key(tag))
    except ValueError as exc:
        raise UpdateError(f"读不出版本号：{tag!r}") from exc
    asset = select_asset(payload.get("assets") or [])
    if asset is None:
        raise UpdateError(f"{tag} 没有找到安装包附件（应为 *{ASSET_SUFFIX}）")
    digest = str(asset.get("digest") or "")
    return Release(
        version=version,
        tag=tag,
        notes=str(payload.get("body") or ""),
        page_url=str(payload.get("html_url") or ""),
        asset_name=str(asset.get("name") or ""),
        asset_url=str(asset.get("browser_download_url") or ""),
        asset_size=int(asset.get("size") or 0),
        sha256=digest.removeprefix("sha256:").strip().lower(),
    )


def check(current: str, feed: str = "", client=None, timeout: float = TIMEOUT_S) -> Release | None:
    """查最新正式版。比 `current` 新才返回，否则返回 `None`（已是最新）。

    网络/源异常一律抛 `UpdateError`：调用方要能区分"没有新版"和"没查成"。
    """
    import httpx

    url = feed or FEED_URL
    own = client is None
    if own:
        client = httpx.Client(
            follow_redirects=True,
            timeout=timeout,
            headers={
                "Accept": "application/vnd.github+json",
                "User-Agent": f"EchoBridge/{current}",
            },
        )
    try:
        response = client.get(url)
        if response.status_code == 404:
            raise UpdateError("更新源不存在：仓库尚未公开，或还没有发布过正式版")
        response.raise_for_status()
        payload = response.json()
    except UpdateError:
        raise
    except Exception as exc:  # 网络、TLS、JSON 全归到这里
        raise UpdateError(f"连接更新源失败：{exc}") from exc
    finally:
        if own:
            client.close()
    release = release_from_json(payload)
    return release if is_newer(release.version, current) else None


def download(
    release: Release,
    dest_dir: Path | None = None,
    progress: Callable[[int, int], None] | None = None,
    cancel: Event | None = None,
    client=None,
) -> Path:
    """下载安装包到 `dest_dir`（默认临时目录），校验后返回路径。

    先写 `.part` 再改名：中途失败或取消不会留下一个"看起来能装"的半截文件。
    """
    import httpx

    folder = Path(dest_dir or tempfile.gettempdir()) / "EchoBridgeUpdate"
    folder.mkdir(parents=True, exist_ok=True)
    dest = folder / release.asset_name
    part = dest.with_name(dest.name + ".part")
    part.unlink(missing_ok=True)

    digest = hashlib.sha256()
    own = client is None
    if own:
        client = httpx.Client(follow_redirects=True, timeout=httpx.Timeout(10.0, read=60.0))
    got = 0
    try:
        with client.stream("GET", release.asset_url) as response:
            response.raise_for_status()
            total = int(response.headers.get("Content-Length") or release.asset_size or 0)
            with part.open("wb") as handle:
                for chunk in response.iter_bytes(CHUNK):
                    if cancel is not None and cancel.is_set():
                        raise UpdateCancelled("下载已取消")
                    handle.write(chunk)
                    digest.update(chunk)
                    got += len(chunk)
                    if progress is not None:
                        progress(got, total)
        if release.sha256 and digest.hexdigest() != release.sha256:
            raise UpdateError(
                f"安装包校验失败（期望 {release.sha256[:12]}…，实际 {digest.hexdigest()[:12]}…），已删除"
            )
        part.replace(dest)
    except UpdateCancelled:
        part.unlink(missing_ok=True)
        raise
    except UpdateError:
        part.unlink(missing_ok=True)
        raise
    except Exception as exc:
        part.unlink(missing_ok=True)
        raise UpdateError(f"下载中断：{exc}") from exc
    finally:
        if own:
            client.close()
    return dest


def launch_installer(path: Path) -> None:
    """静默覆盖安装，装完由安装脚本自己拉起新版本。

    `/SILENT`：只显示进度，不弹向导；`/CLOSEAPPLICATIONS` 让 Restart Manager
    关掉还占着文件的进程；`/NORESTART` 禁止安装器重启系统。

    进程必须脱离本程序：调用方紧接着就会退出，安装器要继续跑完。
    """
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    try:
        subprocess.Popen(
            [str(path), "/SILENT", "/CLOSEAPPLICATIONS", "/NORESTART"],
            close_fds=True,
            creationflags=flags,
        )
    except OSError as exc:
        raise UpdateError(f"无法启动安装包：{exc}") from exc
