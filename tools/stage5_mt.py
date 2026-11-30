"""阶段 5 · 翻译层同条件对比（只读，不改运行时）。

对固定集 `p4-eval-v1.0` 的 120 条句子，按方向分别调用**真实** MT provider，
用与 P4-02 相同的执行器记录耗时/失败分母，另做两类**疑似项**检查：

  - 强制术语命中率（`terms[].mandatory`，按 reference 是否译出决定分母）
  - 数值保留率（`facts[].kind in {number, unit}`，只查"值还在不在"，不判角色配对）

**这不是 P4-05 的保真检查。** 数值角色错配、极性作用域、归属换人都不在这里判；
输出只作 scorecard 的旁证，`suspected` 不等于 confirmed error。

用法：
    PYTHONPATH=src .venv/Scripts/python.exe tools/stage5_mt.py \
        --providers baidu,tencent_mt --out docs/quality/results_stage5/mt
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from echobridge.config import AppConfig
from echobridge.eval import load_all
from echobridge.eval.harness import RunConfig, run
from echobridge.providers import get_mt

ROOT = Path(__file__).resolve().parents[1]

_NUM = re.compile(
    # 前面只排除 ASCII 字母/数字/点：中文输出常写成「估值12亿美元」，
    # 用 \w 会把汉字也算进去，负向后顾直接不匹配（实测数值命中率被压到 13.7%）。
    r"(?<![A-Za-z0-9.])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*"
    r"(billion|million|thousand|percent|亿|万|千|百万|十亿|%)?",
    re.IGNORECASE,
)
_MULT = {
    "billion": 1e9, "十亿": 1e9, "亿": 1e8, "million": 1e6, "百万": 1e6,
    "thousand": 1e3, "千": 1e3, "万": 1e4, "percent": 1.0, "%": 1.0, None: 1.0,
}


def _norm(text: str) -> str:
    """术语比较用：去空白、标点、大小写。"""
    return re.sub(r"[\s\W_]+", "", (text or "").lower())


def _values(text: str) -> list[float]:
    out: list[float] = []
    for m in _NUM.finditer(text or ""):
        raw, unit = m.group(1).replace(",", ""), (m.group(2) or "").lower()
        try:
            out.append(float(raw) * _MULT.get(unit, 1.0))
        except ValueError:
            continue
    return out


def _has_value(text: str, want: float) -> bool:
    for got in _values(text):
        if abs(got - want) <= max(1e-6, abs(want) * 1e-3):
            return True
    return False


def _chrf(ref: str, hyp: str, n_max: int = 4, beta: float = 2.0) -> float | None:
    """字符 n-gram F 值（chrF 的简化实现）。

    只作**表面相似度**的旁证：它奖励字面重合，不判语义等价，
    不能替代人工忠实度；术语/数值命中另算。
    """
    def grams(s: str) -> dict[str, int]:
        s = re.sub(r"\s+", " ", (s or "").lower()).strip()
        out: dict[str, int] = {}
        for n in range(1, n_max + 1):
            for i in range(max(0, len(s) - n + 1)):
                g = s[i : i + n]
                out[g] = out.get(g, 0) + 1
        return out

    rg, hg = grams(ref), grams(hyp)
    if not rg or not hg:
        return None
    overlap = sum(min(c, hg.get(g, 0)) for g, c in rg.items())
    p = overlap / sum(hg.values())
    r = overlap / sum(rg.values())
    if p + r == 0:
        return 0.0
    b2 = beta * beta
    return round((1 + b2) * p * r / (b2 * p + r), 4)


def _check(records: list[dict], outputs: dict[str, str]) -> dict:
    term_hit = term_den = term_excluded = 0
    num_hit = num_den = 0
    chrf: list[float] = []
    missing_terms: list[str] = []
    missing_numbers: list[str] = []
    for rec in records:
        if rec.get("ambiguous"):
            # P4-02 口径：歧义句单列，不进质量总分；延迟/执行分母仍包含它
            continue
        out = outputs.get(rec["id"], "")
        ref = " ".join(rec.get("references") or [])
        score = _chrf(ref, out)
        if score is not None:
            chrf.append(score)
        for t in rec.get("terms") or []:
            if not t.get("mandatory"):
                continue
            accepts = [t.get("target", "")] + list(t.get("accept") or [])
            if not any(_norm(a) and _norm(a) in _norm(ref) for a in accepts):
                term_excluded += 1
                continue
            term_den += 1
            if any(_norm(a) and _norm(a) in _norm(out) for a in accepts):
                term_hit += 1
            else:
                missing_terms.append(f'{rec["id"]}:{t.get("source")}→{t.get("target")}')
        for f in rec.get("facts") or []:
            if f.get("kind") not in ("number", "unit") or f.get("value") is None:
                continue
            want = float(f["value"])
            if not _has_value(ref, want):
                continue
            num_den += 1
            if _has_value(out, want):
                num_hit += 1
            else:
                missing_numbers.append(f'{rec["id"]}:{f.get("surface")}')
    return {
        "terms": {
            "strict": {
                "hit": term_hit,
                "denom": term_den,
                "rate": round(term_hit / term_den, 4) if term_den else None,
            },
            "excluded": term_excluded,
            "missing": missing_terms[:20],
        },
        "numbers": {
            "value_present": {
                "hit": num_hit,
                "denom": num_den,
                "rate": round(num_hit / num_den, 4) if num_den else None,
            },
            "note": "只查数值是否还在；角色错配/极性/归属不判",
            "missing": missing_numbers[:20],
        },
        "chrf": {
            "n": len(chrf),
            "mean": round(sum(chrf) / len(chrf), 4) if chrf else None,
            "note": "字符 n-gram 表面相似度，不是语义评分",
        },
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="阶段 5 翻译层同条件对比（只读）")
    ap.add_argument("--providers", default="baidu,tencent_mt")
    ap.add_argument("--out", default=str(ROOT / "docs" / "quality" / "results_stage5" / "mt"))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--rescore", action="store_true", help="只重算已有 run.jsonl，不重新调用")
    args = ap.parse_args(argv)

    base = AppConfig.load()
    records = load_all()
    if args.limit:
        records = records[: args.limit]
    dirs = sorted({r["dir"] for r in records})
    out_root = Path(args.out)

    summary: dict = {"providers": {}, "dataset": "p4-eval-v1.0", "n": len(records)}
    for provider in [p.strip() for p in args.providers.split(",") if p.strip()]:
        summary["providers"][provider] = {}
        for direction in dirs:
            src, _, dst = direction.partition(">")
            subset = [r for r in records if r["dir"] == direction]
            cfg = AppConfig.load()
            cfg.mt.provider = provider
            cfg.mt.source_lang = src
            cfg.mt.target_lang = dst
            run_id = f"s5-mt-{provider}-{src}-{dst}"
            out_dir = out_root / run_id
            if args.rescore and (out_dir / "run.jsonl").exists():
                report = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
                rows = [
                    json.loads(line)
                    for line in (out_dir / "run.jsonl").read_text(encoding="utf-8").splitlines()
                ]
                checks = _check(subset, {r["item_id"]: r.get("output", "") for r in rows})
                report["stage5_checks"] = checks
                (out_dir / "report.json").write_text(
                    json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
                )
                summary["providers"][provider][direction] = {
                    "run_id": run_id,
                    "counts": report["counts"],
                    "latency_ms": report["latency_ms"],
                    "terms": checks["terms"],
                    "numbers": checks["numbers"],
                    "chrf": checks["chrf"],
                }
                print(
                    f"[{provider} {direction}] rescore "
                    f"term={checks['terms']['strict']['rate']} "
                    f"num={checks['numbers']['value_present']['rate']}"
                )
                continue
            try:
                translator = get_mt(provider)(cfg)
            except Exception as exc:
                print(f"[{provider} {direction}] 构建失败：{type(exc).__name__}: {exc}", file=sys.stderr)
                summary["providers"][provider][direction] = {
                    "build_error": f"{type(exc).__name__}: {exc}"
                }
                continue
            run_id = f"s5-mt-{provider}-{src}-{dst}"
            out_dir = out_root / run_id
            report = run(
                subset,
                translator,
                RunConfig(run_id=run_id, provider=provider, model=getattr(translator, "name", provider)),
                out_dir,
            )
            rows = [json.loads(line) for line in (out_dir / "run.jsonl").read_text(encoding="utf-8").splitlines()]
            checks = _check(subset, {r["item_id"]: r.get("output", "") for r in rows})
            report["stage5_checks"] = checks
            (out_dir / "report.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            summary["providers"][provider][direction] = {
                "run_id": run_id,
                "counts": report["counts"],
                "latency_ms": report["latency_ms"],
                "terms": checks["terms"],
                "numbers": checks["numbers"],
                "chrf": checks["chrf"],
            }
            lat = report["latency_ms"]["complete"]
            print(
                f"[{provider} {direction}] n={report['counts']['total']} "
                f"ok={report['counts']['ok']} p50={lat['p50']} p95={lat['p95']} "
                f"term={checks['terms']['strict']['rate']} num={checks['numbers']['value_present']['rate']}"
            )

    out_root.mkdir(parents=True, exist_ok=True)
    path = out_root / "stage5_mt_summary.json"
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"输出 {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
