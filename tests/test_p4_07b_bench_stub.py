"""P4-07-B 基准工具的量测口径回归。

覆盖三条会被写错的规则：
1. 「单段」按真实 `meta.seg` 判，缺段号不能算匹配（走 Collector → analyze）；
2. 主统计窗 0–75s 的选样，显式判 `None`（恰好 0.0s 开口不能丢）；
3. 满队时段按 `queued_finals≥8` / `_mtq==12` 分开记，且主窗入样行要落在积压区间。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
T0 = 1000.0          # 固定 bench 时间原点，便于构造绝对时间戳


def _bench_mod():
    spec = importlib.util.spec_from_file_location(
        "bench_e2e_for_b", ROOT / "tools" / "bench_e2e.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _collect_round(mod, rows_spec):
    """按 (row, partial_segs, final_segs, clocks) 造一轮 Collector，再走 analyze。"""
    import echobridge.bench as bench
    from echobridge.events import Event

    bench._t0 = T0
    # ClockMap 存的是**相对时间**（`bench.rel`）：这里让 mono 与音频位置同值，
    # analyze 的 `at(a_on)` 才能和事件的相对时间戳对上。
    bench.clock.clear()
    points = sorted({p for _r, _p, _f, cl in rows_spec for pair in cl for p in pair})
    # `ClockMap.add()` 在 ENABLED=False 时直接返回（生产里由 bind() 打开）。
    # 这里只借它做映射，不落盘：临时打开，加完立刻关回去，避免 note() 写文件。
    was_enabled = bench.ENABLED
    bench.ENABLED = True
    try:
        for pos in points:
            bench.clock.add(pos, pos)
    finally:
        bench.ENABLED = was_enabled
    col = mod.Collector()
    for rid, psegs, fsegs, clocks in rows_spec:
        col.clocks[rid] = clocks
        on = clocks[0][0]
        for i, seg in enumerate(psegs):
            col(Event("partial", rid, "字", t=T0 + on + 0.5 + i * 0.01, meta={"seg": seg}))
        for i, seg in enumerate(fsegs):
            col(Event("final", rid, "句子", t=T0 + clocks[-1][1], meta={"seg": seg, "rev": 1}))
    return mod.analyze(col, 1, True, frame_zero=0.0)


def _row(**kw):
    base = {
        "segments": 1, "seg_ids": 1, "seg_state": "single", "l1_valid_seg": True,
        "L1_first_char_ms": 500.0, "a_on": 10.0, "born_by": "partial",
    }
    base.update(kw)
    return base


def test_parse_window_accepts_range_and_empty() -> None:
    mod = _bench_mod()
    assert mod._parse_window("15-55") == (15.0, 55.0)
    assert mod._parse_window("") == (None, None)
    with pytest.raises(SystemExit):
        mod._parse_window("oops")


def test_same_seg_two_finals_stays_valid() -> None:
    """A 的反例：同一 seg 发两次定稿 → clocks=2，但仍是单段有效、L1 500ms。"""
    mod = _bench_mod()
    rows = _collect_round(
        mod,
        [(1, [7], [7, 7], [(10.0, 20.0), (20.0, 30.0)])],
    )
    assert len(rows) == 1
    r = rows[0]
    assert r["segments"] == 2
    assert r["seg_state"] == "single"
    assert r["l1_valid_seg"] is True
    assert r["L1_first_char_ms"] == pytest.approx(500.0, abs=1.0)


def test_true_cross_seg_is_not_valid_but_still_reported() -> None:
    """真正跨段：不进主样本，但行仍保留（L1 可算、state=cross）。"""
    mod = _bench_mod()
    rows = _collect_round(
        mod,
        [(2, [5, 6], [5, 6], [(10.0, 20.0), (20.0, 30.0)])],
    )
    assert rows[0]["seg_state"] == "cross"
    assert rows[0]["l1_valid_seg"] is False
    assert rows[0]["L1_first_char_ms"] is not None
    out = mod._single_seg_l1(rows)
    assert out["l1_single_n"] == 0
    assert out["l1_all_n"] == 1
    assert out["l1_cross_seg_rows"] == 1


def test_missing_first_final_seg_is_unknown_not_match() -> None:
    """A 的反例：首条 final 缺段号、后续 final 有段号 → unknown，不进主样本。"""
    mod = _bench_mod()
    rows = _collect_round(
        mod,
        [(3, [9], [None, 9], [(10.0, 20.0), (20.0, 30.0)])],
    )
    assert rows[0]["seg_state"] == "unknown"
    assert rows[0]["l1_valid_seg"] is False
    out = mod._single_seg_l1(rows)
    assert out["l1_single_n"] == 0
    assert out["l1_unknown_seg_rows"] == 1


def test_later_final_missing_seg_is_unknown_onsite() -> None:
    """A 的新反例：`partial=[7]`、`final=[7, None]`。

    旧现场判定只看首条 final，会判 single；离线看全部条目判 unknown。
    统一后两边都必须记 unknown。
    """
    mod = _bench_mod()
    rows = _collect_round(
        mod,
        [(4, [7], [7, None], [(10.0, 20.0), (20.0, 30.0)])],
    )
    assert rows[0]["seg_state"] == "unknown"
    assert rows[0]["l1_valid_seg"] is False
    out = mod._single_seg_l1(rows)
    assert out["l1_single_n"] == 0
    assert out["l1_unknown_seg_rows"] == 1


def test_seg_state_matches_offline_for_same_inputs() -> None:
    """现场与离线对同一组 (psegs, fsegs) 必须给出同一个三态。"""
    from l1_common import seg_state as shared

    mod = _bench_mod()
    cases = [
        ([7], [7, 7], "single"),
        ([7], [7, None], "unknown"),       # 后半截缺段号
        ([7, None], [7], "unknown"),       # partial 缺段号
        ([5, 6], [5, 6], "cross"),          # 已确认跨段
        ([5, 6], [5, None], "cross"),       # 跨段优先于缺段号
        ([], [7], "unknown"),
        ([7], [], "unknown"),
        ([7], [8], "cross"),                # 首段不同
    ]
    for psegs, fsegs, expected in cases:
        assert shared(psegs, fsegs) == expected, (psegs, fsegs)
        assert mod._seg_state(psegs, fsegs) == expected, (psegs, fsegs)
        assert mod._seg_state(psegs, fsegs) == shared(psegs, fsegs)


def test_main_window_keeps_row_starting_at_zero() -> None:
    """恰好从 0.0s 开口的行必须入样（旧代码 `a_on or -1` 会丢掉）。"""
    mod = _bench_mod()
    rows = _collect_round(
        mod,
        [
            (1, [1], [1], [(0.0, 5.0)]),
            (2, [2], [2], [(10.0, 15.0)]),
            (3, [3], [3], [(80.0, 85.0)]),
        ],
    )
    out = mod._single_seg_l1(rows, (0.0, 75.0))
    assert out["l1_win_n"] == 2
    assert out["l1_win_p50"] is not None


def test_coverage_requires_rows_inside_backlog_spans() -> None:
    """主窗入样行落在积压区间外 → 覆盖失败（该轮应作废）。"""
    mod = _bench_mod()
    rows = [
        _row(a_on=10.0, L1_first_char_ms=500.0),
        _row(a_on=60.0, L1_first_char_ms=700.0),
    ]
    ok = mod._single_seg_l1(rows, (0.0, 75.0), spans=[[0.0, 70.0]])
    assert ok["win_coverage_ok"] is True and ok["l1_win_outside_n"] == 0

    bad = mod._single_seg_l1(rows, (0.0, 75.0), spans=[[0.0, 30.0]])
    assert bad["win_coverage_ok"] is False
    assert bad["l1_win_outside_n"] == 1

    # 常态档没有积压：覆盖不适用，记 None
    none = mod._single_seg_l1(rows, (0.0, 75.0), spans=[])
    assert none["win_coverage_ok"] is None


def test_saturation_separates_finals_threshold_from_mtq_full() -> None:
    """`queued_finals>=8` 与 `_mtq==12` 是两个时段，不能混写成一个数。"""
    mod = _bench_mod()
    samples = [
        {"audio_pos": 0.0, "mtq": 6, "queued": 6, "queued_finals": 6, "inflight": 1},
        {"audio_pos": 5.0, "mtq": 10, "queued": 10, "queued_finals": 10, "inflight": 1},
        {"audio_pos": 10.0, "mtq": 12, "queued": 12, "queued_finals": 12, "inflight": 1},
        {"audio_pos": 15.0, "mtq": 12, "queued": 12, "queued_finals": 11, "inflight": 1},
        {"audio_pos": 20.0, "mtq": 3, "queued": 3, "queued_finals": 3, "inflight": 1},
    ]
    out = mod._saturation_stats(samples)
    assert out["mtq_peak"] == 12
    assert out["pending_saturated_spans"] == [[5.0, 15.0]]
    assert out["pending_saturated_s"] == 10.0
    assert out["mtq_full_spans"] == [[10.0, 15.0]]
    assert out["mtq_full_s"] == 5.0


def test_saturation_empty_when_no_backlog() -> None:
    mod = _bench_mod()
    samples = [
        {"audio_pos": 0.0, "mtq": 4, "queued": 4, "queued_finals": 4, "inflight": 1}
    ]
    out = mod._saturation_stats(samples)
    assert out["pending_saturated_s"] == 0.0
    assert out["mtq_full_spans"] == []


# ---------------------------------------------------------------- 第五轮：原始端点 / 严格纳入
def test_coverage_spans_only_uses_raw_sampling_endpoints() -> None:
    """现场覆盖输入只能取 `*_raw`；取整后的展示跨度不参与判定。"""
    mod = _bench_mod()
    samples = [
        {"audio_pos": 0.44, "mtq": 12, "queued": 12, "queued_finals": 8, "inflight": 1},
        {"audio_pos": 5.0, "mtq": 12, "queued": 12, "queued_finals": 8, "inflight": 1},
        {"audio_pos": 5.2, "mtq": 0, "queued": 0, "queued_finals": 0, "inflight": 0},
    ]
    sat = mod._saturation_stats(samples)
    assert sat["pending_saturated_spans_raw"] == [[0.44, 5.0]]
    assert sat["pending_saturated_spans"] == [[0.4, 5.0]]
    raw = mod.coverage_spans(sat)
    assert raw == [[0.44, 5.0]]
    # 只给展示值（旧产物/误接）时不猜端点：返回 None -> 覆盖 N/A -> 不纳入
    assert mod.coverage_spans({"pending_saturated_spans": [[0.4, 5.0]]}) is None


def test_zero_onset_covered_and_042_before_044_rejected() -> None:
    """0.0s 在覆盖区间内通过；0.42s 早于 0.44s 积压起点必须失败。"""
    mod = _bench_mod()
    zero = mod._single_seg_l1(
        [_row(a_on=0.0)], (0.0, 75.0), spans=[[0.0, 5.0]]
    )
    assert zero["l1_win_n"] == 1
    assert zero["win_coverage_ok"] is True and zero["full_round_admitted"] is True

    early = mod._single_seg_l1(
        [_row(a_on=0.42)], (0.0, 75.0), spans=[[0.44, 5.0]]
    )
    assert early["l1_win_covered_n"] == 0 and early["l1_win_outside_n"] == 1
    assert early["win_coverage_ok"] is False and early["full_round_admitted"] is False

    # 反证：展示取整端点会把这一行误判为已覆盖
    rounded = mod._single_seg_l1(
        [_row(a_on=0.42)], (0.0, 75.0), spans=[[0.4, 5.0]]
    )
    assert rounded["win_coverage_ok"] is True


def test_explicit_none_onset_is_not_covered() -> None:
    """`a_on is None` 是缺值，不能被 `or -1` 悄悄塞进任何区间。"""
    mod = _bench_mod()
    out = mod._single_seg_l1(
        [_row(a_on=None, L1_first_char_ms=None)], (0.0, 75.0), spans=[[0.0, 5.0]]
    )
    assert out["l1_win_n"] == 0
    assert out["win_coverage_ok"] is False   # 有积压但主窗无有效行


def test_should_admit_round_requires_true_coverage_for_full_queue() -> None:
    """满队轮只有 `is True` 才纳入；常态档不按满队条件卡。"""
    mod = _bench_mod()
    base = {
        "evidence_complete": True,
        "drain_ok": True, "clock_ok": True, "dropped_frames": 0, "l1_win_n": 3,
        "queued_finals_peak": 12,
    }
    assert mod.should_admit_round({**base, "win_coverage_ok": True}, True) is True
    assert mod.should_admit_round({**base, "win_coverage_ok": False}, True) is False
    assert mod.should_admit_round({**base, "win_coverage_ok": None}, True) is False
    assert mod.should_admit_round({**base, "win_coverage_ok": 1}, True) is False
    assert mod.should_admit_round({**base, "win_coverage_ok": None}, False) is True
    # 其它作废条件仍然独立生效
    assert mod.should_admit_round({**base, "drain_ok": False}, False) is False
    assert mod.should_admit_round({**base, "clock_ok": False}, False) is False
    assert mod.should_admit_round({**base, "l1_win_n": 0}, False) is False
    assert mod.should_admit_round({**base, "queued_finals_peak": 7}, True) is False
    # 关账后证据是硬门槛：超时轮 / 关账前快照（无该字段）都不能纳入
    assert mod.should_admit_round(
        {**base, "evidence_complete": False, "win_coverage_ok": True}, True
    ) is False
    no_flag = {k: v for k, v in base.items() if k != "evidence_complete"}
    assert mod.should_admit_round({**no_flag, "win_coverage_ok": True}, True) is False
    assert mod.should_admit_round({**no_flag, "win_coverage_ok": None}, False) is False


def test_admit_round_file_rejects_pre_close_and_incomplete(tmp_path) -> None:
    """配对入口只认关账后的 `_summary.json`：两种反例都必须拒绝。"""
    mod = _bench_mod()

    def _write(name: str, payload: dict) -> Path:
        p = tmp_path / name
        p.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return p

    good = {
        "evidence_complete": True, "drain_ok": True, "clock_ok": True,
        "dropped_frames": 0, "l1_win_n": 3, "queued_finals_peak": 12,
        "win_coverage_ok": True,
    }
    admitted, reason = mod.admit_round_file(_write("good_summary.json", good), True)
    assert admitted is True and reason == ""

    incomplete = {**good, "evidence_complete": False}
    admitted, reason = mod.admit_round_file(_write("timeout_summary.json", incomplete), True)
    assert admitted is False and "evidence_complete" in reason

    # JSONL 里那条 summary 是关账前快照：带 summary_scope 且没有 evidence_complete
    pre_close = {k: v for k, v in good.items() if k != "evidence_complete"}
    pre_close["summary_scope"] = "pre_close"
    admitted, reason = mod.admit_round_file(_write("pre_close.json", pre_close), True)
    assert admitted is False and "关账前" in reason

    # 就算手工去掉 summary_scope，缺 evidence_complete 也过不了
    admitted, reason = mod.admit_round_file(
        _write("no_flag.json", {k: v for k, v in good.items() if k != "evidence_complete"}),
        True,
    )
    assert admitted is False and "evidence_complete" in reason

    # 满队轮覆盖失败 / 常态档覆盖 N/A 仍按原规则
    bad_cov = {**good, "win_coverage_ok": False}
    assert mod.admit_round_file(_write("bad_cov.json", bad_cov), True)[0] is False
    normal = {**good, "win_coverage_ok": None}
    assert mod.admit_round_file(_write("normal.json", normal), False)[0] is True
    assert mod.admit_round_file(_write("normal2.json", normal), True)[0] is False
