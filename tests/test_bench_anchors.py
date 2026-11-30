"""阶段 1 口径 v1.1 的回归：锚点、稳定点、绘制版本配对、显示改写率。

这组测试只锁"尺子"，不锁数字：
1. `a_on` 只用帧时钟（`col.clocks`），不再由 `final.meta.dur_s` 反推；
2. 稳定点必须报口径（`window` / `final_prefix`），短句不再被静默剔除；
3. 绘制按**版本**（`rev` 或全文指纹）配对，配不上留空并计数，
   绝不退化成"时间上最近的那次 Paint"；
4. `R1/R2` 只作事件诊断，`R2` 不再把占位 final 算成改写；
5. 字幕改写率由显示版本的 `op` 统计，追加/重排单列。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

T0 = 1000.0


def _bench_mod():
    spec = importlib.util.spec_from_file_location(
        "bench_e2e_for_anchors", ROOT / "tools" / "bench_e2e.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- 显示版本关系
def test_display_op_separates_append_reorder_rewrite() -> None:
    from echobridge import bench

    # 正常出字：后缀追加，不算改写
    assert bench.display_op("各位", "各位同事") == "append"
    # 只差尾部标点：同一版，不能计可比次数
    assert bench.display_op("各位同事", "各位同事。") == "same"
    # 纯重排：字/词集合相同
    assert bench.display_op("abc def", "def abc") == "reorder"
    assert bench.display_op("今天讨论三", "三今天讨论") == "reorder"
    # 真改写
    assert bench.display_op("各位同事", "各位来宾") == "rewrite"


def test_displayed_counts_exclude_repeated_paints() -> None:
    from echobridge import bench

    got = bench.displayed_rewrite_counts(
        ["append", "append", "same", "same", "rewrite", "reorder"]
    )
    assert got == {"rewrites": 1, "compared": 3, "appends": 2, "reorders": 1}


# ---------------------------------------------------------------- 稳定点口径
def test_stable_point_requires_full_window() -> None:
    from echobridge import bench

    series = [(0.0, "各位同事大家"), (0.1, "各位同事大家好"), (0.5, "各位同事大家好。")]
    idx, kind = bench.stable_point(series)
    assert (idx, kind) == (0, "window")


def test_stable_point_short_row_falls_back_to_true_final() -> None:
    from echobridge import bench

    series = [(0.0, "各位同事大家")]
    idx, kind = bench.stable_point(
        series, final_text="各位同事大家好。", t_end=0.1
    )
    assert (idx, kind) == (0, "final_prefix")


def test_stable_point_does_not_backfill_long_rows() -> None:
    from echobridge import bench

    # 行还在继续（>300ms），不能拿"最终 final 的前缀"把稳定点推回开头：
    # 那等于用结果反推起点，L2 会凭空变快。
    series = [(0.0, "各位同事大家")]
    idx, kind = bench.stable_point(
        series, final_text="各位同事大家好。", t_end=2.0
    )
    assert (idx, kind) == (-1, "none")


def test_stable_point_placeholder_final_is_not_evidence() -> None:
    from echobridge import bench

    # 调用方只传真 final；这里模拟"没有真 final"（传 None）
    idx, kind = bench.stable_point([(0.0, "各位同事大家")], t_end=0.1)
    assert (idx, kind) == (-1, "none")


# ---------------------------------------------------------------- P95 门槛
def test_p95_gate_needs_both_sample_and_rounds() -> None:
    from echobridge import bench

    assert bench.p95_ready(19, 3) is False
    assert bench.p95_ready(20, 1) is False
    assert bench.p95_ready(20, 2) is True
    assert bench.p95_ready(64, 2) is True


# ---------------------------------------------------------------- 绘制配对
def test_paint_for_matches_by_digest_not_by_time() -> None:
    mod = _bench_mod()
    from echobridge import bench

    paints = [
        {"which": "src", "h": bench.digest("别的文字"), "t": 1.001, "v": 1, "op": "append"},
        {"which": "src", "h": bench.digest("各位"), "t": 1.05, "v": 2, "op": "append"},
    ]
    hit = mod._paint_for(paints, "src", digest=bench.digest("各位"))
    assert hit is not None and hit["t"] == 1.05, "必须配到同一版本，不能取更早的别的版本"
    assert mod._paint_for(paints, "src", digest=bench.digest("不存在")) is None


def test_paint_for_prefers_exact_rev() -> None:
    mod = _bench_mod()

    paints = [
        {"which": "dst", "rev": 4, "seq": 2, "t": 9.0, "v": 2},
        {"which": "dst", "rev": 3, "seq": 1, "t": 9.5, "v": 1},
    ]
    assert mod._paint_for(paints, "dst", rev=3, seq=1)["t"] == 9.5
    # 配不上就返回 None，绝不拿 9.0 顶替
    assert mod._paint_for(paints, "dst", rev=7, seq=3) is None
    # 缺 seq：无法证明是同一次输出 → 缺测
    assert mod._paint_for(paints, "dst", rev=3) is None


# ---------------------------------------------------------------- 行指标整合
def test_analyze_pairs_paint_by_version_and_excludes_placeholder_from_r2() -> None:
    mod = _bench_mod()
    import echobridge.bench as bench
    from echobridge.events import Event

    bench._t0 = T0
    bench.clock.clear()
    was_enabled = bench.ENABLED
    bench.ENABLED = True
    try:
        for pos in (0.5, 2.3, 2.4, 2.6):
            bench.clock.add(pos, pos)
    finally:
        bench.ENABLED = was_enabled

    col = mod.Collector()
    col.clocks[1] = [(0.5, 2.3), (0.5, 2.4), (0.5, 2.6)]
    col(Event("partial", 1, "各位", t=T0 + 1.0, meta={"seg": 1, "vid": 1}))
    col(Event("partial", 1, "各位同事", t=T0 + 1.2, meta={"seg": 1, "vid": 2}))
    col(Event("final", 1, "各位同事", t=T0 + 2.0,
              meta={"seg": 1, "rev": 1, "placeholder": True, "dur_s": 1.8}))
    col(Event("final", 1, "各位同事好。", t=T0 + 2.4,
              meta={"seg": 1, "rev": 2, "dur_s": 1.9}))
    col(Event("final", 1, "各位同事好。谢谢", t=T0 + 2.6,
              meta={"seg": 1, "rev": 3, "dur_s": 2.1}))
    col(Event("translation", 1, "Hello everyone.", t=T0 + 3.0,
              meta={"seg": 1, "rev": 2, "src_rev": 2, "seq": 2}))

    col.paints[1] = {
        # 更早、但**不是首字那一版**的绘制：旧口径会配到它
        ("src", 1): {"which": "src", "v": 9, "vid": 9, "op": "append", "t": 1.001,
                     "h": bench.digest("别的文字")},
        ("src", 2): {"which": "src", "v": 1, "vid": 1, "op": "append", "t": 1.25,
                     "h": bench.digest("各位")},
        # 同 rev 的草稿先上屏：不能被配给终译
        ("dst", 1): {"which": "dst", "v": 1, "op": "append", "t": 2.9,
                     "rev": 2, "seq": 1, "tkind": "draft", "h": bench.digest("Hello everyone.")},
        ("dst", 2): {"which": "dst", "v": 2, "op": "append", "t": 3.2,
                     "rev": 2, "seq": 2, "tkind": "final", "h": bench.digest("Hello everyone.")},
    }

    row = mod.analyze(col, 1, True, frame_zero=0.0)[0]

    # L6 = 同一版本（首条 partial「各位」）的绘制 − 首字事件
    assert row["L6_paint_after_partial_ms"] == 250.0
    assert row["paint_src_paired"] is True
    assert row["L6_paint_after_mt_ms"] == 200.0
    # R2 只数真 final：占位不参与，也不产生"改写"
    assert row["n_final"] == 3
    assert row["R2_placeholder_excluded"] == 1
    assert row["R2_final_rewrites"] == 0
    # 同 rev 的 MT 滞后：译文 3.0 − 该 rev 的 final 2.4
    assert row["mt_lag_same_rev_ms"] == 600.0
    assert row["L4_off_ms"] == 600.0
    # 显示改写：两次 append 之间一次可比，不算改写
    assert row["display_src_appends"] == 2
    assert row["display_src_rewrites"] == 0
    assert row["display_src_compared"] == 1


def test_summarize_reports_coverage_and_p95_gate() -> None:
    mod = _bench_mod()
    import echobridge.bench as bench

    bench.clock.clear()
    col = mod.Collector()
    rows = [
        {
            "born_by": "partial", "n_partial": 3, "n_final": 2, "n_final_mt": 1,
            "n_draft_mt": 0, "L4_applicable": True, "L4_na_reason": "",
            "mt_paired": True, "placeholder_only": False,
            "L1_first_char_ms": 500.0, "L2_stable_ms": 300.0, "L3_final_ms": 100.0,
            "L3p_placeholder_ms": None, "L4_mt_first_ms": 800.0,
            "L4_off_ms": None, "L5_mt_final_ms": 900.0, "mt_lag_same_rev_ms": 600.0,
            "L6_paint_after_partial_ms": 40.0, "L6_paint_after_mt_ms": None,
            "L3_minus_engine_ms": 0.0, "R1_prefix_stable": 0.5,
            "R1_rewritten": 1, "R1_compared": 2, "R2_final_rewrites": 0,
            "display_src_rewrites": 1, "display_src_compared": 3,
            "display_src_appends": 2, "display_src_reorders": 0,
            "display_dst_rewrites": 0, "display_dst_compared": 0,
            "display_dst_appends": 0, "display_dst_reorders": 0,
            "stable_kind": "window", "paint_src_paired": True, "paint_dst_paired": False,
        }
    ]
    s = mod.summarize(rows, True, "", col, 0, 0.0, rounds=1)
    assert s["metric_version"] == bench.METRIC_VERSION
    assert s["metrics"]["L1_first_char_ms"]["p95_usable"] is False, "单轮不得报 P95 判定"
    assert s["coverage"]["L1_first_char_ms"] == {"eligible": 1, "valid": 1, "missing": 0}
    assert s["coverage"]["L4_off_ms"]["missing"] == 1
    assert s["display"]["src"] == {
        "rewrites": 1, "compared": 3, "appends": 2, "reorders": 0,
        "rows_with_compared": 1,
    }


# ---------------------------------------------------------------- 定稿逐条对账
def test_reconcile_mt_is_per_item_not_just_totals() -> None:
    from echobridge import bench

    # 2 条提交、1 条发布、1 条拒收：总数平，逐条也平
    sub = [("r1", 1, 1), ("r1", 2, 1)]
    ok = bench.reconcile_mt(sub, [("r1", 1, 1)], [], [("r1", 2, 1)])
    assert ok["ok"] is True and ok["unexplained"] == 0
    assert ok["failed"] == 1, "拒收必须计入失败"

    # A 的反例：一条失踪 + 一条被拒收，总数看起来正好 2=1+1，但逐条不平
    bad = bench.reconcile_mt(
        [("r1", 1, 1), ("r1", 2, 1)], [("r1", 1, 1)], [], [("r1", 9, 1)]
    )
    assert bad["ok"] is False
    assert bad["missing"] == 1 and bad["unknown"] == 1
    assert bad["missing_sample"] == ["r1:2:1"]

    # 重复结案也要阻断
    dup = bench.reconcile_mt([("r1", 1, 1)], [("r1", 1, 1)], [("r1", 1, 1)], [])
    assert dup["duplicate"] == 1 and dup["ok"] is False

    # 同一版本排了两条
    res = bench.reconcile_mt([("r1", 1, 1), ("r1", 1, 1)], [("r1", 1, 1)], [], [])
    assert res["resubmitted"] == 1 and res["ok"] is False

    # 自带译文的引擎没有入队这一步：applicable=False，不能拿 0 当"全丢了"
    na = bench.reconcile_mt([], [("r1", 1, 1)], [], [])
    assert na["applicable"] is False and na["ok"] is False


def test_engine_notes_submit_supersede_and_publish(monkeypatch) -> None:
    """对账四个端点必须真的被打点，否则平账只是纸面。"""
    import types

    from echobridge import bench
    from echobridge.config import AppConfig
    from echobridge.engine import Engine

    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(bench, "note", lambda kind, **kw: calls.append((kind, kw)))

    eng = Engine(AppConfig(), lambda ev: None)
    eng._mt = types.SimpleNamespace(name="baidu", supports_context=False)

    eng._enqueue_mt(1, "第一版", 1, 1)
    # 同一行更完整的版本：旧版应被记为"取代"，不是失败
    eng._enqueue_mt(1, "第一版更完整", 2, 1)
    # 队列满到上限：新定稿显式失败，必须记 reject
    for i in range(20):
        eng._enqueue_mt(100 + i, f"第{i}条", 1, 100 + i)
    # 一条被 Line 受理的译文
    eng._publish_translation(1, "译文", 2)

    kinds = [k for k, _ in calls]
    assert "mt_submit" in kinds
    assert "mt_superseded" in kinds
    assert "mt_publish" in kinds
    assert "mt_reject" in kinds



# ---------------------------------------------------------------- A 的合成反例
def test_stable_point_two_partials_100ms_is_not_window() -> None:
    """两条 partial 只覆盖 100ms，且真 final 改写了前缀 → 不能算稳定。"""
    from echobridge import bench

    series = [(0.0, "各位同事大家"), (0.1, "各位同事大家好")]
    idx, kind = bench.stable_point(
        series, final_text="各位来宾大家好。", t_end=0.1
    )
    assert (idx, kind) == (-1, "none")


def test_stable_point_two_partials_100ms_with_prefix_final_is_final_prefix() -> None:
    from echobridge import bench

    series = [(0.0, "各位同事大家"), (0.1, "各位同事大家好")]
    idx, kind = bench.stable_point(
        series, final_text="各位同事大家好。", t_end=0.1
    )
    assert (idx, kind) == (0, "final_prefix")


def test_stable_point_requires_full_window_even_with_events() -> None:
    from echobridge import bench

    # 行在 250ms 就结束：没满 300ms，不能算 window；真 final 又改写了前缀 → 无稳定点
    series = [(0.0, "各位同事大家"), (0.1, "各位同事大家好")]
    assert bench.stable_point(series, final_text="各位来宾大家好。", t_end=0.25) == (
        -1, "none"
    )

    # 覆盖满 300ms 才算 window
    series2 = [(0.0, "各位同事大家"), (0.1, "各位同事大家好"), (0.35, "各位同事大家好。")]
    assert bench.stable_point(series2, t_end=0.4) == (0, "window")


def test_paint_for_separates_draft_from_final_same_rev() -> None:
    mod = _bench_mod()

    paints = [
        {"which": "dst", "rev": 2, "seq": 1, "tkind": "draft", "t": 2.0, "v": 1},
        {"which": "dst", "rev": 2, "seq": 2, "tkind": "final", "t": 3.0, "v": 2},
    ]
    hit = mod._paint_for(paints, "dst", rev=2, seq=2, kind="final")
    assert hit is not None and hit["t"] == 3.0, "同 rev 的草稿绘制不能配给终译"


def test_note_paint_uses_last_painted_version_not_last_set(monkeypatch) -> None:
    """第 2 版没画出来时，第 3 版要对着第 1 版算改写，不能对着第 2 版算追加。"""
    from echobridge import bench
    from echobridge.ui.panel import SegmentItem

    calls: list[dict] = []
    monkeypatch.setattr(bench, "note", lambda kind, **kw: calls.append(kw))

    class _Item:
        seg_id = 7

    item = _Item()
    state = {"v": 0, "text": ""}
    item._probe = {"src": {"v": 1, "text": "abc", "state": state, "rev": 0, "n": 3, "h": "a"}}
    SegmentItem._note_paint(item, "src")

    # 第 2 版只"设置"了，没有画出来：不调用 _note_paint
    # 第 3 版画出来：它扩展第 2 版，但不扩展第 1 版
    item._probe = {"src": {"v": 3, "text": "abXY", "state": state, "rev": 0, "n": 4, "h": "b"}}
    SegmentItem._note_paint(item, "src")

    assert [c["op"] for c in calls] == ["append", "rewrite"]
    assert [c["v"] for c in calls] == [1, 3]


def test_analyze_l3_uses_its_own_final_clock() -> None:
    """先真 final、后下一段占位：L3 只能用真 final 自己那一段的句尾。"""
    mod = _bench_mod()
    import echobridge.bench as bench
    from echobridge.events import Event

    bench._t0 = T0
    bench.clock.clear()
    was_enabled = bench.ENABLED
    bench.ENABLED = True
    try:
        for pos in (0.5, 2.4, 3.0):
            bench.clock.add(pos, pos)
    finally:
        bench.ENABLED = was_enabled

    col = mod.Collector()
    col.clocks[1] = [(0.5, 2.4), (0.5, 3.0)]
    col(Event("final", 1, "各位同事好。", t=T0 + 2.4,
              meta={"seg": 1, "rev": 2, "dur_s": 1.9, "finalize_ms": 100.0}))
    col(Event("final", 1, "下一段", t=T0 + 3.0,
              meta={"seg": 2, "rev": 3, "placeholder": True, "dur_s": 0.6}))

    row = mod.analyze(col, 1, True, frame_zero=0.0)[0]
    assert row["L3_final_ms"] == 0.0, "真 final 的时间不能去减占位那一段的句尾"
    assert row["L3p_placeholder_ms"] == 0.0


def test_summarize_never_claims_p95_usable_per_round() -> None:
    """单轮即使 20 行也不判定 P95——判定属于跨轮汇总。"""
    mod = _bench_mod()
    import echobridge.bench as bench

    bench.clock.clear()
    col = mod.Collector()
    base = {
        "born_by": "partial", "n_partial": 3, "n_final": 2, "n_final_mt": 1,
        "n_draft_mt": 0, "L4_applicable": True, "L4_na_reason": "",
        "mt_paired": True, "placeholder_only": False,
        "L1_first_char_ms": 500.0, "L2_stable_ms": 300.0, "L3_final_ms": 100.0,
        "L3p_placeholder_ms": None, "L4_mt_first_ms": 800.0,
        "L4_off_ms": 700.0, "L5_mt_final_ms": 900.0, "mt_lag_same_rev_ms": 600.0,
        "L6_paint_after_partial_ms": 40.0, "L6_paint_after_mt_ms": 50.0,
        "L3_minus_engine_ms": 0.0, "R1_prefix_stable": 0.5,
        "R1_rewritten": 1, "R1_compared": 2, "R2_final_rewrites": 0,
        "display_src_rewrites": 0, "display_src_compared": 1,
        "display_src_appends": 2, "display_src_reorders": 0,
        "display_dst_rewrites": 0, "display_dst_compared": 1,
        "display_dst_appends": 2, "display_dst_reorders": 0,
        "stable_kind": "window", "paint_src_paired": True, "paint_dst_paired": True,
    }
    rows = [dict(base, row=i) for i in range(20)]

    for rounds in (1, 2, 3):
        s = mod.summarize(rows, True, "", col, 0, 0.0, rounds=rounds)
        m = s["metrics"]["L1_first_char_ms"]
        assert m["n"] == 20
        assert m["p95_usable"] is False
        assert m["p95_basis"] == "per_round"
        assert s["valid_rounds"] == rounds


def test_pool_p95_needs_n_and_contributing_rounds() -> None:
    from echobridge import bench

    # 1 轮 20 行：样本够，但没有第二轮
    one = bench.pool_p95([list(range(20))])
    assert one["n"] == 20 and one["rounds"] == 1 and one["p95_usable"] is False

    # 2 轮各 10 行：轮次够、样本也够 → 可用
    two = bench.pool_p95([list(range(10)), list(range(10))])
    assert two["n"] == 20 and two["rounds"] == 2 and two["p95_usable"] is True

    # 2 轮但空轮不贡献：只有 1 轮有样本 → 不可用
    empty = bench.pool_p95([[], list(range(20))])
    assert empty["rounds"] == 1 and empty["p95_usable"] is False


def test_stable_point_short_row_rewrite_then_restore_is_not_stable() -> None:
    """短句中途被改写、真 final 又恢复旧前缀：首条 partial 不能算稳定。"""
    from echobridge import bench

    series = [(0.0, "各位同事大家"), (0.1, "各位来宾大家好")]
    idx, kind = bench.stable_point(
        series, final_text="各位同事大家好。", t_end=0.2
    )
    assert (idx, kind) == (-1, "none")


def test_analyze_l6_does_not_borrow_previous_rev_paint() -> None:
    """两版终译同文、只有 rev=6 画出来：rev=7 必须记缺测，不能借旧绘制。"""
    mod = _bench_mod()
    import echobridge.bench as bench
    from echobridge.events import Event

    bench._t0 = T0
    bench.clock.clear()
    was_enabled = bench.ENABLED
    bench.ENABLED = True
    try:
        for pos in (0.5, 3.0):
            bench.clock.add(pos, pos)
    finally:
        bench.ENABLED = was_enabled

    col = mod.Collector()
    col.clocks[1] = [(0.5, 3.0)]
    col(Event("partial", 1, "各位", t=T0 + 1.0, meta={"seg": 1}))
    col(Event("final", 1, "各位同事好。", t=T0 + 3.0,
              meta={"seg": 1, "rev": 6, "dur_s": 2.5}))
    col(Event("translation", 1, "Hello", t=T0 + 3.1,
              meta={"seg": 1, "rev": 6, "seq": 1}))
    col(Event("translation", 1, "Hello", t=T0 + 4.0,
              meta={"seg": 1, "rev": 7, "seq": 2}))
    col.paints[1] = {
        ("dst", 1): {"which": "dst", "v": 1, "op": "append", "t": 3.1,
                     "rev": 6, "seq": 1, "tkind": "final", "h": bench.digest("Hello")},
    }

    row = mod.analyze(col, 1, True, frame_zero=0.0)[0]
    assert row["paint_dst_paired"] is False
    assert row["L6_paint_after_mt_ms"] is None, "rev=7 没有绘制，不能借 rev=6 的那次"


def test_engine_reject_after_submit_balances(monkeypatch) -> None:
    """引擎→汇总整条路径：16 条发布 + 1 条明确拒收，必须账平、失败 1 条。"""
    mod = _bench_mod()
    import types

    import echobridge.bench as bench
    from echobridge.config import AppConfig
    from echobridge.engine import Engine

    col = mod.Collector()
    monkeypatch.setattr(
        bench, "note", lambda kind, **kw: mod._route({"kind": kind, **kw}, col)
    )

    eng = Engine(AppConfig(), lambda ev: None)
    eng._mt = types.SimpleNamespace(name="baidu", supports_context=False)
    eng._run_no = 1
    for i in range(16):
        eng._enqueue_mt(i + 1, f"第{i}条", 1, i + 1)
        eng._publish_translation(i + 1, "译文", 1)
    # 第 17 条：容量满，明确拒收
    eng._enqueue_mt(99, "应被拒", 1, 99)

    s = mod.summarize([], True, "", col, 0, 0.0, rounds=2)
    rec = s["mt"]["reconcile"]
    assert rec["submitted"] == 17, rec
    assert rec["published"] == 16, rec
    assert rec["rejected"] == 1 and rec["call_failed"] == 0, rec
    assert rec["failed"] == 1, rec
    assert rec["unknown"] == 0 and rec["missing"] == 0, rec
    assert rec["ok"] is True, rec


def test_analyze_l6_requires_same_output_not_just_same_rev() -> None:
    """同一 rev 被重译两次、只有第一次画出来：第二次必须缺测。"""
    mod = _bench_mod()
    import echobridge.bench as bench
    from echobridge.events import Event

    bench._t0 = T0
    bench.clock.clear()
    was_enabled = bench.ENABLED
    bench.ENABLED = True
    try:
        for pos in (0.5, 3.0):
            bench.clock.add(pos, pos)
    finally:
        bench.ENABLED = was_enabled

    col = mod.Collector()
    col.clocks[1] = [(0.5, 3.0)]
    col(Event("partial", 1, "各位", t=T0 + 1.0, meta={"seg": 1}))
    col(Event("final", 1, "各位同事好。", t=T0 + 3.0, meta={"seg": 1, "rev": 6}))
    col(Event("translation", 1, "Hello", t=T0 + 3.1,
              meta={"seg": 1, "rev": 6, "seq": 1}))
    col(Event("translation", 1, "Hello there", t=T0 + 4.0,
              meta={"seg": 1, "rev": 6, "seq": 2}))
    col.paints[1] = {
        ("dst", 1): {"which": "dst", "v": 1, "op": "append", "t": 3.1,
                     "rev": 6, "seq": 1, "tkind": "final", "h": bench.digest("Hello")},
    }

    row = mod.analyze(col, 1, True, frame_zero=0.0)[0]
    assert row["paint_dst_paired"] is False
    assert row["L6_paint_after_mt_ms"] is None


def test_analyze_l6_uses_seq_within_same_rev() -> None:
    """同一 rev 内 A→B→A：第三次必须配第三次绘制，不能回落到第一次。"""
    mod = _bench_mod()
    import echobridge.bench as bench
    from echobridge.events import Event

    bench._t0 = T0
    bench.clock.clear()
    was_enabled = bench.ENABLED
    bench.ENABLED = True
    try:
        for pos in (0.5, 3.0):
            bench.clock.add(pos, pos)
    finally:
        bench.ENABLED = was_enabled

    col = mod.Collector()
    col.clocks[1] = [(0.5, 3.0)]
    col(Event("partial", 1, "各位", t=T0 + 1.0, meta={"seg": 1}))
    col(Event("final", 1, "各位同事好。", t=T0 + 3.0, meta={"seg": 1, "rev": 6}))
    col(Event("translation", 1, "A", t=T0 + 3.1, meta={"seg": 1, "rev": 6, "seq": 1}))
    col(Event("translation", 1, "B", t=T0 + 3.5, meta={"seg": 1, "rev": 6, "seq": 2}))
    col(Event("translation", 1, "A", t=T0 + 4.0, meta={"seg": 1, "rev": 6, "seq": 3}))
    col.paints[1] = {
        ("dst", 1): {"which": "dst", "v": 1, "op": "append", "t": 3.1,
                     "rev": 6, "seq": 1, "tkind": "final", "h": bench.digest("A")},
        ("dst", 2): {"which": "dst", "v": 2, "op": "rewrite", "t": 4.05,
                     "rev": 6, "seq": 3, "tkind": "final", "h": bench.digest("A")},
    }

    row = mod.analyze(col, 1, True, frame_zero=0.0)[0]
    assert row["paint_dst_paired"] is True
    assert row["L6_paint_after_mt_ms"] == 50.0, "必须配 seq=3 的那次绘制"


def test_analyze_l6_missing_seq_is_unpaired() -> None:
    """第三次输出没画出来时记缺测，不能借第一次（同 rev 同文）。"""
    mod = _bench_mod()
    import echobridge.bench as bench
    from echobridge.events import Event

    bench._t0 = T0
    bench.clock.clear()
    was_enabled = bench.ENABLED
    bench.ENABLED = True
    try:
        for pos in (0.5, 3.0):
            bench.clock.add(pos, pos)
    finally:
        bench.ENABLED = was_enabled

    col = mod.Collector()
    col.clocks[1] = [(0.5, 3.0)]
    col(Event("partial", 1, "各位", t=T0 + 1.0, meta={"seg": 1}))
    col(Event("final", 1, "各位同事好。", t=T0 + 3.0, meta={"seg": 1, "rev": 6}))
    col(Event("translation", 1, "A", t=T0 + 3.1, meta={"seg": 1, "rev": 6, "seq": 1}))
    col(Event("translation", 1, "B", t=T0 + 3.5, meta={"seg": 1, "rev": 6, "seq": 2}))
    col(Event("translation", 1, "A", t=T0 + 4.0, meta={"seg": 1, "rev": 6, "seq": 3}))
    col.paints[1] = {
        ("dst", 1): {"which": "dst", "v": 1, "op": "append", "t": 3.1,
                     "rev": 6, "seq": 1, "tkind": "final", "h": bench.digest("A")},
    }

    row = mod.analyze(col, 1, True, frame_zero=0.0)[0]
    assert row["paint_dst_paired"] is False
    assert row["L6_paint_after_mt_ms"] is None


def test_engine_translation_error_is_failure_not_missing(monkeypatch) -> None:
    """翻译替身抛异常：账平、失败 1 条、缺失 0 条。"""
    mod = _bench_mod()
    import echobridge.bench as bench
    from echobridge.config import AppConfig
    from echobridge.engine import Engine

    col = mod.Collector()
    monkeypatch.setattr(
        bench, "note", lambda kind, **kw: mod._route({"kind": kind, **kw}, col)
    )

    class BoomMT:
        name = "boom"
        supports_context = False

        def translate(self, text, context=None, *, terms=None):
            raise RuntimeError("boom")

    eng = Engine(AppConfig(), lambda ev: None)
    eng._mt = BoomMT()
    eng._run_no = 1
    eng._enqueue_mt(1, "待译文本", 1, 1)
    eng._feeder_step()
    eng._stop.set()
    eng._mt_exit_ok.set()
    eng._mt_loop()          # 处理一条后退出

    rec = mod.summarize([], True, "", col, 0, 0.0, rounds=2)["mt"]["reconcile"]
    assert rec["submitted"] == 1, rec
    assert rec["failed"] == 1, rec
    assert rec["call_failed"] == 1 and rec["rejected"] == 0, rec
    assert rec["missing"] == 0 and rec["unknown"] == 0, rec
    assert rec["ok"] is True, rec


def test_analyze_l6_requires_event_seq_too() -> None:
    """事件端没有 seq 时，即使绘制端有，也必须缺测（A 的 −900ms 反例）。"""
    mod = _bench_mod()
    import echobridge.bench as bench
    from echobridge.events import Event

    bench._t0 = T0
    bench.clock.clear()
    was_enabled = bench.ENABLED
    bench.ENABLED = True
    try:
        for pos in (0.5, 3.0):
            bench.clock.add(pos, pos)
    finally:
        bench.ENABLED = was_enabled

    col = mod.Collector()
    col.clocks[1] = [(0.5, 3.0)]
    col(Event("partial", 1, "各位", t=T0 + 1.0, meta={"seg": 1}))
    col(Event("final", 1, "各位同事好。", t=T0 + 3.0, meta={"seg": 1, "rev": 6}))
    # 事件缺 seq
    col(Event("translation", 1, "Hello", t=T0 + 3.1, meta={"seg": 1, "rev": 6}))
    col.paints[1] = {
        ("dst", 1): {"which": "dst", "v": 1, "op": "append", "t": 3.1,
                     "rev": 6, "seq": 1, "tkind": "final", "h": bench.digest("Hello")},
    }

    row = mod.analyze(col, 1, True, frame_zero=0.0)[0]
    assert row["paint_dst_paired"] is False
    assert row["L6_paint_after_mt_ms"] is None


def test_mt_event_jsonl_contains_seq(tmp_path) -> None:
    """落盘复验：终译事件记录必须带 seq，A→B→A 才有据可查。"""
    import json

    import echobridge.bench as bench
    from echobridge.events import Event

    path = tmp_path / "events.jsonl"
    bench.bind(str(path))
    try:
        col = _bench_mod().Collector()
        for seq, txt in ((1, "A"), (2, "B"), (3, "A")):
            col(Event("translation", 1, txt, meta={"seg": 1, "rev": 6, "seq": seq}))
    finally:
        bench.close()

    lines = [
        json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()
    ]
    mts = [r for r in lines if r.get("kind") == "event" and r.get("ev") == "mt"]
    assert [r.get("seq") for r in mts] == [1, 2, 3]
    assert all(r.get("rev") == 6 for r in mts)


def test_draft_failure_and_final_success_balance(monkeypatch) -> None:
    """草稿失败只作诊断：不能算成定稿拒收，也不能变成未知结案。"""
    mod = _bench_mod()
    import types

    import echobridge.bench as bench
    from echobridge.config import AppConfig
    from echobridge.engine import Engine

    col = mod.Collector()
    monkeypatch.setattr(
        bench, "note", lambda kind, **kw: mod._route({"kind": kind, **kw}, col)
    )

    eng = Engine(AppConfig(), lambda ev: None)
    eng._mt = types.SimpleNamespace(name="baidu", supports_context=False)
    eng._run_no = 1
    eng._fail_mt(1, 1, "TimeoutError", draft=True)   # 草稿失败
    eng._enqueue_mt(2, "待译", 1, 2)                  # 定稿成功
    eng._publish_translation(2, "译文", 1)

    mt = mod.summarize([], True, "", col, 0, 0.0, rounds=2)["mt"]
    rec = mt["reconcile"]
    assert rec["ok"] is True, rec
    assert rec["failed"] == 0 and rec["missing"] == 0 and rec["unknown"] == 0, rec
    assert mt["draft_failures"] == 1, "草稿失败要单列诊断"


def _same_text_engine(monkeypatch, mod):
    import echobridge.bench as bench
    from echobridge.config import AppConfig
    from echobridge.engine import Engine

    col = mod.Collector()
    monkeypatch.setattr(
        bench, "note", lambda kind, **kw: mod._route({"kind": kind, **kw}, col)
    )

    class SameMT:
        name = "same"
        supports_context = False

        def translate(self, text, context=None, *, terms=None):
            return "SAME"

    eng = Engine(AppConfig(), lambda ev: None)
    eng._mt = SameMT()
    eng._run_no = 1
    return eng, col


def _drain(eng) -> None:
    eng._feeder_step()
    eng._stop.set()
    eng._mt_exit_ok.set()
    eng._mt_loop()
    eng._stop.clear()
    eng._mt_exit_ok.clear()


def test_same_version_same_text_is_duplicate_terminal(monkeypatch) -> None:
    """**同一原文版本**返回同文：真重复，记正常去重、不重发事件。"""
    mod = _bench_mod()
    eng, col = _same_text_engine(monkeypatch, mod)

    line = eng._book.get(1)
    line.apply_source("第一版")
    assert eng._publish_translation_ex(1, "SAME", 6, source_text="第一版") == (True, "ok")
    # 同版本再来一次同文：不是"新版结案"，是真重复
    assert eng._publish_translation_ex(1, "SAME", 6, source_text="第一版") == (
        False,
        "same_text",
    )
    assert line.mt_rev == 6, "真重复不该改版本"
    # 账本按理由码记去重（`_mt_loop` 收到 same_text 时走这条）
    eng._note_mt_suppressed(1, 6, "SAME", reason="same_text")
    assert col.mt_ledger["mt_dup"], col.mt_ledger


def test_newer_version_with_same_text_publishes_again(monkeypatch) -> None:
    """**新版**返回同文：不是重复——要更新 `mt_rev` 并重新上屏。

    原文只改标点时两版译文一字不差；界面在原文升版时已清掉旧译，
    这条再被记成 `mt_dup` 就永远拿不回译文（`mt_rev` 也停在旧版）。
    """
    mod = _bench_mod()
    eng, col = _same_text_engine(monkeypatch, mod)

    eng._enqueue_mt(1, "阀门保持开启。", 6, 1)
    _drain(eng)
    eng._enqueue_mt(1, "阀门保持开启！", 7, 1)   # 只改标点 → 译文同文
    _drain(eng)

    rec = mod.summarize([], True, "", col, 0, 0.0, rounds=2)["mt"]["reconcile"]
    assert rec["submitted"] == 2, rec
    assert rec["published"] == 2, rec
    assert rec["duplicates"] == 0, rec
    assert rec["missing"] == 0 and rec["unknown"] == 0, rec
    assert rec["ok"] is True, rec


def _src_aba_col(mod, bench, *, paint_vid: int, paint_t: float = 1.45):
    from echobridge.events import Event

    col = mod.Collector()
    col.clocks[1] = [(0.5, 2.0)]
    col(Event("partial", 1, "A", t=T0 + 1.0, meta={"seg": 1, "vid": 1}))
    col(Event("partial", 1, "B", t=T0 + 1.2, meta={"seg": 1, "vid": 2}))
    col(Event("partial", 1, "A", t=T0 + 1.4, meta={"seg": 1, "vid": 3}))
    col(Event("final", 1, "A", t=T0 + 2.0,
              meta={"seg": 1, "rev": 1, "vid": 3}))
    col.paints[1] = {
        ("src", paint_vid): {
            "which": "src", "v": paint_vid, "vid": paint_vid,
            "op": "append", "t": paint_t, "h": bench.digest("A"),
        },
    }
    return col


def test_analyze_l6_src_does_not_borrow_later_same_text_paint() -> None:
    """原文 A→B→A：只画了第三次，首条 partial（vid=1）必须缺测。"""
    mod = _bench_mod()
    import echobridge.bench as bench

    bench._t0 = T0
    bench.clock.clear()
    was_enabled = bench.ENABLED
    bench.ENABLED = True
    try:
        for pos in (0.5, 2.0):
            bench.clock.add(pos, pos)
    finally:
        bench.ENABLED = was_enabled

    col = _src_aba_col(mod, bench, paint_vid=3)
    row = mod.analyze(col, 1, True, frame_zero=0.0)[0]
    assert row["paint_src_paired"] is False
    assert row["L6_paint_after_partial_ms"] is None


def test_analyze_l6_src_pairs_first_vid() -> None:
    mod = _bench_mod()
    import echobridge.bench as bench

    bench._t0 = T0
    bench.clock.clear()
    was_enabled = bench.ENABLED
    bench.ENABLED = True
    try:
        for pos in (0.5, 2.0):
            bench.clock.add(pos, pos)
    finally:
        bench.ENABLED = was_enabled

    col = _src_aba_col(mod, bench, paint_vid=1, paint_t=1.05)
    row = mod.analyze(col, 1, True, frame_zero=0.0)[0]
    assert row["paint_src_paired"] is True
    assert row["L6_paint_after_partial_ms"] == 50.0


def test_unchanged_block_cannot_confirm_hidden_rewrite(monkeypatch) -> None:
    from PySide6.QtWidgets import QApplication

    from echobridge import bench
    from echobridge.config import AppConfig
    from echobridge.events import Event
    from echobridge.ui.panel import ControlPanel

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setattr(bench, "ENABLED", True)
    paints = []

    def note(kind, **rec):
        if kind == "paint" and rec["which"] == "src":
            paints.append((rec["vid"], rec["op"]))

    monkeypatch.setattr(bench, "note", note)
    app = QApplication.instance() or QApplication([])
    panel = ControlPanel(AppConfig())
    panel.resize(900, 700)
    panel.show()
    try:
        panel.apply_event(Event("final", 1, "第一句。旧的第二句。", meta={"vid": 1}))
        app.processEvents()
        first, changed = panel._blocks[1]
        assert paints == [(1, "append")]

        changed.hide()
        panel.apply_event(Event("final", 1, "第一句。新的第二句。", meta={"vid": 2}))
        first.src.repaint()
        app.processEvents()
        assert not changed.isVisible()
        assert paints == [(1, "append")]

        changed.show()
        app.processEvents()
        panel.scroll.ensureWidgetVisible(changed)
        changed.src.repaint()
        app.processEvents()
        assert paints == [(1, "append"), (2, "rewrite")]
    finally:
        panel.close()
        panel.deleteLater()
