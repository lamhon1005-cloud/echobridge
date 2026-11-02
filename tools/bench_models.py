"""横评各识别引擎：同一段音频、同一套指标、同一套节拍。

为什么不用 probe-engine：那个一次只测一个，要看横向对比得跑八遍再手工抄。
这里一次跑完，直接出表。

指标口径：
  首条   第一个非空中间结果出现的时刻（没有中间结果的引擎记 "-"）
  中间   中间结果条数（去重后），代表"边说边出"的密度
  定稿   句尾文本，用来人工判断准确率
  总耗时 从灌第一个音频块到取到定稿，含 3.5 秒收尾等待

用法：
    python tools/bench_models.py                    # 中文，默认引擎组
    python tools/bench_models.py --lang en --wav samples/speech_en.mp3
    python tools/bench_models.py --only google,volc
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from echobridge.asr.factory import build_asr  # noqa: E402
from echobridge.audio.util import blocks, load_wav  # noqa: E402
from echobridge.config import AppConfig  # noqa: E402

CHUNK = 320          # 20ms @16k
TAIL_WAIT = 3.5      # 流式引擎尾部收口

DEFAULT_ENGINES = [
    "google",         # 当前模型/区域由配置决定
    "aliyun",
    "volc",
    "baidu",
    "azure_speech",
    "azure_translate",
    "sherpa_online",
]


def run_one(cfg: AppConfig, provider: str, wav, label: str) -> dict:
    cfg.asr.provider = provider
    errs: list[str] = []

    t_build = time.perf_counter()
    try:
        asr = build_asr(cfg, on_error=errs.append)
    except Exception as e:
        return {"label": label, "provider": provider, "ok": False,
                "err": f"{type(e).__name__}: {e}"[:70], "build_ms": 0}
    build_ms = (time.perf_counter() - t_build) * 1000

    t0 = time.perf_counter()
    first = None
    parts = 0
    last_txt = ""
    idx = 0
    for blk in blocks(wav, CHUNK):
        try:
            txt = asr.accept(blk)
        except Exception as e:
            errs.append(f"{type(e).__name__}: {e}")
            break
        # 只在文本有变化时计一条，否则同一句会被记几百次
        if txt and txt != last_txt:
            parts += 1
            if first is None:
                first = (time.perf_counter() - t0) * 1000
            last_txt = txt
        idx += 1
        target = t0 + idx * (CHUNK / 16000)
        while time.perf_counter() < target:
            time.sleep(0.002)

    time.sleep(TAIL_WAIT)   # 流式引擎音频灌完后服务端仍在校准尾部
    text = ""
    try:
        text = asr.result() or last_txt
    except Exception as e:
        errs.append(str(e))
    total = (time.perf_counter() - t0) * 1000
    try:
        asr.close()
    except Exception:
        pass

    return {
        "label": label, "provider": provider, "ok": bool(text),
        "first": first, "parts": parts, "total": total,
        "text": text, "errs": errs, "build_ms": build_ms,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wav", default="samples/speech_zh.mp3")
    ap.add_argument("--lang", default="zh")
    ap.add_argument("--only", default="", help="只测这些引擎，逗号分隔")
    ap.add_argument("--gmodel", default="", help="覆盖 Google 模型，如 chirp_3 / long")
    ap.add_argument("--garea", default="", help="覆盖 Google 区域，如 us / global")
    args = ap.parse_args()

    wav = load_wav(args.wav)
    cfg = AppConfig.load()
    cfg.google.language = args.lang
    if args.gmodel:
        cfg.google.model = args.gmodel
    if args.garea:
        cfg.google.area = args.garea
    # 识别语言统一由参数定，避免被配置里的方向带偏
    for sec in ("baidu", "aliyun", "volc", "azure"):
        if hasattr(cfg, sec) and hasattr(getattr(cfg, sec), "language"):
            setattr(getattr(cfg, sec), "language", args.lang)
    # 百度靠 dev_pid 定语种，不跟着 language 走；不改它就会拿英文模型识别中文
    cfg.asr.dev_pid = {"zh": 15372, "en": 17372}.get(args.lang, cfg.asr.dev_pid)

    names = [x.strip() for x in args.only.split(",") if x.strip()] or DEFAULT_ENGINES
    print(f"样本 {args.wav}  {wav.size/16000:.1f}s  语言 {args.lang}")
    if "google" in names:
        print(f"Google 配置：model={cfg.google.model} area={cfg.google.area}")
    print()

    rows = []
    for name in names:
        label = name
        if name == "google":
            label = f"google/{cfg.google.model}"
        row = run_one(cfg, name, wav, label)
        rows.append(row)
        if row["ok"]:
            first = f"{row['first']:.0f}" if row["first"] else "-"
            print(f"  {row['label']:22s} 首条 {first:>5s}ms  中间 {row['parts']:3d}  "
                  f"总耗时 {row['total']/1000:5.1f}s  {row['text'][:38]}")
        elif "err" in row:
            print(f"  {row['label']:22s} ✗ {row['err']}")
        else:
            print(f"  {row['label']:22s} ✗ 无文本  {('｜' + row['errs'][0])[:60] if row['errs'] else ''}")

    print()
    ok = [r for r in rows if r["ok"]]
    if ok:
        fast = min(ok, key=lambda r: r["first"] or 9e9)
        dense = max(ok, key=lambda r: r["parts"])
        print(f"首条最快：{fast['label']}（{fast['first']:.0f}ms）")
        print(f"中间结果最多：{dense['label']}（{dense['parts']} 条）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
