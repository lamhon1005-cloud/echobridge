"""LLM 翻译（OpenAI 兼容接口：DeepSeek / 通义 / 月之暗面 / 本地 vLLM 均可）。

为什么同传选 LLM 而不是传统 MT 接口：
  1. 半句直译可以在 prompt 里约束住，传统 MT 会把残句"补全"；
  2. 带上文两轮后，代词、缩写、术语的连贯性明显好于逐句独立翻译；
  3. 换供应商只改 base_url + model，不用改代码。

代价是首字延迟略高（通常 300–700ms），所以管线里做了「临时译文」与「定稿译文」两级。
"""

from __future__ import annotations

import re

import httpx

from ..config import MtConfig
from .base import TranslationError

SYSTEM = """你是资深同声传译员，为实时字幕提供译文。

硬性要求：
1. 只输出译文本身。不要解释、不要加引号、不要保留原文、不要输出"译文："之类前缀。
2. 译文要口语化、干净、适合一眼扫读；不扩写，不省略信息，不加评论。
3. 数字、单位、型号、缩写、专有名词保留原样；人名地名用通行译法。
4. 原文若是没说完的半句，就按已说的部分直译，绝不允许自行补全后半句。
5. 若原文已经是目标语言，原样返回，不要改写。"""

LANG_NAMES = {
    "zh": "简体中文", "en": "英语", "ja": "日语", "ko": "韩语",
    "fr": "法语", "de": "德语", "es": "西班牙语", "ru": "俄语",
    "auto": "自动判断（跟随原文的主要语言，译成另一种）",
}


def _clean(text: str) -> str:
    t = text.strip()
    t = re.sub(r"^(译文|翻译|Translation)\s*[:：]\s*", "", t, flags=re.I)
    t = t.strip().strip('"').strip("“”").strip()
    return t


class LlmTranslator:
    name = "llm"
    supports_context = True

    def __init__(self, cfg: MtConfig) -> None:
        if not cfg.api_key:
            raise TranslationError("未配置 mt.api_key，无法启用 LLM 翻译")
        self.cfg = cfg
        self._client = httpx.Client(
            base_url=cfg.base_url.rstrip("/"),
            timeout=httpx.Timeout(cfg.timeout_s, connect=5.0),
            headers={"Authorization": f"Bearer {cfg.api_key}", "Content-Type": "application/json"},
            # 同上：默认 5s 的 keepalive 会让每次停顿后的第一句都重新握手
            limits=httpx.Limits(max_keepalive_connections=8, keepalive_expiry=180.0),
        )
        self._endpoint = "/chat/completions"

    def _messages(self, text: str, context: list[tuple[str, str]] | None) -> list[dict]:
        target = LANG_NAMES.get(self.cfg.target_lang, self.cfg.target_lang)
        system = SYSTEM + f"\n\n本次目标语言：{target}。"
        parts: list[str] = []
        if context:
            parts.append("【上文，仅供理解语气与指代，不要翻译】")
            for src, dst in context[-self.cfg.context_turns:]:
                parts.append(f"原文：{src}\n译文：{dst}")
            parts.append("")
        parts.append("【待译原文】")
        parts.append(text)
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": "\n".join(parts)},
        ]

    def translate(self, text: str, context: list[tuple[str, str]] | None = None) -> str:
        text = text.strip()
        if not text:
            return ""
        payload = {
            "model": self.cfg.model,
            "messages": self._messages(text, context),
            "temperature": 0.1,
            "max_tokens": max(64, min(800, len(text) * 3)),
            "stream": False,
        }
        try:
            r = self._client.post(self._endpoint, json=payload)
            r.raise_for_status()
            data = r.json()
            out = data["choices"][0]["message"]["content"]
        except httpx.HTTPStatusError as e:
            raise TranslationError(f"翻译接口 {e.response.status_code}: {e.response.text[:200]}") from e
        except Exception as e:
            raise TranslationError(f"翻译失败: {type(e).__name__}: {e}") from e
        return _clean(out or "")


def build(cfg, on_error=None) -> LlmTranslator:
    return LlmTranslator(cfg.mt)
