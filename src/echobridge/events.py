"""管线对外的事件契约。UI 与测试都只依赖这个模块，不依赖引擎内部。"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Literal

Kind = Literal[
    "partial", "final", "draft_translation", "translation",
    "sealed", "status", "error", "metric",
    #: 撤掉一整行：真定稿证明这一行只是本段的错误预览（上一行收口后另起的空行），
    #: 两个界面都要把该行的块移除并把行号标成已退休，迟到事件不再上屏。
    "retract",
    #: 专业术语 / 专有名词事件。seg_id 为所属行号，payload 见 meta:
    #: {"run": int, "rev": int, "merge": bool, "items": [...]}。
    "terms",
]


@dataclass(slots=True)
class Event:
    """译文可携带送译正文 cover_text。stream_preview / stream_end 标识悬浮条预览。"""

    kind: Kind
    seg_id: int = 0
    text: str = ""
    t: float = field(default_factory=time.perf_counter)
    meta: dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:  # 便于日志与 CLI 打印
        extra = f" {self.meta}" if self.meta else ""
        return f"[{self.kind}] #{self.seg_id} {self.text}{extra}"


@dataclass(slots=True)
class SegmentTiming:
    """一句话的完整时间戳，用来算延迟预算是否达标。"""

    seg_id: int
    t_onset: float = 0.0        # 可信开口时刻（已按 preroll 回溯）；onset_known=False 时为 0.0（未知）
    t_speech_end: float = 0.0   # 静音开始时刻
    t_first_partial: float = 0.0
    t_first_draft_mt: float = 0.0   # 第一句「草稿译文」出现的时刻——同传的真实体验指标
    t_final: float = 0.0
    t_final_exact: float = 0.0  # 云端真 final（非占位）到达时刻
    t_translation: float = 0.0
    chars: int = 0
    text: str = ""
    translation: str = ""
    onset_known: bool = True    # 开口时间是否来自可信语音边界或人工标注；False 表示未知，禁止拿建行时刻冒充
    t_audio_frame: float = 0.0  # 独立保存建行/首次音频帧的单调时刻
    row_id: int = 0
    rev: int = 0
    settled_count: int = 0
    metric_recorded_rev: int = -1
    last_status: str = ""

    def snapshot(self) -> dict[str, float]:
        from ._rust_core import get_core

        core = get_core()
        if core is not None:
            return core.segment_timing_snapshot(
                t_onset=float(self.t_onset or 0.0),
                t_speech_end=float(self.t_speech_end or 0.0),
                t_first_partial=float(self.t_first_partial or 0.0),
                t_first_draft_mt=float(self.t_first_draft_mt or 0.0),
                t_final=float(self.t_final or 0.0),
                t_final_exact=float(self.t_final_exact or 0.0),
                t_translation=float(self.t_translation or 0.0),
                onset_known=bool(self.onset_known),
            )
        out: dict[str, float] = {}
        if self.t_first_partial and self.onset_known and self.t_onset:
            out["首字_ms"] = (self.t_first_partial - self.t_onset) * 1000
        if self.t_final and self.t_speech_end:
            out["落句_ms"] = (self.t_final - self.t_speech_end) * 1000
        # 占位字幕先顶上、真 final 后到：这个差值就是"字幕被改写"的间隔。
        # 它不为 0 是正常的，但持续变大说明云端在拖。
        if self.t_final_exact and self.t_speech_end and self.t_final:
            out["定稿_ms"] = (self.t_final_exact - self.t_speech_end) * 1000
            out["改写_ms"] = (self.t_final_exact - self.t_final) * 1000
        if self.t_translation and (self.t_final_exact or self.t_final):
            # 翻译间隔以"真 final"为基准；占位只是先顶上，不代表译文开始算
            base = self.t_final_exact or self.t_final
            out["翻译_ms"] = (self.t_translation - base) * 1000
        # 观众真正感知的延迟：话说完 → 译文字幕出现在屏幕上
        if self.t_translation and self.t_speech_end:
            out["可见_ms"] = (self.t_translation - self.t_speech_end) * 1000
        # 同传专属：开口 → 译文第一次出现在屏幕上。这个数比「可见_ms」小得多，
        # 它才是"观众觉得跟不跟得上"的判断依据。
        if self.t_first_draft_mt and self.onset_known and self.t_onset:
            out["译文首字_ms"] = (self.t_first_draft_mt - self.t_onset) * 1000
        return {k: round(v, 1) for k, v in out.items()}
