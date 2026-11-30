"""测「引擎吞吐」：把音频尽可能快地灌进去，看它多久处理完。

与 bench_asr 的区别：这里走完整引擎（VAD + 队列 + 事件），能暴露调度层的问题。
判据：引擎 RTF 应接近 bench_asr 的 RTF；若明显更差，说明瓶颈在引擎而不是模型。
"""

from __future__ import annotations

import argparse
import time

from echobridge.audio.util import load_wav
from echobridge.config import AppConfig
from echobridge.drain import stop_and_wait
from echobridge.engine import Engine


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("wav")
    args = ap.parse_args()

    cfg = AppConfig.load()
    cfg.mt.provider = "passthrough"
    events: list = []
    eng = Engine(cfg, events.append)
    eng.prepare()

    wav = load_wav(args.wav)
    dur = wav.size / 16000
    n = cfg.audio.block_frames
    eng.start(capture=False)
    t0 = time.perf_counter()
    for i in range(0, wav.size, n):
        eng.push(wav[i : i + n])
    pushed = time.perf_counter() - t0

    # 等队列清空，再等最后一句落句
    deadline = time.time() + 60
    while time.time() < deadline and eng._q.qsize() > 0:
        time.sleep(0.02)
    drained = time.perf_counter() - t0
    time.sleep(1.5)
    stop_and_wait(eng)

    finals = [e for e in events if e.kind == "final"]
    print(f"音频 {dur:.2f}s  灌入耗时 {pushed*1000:.0f}ms（队列上限 {eng._q.maxsize} 帧）")
    print(f"队列排空 {drained:.2f}s  引擎 RTF={drained/dur:.3f}")
    print(f"落句 {len(finals)} 条")
    for e in finals:
        print(f"  #{e.seg_id} {e.text} {e.meta}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
