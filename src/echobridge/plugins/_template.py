"""新供应商模板：复制这个文件，改名去掉下划线，就能被自动加载。

实现要点只有三条：
  1. 提供 build(cfg, on_error=None) 返回一个实例；
  2. 实例实现 accept(samples) -> str（返回当前完整假设）、result() -> str、reset()；
  3. 需要上报错误时调用 on_error("...")，不要抛异常到引擎线程。
"""

from __future__ import annotations

import numpy as np


class MyAsr:
    name = "my_asr"
    # 可选：告诉引擎这句最长切多少秒再强制落句
    preferred_max_segment_s = 12.0

    def __init__(self, cfg, on_error=None) -> None:
        self.cfg = cfg
        self.on_error = on_error or (lambda m: None)
        self._text = ""
        self._decode_ms = 0.0

    # ---- 必须实现 ----
    def reset(self) -> None:
        self._text = ""

    def accept(self, samples: np.ndarray) -> str:
        """喂一帧 16k 单声道 float32，返回当前完整假设（可为空字符串）。"""
        return self._text

    def result(self) -> str:
        return self._text

    # ---- 可选 ----
    @property
    def last_decode_ms(self) -> float:
        return self._decode_ms

    def warmup(self, seconds: float = 0.0) -> float:
        return 0.0

    def close(self) -> None:
        pass


def build(cfg, on_error=None) -> MyAsr:
    return MyAsr(cfg, on_error)


# 注册后即可在 config.json 里把 asr.provider 设成 "my_asr"
# from echobridge.providers import register_asr
# register_asr("my_asr", "echobridge.plugins.my_asr", "build")
