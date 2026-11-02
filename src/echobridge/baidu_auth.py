"""百度 OAuth token：全程序只在这一处取，也只在这一处缓存。

短语音识别与实时识别都要 token；分开实现会出现两份缓存、两次请求，
排查时很难解释"为什么另一个模块还在报鉴权失败"。
"""

from __future__ import annotations

import time

import httpx

from .config import BaiduConfig

TOKEN_URL = "https://openapi.baidu.com/oauth/2.0/token"

_TOKEN: dict[str, float | str] = {"value": "", "exp": 0.0}


def cached_token() -> str:
    if _TOKEN["value"] and float(_TOKEN["exp"]) > time.time() + 60:
        return str(_TOKEN["value"])
    return ""


def get_token(baidu: BaiduConfig, client: httpx.Client | None = None) -> str:
    """取 access_token；命中缓存不重复请求（有效期 30 天）。"""
    if (hit := cached_token()):
        return hit

    own = client is None
    c = client or httpx.Client(timeout=15.0)
    try:
        r = c.post(
            TOKEN_URL,
            params={
                "grant_type": "client_credentials",
                "client_id": baidu.api_key,
                "client_secret": baidu.secret_key,
            },
        )
        r.raise_for_status()
        obj = r.json()
        if "access_token" not in obj:
            raise RuntimeError(f"取百度 token 失败：{obj.get('error')}: {obj.get('error_description')}")
        _TOKEN["value"] = obj["access_token"]
        _TOKEN["exp"] = time.time() + float(obj.get("expires_in", 2592000))
        return str(obj["access_token"])
    finally:
        if own:
            c.close()


def token_days_left() -> float:
    return (float(_TOKEN["exp"]) - time.time()) / 86400 if _TOKEN["value"] else 0.0
