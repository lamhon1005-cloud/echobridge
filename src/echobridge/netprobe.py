"""测各 Google 语音区域端点的网络往返。

命令行 `ping-google` 和设置页的「测速」按钮共用这里的实现，避免两处逻辑跑偏。

只测 TCP+TLS 握手，**不含模型推理**。chirp_3 首条 3 秒以上是模型在算，
跟节点远近无关；但这个数字决定 area 该填哪里，而且换代理后会变，所以值得随手测。
"""

from __future__ import annotations

import socket
import ssl
import statistics
import time

# 与 ui/google_options.py 的 LOCATIONS 保持一致
REGIONS: list[str] = [
    "global", "us", "eu",
    "asia-northeast1", "asia-southeast1", "asia-south1",
    "asia-southeast2", "australia-southeast1",
]


def host_of(location: str) -> str:
    return "speech.googleapis.com" if location == "global" else f"{location}-speech.googleapis.com"


def probe_endpoint(
    location: str, times: int = 3, timeout: float = 5.0
) -> tuple[float | None, str]:
    """返回 (中位延迟 ms, 错误)。失败时延迟为 None。"""
    host = host_of(location)
    samples: list[float] = []
    for _ in range(max(1, times)):
        t0 = time.perf_counter()
        try:
            with socket.create_connection((host, 443), timeout=timeout) as sock:
                ctx = ssl.create_default_context()
                with ctx.wrap_socket(sock, server_hostname=host):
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
