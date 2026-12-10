"""发布一版到 GitHub：构建安装包 → 打 tag → 推 main → 建 Release → 上传安装包。

一条命令完成，**前提是工作区已提交干净**（脚本不改代码，只发已提交的版本）：

    GITHUB_TOKEN=... PYTHONPATH=src .venv/Scripts/python.exe tools/release_github.py --build

令牌只放进请求头，不落盘、不打印；没给 `GITHUB_TOKEN` 时读本机 git 凭据。
Release 正文默认取 `docs/DEVLOG.md` **顶部那一条**——发版说明就是当天的工作记录。

常用开关：
  --no-push     只构建，不碰 GitHub（验证安装包时用）
  --skip-build  复用 `_artifacts/releases/` 里已有的安装包
  --make-public 顺手把仓库设为公开（客户端读更新源的前提，一次性）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ISCC = Path(r"F:/Agentwork/tools/InnoSetup6/ISCC.exe")
RELEASES = ROOT.parent / "_artifacts" / "releases"
API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"
ASSET_SUFFIX = "-Setup.exe"


def repo_version() -> str:
    text = (ROOT / "src/echobridge/__init__.py").read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if not match:
        raise SystemExit("读不到 src/echobridge/__init__.py 里的 __version__")
    return match.group(1)


def repo_slug() -> str:
    url = subprocess.check_output(["git", "remote", "get-url", "origin"], cwd=ROOT, text=True).strip()
    match = re.search(r"github\.com[:/](?P<slug>[^/]+/[^/]+?)(?:\.git)?$", url)
    if not match:
        raise SystemExit(f"origin 不是 GitHub 地址：{url}")
    return match.group("slug")


def devlog_notes() -> str:
    """取 DEVLOG 顶部一条（`## 日期 · 标题` 到下一个 `##`）。"""
    text = (ROOT / "docs/DEVLOG.md").read_text(encoding="utf-8")
    lines = text.splitlines()
    start = next((i for i, line in enumerate(lines) if line.startswith("## ")), None)
    if start is None:
        return ""
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("## ")), len(lines))
    return "\n".join(lines[start:end]).strip()


def ensure_clean() -> None:
    out = subprocess.check_output(
        ["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT, text=True
    ).strip()
    if out:
        raise SystemExit("工作区有未提交的改动，先提交再发版：\n" + out)


def git(*args: str) -> None:
    subprocess.run(["git", *args], cwd=ROOT, check=True)


def build(version: str, iscc: Path) -> Path:
    if not iscc.exists():
        raise SystemExit(f"找不到 InnoSetup 编译器：{iscc}（或设 ISCC 环境变量）")
    RELEASES.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [sys.executable, str(ROOT / "tools/build_internal.py"), str(iscc), str(RELEASES)],
        cwd=ROOT,
        check=True,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )
    asset = RELEASES / f"EchoBridge-v{version}-Windows-x64-Internal-Setup.exe"
    if not asset.exists():
        raise SystemExit(f"构建完成但没找到安装包：{asset}")
    return asset


def read_token() -> str:
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if token:
        return token
    try:
        out = subprocess.run(
            ["git", "credential", "fill"],
            cwd=ROOT,
            input="protocol=https\nhost=github.com\n\n",
            text=True,
            capture_output=True,
            check=True,
        ).stdout
    except subprocess.CalledProcessError as exc:
        raise SystemExit("没有 GITHUB_TOKEN，也读不到 git 凭据") from exc
    for line in out.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1].strip()
    raise SystemExit("git 凭据里没有密码字段")


def client(token: str) -> httpx.Client:
    return httpx.Client(
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        # 安装包 90 MB 上下：写超时必须和读超时一样宽。
        # 2026-12-08 v0.3.7 就是写超时 60s 把上传掐断，Release 停在「已发布但没有附件」。
        timeout=httpx.Timeout(connect=60.0, read=900.0, write=900.0, pool=60.0),
        follow_redirects=True,
    )


def make_public(http: httpx.Client, repo: str) -> None:
    response = http.patch(f"{API}/repos/{repo}", json={"private": False})
    response.raise_for_status()
    print(f"仓库已设为公开：{response.json()['html_url']}")


def create_release(http: httpx.Client, repo: str, tag: str, version: str, notes: str) -> dict:
    payload = {
        "tag_name": tag,
        "name": f"EchoBridge v{version}",
        "body": notes or f"EchoBridge v{version}",
        "draft": False,
        "prerelease": False,
    }
    response = http.post(f"{API}/repos/{repo}/releases", json=payload)
    if response.status_code == 422:  # 已存在同 tag 的发布：补传资产即可
        existing = http.get(f"{API}/repos/{repo}/releases/tags/{tag}")
        existing.raise_for_status()
        print(f"Release {tag} 已存在，复用 #{existing.json()['id']}")
        return existing.json()
    response.raise_for_status()
    release = response.json()
    print(f"Release 已创建：{release['html_url']}")
    return release


def upload_asset(http: httpx.Client, repo: str, release: dict, asset: Path) -> dict:
    existing = {a["name"]: a for a in release.get("assets") or []}
    old = existing.get(asset.name)
    if old is not None:
        http.delete(f"{API}/repos/{repo}/releases/assets/{old['id']}").raise_for_status()
        print(f"删除旧资产：{asset.name}")
    payload = asset.read_bytes()
    local_sha = hashlib.sha256(payload).hexdigest()
    print(f"上传 {asset.name}（{len(payload) / 1048576:.1f} MB）…")
    # 刚建好的 Release 在 uploads 主机上有一小段缓存延迟，偶尔 404；
    # 也可能遇到 5xx，或者大文件上传中途超时/断流。重试几次比让人重跑一遍整条发布流程便宜得多。
    response = None
    for attempt in range(1, 6):
        try:
            response = http.post(
                f"{UPLOADS}/repos/{repo}/releases/{release['id']}/assets",
                params={"name": asset.name},
                content=payload,
                headers={"Content-Type": "application/octet-stream"},
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            print(f"第 {attempt} 次上传传输异常（{type(exc).__name__}: {exc}），5 秒后重试…")
            time.sleep(5)
            continue
        if response.status_code < 400:
            break
        if response.status_code not in (404, 500, 502, 503, 504):
            raise SystemExit(f"上传失败 {response.status_code}：{response.text[:500]}")
        print(f"第 {attempt} 次上传返回 {response.status_code}，5 秒后重试…")
        time.sleep(5)
    else:
        raise SystemExit("上传多次失败，Release 已建但没有附件——用补传脚本续传，别直接重跑整条流程")
    data = response.json()
    digest = (data.get("digest") or "").removeprefix("sha256:").strip().lower()
    if digest and digest != local_sha:
        raise SystemExit(f"上传后 digest 与本地不一致：{digest} != {local_sha}")
    print(f"资产已上传：{data['name']}  digest={data.get('digest') or '（源未返回）'}")
    return data


def verify(http: httpx.Client, repo: str, version: str, asset: Path) -> None:
    response = http.get(f"{API}/repos/{repo}/releases/latest")
    response.raise_for_status()
    latest = response.json()
    tag = latest["tag_name"]
    names = [a["name"] for a in latest.get("assets") or []]
    ok = tag.lstrip("v") == version and asset.name in names
    print(f"自检：latest={tag}  资产={'齐' if asset.name in names else '缺'}")
    if not ok:
        raise SystemExit("自检失败：latest 指向的版本或资产与本次发布不一致")


def check_marker(asset: Path, version: str) -> None:
    """复用已有安装包时，必须看到构建脚本写下的"已脱敏"标记。

    2026-12-05 事故就是拿了一份含开发机凭证的安装包直接发布；没有标记的包一律拒发。
    """
    marker = asset.with_name(asset.name + ".json")
    if not marker.exists():
        raise SystemExit(f"拒绝发布：缺少出包标记 {marker.name}（先 --build 重新构建）")
    meta = json.loads(marker.read_text(encoding="utf-8"))
    if meta.get("sanitized") is not True or meta.get("version") != version:
        raise SystemExit(f"拒绝发布：{marker.name} 不是本版本的脱敏包（{meta}）")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", action="store_true", help="构建安装包（不构建则用现有产物）")
    parser.add_argument("--skip-build", action="store_true", help="跳过构建，复用已有安装包")
    parser.add_argument("--no-push", action="store_true", help="只构建，不推送、不发布")
    parser.add_argument("--make-public", action="store_true", help="把仓库设为公开")
    parser.add_argument("--iscc", type=Path, default=Path(os.environ.get("ISCC") or DEFAULT_ISCC))
    args = parser.parse_args()

    version = repo_version()
    tag = f"v{version}"
    asset = RELEASES / f"EchoBridge-v{version}-Windows-x64-Internal-Setup.exe"
    print(f"版本 {version} · 安装包 {asset.name}")

    if not args.skip_build:
        asset = build(version, args.iscc)
    if args.no_push:
        return
    if not asset.exists():
        raise SystemExit(f"缺少安装包：{asset}（先 --build 或确认版本号）")
    if args.skip_build:
        check_marker(asset, version)
    ensure_clean()

    if subprocess.run(["git", "rev-parse", "-q", "--verify", f"refs/tags/{tag}"],
                      cwd=ROOT, capture_output=True).returncode != 0:
        git("tag", "-a", tag, "-m", f"EchoBridge {version}")
        print(f"已打 tag {tag}")
    git("push", "origin", "main")
    git("push", "origin", tag)

    token = read_token()
    repo = repo_slug()
    with client(token) as http:
        if args.make_public:
            make_public(http, repo)
        release = create_release(http, repo, tag, version, devlog_notes())
        upload_asset(http, repo, release, asset)
        verify(http, repo, version, asset)
    print(f"完成：{repo}/releases/tag/{tag}")


if __name__ == "__main__":
    main()
