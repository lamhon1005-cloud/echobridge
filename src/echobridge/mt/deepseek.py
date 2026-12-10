"""Low-latency text translation using DeepSeek's non-thinking Flash model."""

import ssl
import sys
from dataclasses import replace
from threading import Lock
from time import monotonic, strftime

import httpx

from ..capabilities import uses_reading_first_mai_zh
from ..config import AppConfig, MtConfig
from .base import TranslationError
from .llm import StreamingLlmTranslator


def _tls_context(curve: str) -> ssl.SSLContext:
    context = httpx.create_ssl_context()
    try:
        context.set_ecdh_curve(curve)
    except (ValueError, NotImplementedError, ssl.SSLError):
        pass  # Keep the library defaults on restricted OpenSSL builds.
    return context


class _DeepSeekClient(httpx.Client):
    def __init__(self, **options) -> None:
        # Some routes time out with the larger default OpenSSL 3.5 ClientHello.
        # Both pools retain HTTPX's trust store, proxy and hostname verification.
        compact = sys.platform == "win32" and ssl.OPENSSL_VERSION_INFO >= (3, 5)
        alternate_tls = _tls_context("prime256v1" if compact else "X25519")
        if compact:
            primary_tls = _tls_context("X25519")
        else:
            primary_tls = True
        super().__init__(**options, verify=primary_tls)
        self._compat = httpx.Client(**options, verify=alternate_tls)
        self._prefer_compat = False

    def send(self, request: httpx.Request, **kwargs) -> httpx.Response:
        prefer_compat = self._prefer_compat
        primary, alternate = super().send, self._compat.send
        if prefer_compat:
            primary, alternate = alternate, primary
        try:
            return primary(request, **kwargs)
        except (httpx.ConnectTimeout, httpx.ConnectError) as exc:
            # A connect failure precedes the HTTP request. Never replay a
            # response that has started, including interrupted streaming output.
            cause = exc
            while cause is not None:
                if isinstance(cause, ssl.SSLCertVerificationError):
                    raise
                cause = cause.__cause__ or cause.__context__
        response = alternate(request, **kwargs)
        self._prefer_compat = not prefer_compat
        return response

    def close(self) -> None:
        try:
            self._compat.close()
        finally:
            super().close()


class DeepSeekTranslator(StreamingLlmTranslator):
    name = "deepseek"
    display_name = "DeepSeek"

    def __init__(self, cfg: MtConfig, *, log_warmup: bool = False) -> None:
        self._log_warmup = log_warmup
        super().__init__(cfg, client_factory=_DeepSeekClient)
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
            response = self._client.get("/models", timeout=2.5)
            result = f"http={response.status_code}" if response is not None else "completed"
        except httpx.RequestError as exc:
            result = type(exc).__name__
        if self._log_warmup:
            print(f"[{strftime('%H:%M:%S')}] [deepseek] warmup {result} "
                  f"elapsed_ms={(monotonic() - now) * 1000:.0f}", flush=True)

    def prepare_request(self, text, context=None, *, terms=None) -> dict:
        request = super().prepare_request(text, context, terms=terms)
        request["payload"]["thinking"] = {"type": "disabled"}
        return request


def build(cfg: AppConfig, on_error=None) -> DeepSeekTranslator:
    key = cfg.deepseek.resolved_key()
    if not key:
        raise TranslationError("请填写 DeepSeek API Key")
    options = replace(cfg.mt, provider="deepseek", api_key=key,
                      base_url="https://api.deepseek.com", model="deepseek-flash")
    return DeepSeekTranslator(options, log_warmup=uses_reading_first_mai_zh(cfg))
