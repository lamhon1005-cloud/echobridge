"""撤行在基准口径里的处理：L3 分母剔除、单列计数、现场与离线同判据。

验收口径（A 的第十一轮要求）：
* 一条有效真定稿 + 一条已撤占位 → `L3 eligible=1 / valid=1 / missing=0`，撤行 1；
* 再加一条应交付但尚未定稿的未撤占位 → `eligible=2 / valid=1 / missing=1`；
* 现场 `bench_e2e.analyze/summarize` 与离线 `rescore` 必须给出同一组数。
"""

from __future__ import annotations

import csv
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

T0 = 1000.0
Z = 2000.0          # 合成钟原点（绝对帧时钟）
WALL = 1000.0       # `feed_done.wall − t` = 日志的时间原点


def _bench_mod():
    spec = importlib.util.spec_from_file_location(
        "bench_e2e_for_retract", ROOT / "tools" / "bench_e2e.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ------------------------------------------------------------------ 现场
def _live(open_placeholder: bool):
    mod = _bench_mod()
    from echobridge import bench
    from echobridge.events import Event

    old_t0, was_enabled = bench._t0, bench.ENABLED
    bench._t0 = T0
    bench.ENABLED = True
    bench.clock.clear()
    try:
        for i in range(0, 11):
            bench.clock.add(float(i), float(i))

        col = mod.Collector()
        # 行 1：有效真定稿（L3 = 2.4 − 2.2 = 200ms）
        col.clocks[1] = [(2.0, 2.2)]
        col(Event("final", 1, "阀门保持开启。", t=T0 + 2.4,
                  meta={"seg": 1, "rev": 1, "dur_s": 1.9}))
        # 行 2：占位后被撤（不进 L3 分母），但画过一版，仍计入显示变更
        col.clocks[2] = [(3.0, 3.2)]
        col(Event("final", 2, "仅当警报解除。", t=T0 + 3.0,
                  meta={"seg": 2, "rev": 1, "placeholder": True, "dur_s": 1.0}))
        col.paints[2] = {
            ("src", 1): {
                "which": "src", "v": 1, "vid": 1, "op": "append", "t": 3.05,
                "h": bench.digest("仅当警报解除。"),
            }
        }
        col(Event("retract", 2, "", t=T0 + 3.6,
                  meta={"seg": 2, "reason": "phantom_preview"}))
        if open_placeholder:
            # 行 3：应交付、还没定稿、也没有撤行 → 留在分母里记缺测
            col.clocks[3] = [(4.0, 4.2)]
            col(Event("final", 3, "请立即撤离现场。", t=T0 + 4.0,
                      meta={"seg": 3, "rev": 1, "placeholder": True, "dur_s": 1.0}))

        rows = mod.analyze(col, 1, True, frame_zero=0.0)
        summary = mod.summarize(rows, True, "", col, 0, 0.0, rounds=1)
    finally:
        bench._t0 = old_t0
        bench.ENABLED = was_enabled
        bench.clock.clear()
    return col, rows, summary


def test_retract_excluded_from_l3_and_counted_separately():
    col, _rows, summary = _live(open_placeholder=False)
    assert summary["coverage"]["L3_final_ms"] == {
        "eligible": 1, "valid": 1, "missing": 0,
    }, summary["coverage"]["L3_final_ms"]
    assert summary["rows_retracted"] == 1
    assert summary["retract"]["n"] == 1
    assert summary["retract"]["events"] == 1
    assert summary["retract"]["by_reason"] == {"phantom_preview": 1}
    # 撤行确实画过：按绘制证据计入显示变更，不从 display 里扣
    assert summary["retract"]["drawn"] == 1
    assert summary["display"]["src"]["appends"] == 1


def test_open_placeholder_stays_in_denominator_as_missing():
    _col, _rows, summary = _live(open_placeholder=True)
    assert summary["coverage"]["L3_final_ms"] == {
        "eligible": 2, "valid": 1, "missing": 1,
    }, summary["coverage"]["L3_final_ms"]
    assert summary["rows_retracted"] == 1


# ------------------------------------------------------------------ 离线
def _write_log(tmp: Path, *, open_placeholder: bool) -> Path:
    recs = [
        {"kind": "session", "t": 0.0, "clip": "retract-case"},
        {
            "kind": "feed_done", "t": 0.0, "wall": WALL,
            "frame_clock": Z, "frame_zero": Z, "audio_end": 5.0,
        },
        {"kind": "clock_map", "every": 1, "samples": [[i, i] for i in range(0, 11)]},
        # 行 1：有效真定稿（t=2.4，句尾 2.2 → L3 200ms）
        {"kind": "event", "ev": "final", "row": 1, "t": 2.4, "n": 7, "ph": False, "rev": 1},
        # 行 2：占位后被撤
        {"kind": "event", "ev": "final", "row": 2, "t": 3.0, "n": 7, "ph": True, "rev": 1},
        {"kind": "event", "ev": "retract", "row": 2, "seg": 2, "t": 3.6,
         "reason": "phantom_preview"},
        # 行 3（可选）：未定稿、未撤的占位
        *(
            [{"kind": "event", "ev": "final", "row": 3, "t": 4.0, "n": 7, "ph": True, "rev": 1}]
            if open_placeholder else []
        ),
        {"kind": "seg_clock", "row": 1, "t_onset": Z + 2.0, "t_end": Z + 2.2},
        {"kind": "seg_clock", "row": 2, "t_onset": Z + 3.0, "t_end": Z + 3.2},
        *(
            [{"kind": "seg_clock", "row": 3, "t_onset": Z + 4.0, "t_end": Z + 4.2}]
            if open_placeholder else []
        ),
    ]
    jsonl = tmp / "case.jsonl"
    jsonl.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n",
        encoding="utf-8",
    )

    rows = [
        {"row": 1, "born_by": "partial", "n_partial": 1, "R1_prefix_stable": "",
         "a_on": 2.0, "n_final_mt": 0, "n_draft_mt": 0},
        {"row": 2, "born_by": "partial", "n_partial": 1, "R1_prefix_stable": "",
         "a_on": 3.0, "n_final_mt": 0, "n_draft_mt": 0},
    ]
    if open_placeholder:
        rows.append(
            {"row": 3, "born_by": "partial", "n_partial": 1, "R1_prefix_stable": "",
             "a_on": 4.0, "n_final_mt": 0, "n_draft_mt": 0}
        )
    with (tmp / "case.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "row", "born_by", "n_partial", "R1_prefix_stable",
                "a_on", "n_final_mt", "n_draft_mt",
            ],
        )
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return jsonl


def _l3(summary: dict) -> dict:
    """把现场（coverage + rows_retracted）与离线（summary["L3"]）归一成同一组数。"""
    if "L3" in summary:
        m = summary["L3"]
        return {
            "eligible": m["eligible"], "valid": m["valid"],
            "missing": m["missing"], "retracted": m.get("retracted", 0),
        }
    c = summary["coverage"]["L3_final_ms"]
    return {
        "eligible": c["eligible"], "valid": c["valid"],
        "missing": c["missing"], "retracted": summary.get("rows_retracted", 0),
    }


def test_offline_rescore_matches_live_retract_predicate(tmp_path):
    import rescore

    for open_placeholder in (False, True):
        tmp = tmp_path / ("open" if open_placeholder else "closed")
        tmp.mkdir()
        live_summary = _live(open_placeholder=open_placeholder)[2]
        jsonl = _write_log(tmp, open_placeholder=open_placeholder)
        rows, offline = rescore.rescore(jsonl)

        assert _l3(offline) == _l3(live_summary), (
            open_placeholder, _l3(offline), _l3(live_summary)
        )
        # 撤行那一行：离线也不进 L3，且 L3 值清空
        row2 = next(r for r in rows if int(r["row"]) == 2)
        assert row2["retracted"] is True
        assert row2["L3_eligible"] is False
        assert row2["L3_final_ms"] == ""
        # 有效行离线重算值 = 现场值（200ms）
        row1 = next(r for r in rows if int(r["row"]) == 1)
        assert float(row1["L3_final_ms"]) == 200.0


# ------------------------------------------------ 同一次产物：撤行 + 绘制去重
def _live_display_case():
    """1 条有效定稿 + 2 条已撤占位（一条画过并重绘、一条未画）+ 1 条未撤占位。"""
    mod = _bench_mod()
    from echobridge import bench
    from echobridge.events import Event

    old_t0, was_enabled = bench._t0, bench.ENABLED
    bench._t0 = T0
    bench.ENABLED = True
    bench.clock.clear()
    try:
        for i in range(0, 11):
            bench.clock.add(float(i), float(i))
        col = mod.Collector()

        def _final(row, t, ph):
            col.clocks[row] = [(t - 0.2, t)]
            col(Event("final", row, "x" * 7, t=T0 + t,
                      meta={"seg": row, "rev": 1, "placeholder": ph, "dur_s": 1.0}))

        _final(1, 2.4, False)
        _final(2, 3.0, True)
        _final(3, 4.0, True)
        _final(4, 5.0, True)          # 未撤、未定稿：留在 L3 分母里记缺测
        col(Event("retract", 2, "", t=T0 + 3.6, meta={"seg": 2, "reason": "phantom_preview"}))
        col(Event("retract", 3, "", t=T0 + 4.6, meta={"seg": 3, "reason": "phantom_preview"}))

        # 行 2 画过一次 append；再注入一次同 (which, v) 的重绘，去重后仍是一次
        paint = {
            "kind": "paint", "row": 2, "which": "src", "v": 1, "vid": 1,
            "op": "append", "t": 3.05, "h": bench.digest("x" * 7),
        }
        mod._route(dict(paint), col)
        mod._route({**paint, "t": 3.90}, col)
        assert len(col.paints[2]) == 1, "现场按 (which, v) 去重，只留最早一次"

        rows = mod.analyze(col, 1, True, frame_zero=0.0)
        summary = mod.summarize(rows, True, "", col, 0, 0.0, rounds=1)
    finally:
        bench._t0 = old_t0
        bench.ENABLED = was_enabled
        bench.clock.clear()
    return mod, col, rows, summary


def _write_display_log(tmp: Path, rows: list[dict]) -> Path:
    from echobridge import bench

    recs = [
        {"kind": "session", "t": 0.0, "clip": "display-case"},
        {"kind": "feed_done", "t": 0.0, "wall": WALL,
         "frame_clock": Z, "frame_zero": Z, "audio_end": 6.0},
        {"kind": "clock_map", "every": 1, "samples": [[i, i] for i in range(0, 11)]},
        {"kind": "event", "ev": "final", "row": 1, "t": 2.4, "n": 7, "ph": False, "rev": 1},
        {"kind": "event", "ev": "final", "row": 2, "t": 3.0, "n": 7, "ph": True, "rev": 1},
        {"kind": "event", "ev": "retract", "row": 2, "seg": 2, "t": 3.6,
         "reason": "phantom_preview"},
        {"kind": "event", "ev": "final", "row": 3, "t": 4.0, "n": 7, "ph": True, "rev": 1},
        {"kind": "event", "ev": "retract", "row": 3, "seg": 3, "t": 4.6,
         "reason": "phantom_preview"},
        {"kind": "event", "ev": "final", "row": 4, "t": 5.0, "n": 7, "ph": True, "rev": 1},
        # 同版本重绘两条：离线也要按 (which, v) 去重
        {"kind": "paint", "row": 2, "which": "src", "v": 1, "vid": 1,
         "op": "append", "t": 3.05, "h": bench.digest("x" * 7)},
        {"kind": "paint", "row": 2, "which": "src", "v": 1, "vid": 1,
         "op": "append", "t": 3.90, "h": bench.digest("x" * 7)},
        {"kind": "seg_clock", "row": 1, "t_onset": Z + 2.2, "t_end": Z + 2.4},
        {"kind": "seg_clock", "row": 2, "t_onset": Z + 2.8, "t_end": Z + 3.0},
        {"kind": "seg_clock", "row": 3, "t_onset": Z + 3.8, "t_end": Z + 4.0},
        {"kind": "seg_clock", "row": 4, "t_onset": Z + 4.8, "t_end": Z + 5.0},
    ]
    jsonl = tmp / "display.jsonl"
    jsonl.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n",
        encoding="utf-8",
    )
    with (tmp / "display.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "row", "born_by", "n_partial", "R1_prefix_stable",
                "a_on", "n_final_mt", "n_draft_mt",
            ],
        )
        w.writeheader()
        for r in sorted(rows, key=lambda x: int(x["row"])):
            w.writerow(
                {
                    "row": r["row"], "born_by": r.get("born_by") or "",
                    "n_partial": r.get("n_partial") or 0,
                    "R1_prefix_stable": "", "a_on": r.get("a_on") or "",
                    "n_final_mt": 0, "n_draft_mt": 0,
                }
            )
    return jsonl


def test_offline_retract_and_display_match_live_from_same_artifacts(tmp_path):
    """同一份现场产物：撤行、绘制去重、显示变更、L3 分母两端逐字段一致。"""
    import rescore

    _mod, _col, live_rows, live = _live_display_case()
    assert _l3(live) == {
        "eligible": 2, "valid": 1, "missing": 1, "retracted": 2,
    }
    assert live["retract"] == {
        "n": 2, "events": 2, "drawn": 1,
        "by_reason": {"phantom_preview": 2},
    }
    assert live["display"]["src"]["appends"] == 1
    assert live["display"]["src"]["compared"] == 0

    jsonl = _write_display_log(tmp_path, live_rows)
    off_rows, offline = rescore.rescore(jsonl)

    # L3 分母与撤行：逐项相同
    assert _l3(offline) == _l3(live)
    for key in ("n", "events", "drawn"):
        assert offline["retract"][key] == live["retract"][key], key
    assert offline["retract"]["by_reason"] == live["retract"]["by_reason"]

    # 显示变更：同一次重绘被去重，两端整块相同
    assert offline["display"] == live["display"]
    assert offline["display"]["src"]["appends"] == 1

    # 缺绘制证据的行：两端都标缺测；画过的撤行保留显示统计
    live_by_row = {int(r["row"]): r for r in live_rows}
    off_by_row = {int(r["row"]): r for r in off_rows}
    for row in (1, 2, 3, 4):
        assert bool(off_by_row[row]["display_missing"]) == bool(
            live_by_row[row]["display_missing"]
        ), row
    assert off_by_row[2]["display_missing"] is False
    assert off_by_row[2]["display_src_appends"] == 1
    assert off_by_row[3]["display_missing"] is True
    assert offline["rows_display_missing"] == live["rows_display_missing"]
