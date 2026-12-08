import json
import ssl

import httpx
import pytest

from echobridge.config import AppConfig
from echobridge.mt.base import TranslationError
from echobridge.providers import get_mt


def test_startup_and_speech_onset_share_one_warmup(monkeypatch):
    cfg = AppConfig()
    cfg.deepseek.api_key = "test-token"
    translator = get_mt("deepseek")(cfg)
    calls = []
    monkeypatch.setattr(translator._client, "get", lambda path, **kw: calls.append(path))
    try:
        translator.warmup()
        translator.warmup()
        assert calls == ["/models"]
    finally:
        translator.close()


def test_non_thinking_flash_and_text_only_drafts():
    cfg = AppConfig()
    cfg.deepseek.api_key = "test-token"
    translator = get_mt("deepseek")(cfg)
    translator.close()
    modes = []

    def respond(request):
        assert request.url == "https://api.deepseek.com/chat/completions"
        assert request.headers["Authorization"] == "Bearer test-token"
        payload = json.loads(request.content)
        assert payload["thinking"] == {"type": "disabled"}
        assert payload["model"] == "deepseek-flash"
        modes.append(payload["stream"])
        if not payload["stream"]:
            return httpx.Response(200, json={"choices": [{"message": {"content": "九点。"}}]})
        choices = [
            {"delta": {"reasoning_content": "private"}},
            {"delta": {"content": "九"}},
            {"delta": {"content": "点。"}, "finish_reason": "stop"},
        ]
        events = [json.dumps({"choices": [choice]}) for choice in choices]
        return httpx.Response(200, text="".join(f"data: {event}\n\n" for event in events + ["[DONE]"]))

    with httpx.Client(base_url="https://api.deepseek.com", headers={"Authorization": "Bearer test-token"},
                      transport=httpx.MockTransport(respond)) as client:
        translator._client = client
        previews = []
        assert translator.translate("Nine.") == "九点。"
        assert translator.translate_stream("Nine.", on_progress=previews.append) == "九点。"
        assert previews == ["九", "九点。"]
    assert modes == [False, True]
    assert cfg.redacted()["deepseek"]["api_key"] == "***"


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("failure,expected_calls", [
    (httpx.ConnectTimeout, 2), (httpx.ConnectError, 2), (httpx.ReadTimeout, 1),
])
def test_reconnect_before_translation_only(monkeypatch, streaming, failure, expected_calls):
    cfg = AppConfig()
    cfg.deepseek.api_key = "test-token"
    translator = get_mt("deepseek")(cfg)
    bodies = []

    def send(client, request, **kwargs):
        bodies.append(request.content)
        if len(bodies) == 1:
            raise failure("connection interrupted", request=request)
        return httpx.Response(200, request=request, json={"choices": [{"message": {"content": "九点。"}}]})

    monkeypatch.setattr(httpx.Client, "send", send)
    try:
        translate = translator.translate_stream if streaming else translator.translate
        if expected_calls == 1:
            with pytest.raises(TranslationError):
                translate("Nine.")
        else:
            assert translate("Nine.") == "九点。"
        assert bodies == [bodies[0]] * expected_calls
    finally:
        translator.close()


def test_persistent_connect_failure_is_bounded(monkeypatch):
    cfg = AppConfig()
    cfg.deepseek.api_key = "test-token"
    translator = get_mt("deepseek")(cfg)
    attempts = []

    def fail(client, request, **kwargs):
        attempts.append(request.method)
        raise httpx.ConnectTimeout("handshake timed out", request=request)

    monkeypatch.setattr(httpx.Client, "send", fail)
    try:
        translator.warmup()
        with pytest.raises(TranslationError, match="ConnectTimeout"):
            translator.translate("Nine.")
        assert attempts == ["GET", "GET", "POST", "POST"]
    finally:
        translator.close()


@pytest.mark.parametrize("prefer_compat", [False, True])
def test_warmup_selects_working_connection_for_stream_and_final(monkeypatch, prefer_compat):
    cfg = AppConfig()
    cfg.deepseek.api_key = "test-token"
    translator = get_mt("deepseek")(cfg)
    translator._client._prefer_compat = prefer_compat
    primary, alternate = translator._client, translator._client._compat
    if prefer_compat:
        primary, alternate = alternate, primary
    connections = []

    def send(client, request, **kwargs):
        connections.append(client)
        if client is primary:
            raise httpx.ConnectTimeout("TLS handshake timed out", request=request)
        return httpx.Response(200, request=request, json={"choices": [{"message": {"content": "九点。"}}]})

    monkeypatch.setattr(httpx.Client, "send", send)
    try:
        translator.warmup()
        assert translator.translate_stream("Nine.") == translator.translate("Nine.") == "九点。"
        assert connections == [primary] + [alternate] * 3
    finally:
        translator.close()
    assert all(client.is_closed for client in connections)


def test_certificate_failure_propagates_without_retry(monkeypatch):
    cfg = AppConfig()
    cfg.deepseek.api_key = "test-token"
    translator = get_mt("deepseek")(cfg)
    calls = []

    def fail(client, request, **kwargs):
        calls.append(client)
        raise httpx.ConnectError("invalid certificate") from ssl.SSLCertVerificationError()

    monkeypatch.setattr(httpx.Client, "send", fail)
    try:
        with pytest.raises(TranslationError, match="invalid certificate"):
            translator.translate("Nine.")
        assert len(calls) == 1
    finally:
        translator.close()
