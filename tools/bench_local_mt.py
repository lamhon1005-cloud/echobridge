"""本地翻译（HY-MT3 + llama.cpp）时延基准：固定英文医学字幕，按轮次重复。

    .venv\\Scripts\\python.exe tools/bench_local_mt.py
    .venv\\Scripts\\python.exe tools/bench_local_mt.py --model hy-mt3:1.8b --threads 4 --ctx 4096

输出 JSON Lines：首字、整句、字符数各一行一项。`first_use` 那次包含
`llama-server` 冷启动，和后面的 `echobridge*` 不能混着看。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from echobridge.config import AppConfig
from echobridge.mt.llama import LlamaTranslator


SAMPLES = (
    "In this video, we'll cover the basics of coronary artery disease.",
    "What is it? Who gets it? The symptoms, diagnosis and treatment.",
    "Coronary artery disease, also called CAD, is a condition that affects your heart.",
)
HISTORY = (
    ("I'm a cardiologist at Mayo Clinic.", "我是梅奥诊所的一名心脏科医生。"),
    ("Today we're talking about heart health.", "今天我们来谈谈心脏健康。"),
)


def measure(translator: LlamaTranslator, text: str, context=None, case: str = "echobridge") -> dict:
    marks: dict[str, float] = {}
    start = time.perf_counter()

    def progress(preview: str) -> None:
        marks.setdefault("first", time.perf_counter() - start)
        marks["chars"] = len(preview)

    out = translator.translate_stream(text, context, on_progress=progress)
    total = time.perf_counter() - start
    if not out:
        raise ValueError("empty translation")
    return {
        "case": case,
        "first_content_ms": round(marks.get("first", total) * 1000, 1),
        "total_ms": round(total * 1000, 1),
        "chars": len(out),
        "translation": out,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", action="append", help="本地标签（可重复）")
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--threads", type=int, help="覆盖 CPU 线程")
    parser.add_argument("--ctx", type=int, help="覆盖上下文长度")
    args = parser.parse_args()
    if args.rounds < 1 or any(v is not None and v < 1 for v in (args.threads, args.ctx)):
        parser.error("rounds / threads / ctx 必须是正数")

    for model in args.model or ["hy-mt3:1.8b"]:
        cfg = AppConfig()
        cfg.local_mt.model = model
        if args.threads:
            cfg.local_mt.threads = args.threads
        if args.ctx:
            cfg.local_mt.ctx = args.ctx
        translator = LlamaTranslator(cfg)
        try:
            start = time.perf_counter()
            if not translator.warmup():
                raise SystemExit(f"{model} 启动失败")
            print(json.dumps({"model": model, "case": "startup",
                              "startup_ms": round((time.perf_counter() - start) * 1000, 1)},
                             ensure_ascii=False), flush=True)
            print(json.dumps({"model": model, **measure(translator, "The topic is cardiology.",
                                                        case="first_use")}, ensure_ascii=False),
                  flush=True)
            for run in range(1, args.rounds + 1):
                for index, text in enumerate(SAMPLES):
                    for case, ctx in (("minimal", None), ("echobridge", None), ("echobridge_history", HISTORY)):
                        body = measure(translator, text, ctx, case)
                        print(json.dumps({"model": model, "sample": index + 1, "run": run, **body},
                                         ensure_ascii=False), flush=True)
        finally:
            translator.close()


if __name__ == "__main__":
    main()
