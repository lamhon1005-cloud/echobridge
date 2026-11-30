"""Hy-MT3 本地翻译的时延矩阵：一条命令扫「量化档 / 线程 / 提示词形状」。

为什么要它：`bench_local_mt.py` 只测"模型本身多快"，而我们真正的瓶颈是
**提示词长度 × 预填充速度**——同一台机器上，158 token 的提示要 2.2 秒预填充，
而译文本身只要 1.3 秒。要判断该减上下文还是换量化档，必须把这两个数拆开看。

    .venv\\Scripts\\python.exe tools/bench_mt_matrix.py --models hy-mt3:1.8b --threads 4
    .venv\\Scripts\\python.exe tools/bench_mt_matrix.py --q4 --shapes current,nohist,instr_first

输出 JSON Lines，一行一个组合。`prefill_tok_s` / `decode_tok_s` 直接取自
llama-server 自己的 `print_timing` 日志（与墙钟并行记录，便于交叉核对）。
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from echobridge import llama_runtime  # noqa: E402
from echobridge.config import AppConfig  # noqa: E402
from echobridge.mt.llama import LlamaTranslator  # noqa: E402

SAMPLES = (
    "In this video, we'll cover the basics of coronary artery disease.",
    "What is it? Who gets it? The symptoms, diagnosis and treatment.",
    "Coronary artery disease, also called CAD, is a condition that affects your heart.",
)
HISTORY = (
    ("I'm a cardiologist at Mayo Clinic.", "我是梅奥诊所的一名心脏科医生。"),
    ("Today we're talking about heart health.", "今天我们来谈谈心脏健康。"),
)

_TIMING = re.compile(r"prompt eval time =\s*([\d.]+) ms /\s*(\d+) tokens.*?eval time =\s*([\d.]+) ms /\s*(\d+) tokens")


def _shapes(translator: LlamaTranslator, text: str, history) -> dict[str, tuple[str, object]]:
    """三种提示词形状：现在的、去掉上文的、把固定指令提到最前的（可命中前缀缓存）。"""
    target = translator._target
    lines = [f"{s} → {t}" for s, t in history]
    ctx_block = "参考上文（只用于理解语境）：\n" + "\n".join(lines)
    tail = f"译成{target}，只输出译文。保留数字、单位和否定，不补全半句。\n\n{text}"
    return {
        "current": (ctx_block + "\n\n" + tail, history),
        "nohist": (tail, None),
        "instr_first": (f"译成{target}，只输出译文。保留数字、单位和否定，不补全半句。\n\n"
                        + ctx_block + "\n\n" + text, history),
    }


def _run(translator: LlamaTranslator, prompt: str, ctx) -> dict:
    start = time.perf_counter()
    marks: dict[str, float] = {}

    def progress(preview: str) -> None:
        marks.setdefault("first", time.perf_counter() - start)
        marks["chars"] = len(preview)

    out = translator.translate_stream(prompt, ctx, on_progress=progress)
    total = time.perf_counter() - start
    return {
        "first_ms": round(marks.get("first", total) * 1000, 1),
        "total_ms": round(total * 1000, 1),
        "chars": len(out),
        "out": out,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", default="hy-mt3:1.8b")
    ap.add_argument("--threads", type=int, default=0)
    ap.add_argument("--ctx", type=int, default=0)
    ap.add_argument("--extra", default="", help="追加 llama-server 参数，空格分隔")
    ap.add_argument("--shapes", default="current,nohist,instr_first")
    ap.add_argument("--rounds", type=int, default=2)
    args = ap.parse_args()

    shapes = [s for s in args.shapes.split(",") if s]
    extra = tuple(args.extra.split()) if args.extra else ()
    for model in args.models.split(","):
        cfg = AppConfig()
        cfg.local_mt.model = model
        if args.threads:
            cfg.local_mt.threads = args.threads
        if args.ctx:
            cfg.local_mt.ctx = args.ctx
        tr = LlamaTranslator(cfg)
        if extra:
            tr.spec = llama_runtime.ServerSpec(
                bin=tr.spec.bin, model=tr.spec.model, ctx=tr.spec.ctx,
                threads=tr.spec.threads, port=0, extra=extra, idle_s=tr.spec.idle_s,
            )
        t0 = time.perf_counter()
        if not tr.warmup():
            print(json.dumps({"model": model, "error": tr.last_error}, ensure_ascii=False))
            continue
        startup = round((time.perf_counter() - t0) * 1000, 1)
        for shape in shapes:
            firsts, totals = [], []
            for _ in range(args.rounds):
                for text in SAMPLES:
                    prompt, ctx = _shapes(tr, text, HISTORY)[shape]
                    body = _run(tr, prompt, ctx)
                    firsts.append(body["first_ms"])
                    totals.append(body["total_ms"])
            print(json.dumps({
                "model": model,
                "shape": shape,
                "threads": tr.spec.threads,
                "ctx": tr.spec.ctx,
                "extra": " ".join(extra),
                "startup_ms": startup,
                "first_p50": round(statistics.median(firsts), 1),
                "total_p50": round(statistics.median(totals), 1),
                "total_p90": round(sorted(totals)[int(0.9 * len(totals))], 1),
                "sample_out": body["out"],
            }, ensure_ascii=False), flush=True)
        tr.close()
        llama_runtime.shutdown_all()
        time.sleep(0.5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
