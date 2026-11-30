"""阶段 5 · 用固定文本合成「同音频」语料（只读工具，产物不进 git）。

为什么用 TTS 而不是再找会议录音：
  - 阶段 1 已确认现有会议样本没有逐字稿，**没有参考文本就没有 CER/WER 分母**；
  - 要横向比较 6 家识别引擎，必须保证「同一段音频、同一文本、同一停顿」；
  - TTS 的唯一用途是给识别引擎一个**干净语音下的字错率对照**，
    不代表真实会议的噪声、口音、抢话。报告里必须这样标注。

产物（默认 `test video/stage5_tts/`，已 gitignore）：
  zh.wav / zh.txt / en.wav / en.txt / manifest.json
每个 wav 是 16 kHz 单声道 16 bit；句间插入固定静音（中文 1.0s / 英文 1.3s），
保证 VAD 能按句切开（本地阈值中文 500–650、英文 1050）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FFMPEG = ROOT / "tools" / "ffmpeg.exe"

# 12 句 × 2 语言，覆盖金融/医学/科技，带数字、单位、否定、条件。
# 全部取自 p4-eval-v1.0 的虚构句子（同一批金标，避免自造文本）。
ZH_TEXTS = [
    "北极星资本完成了 B 轮融资，估值 12 亿美元，同比增长 18%。",
    "如果毛利率低于 30%，公司就会推迟在法兰克福的上市计划。",
    "该基金没有增加对房地产行业的敞口，而是把 2.4 亿元转投了医药。",
    "第三季度营收达到 8.6 亿元，环比下降 4.2%，但净利润持平。",
    "管理层预计明年资本开支约为 15 亿元，其中三分之一用于数据中心。",
    "这笔交易仍需通过反垄断审查，最迟在 2027 年 3 月完成。",
    "患者每天服用 20 毫克，连续 12 周后复查低密度脂蛋白。",
    "该疗法没有显著降低死亡率，但把住院时间缩短了 1.8 天。",
    "只有在肾功能正常且年龄不超过 75 岁的患者中，才推荐使用这个剂量。",
    "影像显示病灶从 3.2 厘米缩小到 1.9 厘米，未见新的转移灶。",
    "新的推理芯片把功耗降低了 35%，单卡吞吐提升到每秒 1200 个 token。",
    "如果延迟超过 200 毫秒，系统会自动回退到上一版模型。",
]

EN_TEXTS = [
    "Northwind Capital raised its Series B at a $1.2 billion valuation, up 18% year over year.",
    "If the gross margin falls below 30%, the company will delay its Frankfurt listing.",
    "The fund did not increase its real estate exposure; it moved 240 million yuan into healthcare.",
    "Third quarter revenue reached 860 million yuan, down 4.2% quarter over quarter, while net income was flat.",
    "Management expects capital expenditure of about 1.5 billion yuan next year, one third of it for data centers.",
    "The deal still requires antitrust review and must close by March 2027 at the latest.",
    "Patients took 20 milligrams daily, and LDL was rechecked after 12 weeks.",
    "The therapy did not significantly reduce mortality, but it shortened hospital stays by 1.8 days.",
    "The dose is recommended only for patients with normal kidney function who are 75 or younger.",
    "Imaging showed the lesion shrank from 3.2 centimeters to 1.9 centimeters, with no new metastases.",
    "The new inference chip cuts power by 35% and raises throughput to 1,200 tokens per second per card.",
    "If latency exceeds 200 milliseconds, the system automatically falls back to the previous model.",
]

VOICES = {"zh": "zh-CN-XiaoxiaoNeural", "en": "en-US-AriaNeural"}
SILENCE_MS = {"zh": 1000, "en": 1300}


async def _synth(text: str, voice: str, path: Path) -> None:
    """用 Azure Speech 合成。

    为什么不用 edge-tts：2026-11-05 实测 `speech.platform.bing.com` 对
    `edge-tts 7.3.1` 返回 503（握手失败），换 Azure 官方 TTS 稳定可用，
    而且凭证就是本项目已经配置的 azure key/region，不引入第二套账号。
    """
    import azure.cognitiveservices.speech as speechsdk

    raw = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))["azure"]
    last = ""
    for attempt in range(3):
        cfg = speechsdk.SpeechConfig(subscription=raw["api_key"], region=raw["region"])
        cfg.set_speech_synthesis_output_format(
            speechsdk.SpeechSynthesisOutputFormat.Riff16Khz16BitMonoPcm
        )
        cfg.speech_synthesis_voice_name = voice
        result = speechsdk.SpeechSynthesizer(
            speech_config=cfg, audio_config=None
        ).speak_text_async(text).get()
        if result.reason == speechsdk.ResultReason.SynthesizingAudioCompleted:
            path.write_bytes(result.audio_data)
            return
        last = str(result.reason)
        if result.reason == speechsdk.ResultReason.Canceled:
            detail = speechsdk.SpeechSynthesisCancellationDetails(result=result)
            last += f" {detail.reason} {detail.error_details}"
        # 503/超时是瞬时的：同一句重试，不让整批语料因为一句失败而中断
        if attempt < 2:
            await asyncio.sleep(1.0)
    raise RuntimeError(f"TTS 失败（{voice}）：{last}｜{text[:30]}")


def build(lang: str, texts: list[str], out_dir: Path) -> dict:
    work = out_dir / f"_{lang}"
    work.mkdir(parents=True, exist_ok=True)
    parts: list[Path] = []
    silence = out_dir / f"silence_{lang}.wav"
    subprocess.run(
        [str(FFMPEG), "-y", "-loglevel", "error", "-f", "lavfi",
         "-i", f"anullsrc=r=16000:cl=mono", "-t", str(SILENCE_MS[lang] / 1000),
         "-c:a", "pcm_s16le", str(silence)],
        check=True,
    )
    for i, text in enumerate(texts):
        wav = work / f"{i:02d}.wav"
        # 断点续跑：已经合成过的句子不重复计费
        if not (wav.exists() and wav.stat().st_size > 1024):
            asyncio.run(_synth(text, VOICES[lang], wav))
        parts.extend([wav, silence])
    listing = work / "concat.txt"
    listing.write_text(
        "\n".join(f"file '{p.as_posix()}'" for p in parts) + "\n", encoding="utf-8"
    )
    final = out_dir / f"{lang}.wav"
    subprocess.run(
        [str(FFMPEG), "-y", "-loglevel", "error", "-f", "concat", "-safe", "0",
         "-i", str(listing), "-c:a", "pcm_s16le", str(final)],
        check=True,
    )
    (out_dir / f"{lang}.txt").write_text("\n".join(texts) + "\n", encoding="utf-8")
    return {"lang": lang, "voice": VOICES[lang], "sentences": len(texts),
            "silence_ms": SILENCE_MS[lang], "wav": final.name}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="阶段 5 TTS 同音频语料")
    ap.add_argument("--out", default=str(ROOT / "test video" / "stage5_tts"))
    args = ap.parse_args(argv)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    meta = {"kind": "tts_clean_speech", "note": "不代表真实会议；只用于同音频 CER/WER 对照"}
    meta["zh"] = build("zh", ZH_TEXTS, out)
    meta["en"] = build("en", EN_TEXTS, out)
    (out / "manifest.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    print(f"输出 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
