import json

import httpx

from echobridge.config import AppConfig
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
