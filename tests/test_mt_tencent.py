"""腾讯混元翻译（hy-mt3-pro）接入测试：不联网，只验接线是否正确。

请求层复用 `mt/llm.py`，所以这里不重复测 prompt；真正要锁的是：
  1. 能力表里有它、界面能选到
  2. 工厂能按 provider 建出来，配置来自 `tencent` 那一节而不是 `mt`
  3. 缺 key 时报清楚的错，而不是发一个空 Bearer 出去
"""

from __future__ import annotations

import httpx
import pytest

from echobridge import capabilities as caps
from echobridge.config import AppConfig
from echobridge.mt.base import TranslationError
from echobridge.mt.factory import build_translator
from echobridge.mt.tencent import DEFAULT_BASE, DEFAULT_MODEL, TencentMtTranslator


def _cfg(**kw) -> AppConfig:
    cfg = AppConfig()
    cfg.mt.source_lang = "zh"
    cfg.mt.target_lang = "en"
    cfg.mt.provider = "tencent_mt"
    for k, v in kw.items():
        setattr(cfg.tencent, k, v)
    return cfg


@pytest.mark.parametrize("saved, expected", [
    ({}, "hy-mt3-pro"),
    ({"model": "hy-mt2-pro"}, "hy-mt3-pro"),
    ({"model": "custom"}, "custom"),
])
def test_saved_tencent_model(saved, expected):
    cfg = AppConfig.from_dict({"tencent": saved})
    assert cfg.tencent.model == expected


# ------------------------------------------------------------------ 能力表
def test_capability_is_listed() -> None:
    assert "tencent_mt" in caps.MT_CAPS
    assert ("tencent_mt" in [v for _, v in caps.mt_choices()])


def test_capability_targets_exclude_yue() -> None:
    """模型官方支持 33 种，但项目里只放开实测过的短码。"""
    cap = caps.MT_CAPS["tencent_mt"]
    assert "zh" in cap.targets and "en" in cap.targets
    assert "yue" not in cap.targets


def test_short_summary_fits_dropdown() -> None:
    label = caps.MT_CAPS["tencent_mt"].choice_label()
    assert label == "（推荐）Hy-MT3-Pro"
    assert len(label) < 24


# ------------------------------------------------------------------ 工厂
def test_build_uses_tencent_section() -> None:
    cfg = _cfg(api_key="sk-test", model="hy-mt3-pro", base_url="https://example.com/v1")
    t = build_translator(cfg)
    assert isinstance(t, TencentMtTranslator)
    assert t.name == "tencent_mt"
    assert t.cfg.api_key == "sk-test"
    assert t.cfg.model == "hy-mt3-pro"
    assert t.cfg.base_url == "https://example.com/v1"
    # 翻译方向跟主配置走，不是 tencent 自己的一份
    assert t.cfg.target_lang == "en"
    t._client.close()


def test_build_passes_prompt_layout() -> None:
    """布局开关必须传到混元：只换 key/端点、布局仍吃默认值，开关等于失效。

    A 用真实工厂复现过：配置 `separate` 后，`tencent_mt` 仍生成旧格式请求。
    根因是 `build()` 自己拼了一个 `MtConfig`，新字段没搬过去。
    """
    import json

    cfg = _cfg(api_key="sk-test")
    cfg.mt.prompt_layout = "separate"
    t = build_translator(cfg)
    assert t.cfg.prompt_layout == "separate"

    msgs = t._messages("hello", [("上一句", "previous")], None)
    payload = json.loads(msgs[1]["content"])
    assert payload["text"] == "hello"
    assert payload["history"] == [{"source": "上一句", "translation": "previous"}]
    assert "【数据边界】" in msgs[0]["content"]
    t._client.close()


def test_build_keeps_legacy_layout_by_default() -> None:
    """默认不选布局时，混元的请求与旧版一致（不含新声明）。"""
    cfg = _cfg(api_key="sk-test")
    t = build_translator(cfg)
    assert t.cfg.prompt_layout == "legacy"
    msgs = t._messages("hello", None, None)
    assert "【数据边界】" not in msgs[0]["content"]
    assert msgs[1]["content"] == "【待译原文】\nhello"
    t._client.close()


def test_build_defaults_when_fields_blank() -> None:
    cfg = _cfg(api_key="sk-test", model="", base_url="")
    t = build_translator(cfg)
    assert t.cfg.model == DEFAULT_MODEL
    assert t.cfg.base_url == DEFAULT_BASE
    t._client.close()


def test_missing_key_raises() -> None:
    cfg = _cfg(api_key="")
    with pytest.raises(TranslationError, match="TokenHub"):
        build_translator(cfg)


def test_same_language_still_rejected() -> None:
    """源=目标时任何翻译器都只返回原文，工厂要拦在更前面。"""
    cfg = _cfg(api_key="sk-test")
    cfg.mt.target_lang = "zh"
    with pytest.raises(TranslationError, match="相同"):
        build_translator(cfg)


def test_redacted_hides_key() -> None:
    cfg = _cfg(api_key="sk-abcdefghijklmnop")
    shown = cfg.redacted()["tencent"]["api_key"]
    assert "abcdefghijklmnop" not in shown


def test_live_streaming_is_opt_in() -> None:
    for enabled in (False, True):
        cfg = _cfg(api_key="sk-test")
        if enabled:
            cfg.tencent.streaming = True
        mt = build_translator(cfg)
        try:
            assert mt.streaming is enabled
        finally:
            mt._client.close()


def test_stream_reads_only_translation_text_and_returns_the_full_response() -> None:
    import json

    mt = build_translator(_cfg(api_key="sk-test"))
    events = [
        {"choices": [{"delta": {"role": "assistant", "reasoning_content": "内部"}}]},
        {"choices": [{"delta": {"content": "Keep the"}}]},
        {"choices": [{"delta": {"content": " valve open."}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"total_tokens": 20}},
    ]
    drained = []

    class Body(httpx.SyncByteStream):
        def __iter__(self):
            yield "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
            yield b"data: [DONE]\n\n"
            drained.append(True)

    def handle(request):
        assert json.loads(request.content)["stream"] is True
        return httpx.Response(200, stream=Body(), headers={"content-type": "text/event-stream"})

    mt._client.close()
    with httpx.Client(base_url=DEFAULT_BASE, transport=httpx.MockTransport(handle)) as client:
        mt._client = client
        previews = []
        out = mt.translate_stream("阀门保持开启。", [], on_progress=previews.append)
    assert previews == ["Keep the", "Keep the valve open."]
    assert out == previews[-1]
    assert drained == [True]


def test_truncated_stream_cannot_be_promoted_to_final() -> None:
    mt = build_translator(_cfg(api_key="sk-test"))
    body = 'data: {"choices":[{"delta":{"content":"Keep the"}}]}\n\n'
    mt._client.close()
    transport = httpx.MockTransport(lambda _: httpx.Response(200, text=body))
    with httpx.Client(base_url=DEFAULT_BASE, transport=transport) as client:
        mt._client = client
        previews = []
        with pytest.raises(TranslationError, match="完成前断开"):
            mt.translate_stream("阀门保持开启。", [], on_progress=previews.append)
    assert previews == ["Keep the"]


def test_live_stream_timeout_is_local_to_the_request() -> None:
    mt = build_translator(_cfg(api_key="sk-test"))
    timeouts = []

    def handle(request):
        timeouts.append(request.extensions["timeout"])
        if len(timeouts) == 1:
            raise httpx.ReadTimeout("no first chunk", request=request)
        return httpx.Response(200, text=(
            'data: {"choices":[{"delta":{"content":"译文"},"finish_reason":"stop"}]}\n\n'
            'data: [DONE]\n\n'
        ))

    mt._client.close()
    with httpx.Client(base_url=DEFAULT_BASE, transport=httpx.MockTransport(handle)) as client:
        mt._client = client
        with pytest.raises(TranslationError, match="ReadTimeout"):
            mt.translate_stream("An old sentence.", [], on_progress=lambda _: None, read_timeout_s=3.5)
        assert mt.translate_stream("The next sentence.", [], on_progress=lambda _: None) == "译文"
    assert (timeouts[0]["read"], timeouts[0]["connect"]) == (3.5, 2.5)
    assert timeouts[1]["read"] == 5.0

@pytest.mark.parametrize("failure,retries", [(httpx.ConnectTimeout, 1), (httpx.ReadTimeout, 0)])
def test_batch_reconnects_only_when_no_request_was_sent(failure, retries):
    mt = build_translator(_cfg(api_key="sk-test"))
    seen = []
    def handle(request):
        seen.append(request.content)
        if len(seen) == 1:
            raise failure("timeout", request=request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "Ready."}}]})
    mt._client.close()
    with httpx.Client(base_url=DEFAULT_BASE, transport=httpx.MockTransport(handle)) as client:
        mt._client = client
        if retries:
            assert mt.translate("准备好了。", []) == "Ready."
            assert seen[0] == seen[1]
        else:
            with pytest.raises(TranslationError):
                mt.translate("准备好了。", [])
        assert len(seen) == 1 + retries
