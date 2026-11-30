"""阶段 5 · 把端到端摘要与逐行 CSV 汇总成一张可比表（只读）。

输出：`docs/quality/results_stage5/stage5_rows.json` + 控制台表。
不重跑、不修改任何配置。
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "docs" / "quality" / "results_stage5"


def _f(v):
    return None if v is None else round(float(v), 1)


def _clip_dur(summary_path: Path, summary: dict) -> tuple[float | None, str]:
    """会话记录里的真实音频时长（秒）。

    以前按文件名猜 120/110，把 TTS 复测的 100.56s 算成 110s，行/分从 10.7 变 9.8。
    先读 summary（未来 bench 会写 clip_dur），再读同名 JSONL 的 session 记录。
    """
    if summary.get("clip_dur"):
        return float(summary["clip_dur"]), "summary"
    jp = summary_path.with_name(summary_path.name.replace("_summary.json", ".jsonl"))
    if jp.exists():
        for line in jp.read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("kind") == "session" and rec.get("clip_dur"):
                return float(rec["clip_dur"]), "session"
    return None, "missing"


def main() -> int:
    rows = []
    for sp in sorted(SRC.glob("*_summary.json")):
        d = json.loads(sp.read_text(encoding="utf-8"))
        if "metrics" not in d:
            continue
        m = d["metrics"]
        mt = d.get("mt") or {}
        clip = d.get("clip", "")
        csv_path = sp.with_name(sp.name.replace("_summary.json", ".csv"))
        src_lens = []
        if csv_path.exists():
            with csv_path.open(encoding="utf-8-sig") as fh:
                for r in csv.DictReader(fh):
                    try:
                        src_lens.append(int(float(r.get("src_len") or 0)))
                    except ValueError:
                        pass
        dur, dur_src = _clip_dur(sp, d)
        rows.append({
            "file": sp.name,
            "provider": d.get("provider"),
            "dir": f"{d.get('src')}>{d.get('dst')}",
            "clip": clip,
            "clip_kind": "tts" if "stage5_tts" in sp.name or "ttsen" in sp.name else "real",
            "clip_dur_s": round(dur, 2) if dur else None,
            "clip_dur_source": dur_src,
            "rows": d.get("rows"),
            "rows_per_min": round((d.get("rows") or 0) / (dur / 60), 1) if dur else None,
            "avg_src_chars": round(sum(src_lens) / len(src_lens), 1) if src_lens else None,
            "max_src_chars": max(src_lens) if src_lens else None,
            "L1_p50": _f((m.get("L1_first_char_ms") or {}).get("p50")),
            "L1_p95": _f((m.get("L1_first_char_ms") or {}).get("p95")),
            "L1_n": (m.get("L1_first_char_ms") or {}).get("n"),
            "L2_p50": _f((m.get("L2_stable_ms") or {}).get("p50")),
            "L3_p50": _f((m.get("L3_final_ms") or {}).get("p50")),
            "L4_p50": _f((m.get("L4_mt_first_ms") or {}).get("p50")),
            "L4_p95": _f((m.get("L4_mt_first_ms") or {}).get("p95")),
            "L4_n": (m.get("L4_mt_first_ms") or {}).get("n"),
            "L4_eligible": (m.get("L4_mt_first_ms") or {}).get("eligible"),
            "L4_failed": (m.get("L4_mt_first_ms") or {}).get("failed"),
            "L5_p50": _f((m.get("L5_mt_final_ms") or {}).get("p50")),
            "L5_p95": _f((m.get("L5_mt_final_ms") or {}).get("p95")),
            "R1": f"{(m.get('R1_prefix_stable') or {}).get('rewritten')}/{(m.get('R1_prefix_stable') or {}).get('compared')}",
            "mt_jobs": mt.get("jobs"),
            "mt_drafts": mt.get("drafts"),
            "mt_errors": mt.get("errors"),
            "mt_wait_p95": mt.get("wait_p95"),
            "mt_call_p95": mt.get("call_p95"),
            "errors": len(d.get("errors") or []),
            "evidence_ok": d.get("evidence_ok"),
            "note": (
                "网络故障轮，不作排名"
                if ((mt.get("errors") or 0) >= 3
                    or ((m.get("L4_mt_first_ms") or {}).get("p50") or 0) > 15000)
                else ""
            ),
        })
    out = SRC / "stage5_rows.json"
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{'provider':<18}{'dir':<7}{'rows':>5}{'/min':>6}{'avg':>6}{'L1':>8}{'L4':>8}{'L5':>8}{'R1':>10}{'jobs':>6}")
    for r in rows:
        print(
            f"{r['provider']:<18}{r['dir']:<7}{r['rows']:>5}{r['rows_per_min']:>6}"
            f"{r['avg_src_chars']:>6}{str(r['L1_p50']):>8}{str(r['L4_p50']):>8}"
            f"{str(r['L5_p50']):>8}{r['R1']:>10}{str(r['mt_jobs']):>6}"
        )
    print(f"\n输出 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
