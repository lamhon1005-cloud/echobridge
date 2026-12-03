"""采集线程：把设备音频切成固定帧，转 16k 单声道 float32，推给引擎。

设计约束：
  - 采集必须在独立线程，且只做"读 + 混单声道"，任何重活都不能放在这里，
    否则 WASAPI 缓冲会溢出，表现为字幕延迟越来越大。
  - 队列有界。真的处理不过来时宁可丢帧并上报 backlog，也不要无限堆积。
"""

from __future__ import annotations

import threading
import time
import warnings
from collections.abc import Callable

# soundcard 在环回采集偶尔丢帧时会每帧刷一条 SoundcardRuntimeWarning——
# 一次会议就是几千条 stderr，把真正的报错淹掉，看起来像"满屏异常"。
# 它不是错误（丢 1–2 帧对识别没有影响），压掉即可；真丢了整段会由 VAD 断句体现。
warnings.filterwarnings("ignore", message="data discontinuity in recording")

import numpy as np

from ..config import AudioConfig
from .devices import resolve_device
from .frame import Frame


class AudioCapture(threading.Thread):
    def __init__(
        self,
        cfg: AudioConfig,
        on_block: Callable[[Frame], None],
        on_error: Callable[[Exception], None] | None = None,
    ) -> None:
        super().__init__(name="capture", daemon=True)
        self.cfg = cfg
        self.on_block = on_block
        self.on_error = on_error
        self._stop = threading.Event()
        self.device_name = ""
        self.blocks = 0
        self._seq = 0

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        try:
            mic = resolve_device(self.cfg)
            self.device_name = str(getattr(mic, "name", mic))
            with mic.recorder(
                samplerate=self.cfg.samplerate, blocksize=self.cfg.block_frames
            ) as rec:
                while not self._stop.is_set():
                    data = rec.record(numframes=self.cfg.block_frames)
                    if self._stop.is_set():
                        break
                    if data is None:
                        continue
                    block = self._to_mono(data)
                    if block.size == 0:
                        continue
                    self.blocks += 1
                    self._seq += 1
                    # 采集时刻必须在这里取：交给消费线程时已经晚了一截
                    self.on_block(Frame(self._seq, time.perf_counter(), block))
            # 收尾补一段静音，保证最后一句能走完断句
            if self.on_block is not None:
                self._seq += 1
                self.on_block(
                    Frame(
                        self._seq,
                        time.perf_counter(),
                        np.zeros(self.cfg.samplerate // 2, dtype=np.float32),
                        drain_padding=True,
                    )
                )
        except Exception as e:  # 设备被拔出 / 被独占 / COM 失败
            if self.on_error:
                self.on_error(e)

    @staticmethod
    def _to_mono(data) -> np.ndarray:
        arr = np.asarray(data, dtype=np.float32)
        if arr.ndim == 2:
            arr = arr.mean(axis=1)
        if arr.dtype != np.float32:
            arr = arr.astype(np.float32)
        return np.clip(arr, -1.0, 1.0).reshape(-1)
