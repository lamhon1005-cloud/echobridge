"""翻译器工厂：走注册表，加新供应商不用改这里。"""

from __future__ import annotations

from ..config import AppConfig
from ..providers import get_mt
from .base import TranslationError, Translator


def build_translator(cfg: AppConfig) -> Translator:
    provider = cfg.mt.provider
    # 源=目标 时任何翻译器都只会原样返回，属于静默失效，直接拦下来
    if provider != "passthrough" and cfg.mt.source_lang == cfg.mt.target_lang and cfg.mt.source_lang != "auto":
        raise TranslationError(
            f"源语言与目标语言相同（都是 {cfg.mt.source_lang}），翻译不会产生任何效果。"
            "请在面板把源语言设为「自动识别」，或把目标语言改成另一种语言。"
        )
    return get_mt(provider)(cfg)
