"""sherpa-onnx 流式识别（zipformer transducer，int8）。

关键参数说明（这几个值直接决定延迟与断句手感）：
  - chunk 由模型自身决定（本模型 32 帧 ≈ 320ms），所以 partial 的自然节奏就是 ~300ms 一版；
  - greedy_search 比 modified_beam_search 快，同传场景够用；
  - endpoint 检测关掉，断句交给我们的 VAD 掌管，否则两套规则会打架。
"""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np
import sherpa_onnx

from ..config import AsrConfig


class SherpaOnlineAsr:
    name = "sherpa_online"

    def __init__(self, cfg: AsrConfig) -> None:
        self.cfg = cfg
        d = cfg.resolved_model_dir()
        self.model_dir: Path = d
        enc = self._pick(d, "encoder", ".int8.onnx", ".onnx")
        dec = self._pick(d, "decoder", ".int8.onnx", ".onnx")
        joi = self._pick(d, "joiner", ".int8.onnx", ".onnx")
        tokens = d / "tokens.txt"
        if not tokens.exists():
            raise FileNotFoundError(f"缺少 tokens.txt：{d}")

        self.rec = sherpa_onnx.OnlineRecognizer.from_transducer(
            tokens=str(tokens),
            encoder=str(enc),
            decoder=str(dec),
            joiner=str(joi),
            num_threads=int(cfg.num_threads),
            decoding_method=cfg.decoding_method,
            sample_rate=16000,
            feature_dim=80,
            enable_endpoint_detection=False,
        )
        self.stream = self.rec.create_stream()
        self._text = ""
        self._decode_ms = 0.0

    @staticmethod
    def _pick(d: Path, stem: str, *suffixes: str) -> Path:
        for suf in suffixes:
            for p in sorted(d.glob(f"{stem}*{suf}")):
                return p
        raise FileNotFoundError(f"{d} 下找不到 {stem}* 模型文件")

    def reset(self) -> None:
        self.rec.reset(self.stream)
        self._text = ""

    def accept(self, samples: np.ndarray) -> str:
        t0 = time.perf_counter()
        self.stream.accept_waveform(16000, samples.astype(np.float32, copy=False))
        while self.rec.is_ready(self.stream):
            self.rec.decode_stream(self.stream)
        self._decode_ms = (time.perf_counter() - t0) * 1000
        self._text = self.rec.get_result(self.stream) or ""
        return self._text

    def result(self) -> str:
        return self._text

    @property
    def last_decode_ms(self) -> float:
        return self._decode_ms

    def warmup(self, seconds: float = 1.0) -> float:
        """预热：首帧要建计算图，会额外多几百毫秒，不能算进延迟统计。"""
        t0 = time.perf_counter()
        self.accept(np.zeros(int(16000 * seconds), dtype=np.float32))
        self.reset()
        return (time.perf_counter() - t0) * 1000


def build_asr(cfg: AsrConfig):
    if cfg.provider == "null":
        from .base import NullAsr

        return NullAsr()
    if cfg.provider == "sherpa_online":
        return SherpaOnlineAsr(cfg)
    raise ValueError(f"未知 ASR provider: {cfg.provider}")


def build(cfg, on_error=None) -> SherpaOnlineAsr:
    """统一构造入口：多引擎并行/插件加载都走这里。"""
    return SherpaOnlineAsr(cfg.asr)
