"""腾讯云 TokenHub 的 Hy-MT2 专用翻译模型（OpenAI 兼容 Chat Completions）。

## 为什么单独成一条 provider，而不是让用户继续用 `llm`

`llm` 的定位是「任何 OpenAI 兼容接口」——靠 `base_url` + `model` 两个字段换供应商，
适合 DeepSeek / 通义 / 本地 vLLM 这类通用大模型。Hy-MT2 不一样：

- 它是**专用翻译模型**（33 语种、8K 上下文、4K 输入 + 4K 输出），
  端点和模型名由 TokenHub 定死，填错了只会 404 或 400004；
- 用户的 DeepSeek key 还要留着给 `llm` 用，不能让两条链路抢同一个字段。

## 请求实现为什么不重写

prompt 和收发逻辑直接继承 `mt/llm.py`。2026-10-31 实测现有措辞对这台模型
完全适用：半句不补全、中英双向都准、带两轮上下文后术语一致，延迟 0.9–1.1 秒。
再写一套只会让两边的 prompt 慢慢分叉。

唯一要注意的是**目标语言必须写进 system**：只给"你是译员"不给目标语种，
它会原样返回原文（中文进中文出），看起来像"没翻译"。
"""

from __future__ import annotations

from ..config import AppConfig, MtConfig
from .base import TranslationError
from .llm import LlmTranslator

DEFAULT_BASE = "https://tokenhub.tencentmaas.com/v1"
DEFAULT_MODEL = "hy-mt2-pro"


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
        model=(t.model or DEFAULT_MODEL).strip(),
        source_lang=cfg.mt.source_lang,
        target_lang=cfg.mt.target_lang,
        context_turns=cfg.mt.context_turns,
        timeout_s=cfg.mt.timeout_s,
    )
    return TencentMtTranslator(shim)
