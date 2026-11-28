"""腾讯云 TokenHub 翻译适配器，复用 OpenAI 兼容的请求格式和翻译提示词。"""

from __future__ import annotations

from ..config import AppConfig, MtConfig, TencentMtConfig
from .base import TranslationError
from .llm import LlmTranslator

DEFAULT_BASE = "https://tokenhub.tencentmaas.com/v1"
DEFAULT_MODEL = TencentMtConfig.model


class TencentMtTranslator(LlmTranslator):
    """复用 LLM 那套 prompt 与 HTTP 客户端，只是配置来源不同。"""

    name = "tencent_mt"

    def __init__(self, cfg: MtConfig) -> None:  # noqa: D107 - 与父类同签名
        super().__init__(cfg)


def build(cfg: AppConfig, on_error=None) -> TencentMtTranslator:
    t = cfg.tencent
    if not t.ready():
        raise TranslationError(
            "腾讯混元翻译需要 TokenHub 的 API Key（控制台 → API Key 管理，sk- 开头）。"
        )
    # 把两条配置合一个 MtConfig 交给父类：翻译方向、上下文轮数、超时都跟主配置走，
    # 只有 key / 端点 / 模型来自 tencent 自己的那一节。
    shim = MtConfig(
        provider="tencent_mt",
        api_key=t.api_key.strip(),
        base_url=(t.base_url or DEFAULT_BASE).strip().rstrip("/"),
        model=(t.model or "").strip() or DEFAULT_MODEL,
        source_lang=cfg.mt.source_lang,
        target_lang=cfg.mt.target_lang,
        context_turns=cfg.mt.context_turns,
        timeout_s=cfg.mt.timeout_s,
    )
    return TencentMtTranslator(shim)
