"""量「建连窗口」与「未就绪期间被丢掉的音频」——只针对走 PendingAudio 的流式适配器。

    PYTHONPATH=src .venv/Scripts/python.exe tools/probe_pending.py aliyun "test video/zh-jiebian test.wav"
    PYTHONPATH=src .venv/Scripts/python.exe tools/probe_pending.py qwen   "test video/eng-ch test.wav" --lang=en

为什么需要它：`dropped_ms` 只在 `status` 事件里出现，一闪而过；而"开头丢字"
在界面上表现为「第一句少了几个词」，事后无法归因。这个探针按 20ms 一帧真实地喂
音频（不经过 VAD），记录从 `warmup()` 到「适配器真的能发数据」的时间窗，
以及这个窗口里 `PendingAudio` 丢了多少毫秒。

它不写 config.json，也不发字幕事件，只调适配器本身。
"""

from __future__ import annotations

import sys
import time

import numpy as np

from echobridge.audio.util import load_wav
from echobridge.config import AppConfig


def _opt(name: str, default: str = "") -> str:
    pre = f"--{name}="
    for a in sys.argv[1:]:
        if a.startswith(pre):
            return a[len(pre) :]
    return default


def main() -> int:
    if len(sys.argv) < 3:
        print("用法: probe_pending.py <provider> <wav> [--lang=zh] [--seconds=4]")
        return 2
    provider = sys.argv[1]
    wav = sys.argv[2]
    seconds = float(_opt("seconds", "4"))

    cfg = AppConfig.load()
    cfg.asr.provider = provider
    lang = _opt("lang")
    if lang:
        cfg.mt.source_lang = lang
        cfg.azure.language = lang
        cfg.mt.target_lang = "en" if lang == "zh" else "zh"
    cfg.mode = "asr"

    from echobridge.capabilities import apply_to

    apply_to(cfg, provider, cfg.mt.source_lang, cfg.mt.target_lang)

    from echobridge.asr.factory import build_asr

    asr = build_asr(cfg, on_error=lambda m: print(f"  ! {m}"))
    audio = load_wav(wav, cfg.audio.samplerate)
    block = int(cfg.audio.samplerate * cfg.audio.block_ms / 1000)

    t0 = time.perf_counter()
    asr.warmup()
    print(f"{provider}: warmup() 返回 {1000 * (time.perf_counter() - t0):.0f} ms")

    ready_at = None
    fed = 0
    src = 0
    while (time.perf_counter() - t0) < seconds:
        target = int((time.perf_counter() - t0) * cfg.audio.samplerate)
        while fed < target:
            if src >= audio.size:
                src = 0
            chunk = audio[src : src + block]
            src += block
            asr.accept(chunk)
            fed += chunk.size
        if ready_at is None and not getattr(asr, "_flushing", True):
            ready_at = time.perf_counter() - t0
        time.sleep(0.005)

    window = (ready_at if ready_at is not None else float("nan")) * 1000
    print(f"  可发送起点     {window:.0f} ms")
    print(f"  喂入音频       {fed / cfg.audio.samplerate * 1000:.0f} ms")
    print(f"  丢弃(dropped)  {asr.dropped_ms:.0f} ms")
    try:
        asr.close()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
