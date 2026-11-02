"""翻译抽象层。

同传对翻译的要求和文档翻译完全不同：
  - 要快（<800ms 出结果才有意义）
  - 要短（字幕一行读得完）
  - 允许"半句直译"（原文还没说完，不能脑补）
所以这里不做逐词对齐、不做术语表强制替换，只保留上下文与风格约束。
"""

from __future__ import annotations

from typing import Protocol


class TranslationError(RuntimeError):
    pass


class Translator(Protocol):
    name: str
    supports_context: bool

    def translate(self, text: str, context: list[tuple[str, str]] | None = None) -> str: ...


class PassthroughTranslator:
    """不翻译，原样返回。用于打通管线与压缩测试成本，UI 会给它打「未接引擎」标记。"""

    name = "passthrough"
    supports_context = False

    def translate(self, text: str, context: list[tuple[str, str]] | None = None) -> str:
        return text


def build(cfg, on_error=None) -> "PassthroughTranslator":
    return PassthroughTranslator()
