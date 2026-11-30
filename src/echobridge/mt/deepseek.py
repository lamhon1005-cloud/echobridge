"""Low-latency text translation using DeepSeek's non-thinking Flash model."""

from dataclasses import replace
from threading import Lock
from time import monotonic

import httpx

from ..config import AppConfig, MtConfig
from .base import TranslationError
from .llm import StreamingLlmTranslator


class DeepSeekTranslator(StreamingLlmTranslator):
    name = "deepseek"
    display_name = "DeepSeek"

    def __init__(self, cfg: MtConfig) -> None:
        super().__init__(cfg)
        self._warm_lock = Lock()
        self._next_warm_at = 0.0

    def warmup(self) -> None:
        # Startup and speech onset may both request a warm connection.
        with self._warm_lock:
            now = monotonic()
            if now < self._next_warm_at:
                return
            self._next_warm_at = now + 45
        try:
            self._client.get("/models", timeout=2.5)
        except httpx.RequestError:
            pass  # Real translations can still open their own connection.

    def prepare_request(self, text, context=None, *, terms=None) -> dict:
        request = super().prepare_request(text, context, terms=terms)
        request["payload"]["thinking"] = {"type": "disabled"}
        return request


def build(cfg: AppConfig, on_error=None) -> DeepSeekTranslator:
    key = cfg.deepseek.resolved_key()
    if not key:
        raise TranslationError("请填写 DeepSeek API Key")
    return DeepSeekTranslator(replace(cfg.mt, provider="deepseek", api_key=key,
                                     base_url="https://api.deepseek.com", model="deepseek-flash"))
