"""云端分段阈值扫描：到底设多大，final 才既早到、又不把句子切碎。

背景：客户端本地 VAD 用 650/1050ms 判句尾，云端默认 500ms 就切。
两边不等，结果要么云端先切（句子碎），要么云端后切（final 晚 2 秒）。
本脚本在同一段音频上扫不同 SegmentationSilenceTimeoutMs，量化三件事：
  碎片数 / 末个 final 相对音频结束的时刻 / 拼接后的文本是否完整。

用法：
    python tools/bench_cloud_seg.py --lang en --values 0,400,600,800,1050
    python tools/bench_cloud_seg.py --lang zh --values 0,400,600,800,1050
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE / "src"))

from echobridge.audio.util import load_wav  # noqa: E402

import azure.cognitiveservices.speech as speechsdk  # noqa: E402
from azure.cognitiveservices.speech import audio as sp_audio  # noqa: E402
from azure.cognitiveservices.speech.translation import (  # noqa: E402
    SpeechTranslationConfig,
    TranslationRecognizer,
)

BLOCK = 320  # 16k * 20ms


def run(audio: np.ndarray, src: str, dst: str, seed: str, region: str, silence_ms: int,
        tail_s: float = 4.0) -> dict:
    cfg = SpeechTranslationConfig(subscription=seed, region=region)
    cfg.speech_recognition_language = src
    cfg.add_target_language(dst)
    if silence_ms > 0:
        cfg.set_property(
            speechsdk.PropertyId.Speech_SegmentationSilenceTimeoutMs, str(silence_ms)
        )

    stream = sp_audio.PushAudioInputStream()
    rec = TranslationRecognizer(translation_config=cfg, audio_config=sp_audio.AudioConfig(stream=stream))
    finals: list[tuple[float, float, str]] = []   # (相对时刻, offset秒, 文本)

    def on_final(evt) -> None:
        finals.append((
            time.perf_counter() - t0[0],
            float(evt.result.offset) / 1e7,
            (evt.result.text or "").strip(),
        ))

    rec.recognized.connect(on_final)
    rec.start_continuous_recognition()
    time.sleep(0.3)
    t0 = [time.perf_counter()]
    for i in range(0, audio.size, BLOCK):
        stream.write((np.clip(audio[i:i + BLOCK], -1, 1) * 32767).astype("<i2").tobytes())
        time.sleep(0.02)
    feed_end = time.perf_counter() - t0[0]
    # 一直推静音，直到 final 不再增长（最多 tail_s 秒）
    quiet_deadline = time.perf_counter() + tail_s
    last_n, stable_since = -1, time.perf_counter()
    while time.perf_counter() < quiet_deadline:
        stream.write(b"\x00" * (BLOCK * 2))
        time.sleep(0.02)
        if len(finals) != last_n:
            last_n, stable_since = len(finals), time.perf_counter()
        elif time.perf_counter() - stable_since > 1.2:
            break
    rec.stop_continuous_recognition()
    stream.close()

    text = " ".join(f[2] for f in finals if f[2])
    return {
        "阈值ms": silence_ms or 500,
        "final数": len(finals),
        "首final": f"{finals[0][0]:.2f}s" if finals else "—",
        "末final": f"{finals[-1][0]:.2f}s" if finals else "—",
        "末final落后音频结束": f"{finals[-1][0] - feed_end:+.2f}s" if finals else "—",
        "拼接字数": len(text),
        "_text": text,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lang", default="en", choices=["en", "zh"])
    ap.add_argument("--values", default="0,400,600,800,1050")
    ap.add_argument("--repeat", type=int, default=1)
    args = ap.parse_args()

    cfg_json = json.load(open(HERE / "config.json", encoding="utf-8"))
    key = cfg_json["azure"]["api_key"]
    region = cfg_json["azure"]["region"]

    if args.lang == "en":
        wav, src, dst = "samples/speech_en.mp3", "en-US", "zh-Hans"
    else:
        wav, src, dst = "samples/speech_zh.mp3", "zh-CN", "en"

    audio = load_wav(str(HERE / wav), 16000)
    print(f"音频 {wav}  {audio.size / 16000:.2f}s  源 {src}\n")

    rows = []
    for v in [int(x) for x in args.values.split(",")]:
        for _ in range(args.repeat):
            r = run(audio, src, dst, key, region, v)
            rows.append(r)

    keys = ["阈值ms", "final数", "首final", "末final", "末final落后音频结束", "拼接字数"]
    width = [max(len(k) * 2, 8) for k in keys]
    print(" | ".join(k.ljust(w) for k, w in zip(keys, width)))
    print("-+-".join("-" * w for w in width))
    for r in rows:
        print(" | ".join(str(r[k]).ljust(w) for k, w in zip(keys, width)))
    print()
    seen = set()
    for r in rows:
        if r["阈值ms"] in seen:
            continue
        seen.add(r["阈值ms"])
        print(f"[阈值 {r['阈值ms']}ms] {r['_text'][:150]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
