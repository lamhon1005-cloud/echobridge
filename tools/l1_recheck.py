"""离线重算 Gate 0 的 L1：按真实 `meta.seg` 判单段，并冻结尾窗口。

用法：
    python tools/l1_recheck.py <xxx.jsonl> <xxx_rows.csv> [<xxx_pending.csv>] --window 0-75

只读现有产物，不调用任何供应商。判据与 `tools/bench_e2e.py` 保持一致：
- 单段有效：只涉及一个音频段，且**每条** partial / final 的段号都存在且相同；
  缺段号记 `unknown`，不进主样本（可用同轮同 `(row, rev)` 的**定稿** MT 记录补证）；
- 补证：逐条补齐所有缺段号的 final；只接受同轮、同 `(row, rev)`、`draft is False`
  的定稿 MT 记录，且该键下段号唯一（多个不同段号 = 歧义，不补）；
- 三态：已确认跨段（出现 ≥2 个段号）记 `cross`，其余仍缺段号的记 `unknown`；
- 主统计窗：按行 `a_on` 落在窗口内（**显式判 `None`**，0.0s 也算）；
- 覆盖：主窗内入样行的开口必须落在 `queued_finals>=8` 的**原始采样端点**区间；
  `a_on` 同样显式判 `None`，0.0s 不该被 `or -1` 当成缺值；
- 满队轮只有在 `win_coverage_ok is True` 时才纳入（`None`/`False` 都不算）。
- 跨段行仍进 `all`，不删。
"""

from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
from pathlib import Path

import numpy as np

# 与现场路径共用同一份覆盖判定（原始采样端点 / 显式 None / 严格纳入）。
# 作为脚本直接跑时 tools/ 已在 sys.path；被 importlib 按绝对路径加载时补一次。
try:
    from l1_common import FULL_FINALS, MTQ_CAP, coverage_verdict, seg_state, spans_of
except ImportError:  # pragma: no cover - 仅测试用动态加载时走这里
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from l1_common import FULL_FINALS, MTQ_CAP, coverage_verdict, seg_state, spans_of

#: 一轮 JSONL 里没有 `kind=session` 时的默认轮次；rows.csv 没有 round 列时也用它。
DEFAULT_ROUND = 1


def _pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    return round(float(np.percentile(values, q, method="linear")), 1)


def _p50(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def load_events(
    jsonl: Path,
) -> tuple[dict[tuple[int, int], dict], dict[tuple[int, int, int], set[int]]]:
    """返回 ((round,row)->段号序列, (round,row,rev)->非草稿定稿 MT 段号集合)。

    - 轮次来自 `kind=session` 的 `round`，一条 JSONL 可以串多轮；每个记录归属
      它前面最近的那条 session。补证**不跨轮**。
    - 补证表只收 `kind=mt` 且 `draft is False` 的记录：`kind=event, ev=mt`
      是译文展示事件（没有 seg），草稿 MT 记录也不能拿来给 final 定段号。
    - 同一 `(round,row,rev)` 出现多个不同段号时保留集合，由 `corroborate`
      判「段号必须唯一」；不在这里挑一个。
    """
    segs: dict[tuple[int, int], dict] = {}
    mt_segs: dict[tuple[int, int, int], set[int]] = {}
    round_no = DEFAULT_ROUND
    for line in jsonl.open(encoding="utf-8"):
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = rec.get("kind")
        if kind == "session":
            if isinstance(rec.get("round"), int):
                round_no = rec["round"]
            continue
        row = rec.get("row")
        if row is None:
            continue
        row = int(row)
        if kind == "mt":
            # 只接受明确标记为「非草稿」的定稿 MT 记录；缺省 draft 也不采信。
            if rec.get("draft") is not False:
                continue
            rev, seg = rec.get("rev"), rec.get("seg")
            if isinstance(rev, int) and isinstance(seg, int):
                mt_segs.setdefault((round_no, row, rev), set()).add(seg)
            continue
        if kind != "event":
            continue
        item = segs.setdefault((round_no, row), {"psegs": [], "fsegs": [], "frevs": []})
        seg = rec.get("seg") if isinstance(rec.get("seg"), int) else None
        if rec.get("ev") == "partial":
            item["psegs"].append(seg)
        elif rec.get("ev") == "final":
            item["fsegs"].append(seg)
            rev = rec.get("rev")
            item["frevs"].append(rev if isinstance(rev, int) else None)
    return segs, mt_segs


def corroborate(
    fsegs: list, frevs: list, round_no: int, row: int, mt_segs: dict
) -> tuple[int, int]:
    """逐条补齐缺段号的 final，返回 (补齐条数, 仍缺条数)。

    只接受同轮、同 `(row, rev)` 的非草稿定稿 MT 记录，且该键下段号唯一。
    同一行发了多次定稿时逐条各查各的 rev，不能只补首条。
    """
    fixed = 0
    for i, seg in enumerate(fsegs):
        if seg is not None:
            continue
        rev = frevs[i] if i < len(frevs) else None
        if rev is None:
            continue
        candidates = mt_segs.get((round_no, row, rev), set())
        if len(candidates) == 1:
            fsegs[i] = next(iter(candidates))
            fixed += 1
    return fixed, sum(1 for s in fsegs if s is None)


def load_rows(csv_path: Path) -> list[dict]:
    out = []
    for r in csv.DictReader(csv_path.open(encoding="utf-8-sig")):
        try:
            row = int(r["row"])
        except (KeyError, ValueError):
            continue
        a_on = r.get("a_on")
        l1 = r.get("L1_first_char_ms")
        out.append(
            {
                "row": row,
                "round": int(r["round"]) if r.get("round") else DEFAULT_ROUND,
                # 显式判空字符串，不要把 "0" / "0.0" 当缺值。
                "a_on": float(a_on) if a_on not in (None, "") else None,
                "L1": float(l1) if l1 not in (None, "") else None,
                "born_by": r.get("born_by") or "",
                "segments": int(r["segments"]) if r.get("segments") else 0,
            }
        )
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("jsonl", type=Path)
    ap.add_argument("rows_csv", type=Path)
    ap.add_argument("pending_csv", type=Path, nargs="?")
    ap.add_argument("--window", default="0-75")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args(argv)

    lo, hi = (float(x) for x in args.window.split("-", 1))
    segs, mt_segs = load_events(args.jsonl)
    rows = load_rows(args.rows_csv)

    all_l1, single, win, cross, unknown, born_final = [], [], [], 0, 0, 0
    corroborated_rows, corroborated_finals, unresolved_finals = 0, 0, 0
    detail = []
    for r in rows:
        if r["born_by"] == "final":
            born_final += 1
        if r["L1"] is None:
            continue
        info = segs.get((r["round"], r["row"]), {"psegs": [], "fsegs": [], "frevs": []})
        psegs, fsegs = list(info["psegs"]), list(info["fsegs"])
        fixed, missing = corroborate(fsegs, info["frevs"], r["round"], r["row"], mt_segs)
        corroborated_finals += fixed
        unresolved_finals += missing
        if fixed:
            corroborated_rows += 1

        state = seg_state(psegs, fsegs)
        if state == "cross":
            cross += 1
        elif state == "unknown":
            unknown += 1

        all_l1.append(r["L1"])
        in_win = r["a_on"] is not None and lo <= r["a_on"] <= hi
        if state == "single":
            single.append(r["L1"])
            if in_win:
                win.append(r["L1"])
        detail.append(
            {
                "row": r["row"],
                "round": r["round"],
                "a_on": r["a_on"],
                "L1": r["L1"],
                "psegs": psegs,
                "fsegs": fsegs,
                "clocks": r["segments"],
                "state": state,
                "in_window": in_win,
            }
        )

    result = {
        "jsonl": args.jsonl.name,
        "rows_csv": args.rows_csv.name,
        "window": [lo, hi],
        "l1_all_n": len(all_l1),
        "l1_all_p50": _p50(all_l1),
        "l1_single_n": len(single),
        "l1_single_p50": _p50(single),
        "l1_single_p95": _pct(single, 95),
        "l1_win_n": len(win),
        "l1_win_p50": _p50(win),
        "l1_cross_seg_rows": cross,
        "l1_unknown_seg_rows": unknown,
        "seg_corroborated_rows": corroborated_rows,
        "seg_corroborated_finals": corroborated_finals,
        "seg_unresolved_finals": unresolved_finals,
        "born_by_final": born_final,
        "rows": detail,
    }

    if args.pending_csv and args.pending_csv.exists():
        samples = []
        for r in csv.DictReader(args.pending_csv.open(encoding="utf-8")):
            samples.append({k: float(v) for k, v in r.items()})
        fins = spans_of(samples, lambda s: s["queued_finals"] >= FULL_FINALS)
        full = spans_of(samples, lambda s: s["mtq"] >= MTQ_CAP)
        in_win_rows = [d for d in detail if d["in_window"] and d["state"] == "single"]
        verdict = coverage_verdict((d["a_on"] for d in in_win_rows), fins)
        result["pending"] = {
            "mtq_peak": max(s["mtq"] for s in samples),
            "queued_finals_peak": max(s["queued_finals"] for s in samples),
            # 展示值取整，判定用 `*_raw` 的原始采样端点。
            "pending_saturated_spans": [[round(a, 1), round(b, 1)] for a, b in fins],
            "pending_saturated_spans_raw": fins,
            "pending_saturated_s": round(sum(b - a for a, b in fins), 1),
            "mtq_full_spans": [[round(a, 1), round(b, 1)] for a, b in full],
            "mtq_full_spans_raw": full,
            "mtq_full_s": round(sum(b - a for a, b in full), 1),
            **verdict,
        }

    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        args.out.write_text(text, encoding="utf-8", newline="\n")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
