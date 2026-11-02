"""复现「同一句话被拆成多行、每行都带前面全文」的问题。

用假识别器模拟火山/阿里那种**段内累积**的返回：`accept()` 给的是这句话
到目前为止的全文，本地按标点切段后，新段拿到的仍然是同一句的全文。
"""

from __future__ import annotations

import numpy as np

from echobridge.audio.frame import Frame
from echobridge.config import AppConfig
from echobridge.engine import Engine


class FakeVAD:
    """一直说话，从不判句尾——逼引擎只能靠标点切段。"""

    def __init__(self) -> None:
        self.in_speech = False
        self.n = 0

    def process(self, pcm, t):
        self.n += 1
        r = type("R", (), {})()
        r.db = -20.0
        r.started = self.n == 1
        r.ended = False
        r.onset_t = t
        r.end_t = t
        if r.started:
            self.in_speech = True
        return r

    def reset(self):
        pass


class FakeASR:
    """段内累积型识别器：文本只增不减，跨段不清。"""

    name = "fake_cumulative"
    provides_translation = False

    def __init__(self) -> None:
        self.text = ""

    def set_segment(self, seg_id):
        pass

    def reset(self):
        pass

    def accept(self, block):
        return self.text

    def take_final(self, seg_id):
        return (self.text, "") if self.text else None

    def result(self):
        return self.text

    def bind_final_sink(self, cb):
        pass


SCRIPT = [
    "Part of that pool every single day.",
    "Part of that pool every single day and getting.",
    "Part of that pool every single day and getting to.",
    "Part of that pool every single day and getting to ask the.",
    "Part of that pool every single day and getting to ask the president questions, we.",
    "Part of that pool every single day and getting to ask the president questions, we reserve.",
    "Part of that pool every single day and getting to ask the president questions, we reserve the right.",
]


def main() -> None:
    cfg = AppConfig.load()
    cfg.asr.provider = "fake"
    cfg.mt.provider = "passthrough"
    cfg.mode = "translate"
    cfg.interim.enabled = False

    seen = []
    eng = Engine(cfg, seen.append)
    vad, asr = FakeVAD(), FakeASR()
    eng._vad = vad
    eng._asr = asr
    eng._seg = None

    t = 0.0
    pcm = np.zeros(320, dtype=np.float32)
    for i, piece in enumerate(SCRIPT):
        asr.text = piece
        t += 0.3
        eng._process(Frame(seq=i, t=t, pcm=pcm), wall=t, backlog_ms=0.0)

    finals = [e for e in seen if e.kind == "final"]
    print("段落数 %d，final 事件 %d" % (len(SCRIPT), len(finals)))
    for e in finals:
        print("  row %-3s seg %-3s closed=%-5s %s"
              % (e.seg_id, e.meta.get("seg"), e.meta.get("closed"), e.text[:80]))

    rows = []
    for e in finals:
        if not rows or rows[-1][0] != e.seg_id:
            rows.append((e.seg_id, e.text))
        else:
            rows[-1] = (e.seg_id, e.text)
    print("\n界面上会看到 %d 行：" % len(rows))
    for rid, txt in rows:
        print("  %-3s %s" % (rid, txt))


if __name__ == "__main__":
    main()
