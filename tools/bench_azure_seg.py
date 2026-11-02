"""实验：Azure TranslationRecognizer 的分段策略 / 稳定中间结果 / 重启会话代价。

要回答四个问题（全部是当前实现里的假设）：
  Q1 本地 VAD 与云端断句阈值不一致时，一句会被云端切成几个 final？
  Q2 打开 Semantic 分段能否减少"话没说完就被切"？
  Q3 打开 TranslationRequestStablePartialResult 后，中间译文还会不会每帧跳变？
  Q4 「第一次 final 之后就不再出 recognizing，必须 stop/start」这个前提成立吗？

做法：同一段音频按实时节奏灌进 PushAudioInputStream，只用原始 SDK，
不经过 echobridge 引擎，避免被测对象自己改口径。
每个变体跑同样的音频：A 段 + 1.0s 静音 + A 段（要跨 final 才能验 Q4）。

    run.bat 里没这条，直接：
    .venv\\Scripts\\python.exe tools\\bench_azure_seg.py --lang en
    .venv\\Scripts\\python.exe tools\\bench_azure_seg.py --lang zh --variants base,rearm
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from echobridge.audio.util import load_wav  # noqa: E402

SR = 16000
FRAME = 320  # 20 ms

# 变体 → 额外属性
VARIANTS: dict[str, dict[str, str]] = {
    "base": {},
    "silence": {"Speech_SegmentationSilenceTimeoutMs": "1050"},
    "semantic": {
        "Speech_SegmentationStrategy": "Semantic",
        "Speech_SegmentationMaximumTimeMs": "30000",
    },
    "stable": {
        "SpeechServiceResponse_TranslationRequestStablePartialResult": "true",
        "SpeechServiceResponse_StablePartialResultThreshold": "3",
    },
}


@dataclass
class Trace:
    """一次运行的事件流水（时间都相对「第一帧音频」）。"""

    t0: float = 0.0
    recog: list[tuple[float, str, str]] = field(default_factory=list)  # 中间结果
    finals: list[tuple[float, str, str]] = field(default_factory=list)
    speech_marks: list[tuple[float, str]] = field(default_factory=list)
    synth: list[tuple[float, int]] = field(default_factory=list)  # (时刻, 内联合成音频字节数)
    errors: list[str] = field(default_factory=list)
    rearm_ms: list[float] = field(default_factory=list)

    def rel(self, t: float) -> float:
        return (t - self.t0) * 1000 if self.t0 else 0.0


def run_variant(name: str, audio: np.ndarray, key: str, region: str, src: str, dst: str,
                rearm: bool = False, tail_silence_s: float = 1.6,
                synth_voice: str = "") -> Trace:
    import azure.cognitiveservices.speech as speechsdk
    from azure.cognitiveservices.speech import audio as sp_audio
    from azure.cognitiveservices.speech.translation import (
        SpeechTranslationConfig,
        TranslationRecognizer,
    )

    cfg = SpeechTranslationConfig(subscription=key, region=region)
    cfg.speech_recognition_language = src
    cfg.add_target_language(dst)
    if synth_voice:
        cfg.speech_synthesis_voice_name = synth_voice
    for k, v in VARIANTS[name].items():
        cfg.set_property(getattr(speechsdk.PropertyId, k), v)

    stream = sp_audio.PushAudioInputStream()
    rec = TranslationRecognizer(translation_config=cfg, audio_config=sp_audio.AudioConfig(stream=stream))
    tr = Trace()
    lock = threading.Lock()
    first_final_at: list[float] = []

    def mt_of(result) -> str:
        try:
            trs = result.translations or {}
            return (trs.get(dst) or "").strip()
        except Exception:
            return ""

    def on_recog(evt):
        now = time.perf_counter()
        text = evt.result.text or ""
        with lock:
            tr.recog.append((tr.rel(now), text, mt_of(evt.result)))

    def do_rearm() -> None:
        """在独立线程里重启会话。

        不能在 recognized 回调里直接调 stop_continuous_recognition()：
        stop 会等回调返回，而回调正卡在 stop 上 —— 实测死锁满 10s 才由 SDK 超时解开。
        这正是"落句卡住"的第二种可能来源，所以这里显式避开。
        """
        t = time.perf_counter()
        try:
            rec.stop_continuous_recognition()
            rec.start_continuous_recognition()
        except Exception as e:  # noqa: BLE001
            with lock:
                tr.errors.append(f"rearm: {e}")
        with lock:
            tr.rearm_ms.append((time.perf_counter() - t) * 1000)

    def on_final(evt):
        now = time.perf_counter()
        text = evt.result.text or ""
        with lock:
            tr.finals.append((tr.rel(now), text, mt_of(evt.result)))
            if len(tr.finals) == 1:
                first_final_at.append(now)
        if rearm:
            threading.Thread(target=do_rearm, daemon=True).start()

    def on_cancel(evt):
        if evt.reason == speechsdk.CancellationReason.Error:
            with lock:
                tr.errors.append(evt.error_details or "canceled")

    def on_synth(evt):
        try:
            n = len(evt.result.audio or b"")
        except Exception:
            n = 0
        with lock:
            tr.synth.append((tr.rel(time.perf_counter()), n))

    if synth_voice:
        rec.synthesizing.connect(on_synth)
    rec.recognizing.connect(on_recog)
    rec.recognized.connect(on_final)
    rec.canceled.connect(on_cancel)
    try:
        rec.speech_start_detected.connect(lambda e: tr.speech_marks.append((tr.rel(time.perf_counter()), "start")))
        rec.speech_end_detected.connect(lambda e: tr.speech_marks.append((tr.rel(time.perf_counter()), "end")))
    except Exception:
        pass

    rec.start_continuous_recognition()
    time.sleep(0.25)  # 让会话建起来，避免把建链时间算进首字

    tr.t0 = time.perf_counter()
    n = FRAME
    for i in range(0, audio.size, n):
        chunk = audio[i : i + n]
        if chunk.size < n:
            chunk = np.pad(chunk, (0, n - chunk.size))
        pcm = np.clip(chunk, -1, 1)
        stream.write((pcm * 32767).astype("<i2").tobytes())
        time.sleep(n / SR)
    # 尾部静音：给服务端断句
    silence = np.zeros(int(SR * tail_silence_s), dtype=np.float32)
    for i in range(0, silence.size, n):
        stream.write((silence[i : i + n] * 32767).astype("<i2").tobytes())
        time.sleep(n / SR)
    time.sleep(3.0)

    try:
        rec.stop_continuous_recognition()
        stream.close()
    except Exception:
        pass
    return tr


def _lev(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def churn_stats(texts: list[str]) -> tuple[float, int]:
    """草稿抖动：相邻两次中间结果的归一化编辑距离，以及"变短"的次数。

    变短 = 这一帧把上一帧说过的话改掉了（不是追加），用户在屏幕上看到的就是回退。
    """
    ds: list[float] = []
    shrink = 0
    for a, b in zip(texts, texts[1:]):
        if not a or not b:
            continue
        ds.append(_lev(a, b) / max(len(a), len(b)))
        if len(b) < len(a) - 2:
            shrink += 1
    return (sum(ds) / len(ds) if ds else 0.0), shrink


def summarize(name: str, tr: Trace, audio_ms: float) -> dict:
    first_p = tr.recog[0][0] if tr.recog else None
    first_pmt = next((t for t, s, m in tr.recog if m), None)
    after_first_final = 0
    if tr.finals:
        t_first_final = tr.finals[0][0]
        after_first_final = sum(1 for t, _, _ in tr.recog if t > t_first_final)
    churn, shrink = churn_stats([s for _, s, _ in tr.recog if s])
    mt_churn, mt_shrink = churn_stats([m for _, _, m in tr.recog if m])
    synth_info = "—"
    if tr.synth:
        first = tr.synth[0]
        synth_info = f"{first[0]/1000:.2f}s/{sum(n for _, n in tr.synth)//1024}KB×{len(tr.synth)}"
    return {
        "变体": name,
        "内联合成": synth_info,
        "中间结果": len(tr.recog),
        "首个中间": f"{first_p/1000:.2f}s" if first_p else "—",
        "首个中间译文": f"{first_pmt/1000:.2f}s" if first_pmt else "—",
        "final 数": len(tr.finals),
        "末个 final": f"{tr.finals[-1][0]/1000:.2f}s" if tr.finals else "—",
        "原文抖动": f"{churn:.2f}/{shrink}",
        "译文抖动": f"{mt_churn:.2f}/{mt_shrink}",
        "firstFinal 后仍有中间结果": after_first_final,
        "重启耗时": f"{sum(tr.rearm_ms)/len(tr.rearm_ms):.0f}ms×{len(tr.rearm_ms)}" if tr.rearm_ms else "—",
        "错误": "; ".join(tr.errors)[:90] or "—",
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lang", default="en", choices=["en", "zh"])
    ap.add_argument("--variants", default="base,silence,semantic,stable,rearm")
    ap.add_argument("--repeat", type=int, default=1, help="音频重复次数（跨 final 用）")
    ap.add_argument("--gap", type=float, default=1.0, help="两次重复之间的静音秒数")
    ap.add_argument("--synth", default="", help="内联合成音色，如 zh-CN-XiaoxiaoNeural")
    args = ap.parse_args()

    cfg_path = ROOT / "config.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    key = cfg["azure"]["api_key"]
    region = cfg["azure"]["region"]
    if not key:
        print("config.json 里 azure.api_key 为空")
        return 1

    sample = ROOT / "samples" / f"speech_{args.lang}.mp3"
    x = load_wav(sample, SR)
    gap = np.zeros(int(SR * args.gap), dtype=np.float32)
    audio = x.copy()
    for _ in range(max(0, args.repeat - 1)):
        audio = np.concatenate([audio, gap, x])

    src, dst = ("en-US", "zh-Hans") if args.lang == "en" else ("zh-CN", "en")
    audio_ms = audio.size / SR * 1000
    print(f"样例 {sample.name}  {audio_ms/1000:.2f}s  {args.lang} → {dst}\n")

    rows = []
    for name in [v.strip() for v in args.variants.split(",") if v.strip()]:
        rearm = name == "rearm"
        base = "base" if rearm else name
        VARIANTS.setdefault("rearm", VARIANTS["base"])
        tr = run_variant(base, audio, key, region, src, dst, rearm=rearm,
                         synth_voice=args.synth)
        rows.append(summarize(name, tr, audio_ms))
        print(f"[{name}] 中间结果 {len(tr.recog)} / final {len(tr.finals)}")
        for t, s, m in tr.finals:
            print(f"   final {t/1000:6.2f}s  {s[:60]}")
            if m:
                print(f"          译文 {m[:60]}")
        if tr.recog:
            print(f"   首条中间 {tr.recog[0][0]/1000:.2f}s: {tr.recog[0][1][:50]}")
            print(f"   末条中间 {tr.recog[-1][0]/1000:.2f}s: {tr.recog[-1][1][:50]}")
        if tr.errors:
            print("   错误:", "; ".join(tr.errors)[:200])
        print()

    keys = list(rows[0].keys())
    print("| " + " | ".join(keys) + " |")
    print("|" + "|".join(["---"] * len(keys)) + "|")
    for r in rows:
        print("| " + " | ".join(str(r[k]) for k in keys) + " |")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
