"""阶段 5 复测汇总：保留逐轮明细，按已验证的运行条件计算 P95。

只读 `results_stage5_retest/` 的 summary / CSV / JSONL，不重跑引擎。

口径：
  - 有效轮：时钟、日志和排空均有效，完成关账，且运行条件可核验；
  - L4 成功 = CSV 里 `L4_mt_first_ms` 非空；适用/失败取 summary；
  - 每轮首个成功 L4 行单列。冷暖分组以运行条件里的批次标记为准；
  - 分位数一律用 `echobridge.bench.pct`（线性插值），与项目基准同口径；
  - 按指标版本、引擎组合、语向、素材指纹和生效条件指纹分组；
  - P95 只在合并后 n>=20 **且** 实际贡献样本的有效轮次 >=2 时判定，
    否则 None + note（单轮满 20 行也不算——那是同一条件的一个样本点）；
  - 费用按 JSONL `mt` 记录的 `in_len` 累加，区分为成功草稿/定稿、失败/重试。
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from echobridge.bench import condition_fingerprint  # noqa: E402
from echobridge.bench import pct as _pct_raw  # noqa: E402  （与基准同口径：线性插值）
from echobridge.bench import pool_p95 as _pool_p95  # noqa: E402


def _pct(values: list[float], q: float) -> float | None:
    """bench.pct 的线性插值结果；只做展示精度取整（0.1ms），不改算法。"""
    v = _pct_raw(values, q)
    return None if v is None else round(float(v), 1)


def _pool(per_round: list[list[float]]) -> dict:
    """按轮次进池：n 与"实际贡献样本的轮次"必须一起看。

    单轮满 20 行也不算 P95 可用——那是同一批条件下的一个样本点，
    换个时段就可能跳。跨轮汇总至少要有 2 个真正贡献了样本的有效轮次。
    """
    d = _pool_p95(per_round)
    d["p50"] = None if d["p50"] is None else round(float(d["p50"]), 1)
    d["p95"] = None if d["p95"] is None else round(float(d["p95"]), 1)
    if d["p95_usable"]:
        d["note"] = ""
    elif d["n"] < 20:
        d["note"] = "n<20 待验证"
    else:
        d["note"] = "贡献轮次<2 待验证"
    return d


def _read_csv(path: Path) -> list[dict]:
    with path.open(encoding="utf-8-sig") as fh:
        return list(csv.DictReader(fh))


def _read_jsonl(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def _round(summary_path: Path) -> dict:
    s = json.loads(summary_path.read_text(encoding="utf-8"))
    base = summary_path.name.replace("_summary.json", "")
    csv_path = summary_path.with_name(base + ".csv")
    jsonl_path = summary_path.with_name(base + ".jsonl")
    rows = _read_csv(csv_path) if csv_path.exists() else []
    def _vals(name: str) -> list[float]:
        out = []
        for r in rows:
            try:
                out.append(float(r.get(name) or ""))
            except ValueError:
                continue
        return out

    l4 = _vals("L4_mt_first_ms")
    l1 = _vals("L1_first_char_ms")
    l2 = _vals("L2_stable_ms")
    l5 = _vals("L5_mt_final_ms")
    r1r = sum(int(float(r.get("R1_rewritten") or 0)) for r in rows)
    r1c = sum(int(float(r.get("R1_compared") or 0)) for r in rows)
    mt_rows = [r for r in _read_jsonl(jsonl_path) if r.get("kind") == "mt"]
    ok_draft = sum(int(r.get("in_len") or 0) for r in mt_rows if r.get("ok") and r.get("draft"))
    ok_final = sum(int(r.get("in_len") or 0) for r in mt_rows if r.get("ok") and not r.get("draft"))
    fail_chars = sum(int(r.get("in_len") or 0) for r in mt_rows if not r.get("ok"))
    m = s.get("metrics", {}).get("L4_mt_first_ms", {})
    conditions = s.get("run_conditions")
    condition_id = s.get("condition_id")
    conditions_verified = (
        isinstance(conditions, dict) and bool(conditions)
        and condition_id == condition_fingerprint(conditions)
    )
    return {
        "file": summary_path.name,
        "provider": s.get("provider"),
        "mt": s.get("mt_provider"),
        "dir": f"{s.get('src')}>{s.get('dst')}",
        "clip": s.get("clip"),
        "clip_dur": s.get("clip_dur"),
        "rows": s.get("rows"),
        "clock_ok": bool(s.get("clock_ok")),
        "evidence_ok": bool(s.get("evidence_ok")),
        "closed_verified": "evidence_complete" in s,
        "closed_ok": s.get("evidence_complete") is True,
        "metric_version": s.get("metric_version") or "unknown",
        "clip_sha1": s.get("clip_sha1") or "",
        "run_conditions": conditions,
        "condition_id": condition_id,
        "conditions_verified": conditions_verified,
        # 运行条件：真实服务档 / 压力替身档 / 替身负载 / 草稿策略 / 回放模式
        "mt_stub": bool(s.get("mt_stub")),
        "stub_fast_ms": s.get("stub_fast_ms"),
        "stub_block": s.get("stub_block") or "",
        "no_draft": bool(s.get("no_draft")),
        "pacing": s.get("pacing") or "",
        # 实际负载与切段条件：预填条数、有效 VAD、冷暖
        "prefill_finals": int(s.get("prefill_finals") or 0),
        "vad_silence_ms": s.get("vad_silence_ms"),
        "cold_start": bool(s.get("cold_start")),
        "dropped_frames": s.get("dropped_frames"),
        "valid": (
            conditions_verified and bool(s.get("clip_sha1")) and bool(s.get("metric_version"))
            and s.get("clock_ok") is True and s.get("evidence_ok") is True
            and s.get("evidence_complete") is True and s.get("drain_ok") is True
            and s.get("dropped_frames") == 0
        ),
        "L4": l4,
        "L1": l1,
        "L2": l2,
        "L5": l5,
        "R1": [r1r, r1c],
        "L4_first": l4[:1],
        "L4_rest": l4[1:],
        "L4_eligible": m.get("eligible"),
        "L4_failed": m.get("failed"),
        "L4_p50": m.get("p50"),
        "L4_p95": m.get("p95"),
        "mt_jobs": len(mt_rows),
        "mt_drafts": sum(1 for r in mt_rows if r.get("draft")),
        "mt_finals": sum(1 for r in mt_rows if not r.get("draft")),
        "mt_fail": sum(1 for r in mt_rows if not r.get("ok")),
        "mt_slow": sum(1 for r in mt_rows if (r.get("call_ms") or 0) > 3000),
        "chars_ok_draft": ok_draft,
        "chars_ok_final": ok_final,
        "chars_fail": fail_chars,
        "errors": s.get("errors") or [],
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="阶段 5 复测按运行条件汇总")
    ap.add_argument("--dir", default=str(ROOT / "docs" / "quality" / "results_stage5_retest"))
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)

    root = Path(args.dir)
    rounds = [_round(p) for p in sorted(root.glob("*_summary.json"))]
    unclosed = [r for r in rounds if not r["closed_verified"]]
    if unclosed:
        print(f"跳过 {len(unclosed)} 轮：摘要未记录关账状态（旧格式，不能证明排空成功）")
    no_conditions = [r for r in rounds if r["closed_ok"] and not r["conditions_verified"]]
    if no_conditions:
        print(f"跳过 {len(no_conditions)} 轮：运行条件快照缺失或指纹不一致")
    by_cond: dict[tuple, list[dict]] = {}
    for r in rounds:
        if r["valid"]:
            key = (
                r["metric_version"], r["provider"], r["mt"], r["dir"],
                r["clip_sha1"], r["condition_id"],
            )
            by_cond.setdefault(key, []).append(r)

    pooled = {}
    for cond, rs in sorted(by_cond.items(), key=lambda kv: str(kv[0])):
        label = "/".join(str(x or "") for x in cond)
        l1 = _pool([r["L1"] for r in rs])
        l4 = _pool([r["L4"] for r in rs])
        l5 = _pool([r["L5"] for r in rs])
        rest = _pool([r["L4_rest"] for r in rs])
        pooled[label] = {
            "metric_version": cond[0], "provider": cond[1], "mt": cond[2],
            "dir": cond[3], "clip": cond[4],
            "condition_id": cond[5], "run_conditions": rs[0]["run_conditions"],
            **{k: rs[0][k] for k in (
                "mt_stub", "stub_fast_ms", "stub_block", "no_draft", "pacing",
                "prefill_finals", "vad_silence_ms", "cold_start",
            )},
            "rounds": len(rs),
            "l1": l1, "l4": l4, "l5": l5, "rest": rest,
            "l1_n": l1["n"],
            "l1_p50": l1["p50"],
            "l1_p95": l1["p95"],
            "l1_p95_usable": l1["p95_usable"],
            "l1_rounds": l1["rounds"],
            "l2_n": sum(len(r["L2"]) for r in rs),
            "l2_p50": _pct([v for r in rs for v in r["L2"]], 50),
            "l5_n": l5["n"],
            "l5_p50": l5["p50"],
            "l5_p95": l5["p95"],
            "l5_p95_usable": l5["p95_usable"],
            "l5_rounds": l5["rounds"],
            "l4_n": l4["n"],
            "l4_p50": l4["p50"],
            "l4_p95": l4["p95"],
            "l4_p95_usable": l4["p95_usable"],
            "l4_rounds": l4["rounds"],
            "p95_note": l4["note"],
            "rest_n": rest["n"],
            "rest_p50": rest["p50"],
            "rest_p95": rest["p95"],
            "rest_p95_usable": rest["p95_usable"],
            "rest_rounds": rest["rounds"],
            "rest_p95_note": rest["note"],
            "first_n": sum(len(r["L4_first"]) for r in rs),
            "first_values": [round(v, 1) for r in rs for v in r["L4_first"]],
            "r1": [sum(r["R1"][0] for r in rs), sum(r["R1"][1] for r in rs)],
            "chars_ok": sum(r["chars_ok_draft"] + r["chars_ok_final"] for r in rs),
            "chars_fail": sum(r["chars_fail"] for r in rs),
            "mt_jobs": sum(r["mt_jobs"] for r in rs),
            "mt_fail": sum(r["mt_fail"] for r in rs),
            "mt_slow": sum(r["mt_slow"] for r in rs),
        }

    out = {"rounds": rounds, "pooled": pooled}
    path = Path(args.out) if args.out else root / "retest_pool.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"{'file':<58}{'dir':<6}{'valid':<6}{'L4n':>4}{'elig':>5}{'fail':>5}{'P50':>8}{'P95':>9}{'chars':>8}")
    for r in rounds:
        print(f"{r['file'][:56]:<58}{r['dir']:<6}{str(r['valid']):<6}{len(r['L4']):>4}"
              f"{str(r['L4_eligible']):>5}{str(r['L4_failed']):>5}{str(r['L4_p50']):>8}"
              f"{str(r['L4_p95']):>9}{r['chars_ok_draft'] + r['chars_ok_final']:>8}")
    print("\n== 合并 ==")
    for label, p in pooled.items():
        print(f"{label}: rounds={p['rounds']} | "
              f"L1 n={p['l1_n']}/{p['l1_rounds']}轮 P50={p['l1_p50']} P95={p['l1_p95']} | "
              f"L4 n={p['l4_n']}/{p['l4_rounds']}轮 P50={p['l4_p50']} P95={p['l4_p95']}"
              f" ({p['p95_note'] or 'ok'}) | "
              f"L5 P50={p['l5_p50']} | R1={p['r1'][0]}/{p['r1'][1]} | "
              f"rest n={p['rest_n']} P95={p['rest_p95']} ({p['rest_p95_note'] or 'ok'}) | first={p['first_values']}")
    print(f"\n输出 {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
