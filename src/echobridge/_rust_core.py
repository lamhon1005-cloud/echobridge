"""可选 Rust 共享核心（`echobridge_core`）的运行时开关与适配辅助。

默认关闭（`ECHOBRIDGE_USE_RUST=0`），保留全部原 Python 实现；
设置 `ECHOBRIDGE_USE_RUST=1` 且环境可导入 `echobridge_core` 时启用 Rust 后端，
否则安全回退到原 Python 实现（不会中断桌面版）。
"""

from __future__ import annotations

import os
from typing import Any

_TRUTHY = frozenset({"1", "true", "on", "yes"})
_CORE: Any = None
_LAST_ERROR: str = ""


def use_rust() -> bool:
    """环境变量是否请求启用 Rust 核心。"""
    return os.environ.get("ECHOBRIDGE_USE_RUST", "0").strip().lower() in _TRUTHY


def _load_core() -> Any:
    global _CORE, _LAST_ERROR
    if _CORE is not None:
        return _CORE
    try:
        import echobridge_core as mod  # type: ignore[import-not-found]
    except Exception as exc:  # noqa: BLE001
        _LAST_ERROR = f"{type(exc).__name__}: {exc}"
        return None
    _CORE = mod
    _LAST_ERROR = ""
    return _CORE


def get_core() -> Any:
    """开关开启且成功导入时返回 `echobridge_core` 模块，否则返回 `None`。"""
    if not use_rust():
        return None
    return _load_core()


def is_active() -> bool:
    """当前进程调用是否实际命中 Rust 后端。"""
    return get_core() is not None


def status() -> str:
    """返回人类可读的后端状态（仅含模块名与版本号，不含任何敏感信息）。"""
    if not use_rust():
        return "python-fallback (ECHOBRIDGE_USE_RUST disabled)"
    core = _load_core()
    if core is None:
        return f"python-fallback ({_LAST_ERROR or 'echobridge_core unavailable'})"
    ver = getattr(core, "core_version", lambda: "unknown")()
    return f"rust-active (echobridge_core v{ver})"


def extract_route_config(cfg: Any, core: Any) -> Any:
    """从 Python `AppConfig`（或 duck-typed 配置对象）提取平铺的 `RouteConfig`。"""
    asr = getattr(cfg, "asr", None)
    mt = getattr(cfg, "mt", None)
    azure = getattr(cfg, "azure", None)
    google = getattr(cfg, "google", None)
    fanyi = getattr(cfg, "fanyi", None)
    tencent = getattr(cfg, "tencent", None)
    deepseek = getattr(cfg, "deepseek", None)

    eff_mode = ""
    if fanyi is not None:
        fn = getattr(fanyi, "effective_mode", None)
        if callable(fn):
            eff_mode = str(fn() or "")

    return core.RouteConfig(
        mode=str(getattr(cfg, "mode", "") or ""),
        asr_provider=str(getattr(asr, "provider", "") or ""),
        mt_provider=str(getattr(mt, "provider", "") or ""),
        mt_source_lang=str(getattr(mt, "source_lang", "") or ""),
        mt_target_lang=str(getattr(mt, "target_lang", "") or ""),
        azure_language=str(getattr(azure, "language", "") or ""),
        google_language=str(getattr(google, "language", "") or ""),
        fanyi_effective_mode=eff_mode,
        fanyi_model=str(getattr(fanyi, "model", "") or ""),
        tencent_model=str(getattr(tencent, "model", "") or ""),
        tencent_base_url=str(getattr(tencent, "base_url", "") or ""),
        deepseek_interpreter=bool(getattr(deepseek, "interpreter", True)),
    )


def extract_live_caption_options(cfg: Any) -> tuple[str, str, str]:
    """提取 `live_caption_units` 所需的 `(asr_provider, google_model, source_lang)`。"""
    if cfg is None:
        return "", "", ""
    asr = getattr(cfg, "asr", None)
    google = getattr(cfg, "google", None)
    mt = getattr(cfg, "mt", None)
    return (
        str(getattr(asr, "provider", "") or ""),
        str(getattr(google, "model", "") or ""),
        str(getattr(mt, "source_lang", "") or ""),
    )
