"""固定集评测入口（P4-02 骨架）。

**只做离线评测，不接 engine、不读 config.json、不发云端请求。**

用法：
    # 1) 只校验数据集
    PYTHONPATH=src .venv/Scripts/python.exe tools/eval_mt.py --validate

    # 2) 用替身跑一遍，验证输出格式与失败分母
    PYTHONPATH=src .venv/Scripts/python.exe tools/eval_mt.py --stub mixed --limit 40

输出目录默认 `test video/eval_out/<run_id>/`（已 gitignore），含：
  - `run.jsonl`   每条一次调用（状态、耗时、原文/译文）
  - `report.json` 计数、覆盖率、延迟两视图、待实现项占位
"""

from __future__ import annotations

import argparse
import sys
import time
import uuid
from pathlib import Path

from echobridge.eval import (
    EVAL_VERSION, check_manifest, coverage, load_all, load_probes, summary, validate,
)
from echobridge.eval.harness import IdentityStub, MixedStub, RunConfig, run

ROOT = Path(__file__).resolve().parents[1]


def _print_dataset(rows: list[dict]) -> None:
    s = summary(rows)
    print(f"条数 {s['total']}  领域 {s['by_domain']}  方向 {s['by_dir']}")
    print(f"歧义 {s['ambiguous']}  事实 {s['facts']}  术语 {s['terms']}（强制 {s['mandatory_terms']}）")
    for dom, c in sorted(coverage(rows).items()):
        print(
            f"  {dom:<10} 实体 {c['entity']:>3}  数值/单位 {c['number_unit']:>3}  "
            f"否定 {c['polarity']:>2}  条件 {c['condition']:>2}  比较 {c['comparison']:>2}  "
            f"归属 {c['attribution']:>2}  术语 {c['terms']:>2}"
        )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="阶段 4 固定集评测（离线，不接引擎）")
    ap.add_argument("--validate", action="store_true", help="只校验数据集")
    ap.add_argument("--stub", choices=["identity", "mixed"], default="identity")
    ap.add_argument(
        "--provider", choices=["stub", "llm", "tencent_mt"], default="stub",
        help="真实翻译器（读 config.json）；双向评测会按样本语向各建一个翻译器",
    )
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 条（调试用）")
    ap.add_argument("--out", default="", help="输出目录；默认 test video/eval_out/<run_id>")
    ap.add_argument("--run-id", default="", help="运行标识；默认按时间生成")
    ap.add_argument(
        "--context", choices=["on", "off"], default="off",
        help="是否把数据集里的上文真的发给翻译器（默认 off，与旧版一致）",
    )
    ap.add_argument(
        "--glossary", choices=["on", "off"], default="off",
        help="是否把数据集里的术语真的发给翻译器（默认 off）",
    )
    ap.add_argument(
        "--probes", action="store_true",
        help="跑 P4-06 探针集（依赖上文的对照 + 指令/复述/标记探针），不跑 120 条固定集",
    )
    args = ap.parse_args(argv)

    rows = load_probes() if args.probes else load_all()
    errors = [] if args.probes else validate(rows)
    if errors:
        print(f"数据集不合法：{len(errors)} 处", file=sys.stderr)
        for e in errors[:20]:
            print(f"  - {e}", file=sys.stderr)
        return 1
    if args.validate:
        _print_dataset(rows)
        me = check_manifest()
        if me:
            print(f"冻结清单不通过：{len(me)} 处", file=sys.stderr)
            for e in me[:10]:
                print(f"  - {e}", file=sys.stderr)
            return 1
        print(f"校验通过；冻结清单一致（{EVAL_VERSION}）。")
        return 0

    subset = rows[: args.limit] if args.limit and args.limit > 0 else rows
    switches = {"glossary": args.glossary == "on", "context": args.context == "on"}
    translator_for = None
    provider_name = "stub"
    model_name = args.stub
    suffix = "probes" if args.probes else args.stub
    # 默认 run_id 必须唯一：A/B 核验拿它判"是不是同一次运行"，
    # 同一秒内连跑两轮会撞号，有效对照会被误判成自比。
    run_id = args.run_id or (
        f"{time.strftime('%Y%m%dT%H%M%S')}-{suffix}-{uuid.uuid4().hex[:6]}"
    )
    out = Path(args.out) if args.out else ROOT / "test video" / "eval_out" / run_id
    if args.provider == "stub":
        translator = IdentityStub() if args.stub == "identity" else MixedStub()
    else:
        # 双向评测必须按样本语向各建一个翻译器：单个翻译器的目标语是配置里
        # 定死的，混方向的 14 条探针会有一半被翻成"要求输出中文却走了中译英"。
        import copy

        from echobridge.config import AppConfig
        from echobridge.mt.factory import build_translator

        base = AppConfig.load()
        cache: dict[str, object] = {}

        def translator_for(dir_str: str):
            if dir_str in cache:
                return cache[dir_str]
            sub = copy.deepcopy(base)
            src, _, dst = (dir_str or "").partition(">")
            sub.mt.provider = args.provider
            sub.mt.source_lang = src or "auto"
            sub.mt.target_lang = dst
            tr = build_translator(sub)
            cache[dir_str] = tr
            return tr

        translator = translator_for("en>zh")
        provider_name = args.provider
        model_name = str(getattr(getattr(translator, "cfg", None), "model", "") or "")
    cfg = RunConfig(
        run_id=run_id,
        provider=provider_name,
        model=model_name,
        switches=switches,
        translator_for=translator_for,
    )
    report = run(subset, translator, cfg, out)

    c = report["counts"]
    lat = report["latency_ms"]
    print(f"run_id {run_id}  context={args.context} glossary={args.glossary}"
          f" probes={bool(args.probes)}")
    print(
        f"total {c['total']}  ok {c['ok']}  empty {c['empty']}  "
        f"timeout {c['timeout']}  error {c['error']}"
    )
    print(f"ok_rate {report['coverage']['ok_rate']}  failure_rate {report['coverage']['failure_rate']}")
    print(
        "complete(warm)  n={n} p50={p50} p95={p95} ms".format(
            n=lat["complete"]["n"],
            p50=lat["complete"]["p50"],
            p95=lat["complete"]["p95"],
        )
    )
    cs = lat["cold_start"]
    print(f"cold_start      status={cs['status']} value={cs['value_ms']} ms（不计入暖调用分位）")
    diag = report["diagnostics"]
    print(
        "诊断 timeout_penalty n={n} p50={p50} p95={p95} ms（惩罚统计，非实际完成 P95）".format(
            n=diag["timeout_penalty"]["n"],
            p50=diag["timeout_penalty"]["p50"],
            p95=diag["timeout_penalty"]["p95"],
        )
    )
    print(
        f"诊断 失败明细 empty {len(diag['failures']['empty'])} / "
        f"timeout {len(diag['failures']['timeout'])} / error {len(diag['failures']['error'])}"
    )
    print(f"输出 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
