"""自更新链路的判据：版本比较、附件挑选、校验与取消。

这里不碰网络，全部用 `httpx.MockTransport` 造响应。三条硬要求：
1. 同版本 / 旧版本**不能**被判成"有更新"（否则每次开机都提示升级）；
2. 校验和对不上必须删掉文件并报错，不能把坏包交给安装器；
3. 取消之后不能留下半截安装包。
"""

from __future__ import annotations

import hashlib
from threading import Event

import httpx
import pytest

from echobridge import update as U

RELEASE_JSON = {
    "tag_name": "v0.3.5",
    "body": "修复若干问题",
    "html_url": "https://github.com/lamhon1005-cloud/echobridge/releases/tag/v0.3.5",
    "assets": [
        {"name": "EchoBridge-v0.3.5-Windows-x64-Portable.zip", "size": 10,
         "browser_download_url": "https://example.test/portable.zip", "digest": "sha256:deadbeef"},
        {"name": "EchoBridge-v0.3.5-Windows-x64-Internal-Setup.exe", "size": 4,
         "browser_download_url": "https://example.test/setup.exe",
         "digest": "sha256:" + hashlib.sha256(b"evbs").hexdigest()},
    ],
}


def _client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def test_version_key_accepts_tag_prefix_and_suffix():
    assert U.version_key("v0.3.5") == (0, 3, 5)
    assert U.version_key("0.3.5-beta") == (0, 3, 5)
    assert U.version_key("EchoBridge 1.2.10") == (1, 2, 10)
    with pytest.raises(ValueError):
        U.version_key("nightly")


def test_is_newer_is_strict():
    assert U.is_newer("0.3.5", "0.3.0")
    assert U.is_newer("0.3.10", "0.3.9")
    assert U.is_newer("0.10.0", "0.9.9")
    assert not U.is_newer("0.3.5", "0.3.5")
    assert not U.is_newer("v0.3.5", "0.3.5.0")
    assert not U.is_newer("0.2.9", "0.3.0")
    # 读不出版本号时按"没有更新"处理，不能把客户端骗去装一个不存在的版本
    assert not U.is_newer("latest", "0.3.0")


def test_select_asset_prefers_internal_setup():
    chosen = U.select_asset(RELEASE_JSON["assets"])
    assert chosen is not None and chosen["name"].endswith("-Internal-Setup.exe")
    assert U.select_asset([{"name": "notes.txt"}]) is None
    fallback = U.select_asset([{"name": "OtherSetup.exe"}, {"name": "a.zip"}])
    assert fallback is not None and fallback["name"] == "OtherSetup.exe"


def test_release_from_json_parses_digest_and_version():
    release = U.release_from_json(RELEASE_JSON)
    assert release.version == "0.3.5"
    assert release.tag == "v0.3.5"
    assert release.asset_size == 4
    assert release.sha256 == hashlib.sha256(b"evbs").hexdigest()
    with pytest.raises(U.UpdateError):
        U.release_from_json({"tag_name": "v0.3.6", "assets": []})


def test_check_returns_none_when_current_is_up_to_date():
    client = _client(lambda request: httpx.Response(200, json=RELEASE_JSON))
    assert U.check("0.3.5", client=client) is None
    assert U.check("0.3.9", client=client) is None
    fresh = U.check("0.3.4", client=client)
    assert fresh is not None and fresh.version == "0.3.5"


def test_check_translates_404_into_actionable_error():
    client = _client(lambda request: httpx.Response(404, json={"message": "Not Found"}))
    with pytest.raises(U.UpdateError, match="更新源不存在"):
        U.check("0.3.0", client=client)


def test_check_wraps_network_errors():
    def boom(request):
        raise httpx.ConnectError("no route")

    with pytest.raises(U.UpdateError, match="连接更新源失败"):
        U.check("0.3.0", client=_client(boom))


def test_download_verifies_digest_and_reports_progress(tmp_path):
    seen: list[tuple[int, int]] = []

    def handler(request):
        return httpx.Response(200, content=b"evbs", headers={"Content-Length": "4"})

    path = U.download(
        U.release_from_json(RELEASE_JSON),
        dest_dir=tmp_path,
        progress=lambda got, total: seen.append((got, total)),
        client=_client(handler),
    )
    assert path.read_bytes() == b"evbs"
    assert seen and seen[-1] == (4, 4)
    assert not list(tmp_path.rglob("*.part"))


def test_download_rejects_bad_digest_and_leaves_nothing(tmp_path):
    bad = {
        **RELEASE_JSON,
        "assets": [{**RELEASE_JSON["assets"][1], "digest": "sha256:" + "0" * 64}],
    }

    def handler(request):
        return httpx.Response(200, content=b"evbs", headers={"Content-Length": "4"})

    with pytest.raises(U.UpdateError, match="校验失败"):
        U.download(U.release_from_json(bad), dest_dir=tmp_path, client=_client(handler))
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]


def test_download_stops_on_cancel(tmp_path):
    cancel = Event()
    cancel.set()

    def handler(request):
        return httpx.Response(200, content=b"evbs", headers={"Content-Length": "4"})

    with pytest.raises(U.UpdateCancelled):
        U.download(
            U.release_from_json(RELEASE_JSON),
            dest_dir=tmp_path,
            cancel=cancel,
            client=_client(handler),
        )
    assert not [p for p in tmp_path.rglob("*") if p.is_file()]
