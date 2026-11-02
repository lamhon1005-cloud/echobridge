"""多引擎并行：快引擎出草稿，准引擎出定稿。

同传里"快"和"准"通常是两家供应商各自的长处：本机流式模型 300ms 就能出字，但中文
准确率一般；云端模型要等句子说完（1.5s 左右），字却几乎全对。

串行用任何一家都要在两者之间取舍，并行则两头都要：
  - draft 引擎负责"立刻有字"，先让屏幕上出现原文（哪怕有错字）；
  - final 引擎负责"最后是对的"，落句时用它的结果覆盖草稿，翻译也基于它。
用户看到的是"字幕瞬间出现、随后自动纠正"，这是单引擎做不到的。

成员按角色配置，未配置则默认 sherpa_online(草稿) + baidu(定稿)。
任何成员构建失败只跳过该成员，不影响其它成员——单个供应商挂掉不该拖垮整块功能。
"""

from __future__ import annotations

import threading

import numpy as np

from ..providers import get_asr

ROLE_DRAFT = "draft"
ROLE_FINAL = "final"
ROLE_BOTH = "both"


class _Member:
    __slots__ = ("provider", "role", "engine")

    def __init__(self, provider: str, role: str, engine) -> None:
        self.provider = provider
        self.role = role
        self.engine = engine

    @property
    def is_draft(self) -> bool:
        return self.role in (ROLE_DRAFT, ROLE_BOTH)

    @property
    def is_final(self) -> bool:
        return self.role in (ROLE_FINAL, ROLE_BOTH)


class EnsembleAsr:
    name = "ensemble"

    def __init__(self, cfg, on_error=None) -> None:
        self.cfg = cfg
        self.on_error = on_error or (lambda m: None)
        self._members: list[_Member] = []
        self._lock = threading.Lock()
        self._decode_ms = 0.0

        specs = cfg.asr.members or [
            {"provider": "sherpa_online", "role": ROLE_DRAFT},
            {"provider": "baidu", "role": ROLE_FINAL},
        ]
        for spec in specs:
            provider = str(spec.get("provider", "")).strip()
            role = str(spec.get("role", ROLE_BOTH)).strip() or ROLE_BOTH
            if not provider:
                continue
            try:
                engine = get_asr(provider)(_sub_cfg(cfg, provider), on_error)
            except Exception as e:
                self.on_error(f"并行引擎 {provider} 初始化失败，已跳过：{type(e).__name__}: {e}")
                continue
            self._members.append(_Member(provider, role, engine))

        if not self._members:
            raise RuntimeError("多引擎并行：没有任何一个引擎初始化成功")

        # 段落切分取各成员建议值的最小者，避免定稿引擎等太久
        caps = [getattr(m.engine, "preferred_max_segment_s", 0) for m in self._members]
        caps = [c for c in caps if c]
        self.preferred_max_segment_s = min(caps) if caps else 0

    # ------------------------------------------------------------------
    @property
    def active(self) -> list[tuple[str, str]]:
        return [(m.provider, m.role) for m in self._members]

    def reset(self) -> None:
        for m in self._members:
            try:
                m.engine.reset()
            except Exception as e:
                self.on_error(f"{m.provider} reset 失败：{e}")

    def accept(self, samples: np.ndarray) -> str:
        """喂给所有引擎，返回草稿层的最佳文本（谁长用谁）。"""
        best = ""
        decode_ms = 0.0
        for m in self._members:
            try:
                text = m.engine.accept(samples)
                decode_ms = max(decode_ms, float(getattr(m.engine, "last_decode_ms", 0.0)))
            except Exception as e:
                self.on_error(f"{m.provider} 识别异常：{type(e).__name__}: {e}")
                continue
            if m.is_draft and text and len(text) > len(best):
                best = text
        self._decode_ms = decode_ms
        with self._lock:
            self._last_draft = best
        return best

    def result(self) -> str:
        """落句：优先定稿引擎，空则退回草稿。"""
        final_text = ""
        for m in self._members:
            if not m.is_final:
                continue
            try:
                text = (m.engine.result() or "").strip()
            except Exception as e:
                self.on_error(f"{m.provider} 取结果失败：{type(e).__name__}: {e}")
                continue
            if len(text) > len(final_text):
                final_text = text
        if final_text:
            return final_text
        # 定稿引擎没给结果（太短/失败），别让这一句凭空消失
        for m in self._members:
            if not m.is_draft:
                continue
            try:
                text = (m.engine.result() or "").strip()
            except Exception:
                continue
            if len(text) > len(final_text):
                final_text = text
        return final_text

    @property
    def last_decode_ms(self) -> float:
        return self._decode_ms

    def warmup(self, seconds: float = 0.0) -> float:
        import time

        t0 = time.perf_counter()
        for m in self._members:
            if hasattr(m.engine, "warmup"):
                try:
                    m.engine.warmup()
                except Exception as e:
                    self.on_error(f"{m.provider} 预热失败：{e}")
        return (time.perf_counter() - t0) * 1000

    def close(self) -> None:
        for m in self._members:
            if hasattr(m.engine, "close"):
                try:
                    m.engine.close()
                except Exception:
                    pass


def _sub_cfg(cfg, provider: str):
    """给成员构造一个"看起来就是它自己"的配置对象。"""
    from ..config import AppConfig

    sub = AppConfig.from_dict(cfg.to_dict())
    sub.asr.provider = provider
    return sub
