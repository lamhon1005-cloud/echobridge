"""阿里云百炼极速顺句翻译（dashscope_mt）同步适配器。

复用 ``StreamingLlmTranslator`` 的提示词与流式管线（参考 ``tencent.py`` 的极简
写法），只换三处：
  - 端点：百炼 OpenAI 兼容模式（北京 / 新加坡），同步客户端同样
    ``trust_env=False`` 直连，绝不走本机海外代理；
  - 模型：``cfg.dashscope.mt_prefix_model or "qwen-flash"``；
  - 关思考：请求体追加 ``"enable_thinking": False``。

供设置页「测试翻译」按钮与 ``fast_pipeline=False`` 回退使用；在线顺句翻译走
``dashscope_async.AsyncDashScopeClient``。
"""

from __future__ import annotations

import httpx

from ..config import AppConfig, DashScopeConfig, MtConfig
from .base import TranslationError
from .dashscope_async import BASE_URLS
from .llm import StreamingLlmTranslator

DEFAULT_MODEL = "qwen-flash"


def _dashscope_sync_client(**options) -> httpx.Client:
    # 铁律：国内直连北京/新加坡，绝不走本机海外代理（trust_env=False）。
    options["trust_env"] = False
    return httpx.Client(**options)


class DashScopeMtTranslator(StreamingLlmTranslator):
    """阿里云百炼 qwen-flash 同步翻译器（复用 LLM 提示词与流式管线）。"""

    name = "dashscope_mt"
    display_name = "阿里云极速翻译"
    incremental = True
    streaming = True

    def __init__(self, cfg: MtConfig) -> None:
        super().__init__(cfg, client_factory=_dashscope_sync_client)

    def prepare_request(self, text, context=None, *, terms=None) -> dict:
        request = super().prepare_request(text, context, terms=terms)
        payload = dict(request["payload"])
        payload["enable_thinking"] = False
        request["payload"] = payload
        return request


def build(cfg: AppConfig, on_error=None) -> DashScopeMtTranslator:
    d: DashScopeConfig = cfg.dashscope
    if not d.ready():
        raise TranslationError("请填写阿里云百炼 API Key（sk- 开头）。")
    region = (d.region or "beijing").strip().lower()
    base_url = BASE_URLS.get(region, BASE_URLS["beijing"])
    model = str(getattr(d, "mt_prefix_model", "") or "").strip() or DEFAULT_MODEL
    # 把两条配置合一个 MtConfig 交给父类：翻译方向、上下文轮数、超时、布局都跟
    # 主配置走，只有 key / 端点 / 模型来自 dashscope 自己的那一节。
    shim = MtConfig(
        provider="dashscope_mt",
        api_key=d.api_key.strip(),
        base_url=base_url,
        model=model,
        source_lang=cfg.mt.source_lang,
        target_lang=cfg.mt.target_lang,
        context_turns=cfg.mt.context_turns,
        timeout_s=cfg.mt.timeout_s,
        prompt_layout=cfg.mt.prompt_layout,
    )
    return DashScopeMtTranslator(shim)
