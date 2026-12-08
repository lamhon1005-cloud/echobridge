"""测各 Google 语音区域端点的网络往返。

命令行 `ping-google` 和设置页的「测速」按钮共用这里的实现，避免两处逻辑跑偏。

只测 gRPC 安全通道握手，**不含模型推理**。chirp_3 首条 3 秒以上是模型在算，
跟节点远近无关；但这个数字决定 area 该填哪里，而且换代理后会变，所以值得随手测。
"""

from __future__ import annotations

import os
import sys
from urllib.parse import unquote, urlparse
from urllib.request import getproxies, proxy_bypass
import statistics
import time
from typing import Any

# 与 ui/google_options.py 的 LOCATIONS 保持一致
REGIONS: list[str] = [
    "global", "us", "eu", "us-central1",
    "asia-northeast1", "asia-southeast1", "asia-south1",
    "asia-southeast2", "australia-southeast1",
]


def host_of(location: str) -> str:
    return "speech.googleapis.com" if location == "global" else f"{location}-speech.googleapis.com"


def grpc_proxy_options(host: str) -> list[tuple[str, str]]:
    """gRPC reads proxy environment variables but misses Windows Internet Settings."""
    if sys.platform != "win32" or any(name in os.environ for name in
                                     ("grpc_proxy", "https_proxy", "http_proxy")):
        return []
    proxy = getproxies().get("https", "")
    if proxy.startswith("http://") and not proxy_bypass(host):
        return [("grpc.http_proxy", proxy)]
    return []


def ws_proxy_options(url: str) -> dict[str, Any]:
    """Resolve Windows system proxy options for websocket-client when env proxies are unset."""
    if sys.platform != "win32" or any(
        os.environ.get(name) for name in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY")
    ):
        return {}
    parsed_url = urlparse(url)
    host = parsed_url.hostname or ""
    if not host or proxy_bypass(host):
        return {}
    proxies = getproxies()
    raw = (proxies.get("https") or proxies.get("http") or "").strip()
    if not raw:
        return {}
    if "://" not in raw:
        raw = f"http://{raw}"
    proxy = urlparse(raw)
    if not proxy.hostname or not proxy.port:
        return {}
    scheme = (proxy.scheme or "http").lower()
    proxy_type = "http" if scheme in ("http", "https") else scheme
    if proxy_type not in ("http", "socks4", "socks4a", "socks5", "socks5h"):
        return {}
    opts: dict[str, Any] = {
        "http_proxy_host": proxy.hostname,
        "http_proxy_port": int(proxy.port),
        "proxy_type": proxy_type,
    }
    if proxy.username is not None:
        opts["http_proxy_auth"] = (unquote(proxy.username), unquote(proxy.password or ""))
    return opts


def probe_endpoint(
    location: str, times: int = 3, timeout: float = 5.0
) -> tuple[float | None, str]:
    """返回 (中位延迟 ms, 错误)。失败时延迟为 None。"""
    host = host_of(location)
    samples: list[float] = []
    for _ in range(max(1, times)):
        t0 = time.perf_counter()
        try:
            import grpc

            with grpc.secure_channel(f"{host}:443", grpc.ssl_channel_credentials(),
                                     options=grpc_proxy_options(host)) as channel:
                grpc.channel_ready_future(channel).result(timeout=timeout)
                samples.append((time.perf_counter() - t0) * 1000.0)
        except Exception as e:
            return None, f"{type(e).__name__}: {str(e)[:50]}"
    if not samples:
        return None, "无样本"
    return statistics.median(samples), ""


def probe_all(
    locations: list[str] | None = None, times: int = 3, timeout: float = 5.0
) -> list[tuple[str, float | None, str]]:
    """按传入顺序逐个测，返回 [(location, ms, err)]。"""
    return [tuple([loc] + list(probe_endpoint(loc, times, timeout)))  # type: ignore[misc]
            for loc in (locations or REGIONS)]


def ranked(rows: list[tuple[str, float | None, str]]) -> list[tuple[str, float]]:
    """把成功的按快慢排好，失败的丢掉。"""
    return sorted(
        ((loc, ms) for loc, ms, _ in rows if ms is not None),
        key=lambda x: x[1],
    )
