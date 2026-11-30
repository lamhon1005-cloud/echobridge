"""翻译抽象层。

同传对翻译的要求和文档翻译完全不同：
  - 要快（<800ms 出结果才有意义）
  - 要短（字幕一行读得完）
  - 允许"半句直译"（原文还没说完，不能脑补）

术语约束由 `mt/glossary.py` 提供，**是否进请求由调用方按 provider 能力决定**；
本层只声明协议，不强制替换、不改写任何 provider 的默认行为。
"""

from __future__ import annotations

from typing import Protocol

from .glossary import TermHint


class TranslationError(RuntimeError):
    pass


class Translator(Protocol):
    name: str
    supports_context: bool
    #: prompt = 术语进提示词；native = provider 原生术语参数；
    #: check_only = 只能后置检查；none = 不参与。
    glossary_mode: str

    def translate(
        self,
        text: str,
        context: list[tuple[str, str]] | None = None,
        *,
        terms: list[TermHint] | None = None,
    ) -> str: ...


class PassthroughTranslator:
    """不翻译，原样返回。用于打通管线与压缩测试成本，UI 会给它打「未接引擎」标记。"""

    name = "passthrough"
    supports_context = False
    glossary_mode = "none"

    def translate(
        self,
        text: str,
        context: list[tuple[str, str]] | None = None,
        *,
        terms: list[TermHint] | None = None,
    ) -> str:
        return text


def build(cfg, on_error=None) -> "PassthroughTranslator":
    return PassthroughTranslator()
