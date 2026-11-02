"""断句器（VAD）。这是同传体验的分水岭：多久算一句话说完，直接决定字幕的"跟手感"。

两条路都留了口子：
  - energy：零依赖、可解释、延迟可控，P0 默认。靠自适应本底噪声做门限。
  - silero：模型级 VAD，抗噪更好，等 models/ 里放了 silero_vad.onnx 再切。

约定：process() 每帧调用一次，返回本帧结论。开口与句尾都由"连续 N 帧"确认，
确认时把时间戳向前回溯到真实起点，避免把 min_speech/min_silence 的判定延迟算进歌词延迟。
"""

from __future__ import annotations

import time
from dataclasses import dataclass

import numpy as np

from ..config import VadConfig


@dataclass(slots=True)
class VadResult:
    speech: bool = False          # 当前帧是否语音
    started: bool = False         # 本帧确认「开口」
    ended: bool = False           # 本帧确认「句尾」
    onset_t: float = 0.0          # 回溯后的开口时刻
    end_t: float = 0.0            # 回溯后的句尾时刻
    db: float = -120.0
    #: 刚刚出现过一次**短停顿**（≥ `soft_break_ms`，比句尾短）。
    #: 中文硬切时用它对齐切点——切在停顿处不会把词劈开（"嫉妒" → "极。/妒？"）。
    soft_break: bool = False


def _db(block: np.ndarray) -> float:
    if block.size == 0:
        return -120.0
    rms = float(np.sqrt(np.mean(np.square(block, dtype=np.float64))))
    return 20.0 * np.log10(max(rms, 1e-7))


class EnergyVad:
    def __init__(self, cfg: VadConfig, block_ms: int) -> None:
        self.cfg = cfg
        self.block_ms = block_ms
        self._noise_db = -60.0
        self._speech_run_ms = 0.0
        self._silence_run_ms = 0.0
        self._in_speech = False
        self._first_speech_t = 0.0

    def reset(self) -> None:
        self._speech_run_ms = 0.0
        self._silence_run_ms = 0.0
        self._in_speech = False

    @property
    def in_speech(self) -> bool:
        return self._in_speech

    def _threshold(self) -> float:
        return max(self.cfg.floor_db, self._noise_db + self.cfg.margin_db)

    def process(self, block: np.ndarray, now: float | None = None) -> VadResult:
        now = time.perf_counter() if now is None else now
        db = _db(block)
        raw = db > self._threshold()

        # 本底噪声：下降快、上升慢。只在非语音段更新，避免把人声学成噪声。
        if not self._in_speech and not raw:
            rate = 0.08 if db < self._noise_db else 0.008
            self._noise_db += rate * (db - self._noise_db)

        res = VadResult(speech=raw, db=db)

        if not self._in_speech:
            if raw:
                if self._speech_run_ms == 0.0:
                    self._first_speech_t = now
                self._speech_run_ms += self.block_ms
                if self._speech_run_ms >= self.cfg.min_speech_ms:
                    self._in_speech = True
                    res.started = True
                    res.onset_t = self._first_speech_t
            else:
                self._speech_run_ms = 0.0
                self._first_speech_t = 0.0
            return res

        # 已在语音段内
        if raw:
            self._silence_run_ms = 0.0
            res.speech = True
            return res

        self._silence_run_ms += self.block_ms
        if self._silence_run_ms >= getattr(self.cfg, "soft_break_ms", 200):
            # 短停顿：够用来对齐硬切点（不劈词），但还不够判句尾
            res.soft_break = True
        if self._silence_run_ms >= self.cfg.min_silence_ms:
            self._in_speech = False
            res.ended = True
            res.end_t = now - self._silence_run_ms / 1000.0
            self._silence_run_ms = 0.0
            self._speech_run_ms = 0.0
            self._first_speech_t = 0.0
        return res


def build_vad(cfg: VadConfig, block_ms: int):
    return EnergyVad(cfg, block_ms)
