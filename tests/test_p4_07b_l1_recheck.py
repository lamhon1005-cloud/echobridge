"""P4-07-B 第五轮：离线复算工具 `tools/l1_recheck.py` 的定向回归。

锁定 A 复审维持后仍要求修正的三条口径：
1. MT 补证逐条补齐所有缺段号 final，只接受同轮 / 同 `(row, rev)` /
   `draft is False` 的定稿记录，且该键下段号唯一；
2. 已确认跨段记 `cross`，其余仍缺段号记 `unknown`；
3. 逐行覆盖用原始采样端点 + 显式 `None`（0.0s 可入样，0.42s 早于 0.44s 失败），
   满队轮只有 `win_coverage_ok is True` 才纳入。
"""

from __future__ import annotations

import csv
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))


def _mod(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    assert spec is not None and spec.loader is not None
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.fixture(scope="module")
def rec():
    return _mod("l1_recheck_for_b", "tools/l1_recheck.py")


@pytest.fixture(scope="module")
def common():
    return _mod("l1_common_for_b", "tools/l1_common.py")


def _event(**kw) -> dict:
    return {"kind": "event", **kw}


def _mt(row: int, rev: int, seg: int, *, draft: bool = False, **kw) -> dict:
    return {"kind": "mt", "row": row, "rev": rev, "seg": seg, "draft": draft, **kw}


def _write_jsonl(path: Path, records: list[dict]) -> Path:
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return path


def _write_rows(path: Path, rows: list[dict]) -> Path:
    cols = ["row", "round", "a_on", "L1_first_char_ms", "born_by", "segments"]
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})
    return path


def _row(row: int = 1, **kw) -> dict:
    base = {
        "row": row, "round": 1, "a_on": 10.0, "L1_first_char_ms": 500.0,
        "born_by": "partial", "segments": 1,
    }
    base.update(kw)
    return base


def _pending(path: Path, samples: list[dict]) -> Path:
    cols = ["audio_pos", "mtq", "queued_finals"]
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for s in samples:
            w.writerow({c: s.get(c, 0) for c in cols})
    return path


def _run(rec, tmp_path, records, rows, samples=None) -> dict:
    out = tmp_path / "out.json"
    argv = [
        str(_write_jsonl(tmp_path / "e.jsonl", records)),
        str(_write_rows(tmp_path / "r.csv", rows)),
    ]
    if samples is not None:
        argv.append(str(_pending(tmp_path / "p.csv", samples)))
    argv += ["--window", "0-75", "--out", str(out)]
    assert rec.main(argv) == 0
    return json.loads(out.read_text(encoding="utf-8"))


# ------------------------------------------------------------------ 补证
def test_load_events_keeps_only_non_draft_final_mt(rec, tmp_path) -> None:
    """草稿 MT 记录、译文展示事件都不进补证表。"""
    recs = [
        {"kind": "session", "round": 1},
        _mt(1, 1, 7, draft=True),          # 草稿，排除
        _mt(1, 1, 8),                      # 定稿，保留
        _event(ev="mt", row=1, rev=1, seg=9),   # 译文展示事件，排除
        _event(ev="partial", row=1, seg=8),
    ]
    _segs, mt = rec.load_events(_write_jsonl(tmp_path / "e.jsonl", recs))
    assert mt == {(1, 1, 1): {8}}


def test_load_events_groups_by_session_round(rec, tmp_path) -> None:
    """一条 JSONL 串多轮时，记录归属最近一条 session，不跨轮混键。"""
    recs = [
        {"kind": "session", "round": 1}, _mt(1, 1, 7),
        {"kind": "session", "round": 2}, _mt(1, 1, 9),
    ]
    _segs, mt = rec.load_events(_write_jsonl(tmp_path / "e.jsonl", recs))
    assert mt == {(1, 1, 1): {7}, (2, 1, 1): {9}}


def test_corroborate_fills_every_final_not_only_first(rec, tmp_path) -> None:
    """同一行两条 final 各按自己的 rev 补证，逐条补齐。"""
    recs = [
        {"kind": "session", "round": 1},
        _event(ev="partial", row=1, seg=7),
        _event(ev="final", row=1, rev=1),
        _event(ev="final", row=1, rev=2),
        _mt(1, 1, 7), _mt(1, 2, 7),
    ]
    out = _run(rec, tmp_path, recs, [_row(segments=2)])
    assert out["seg_corroborated_finals"] == 2
    assert out["seg_corroborated_rows"] == 1
    assert out["rows"][0]["fsegs"] == [7, 7]
    assert out["rows"][0]["state"] == "single"
    assert out["l1_single_n"] == 1 and out["l1_unknown_seg_rows"] == 0


def test_draft_only_corroboration_leaves_unknown(rec, tmp_path) -> None:
    """只有草稿记录能给段号 -> 不采信，仍缺段号记 unknown。"""
    recs = [
        {"kind": "session", "round": 1},
        _event(ev="partial", row=1, seg=7),
        _event(ev="final", row=1, rev=1),
        _mt(1, 1, 7, draft=True),
    ]
    out = _run(rec, tmp_path, recs, [_row()])
    assert out["seg_corroborated_finals"] == 0
    assert out["seg_unresolved_finals"] == 1
    assert out["rows"][0]["state"] == "unknown"
    assert out["l1_single_n"] == 0 and out["l1_unknown_seg_rows"] == 1


def test_ambiguous_seg_is_not_corroboration(rec, tmp_path) -> None:
    """同键下出现两个不同段号 -> 歧义，不补证。"""
    recs = [
        {"kind": "session", "round": 1},
        _event(ev="partial", row=1, seg=7),
        _event(ev="final", row=1, rev=1),
        _mt(1, 1, 7), _mt(1, 1, 8),
    ]
    out = _run(rec, tmp_path, recs, [_row()])
    assert out["seg_corroborated_finals"] == 0
    assert out["rows"][0]["state"] == "unknown"


def test_cross_round_corroboration_is_rejected(rec, tmp_path) -> None:
    """rows.csv 的轮次对不上 MT 记录所在轮 -> 不补证。"""
    recs = [
        {"kind": "session", "round": 1},
        _event(ev="partial", row=1, seg=7),
        _event(ev="final", row=1, rev=1),
        {"kind": "session", "round": 2},
        _mt(1, 1, 7),
    ]
    out = _run(rec, tmp_path, recs, [_row(round=1)])
    assert out["seg_corroborated_finals"] == 0
    assert out["rows"][0]["state"] == "unknown"


def test_confirmed_cross_wins_over_missing_seg(rec, tmp_path) -> None:
    """已确认跨段（≥2 个段号）记 cross，即使还有一条 final 缺段号。"""
    recs = [
        {"kind": "session", "round": 1},
        _event(ev="partial", row=1, seg=5),
        _event(ev="final", row=1, rev=1),
        _event(ev="final", row=1, rev=2),
        _mt(1, 1, 6),           # 补出与 partial 不同的段号
        # rev=2 无记录，仍缺段号
    ]
    out = _run(rec, tmp_path, recs, [_row(segments=2)])
    assert out["rows"][0]["state"] == "cross"
    assert out["l1_cross_seg_rows"] == 1 and out["l1_unknown_seg_rows"] == 0


def test_partially_corroborated_row_is_unknown_rec(rec, tmp_path) -> None:
    """只补上首条、后续 final 仍缺段号 -> 不能算 single（旧实现会漏）。"""
    recs = [
        {"kind": "session", "round": 1},
        _event(ev="partial", row=1, seg=7),
        _event(ev="final", row=1, rev=1),
        _event(ev="final", row=1, rev=2),
        _mt(1, 1, 7),           # rev=2 没有补证记录
    ]
    out = _run(rec, tmp_path, recs, [_row(segments=2)])
    assert out["seg_corroborated_finals"] == 1
    assert out["seg_unresolved_finals"] == 1
    assert out["rows"][0]["fsegs"] == [7, None]
    assert out["rows"][0]["state"] == "unknown"
    assert out["l1_single_n"] == 0


# ------------------------------------------------------------------ 覆盖
def _single_row_recs() -> list[dict]:
    return [
        {"kind": "session", "round": 1},
        _event(ev="partial", row=1, seg=7),
        _event(ev="final", row=1, rev=1),
        _mt(1, 1, 7),
    ]


def test_zero_onset_is_covered_with_raw_endpoints(rec, tmp_path) -> None:
    """0.0s 开口落在 [0.0, ...] 积压区间内 -> 覆盖通过（旧 `or -1` 会丢）。"""
    samples = [
        {"audio_pos": 0.0, "mtq": 12, "queued_finals": 8},
        {"audio_pos": 5.0, "mtq": 12, "queued_finals": 9},
        {"audio_pos": 5.2, "mtq": 0, "queued_finals": 0},
    ]
    out = _run(rec, tmp_path, _single_row_recs(), [_row(a_on=0.0)], samples)
    p = out["pending"]
    assert p["pending_saturated_spans_raw"] == [[0.0, 5.0]]
    assert p["win_covered_n"] == 1 and p["win_outside_n"] == 0
    assert p["win_coverage_ok"] is True
    assert p["full_round_admitted"] is True
    assert out["rows"][0]["in_window"] is True


def test_042_before_044_backlog_start_fails(rec, tmp_path) -> None:
    """0.42s 早于 0.44s 的积压起点 -> 覆盖失败。

    展示端点会取整成 0.4s，从而把 0.42 误判为已覆盖；判定必须用原始端点。
    """
    samples = [
        {"audio_pos": 0.0, "mtq": 0, "queued_finals": 0},
        {"audio_pos": 0.44, "mtq": 12, "queued_finals": 8},
        {"audio_pos": 5.0, "mtq": 12, "queued_finals": 8},
        {"audio_pos": 5.2, "mtq": 0, "queued_finals": 0},
    ]
    out = _run(rec, tmp_path, _single_row_recs(), [_row(a_on=0.42)], samples)
    p = out["pending"]
    assert p["pending_saturated_spans_raw"] == [[0.44, 5.0]]
    assert p["pending_saturated_spans"] == [[0.4, 5.0]]   # 展示值确实取整了
    assert p["win_covered_n"] == 0 and p["win_outside_n"] == 1
    assert p["win_coverage_ok"] is False
    assert p["full_round_admitted"] is False


def test_no_backlog_coverage_is_na_not_failure(rec, tmp_path) -> None:
    """常态档没有积压 -> 覆盖 N/A（None），不能当通过也不能当失败。"""
    samples = [{"audio_pos": 0.0, "mtq": 0, "queued_finals": 0}]
    out = _run(rec, tmp_path, _single_row_recs(), [_row(a_on=10.0)], samples)
    p = out["pending"]
    assert p["win_coverage_ok"] is None
    assert p["full_round_admitted"] is False


def test_strict_admission_three_states(common) -> None:
    """只有 `is True` 纳入；None / False / 真值 1 / 缺字段都不纳入。"""
    assert common.full_round_admitted({"win_coverage_ok": True}) is True
    assert common.full_round_admitted({"win_coverage_ok": False}) is False
    assert common.full_round_admitted({"win_coverage_ok": None}) is False
    assert common.full_round_admitted({"win_coverage_ok": 1}) is False
    assert common.full_round_admitted({}) is False
    assert common.round_admissible({"win_coverage_ok": None}, full_queue=True) is False
    assert common.round_admissible({"win_coverage_ok": True}, full_queue=True) is True
    # 常态档不按满队条件卡
    assert common.round_admissible({"win_coverage_ok": None}, full_queue=False) is True


def test_in_spans_uses_explicit_none(common) -> None:
    """`0.0` 是有效开口，`None` 是缺值，两者都不能被 `or -1` 混为一谈。"""
    assert common.in_spans(0.0, [[0.0, 1.0]]) is True
    assert common.in_spans(None, [[0.0, 1.0]]) is False
    assert common.in_spans(0.42, [[0.44, 1.0]]) is False
    assert common.in_spans(0.44, [[0.44, 1.0]]) is True


# ------------------------------------------------------------------ 原产物复算
GATE0 = ROOT / "docs" / "quality" / "results_p4_07"


@pytest.mark.skipif(not GATE0.exists(), reason="Gate 0 产物未随仓库分发")
@pytest.mark.parametrize(
    "tag,expected",
    [
        ("gate0_full4", {"single": 7, "win": 3, "p50": 1200.2, "coverage": True}),
        ("gate0_normal2", {"single": 6, "win": 4, "p50": 1460.7, "coverage": None}),
    ],
)
def test_recheck_gate0_artifacts_unchanged(rec, tmp_path, tag, expected) -> None:
    """用原产物离线复算（不调供应商），核心数字与留档一致。"""
    paths = [GATE0 / f"{tag}.jsonl", GATE0 / f"{tag}_rows.csv", GATE0 / f"{tag}_pending.csv"]
    if not all(p.exists() for p in paths):
        pytest.skip(f"{tag} 产物不全")
    out = tmp_path / f"{tag}.json"
    assert rec.main([str(p) for p in paths] + ["--window", "0-75", "--out", str(out)]) == 0
    d = json.loads(out.read_text(encoding="utf-8"))
    assert d["l1_single_n"] == expected["single"]
    assert d["l1_win_n"] == expected["win"]
    assert d["l1_win_p50"] == expected["p50"]
    assert d["l1_cross_seg_rows"] == 0 and d["l1_unknown_seg_rows"] == 0
    assert d["seg_unresolved_finals"] == 0
    assert d["pending"]["win_coverage_ok"] is expected["coverage"]
    assert d["pending"]["full_round_admitted"] is (expected["coverage"] is True)
