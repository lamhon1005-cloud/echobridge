"""给「只吐全小写裸文本」的引擎补最小可用标点。

百度实时接口不给标点、不给句首大写、也不在云端断句。32 秒视频实测：
`dur_s=20.02`，317 个字里一个句号都没有，界面只能把它当成一整块。

本地标点模型（CT-Transformer）没随包分发（`models/punct*` 是空目录），
这里只做两件**不需要模型**的事：

* **段首大写**——界面按句切块，每块要从句首起才读得下去；
* **段末补句号**——只给 `take_final`，**不给 `accept`**。
  partial 是半句，补了句号 `RowAssembler` 当场判 STRONG 收口，
  界面就会在半句处切成两块——那正是之前要修的病。

句界的精度到此为止：一段 = 一句，停顿由 VAD 给
（`LOCAL_SENTENCE.min_silence_ms=280` + 6 秒兜底切一次）。
要更准只能上真标点模型。
"""

from __future__ import annotations

import re

from ..subtitle import SENT_END

_CJK = re.compile(r"[\u3400-\u9fff]")
#: 英文句末也认 `.`：云端偶尔会给一个点（"Dr." 之类），别在它后面再补一个
_ANY_END = set(SENT_END) | {".", ";", ":", ","}
#: 中文的**未完**停顿标点。段尾停在这里说明这句话还没说完，补句号就是把
#: 半句封成一句——屏幕上一块只有"各位同事，。"（逗号后面还跟着一个句号）。
#: 原来的 `_ANY_END` 只收了 ASCII 的 `, ; :`，中文的全角标点一个都没收。
_SOFT_END = set("，、；：,;:")


class RulePunctuatedAsr:
    """包在识别器外面，只改 `accept` / `take_final` 的返回值。

    其余属性、方法一律透传（`preferred_min_silence_ms`、`reset`、`set_segment`…），
    所以引擎那一层完全不知道多了一层包装。
    """

    def __init__(self, inner) -> None:
        object.__setattr__(self, "_inner", inner)

    @property
    def inner(self):
        """里面那层真识别器。诊断/测试要判类型时用它，别判外层。"""
        return self._inner

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    @staticmethod
    def _is_cjk(text: str) -> bool:
        return bool(_CJK.search(text))

    def _cap(self, text: str) -> str:
        """首个字母大写。中文不动（中文没有大小写）。"""
        if not text or self._is_cjk(text):
            return text
        for i, ch in enumerate(text):
            if ch.isalpha():
                return text[:i] + ch.upper() + text[i + 1 :]
        return text

    def _finish(self, text: str) -> str:
        text = self._cap(text).rstrip()
        if not text:
            return text
        if text[-1] in _ANY_END or text[-1] in SENT_END:
            return text
        # 段尾停在中文逗号/顿号/分号/冒号上：这句话还没说完，**不补句号**。
        # 补了就是"各位同事，。"——界面按句切块时真的会在这里切一刀，
        # 一块只剩半句；不补则这一段保持"未收口"，下一段并进来还能拼回整句。
        if text[-1] in _SOFT_END:
            return text
        return text + ("。" if self._is_cjk(text) else ".")

    # -- 识别器接口 ----------------------------------------------------
    def accept(self, samples) -> str:
        return self._cap(self._inner.accept(samples))

    def take_final(self, seg_id: int):
        got = self._inner.take_final(seg_id)
        if got is None:
            return None
        src, dst = got
        return self._finish(src), dst
