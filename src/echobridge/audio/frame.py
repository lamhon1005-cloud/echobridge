"""一帧音频：序号 + 采集时刻 + PCM。

为什么要带这两样：日志第 21.4 节第一条就是「帧序号、单调时间戳、明确 PCM 格式」。
原来队列里只有裸数组，于是
  - 分不清「晚到的是这一帧还是补发的前一帧」；
  - VAD 用的是**消费时刻**，主循环一旦被占住（等定稿、建连），
    句子起点/终点会被整体推后，测出来的延迟跟着失真；
  - 设备掉帧、队列积压都只能从 backlog 间接猜。

`seq` 从采集线程单调递增，`t` 是采集那一刻的 perf_counter。
两者都是诊断信息，不参与断句判断（断句仍然只看音频内容）。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(slots=True)
class Frame:
    seq: int
    t: float
    pcm: np.ndarray
    drain_padding: bool = False

    @property
    def ms(self) -> float:
        """这帧音频的时长（按 16 kHz 算）。"""
        return self.pcm.size / 16.0
