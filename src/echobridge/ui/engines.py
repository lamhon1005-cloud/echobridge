"""识别引擎清单与能力表——首页和设置页共用一份。

**能力的唯一事实源是 `capabilities.py`**，这里只做界面层的派生与文案。
原来这里手写了第二份语种表（ENGINE_INFO），和 panel 里写死的语言下拉各说各话，
结果「引擎其实能听」却被标红、「引擎其实听不了」却能选。现在不再手写任何语种。
"""

from __future__ import annotations

from .. import capabilities as caps

# (下拉显示文案, provider)
# 只剩流式引擎：分段那三条（百度短语音 / Azure 全文 / MAI 全文）已从工程移除。
ENGINE_CHOICES: list[tuple[str, str]] = caps.engine_choices()

# provider -> (短名, 能听的语言)
ENGINE_INFO: dict[str, tuple[str, tuple[str, ...]]] = {
    c.key: (c.short, c.langs) for c in caps.ASR_CAPS.values()
}

# 流式（有中间结果）的引擎，用来给首页标一下"能不能实时出字"
STREAMING: set[str] = caps.streaming_providers()


# 各家的额度页。官方没有公开的额度查询接口，能给用户的最实在帮助
# 就是一键跳到那个能看到余量的页面，别让人在控制台里找。
CONSOLE_URL: dict[str, str] = {
    "volc": "https://console.volcengine.com/speech/app",
    "aliyun": "https://nls-portal.console.aliyun.com/overview",
    "baidu": "https://console.bce.baidu.com/ai-engine/speech/overview/index",
    "azure_translate": "https://portal.azure.com/",
    "azure_speech": "https://portal.azure.com/",
    "azure_mai_sdk": "https://portal.azure.com/",
    "google": "https://console.cloud.google.com/",
    "gemini_transcribe": "https://aistudio.google.com/usage",
    "qwen_translate": "https://bailian.console.aliyun.com/",
    "qwen_cloud_asr": "https://bailian.console.aliyun.com/",
}

CONSOLE_HINT: dict[str, str] = {
    "volc": "豆包语音控制台 → 服务详情 → 资源包剩余额度",
    "aliyun": "智能语音交互控制台 → 总览 → 资源包剩余量",
    "baidu": "语音能力引擎 → 概览 → 服务列表（数据延迟约 15 分钟）",
    "azure_translate": "Azure 门户 → 成本管理",
    "azure_speech": "Azure 门户 → 成本管理",
    "azure_mai_sdk": "Azure 门户 → 成本管理",
    "google": "Google Cloud 控制台 → 结算",
    "gemini_transcribe": "Google AI Studio → Usage / API Keys（Live Transcribe 约 $0.009/分钟）",
    "qwen_translate": "百炼控制台 → 费用与账单（按 token 计费，音频输入约 7 token/秒）",
    "qwen_cloud_asr": "百炼控制台 → 费用与账单（按 token 计费）",
}


def console_url(provider: str) -> str:
    return CONSOLE_URL.get(provider, "")


def console_hint(provider: str) -> str:
    return CONSOLE_HINT.get(provider, "")


def engine_label(provider: str) -> str:
    return caps.label_of(provider)


def engine_short_label(provider: str) -> str:
    """下拉项用：名称 + 能力摘要。"""
    cap = caps.cap_of(provider)
    return cap.choice_label() if cap else provider


def engine_supports(provider: str, lang: str) -> bool:
    return caps.supports(provider, lang)


def engine_is_streaming(provider: str) -> bool:
    return provider in STREAMING


def engine_has_translation(provider: str) -> bool:
    """识别器是否自带译文（同传不必再走翻译层）。"""
    return caps.has_builtin_translation(provider)


def engine_langs(provider: str) -> tuple[str, ...]:
    return caps.langs_of(provider)
