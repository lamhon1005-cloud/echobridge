"""UI 基线的指标算法。**不需要 Qt**——纯函数先钉死口径，再谈界面好不好。

这里重点钉三件容易糊的事：
1. 「屏幕上看不见的块动了」不算可见跳动；
2. 「内容坐标变了、屏幕位置没变」不算可见跳动；
3. 「上一句→下一句」要区分**同屏 / 无缝替换 / 空拍**，不能一律叫"断档"。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load():
    spec = importlib.util.spec_from_file_location("_ui_baseline", ROOT / "tools" / "ui_baseline.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_ui_baseline"] = mod
    spec.loader.exec_module(mod)
    return mod


ub = _load()


# ------------------------------------------------------------------ 变化分类
def test_append_is_not_a_rewrite():
    assert ub.classify_change("各位同事", "各位同事今天上午") == ("append", 0, 4)


def test_shrink_counts_deleted_chars():
    assert ub.classify_change("各位同事今天上午", "各位同事") == ("shrink", 4, 0)


def test_middle_revision_counts_replaced_chars():
    kind, changed, added = ub.classify_change(
        "我们会看到一个比较好的监察机会", "我们会看到一个比较好的建仓的机会"
    )
    assert kind == "rewrite"
    assert changed == 4
    assert added == 5


def test_identical_text_is_same():
    assert ub.classify_change("一样", "一样") == ("same", 0, 0)


def test_common_prefix_handles_empty_and_prefix():
    assert ub.common_prefix("", "abc") == 0
    assert ub.common_prefix("abc", "abcd") == 3
    assert ub.common_prefix("abc", "abd") == 2


# ------------------------------------------------------------------ 跳动分桶
def _snap(t, view, seg, idx, src, dst, y_view=0, y_content=0, vis=1.0,
          op=None, scroll=0, clip=False, outside=False, overlap=False, h=40, w=600,
          shown=None, want=None, avail=None):
    return {
        "t": t, "view": view, "seg": seg, "idx": idx, "src": src, "dst": dst,
        "y_view": y_view, "y_content": y_content, "vis": vis, "h": h, "w": w,
        "clip": clip, "outside": outside, "overlap": overlap,
        "active": False, "op": op, "scroll": scroll, "scroll_max": 1000,
        "scroll_visible": True, "text_width": w,
        "shown": shown, "want": want, "avail": avail,
    }


def test_visible_jump_requires_both_ticks_on_screen():
    """屏外的块怎么动都不算可见跳动。"""
    a = _snap(0.0, "panel", 1, 0, "一句。", "", y_view=-200, vis=0.0, y_content=0)
    b = _snap(0.04, "panel", 1, 0, "一句。", "", y_view=-160, vis=0.0, y_content=80)
    assert ub._jump_bucket(a, b) == "offscreen"


def test_content_move_without_screen_move_is_not_a_jump():
    """内容坐标变了、但被滚动抵消、屏幕位置没变 → 不是观众看到的跳动。"""
    a = _snap(0.0, "panel", 1, 0, "一句。", "", y_view=100, y_content=100, scroll=0)
    b = _snap(0.04, "panel", 1, 0, "一句。", "", y_view=100, y_content=140, scroll=40)
    assert ub._jump_bucket(a, b) == "content_only"


def test_scroll_is_its_own_bucket():
    a = _snap(0.0, "panel", 1, 0, "一句。", "", y_view=100, scroll=0)
    b = _snap(0.04, "panel", 1, 0, "一句。", "", y_view=60, scroll=40)
    assert ub._jump_bucket(a, b) == "scroll"


def test_resize_ticks_are_listed_separately():
    a = _snap(0.0, "overlay", 1, 0, "一句。", "A line.", y_view=40)
    b = _snap(0.04, "overlay", 1, 0, "一句。", "A line.", y_view=60, op="字号→40")
    assert ub._jump_bucket(a, b) == "op"


def test_visible_jump_is_the_acceptance_bucket():
    a = _snap(0.0, "panel", 1, 0, "一句。", "", y_view=100)
    b = _snap(0.04, "panel", 1, 0, "一句。", "", y_view=160)
    assert ub._jump_bucket(a, b) == "visible"


def test_text_change_never_counts_as_jump():
    a = _snap(0.0, "panel", 1, 0, "一句", "one")
    b = _snap(0.04, "panel", 1, 0, "一句。", "one.", y_view=60)
    assert ub._jump_bucket(a, b) is None


def test_summary_separates_buckets():
    snaps = [
        _snap(0.00, "panel", 1, 0, "一句。", "", y_view=100, y_content=100),
        _snap(0.04, "panel", 1, 0, "一句。", "", y_view=160, y_content=160),   # visible
        _snap(0.08, "panel", 1, 0, "一句。", "", y_view=160, y_content=200),   # content_only
        _snap(0.12, "panel", 1, 0, "一句。", "", y_view=120, y_content=200, scroll=40),  # scroll
        _snap(0.16, "panel", 1, 0, "一句。", "", y_view=180, y_content=220, op="字号→40"),
    ]
    m = ub.summarize(snaps, [0.0, 0.04, 0.08, 0.12, 0.16], [])
    j = m["panel"]["jump"]
    assert j["visible"]["count"] == 1
    assert j["content_only"]["count"] == 1
    assert j["scroll"]["count"] == 1
    assert j["op"]["count"] == 1


# ------------------------------------------------------------------ 交接分类
def _overlay_ticks(seg, ticks, src="一句。", dst="One."):
    return [_snap(t, "overlay", seg, 0, src, dst, vis=1.0) for t in ticks]


def _ticks(n):
    return [round(i * ub.TICK, 3) for i in range(n)]


def test_handover_seamless_replace_is_not_a_gap():
    """上一段最后一拍的下一个拍就是下一段第一拍 → 无缝替换，不是断档。"""
    ts = _ticks(4)
    snaps = _overlay_ticks(1, ts[:2]) + _overlay_ticks(2, ts[2:])
    h = ub.handover(snaps, ts)
    assert h["replace_count"] == 1
    assert h["gap_count"] == 0


def test_handover_one_empty_tick_is_a_gap():
    ts = _ticks(4)
    snaps = _overlay_ticks(1, ts[:2]) + _overlay_ticks(2, ts[3:])
    h = ub.handover(snaps, ts)
    assert h["gap_count"] == 1
    assert h["gap_max_s"] == pytest.approx(ub.TICK)


def test_handover_overlap_is_reported_separately():
    ts = _ticks(4)
    snaps = _overlay_ticks(1, ts[:3]) + _overlay_ticks(2, ts[2:])
    h = ub.handover(snaps, ts)
    assert h["overlap_count"] == 1
    assert h["overlap_p50_s"] == pytest.approx(ub.TICK)
    assert h["gap_count"] == 0


def test_handover_flags_old_segment_reappearing():
    """旧段消失后又出现 → 说明块被回收/复用顺序错了，必须报出来。"""
    ts = _ticks(5)
    snaps = _overlay_ticks(1, [ts[0], ts[1], ts[3]])
    h = ub.handover(snaps, ts)
    assert h["reappear_count"] == 1


def test_handover_ignores_invisible_rows():
    ts = _ticks(3)
    snaps = _overlay_ticks(1, ts[:2]) + [
        _snap(ts[2], "overlay", 2, 0, "二句。", "Two.", vis=0.0)
    ]
    h = ub.handover(snaps, ts)
    assert h["segments"] == 1


# ------------------------------------------------------------------ 汇总口径
def test_growth_and_translation_are_separated():
    snaps = [
        _snap(0.00, "panel", 1, 0, "各位同事", ""),
        _snap(0.04, "panel", 1, 0, "各位同事今天", ""),
        _snap(0.08, "panel", 1, 0, "各位同事今天上午", "Colleagues"),
        _snap(0.12, "panel", 1, 0, "各位同事今天上午", "Colleagues, this morning"),
    ]
    m = ub.summarize(snaps, [0.0, 0.04, 0.08, 0.12], [])
    p = m["panel"]
    assert p["src"]["rewrite"] == 0
    assert p["src"]["added_chars"] == 4
    assert p["dst"]["added_chars"] == 24
    assert p["dst"]["rewrite"] == 0


def test_rewrite_chars_are_counted_on_the_right_channel():
    snaps = [
        _snap(0.00, "panel", 1, 0, "我们会看到一个比较好的监察机会", ""),
        _snap(0.04, "panel", 1, 0, "我们会看到一个比较好的建仓的机会", "We see a window"),
        _snap(0.08, "panel", 1, 0, "我们会看到一个比较好的建仓的机会", "We see a good window"),
    ]
    m = ub.summarize(snaps, [0.0, 0.04, 0.08], [])
    assert m["panel"]["src"]["rewrite"] == 1
    assert m["panel"]["src"]["rewrite_chars"] >= 3
    assert m["panel"]["dst"]["rewrite"] == 1
    assert m["panel"]["dst"]["max_rewrite_chars"] >= 5


def test_clip_and_outside_rates():
    snaps = [
        _snap(0.00, "overlay", 1, 0, "a", "b", clip=True),
        _snap(0.04, "overlay", 1, 0, "a", "b", outside=True),
        _snap(0.08, "overlay", 2, 0, "c", "d"),
        _snap(0.12, "overlay", 2, 0, "c", "d"),
    ]
    m = ub.summarize(snaps, [0.0, 0.04, 0.08, 0.12], [])
    assert m["overlay"]["clip_rate"] == pytest.approx(0.25)
    assert m["overlay"]["outside_rate"] == pytest.approx(0.25)


def test_visible_block_ratio_guards_against_hiding_content():
    """把块藏起来能让跳动变少，但可见比会掉——两个数要一起看。"""
    snaps = [
        _snap(0.00, "panel", 1, 0, "一。", "", vis=1.0),
        _snap(0.04, "panel", 2, 0, "二。", "", vis=0.0),
    ]
    m = ub.summarize(snaps, [0.0, 0.04], [])
    assert m["panel"]["visible_block_ratio"] == pytest.approx(0.5)


def test_occlusion_counts_history_missing_from_overlay():
    snaps = [
        _snap(0.00, "panel", 1, 0, "一。", ""), _snap(0.00, "overlay", 1, 0, "一。", ""),
        _snap(0.04, "panel", 1, 0, "一。", ""), _snap(0.04, "overlay", 2, 0, "二。", ""),
        _snap(0.08, "panel", 2, 0, "二。", ""), _snap(0.08, "overlay", 2, 0, "二。", ""),
    ]
    m = ub.summarize(snaps, [0.0, 0.04, 0.08], [])
    assert m["occlusion"]["hidden_max"] >= 1


def test_sample_quantization_uses_first_event_per_segment_only():
    events = [
        {"t": 1.00, "kind": "partial", "seg_id": 7, "text": "a"},
        {"t": 1.20, "kind": "partial", "seg_id": 7, "text": "ab"},
        {"t": 1.60, "kind": "translation", "seg_id": 7, "text": "A"},
    ]
    snaps = [
        _snap(0.96, "panel", 7, 0, "", ""),
        _snap(1.00, "panel", 7, 0, "a", ""),
        _snap(1.60, "panel", 7, 0, "ab", "A"),
    ]
    m = ub.summarize(snaps, [0.96, 1.00, 1.60], events)
    q = m["sample_quantization"]
    assert q["src"]["n"] == 1
    assert q["src"]["p50_ms"] == pytest.approx(0.0)
    assert q["dst"]["p50_ms"] == pytest.approx(0.0)
    assert "不是 UI 延迟" in q["note"]


def test_no_change_means_zero_rewrites():
    snaps = [_snap(t, "panel", 1, 0, "稳定的一句。", "A stable line.") for t in _ticks(4)]
    m = ub.summarize(snaps, _ticks(4), [])
    for ch in ("src", "dst"):
        assert m["panel"][ch]["rewrite"] == 0
        assert m["panel"][ch]["added_chars"] == 0
    assert m["panel"]["jump"]["visible"]["count"] == 0


def test_script_order_is_preserved_for_equal_timestamps():
    """同一时刻的 partial/final 不能因为种类不同被重排——那会改掉真实先后。"""
    import json
    import tempfile

    rows = [
        {"t": 1.0, "kind": "partial", "seg_id": 1, "text": "a"},
        {"t": 1.0, "kind": "final", "seg_id": 1, "text": "a"},
        {"t": 1.0, "kind": "sealed", "seg_id": 1, "text": ""},
    ]
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")
        path = Path(fh.name)
    try:
        got = [r["kind"] for r in ub.load_script(path)]
    finally:
        path.unlink()
    assert got == ["partial", "final", "sealed"]


def test_summary_is_json_serialisable():
    import json

    snaps = [_snap(0.0, "panel", 1, 0, "一句。", "One line.")]
    json.dumps(ub.summarize(snaps, [0.0], []), ensure_ascii=False)

# ------------------------------------------------------------ 绘制配对（探针）
class _Node:
    """最小的控件替身：只有探针真正用到的几个方法。"""

    def __init__(self, name: str = "", text: str = "", visible: bool = True) -> None:
        self._name = name
        self._text = text
        self._visible = visible
        self._parent = None

    def objectName(self) -> str:  # noqa: N802
        return self._name

    def text(self) -> str:
        return self._text

    def isVisible(self) -> bool:  # noqa: N802
        return self._visible

    def parent(self):
        return self._parent

    def setParent(self, p) -> None:  # noqa: N802
        self._parent = p


class SegmentItem(_Node):
    def __init__(self, seg: int) -> None:
        super().__init__()
        self.seg_id = seg


class SubtitleRow(_Node):
    def __init__(self, seg: int) -> None:
        super().__init__()
        self.seg_id = seg


class _Owner:
    """只提供 `_blocks`：探针要用它把控件换算成块号。"""

    def __init__(self, rows: dict) -> None:
        self._blocks = rows


class _Paint:
    from PySide6.QtCore import QEvent as _E

    def type(self):
        return self._E.Type.Paint


def _rig(view="panel", seg=1, n_blocks=1, name="itemSrc"):
    """造一条 `(行, 若干块标签)` 的架子，返回 (probe, rows, labels)。"""
    rows, labels = [], []
    for _ in range(n_blocks):
        row = SegmentItem(seg) if view == "panel" else SubtitleRow(seg)
        lab = _Node(name, "")
        lab.setParent(row)
        rows.append(row)
        labels.append(lab)
    probe = ub.PaintProbe({view: _Owner({seg: rows})})
    return probe, rows, labels


# ---- 同一次刷写的多块：是"同时出现的内容"，不是"版本取代" ----------------
def test_same_batch_multiple_blocks_merge_into_one_dispatch():
    probe, rows, labels = _rig(n_blocks=2)
    probe.begin_batch()
    probe.note_update("panel", 1, "src", 0, "第一块")
    probe.note_update("panel", 1, "src", 1, "第二块")
    probe.end_batch()
    assert len(probe.all) == 1
    d = probe.all[0]
    assert d.state == "open"
    assert d.changed == {0: "第一块", 1: "第二块"}
    assert not [x for x in probe.all if x.state == "superseded"]


def test_cross_batch_update_does_supersede():
    """跨批次才是真取代：前一次还没画出来就被新内容盖掉。"""
    probe, rows, labels = _rig()
    probe.begin_batch()
    probe.note_update("panel", 1, "src", 0, "第一版")
    probe.end_batch()
    probe.begin_batch()
    probe.note_update("panel", 1, "src", 0, "第二版")
    probe.end_batch()
    assert [d.state for d in probe.all] == ["superseded", "open"]
    labels[0]._text = "第二版"
    probe.eventFilter(labels[0], _Paint())
    assert [d.state for d in probe.all] == ["superseded", "painted"]


# ---- 来源：有事件 / 无事件 ------------------------------------------------
def test_event_origin_vs_update_origin_are_separated():
    probe, rows, labels = _rig()
    probe.begin_batch()
    probe.note_event("panel", 1, "src", 100.0)
    probe.note_update("panel", 1, "src", 0, "有事件")
    probe.end_batch()
    probe.begin_batch()
    probe.note_update("panel", 1, "src", 0, "无事件")     # 例如窗口缩放
    probe.end_batch()
    assert [d.origin for d in probe.all] == ["event", "update"]

    # 只有事件来源才进延迟；无来源那条哪怕画了也不算
    probe.open.clear()
    for d in probe.all:
        d.state, d.paint_at = "painted", d.at + 0.01
    acc = ub.summarize_dispatch(probe)
    assert acc["counts"]["event_origin"] == 1
    assert acc["counts"]["update_origin"] == 1
    assert acc["dispatch_latency"]["panel"]["src"]["n"] == 1
    assert acc["row_first"]["panel"]["src"]["n"] == 1


def test_update_without_event_does_not_borrow_later_event_time():
    """无来源更新不能挂在后面某次事件上（旧版就是这么算出负值的）。"""
    probe, rows, labels = _rig()
    probe.begin_batch()
    probe.note_update("panel", 1, "src", 0, "缩放触发")
    probe.end_batch()
    assert len(probe.pending_event) == 0
    assert probe.all[0].origin == "update"
    assert probe.all[0].at == probe.all[0].update_at


def test_late_event_is_dropped_when_batch_wrote_nothing():
    """立即重排的事件一块都没写 → 它自己那条事件时刻必须清掉。"""
    probe, rows, labels = _rig()
    tok = probe.note_event("panel", 1, "dst", 100.0)
    probe.settle_after([tok], immediate=True)
    assert probe.pending_event == {}
    assert probe.skipped[-1]["reason"] == "no_visible_change"


def test_partial_event_survives_settle_because_it_is_deferred():
    """partial 要等 50ms 批处理，这一刻没写是正常的。"""
    probe, rows, labels = _rig()
    tok = probe.note_event("panel", 1, "src", 100.0)
    probe.settle_after([tok], immediate=False)
    assert ("panel", 1, "src") in probe.pending_event


# ---- 结案只能清自己那几条（复核阻断项） -------------------------------
def test_settle_does_not_clear_other_rows_pending_partial():
    """行 2 的无变化译文事件，不能清掉行 1 正在等 50ms 刷新的原文登记。"""
    probe, rows, labels = _rig(seg=1)
    probe._owners = None
    tok_row1 = probe.note_event("panel", 1, "src", 100.0)      # 行 1 的 partial
    tok_row2 = probe.note_event("panel", 2, "dst", 140.0)      # 行 2 的译文
    probe.settle_after([tok_row2], immediate=True)             # 只结案行 2
    assert ("panel", 2, "dst") not in probe.pending_event
    assert probe.pending_event.get(("panel", 1, "src")) == 100.0


def test_repeated_partial_keeps_the_earliest_start():
    """同一条通道连来两次 partial：起点取最早那个，第二次不新建登记。"""
    probe, rows, labels = _rig()
    first = probe.note_event("panel", 1, "src", 100.0)
    second = probe.note_event("panel", 1, "src", 160.0)
    assert first is not None
    assert second is None                      # 不拥有，结案时也就清不到它
    assert probe.pending_event[("panel", 1, "src")] == 100.0


def test_settle_resolves_each_view_separately():
    """一个视图更新了、另一个没更新：只结案没更新的那一路。"""
    probe, rows, labels = _rig()
    tok_panel = probe.note_event("panel", 1, "dst", 100.0)
    tok_overlay = probe.note_event("overlay", 1, "dst", 100.0)
    probe.begin_batch()
    probe.note_update("panel", 1, "dst", 0, "只更新了主面板")
    probe.end_batch()
    probe.settle_after([tok_panel, tok_overlay], immediate=True)
    assert ("panel", 1, "dst") not in probe.pending_event     # 已被更新消费
    assert ("overlay", 1, "dst") not in probe.pending_event   # 无变化，被结案
    assert probe.all[0].origin == "event"
    assert not [x for x in probe.skipped if x["reason"] == "no_visible_change"
                and x["view"] == "panel"]


# ---- 闭合条件 -------------------------------------------------------------
def test_paint_closes_only_matching_block_and_text():
    probe, rows, labels = _rig()
    probe.begin_batch()
    probe.note_event("panel", 1, "src", 100.0)
    probe.note_update("panel", 1, "src", 0, "新文字")
    probe.end_batch()
    labels[0]._text = "旧文字"
    probe.eventFilter(labels[0], _Paint())
    assert probe.all[0].state == "open"           # 画的是旧文字 → 不闭合
    assert probe.stale[-1]["reason"] == "old_text"
    labels[0]._text = "新文字"
    probe.eventFilter(labels[0], _Paint())
    assert probe.all[0].state == "painted"


def test_paint_of_unchanged_block_does_not_close():
    """同一行里没变的另一块先重绘，不能算这次更新已上屏。"""
    probe, rows, labels = _rig(n_blocks=2)
    probe.begin_batch()
    probe.note_update("panel", 1, "src", 1, "新文字")     # 这次只改块 1
    probe.end_batch()
    labels[0]._text = "没变的那块"
    probe.eventFilter(labels[0], _Paint())                 # 先画块 0
    assert probe.all[0].state == "open"
    assert probe.stale[-1]["reason"] == "unchanged_block"
    labels[1]._text = "新文字"
    probe.eventFilter(labels[1], _Paint())
    assert probe.all[0].state == "painted"


def test_empty_and_unchanged_text_are_not_registered():
    probe, rows, labels = _rig()
    probe.begin_batch()
    assert probe.note_update("panel", 1, "dst", 0, "   ") is None
    probe.end_batch()
    assert probe.all == []
    assert probe.skipped[-1]["reason"] == "empty_text"


# ---- 账目与负值 ------------------------------------------------------------
def test_account_reconciles_all_states():
    probe, rows, labels = _rig()
    probe.begin_batch()
    probe.note_update("panel", 1, "src", 0, "A")
    probe.end_batch()
    probe.begin_batch()
    probe.note_update("panel", 1, "src", 0, "B")      # 取代 A
    probe.end_batch()
    probe.begin_batch()
    probe.note_update("panel", 1, "dst", 0, "C")
    probe.end_batch()
    labels[0]._text = "B"
    probe.eventFilter(labels[0], _Paint())
    acc = ub.summarize_dispatch(probe)
    c = acc["counts"]
    assert c["registered"] == 3
    assert c["painted"] == 1 and c["superseded"] == 1 and c["open"] == 1
    assert c["registered"] == c["painted"] + c["superseded"] + c["open"]


def test_negative_is_caught_on_both_paths():
    """逐次更新与行级两条路径都要查负值，不能只查一条。"""
    probe, rows, labels = _rig()
    probe.begin_batch()
    probe.note_event("panel", 1, "src", 200.0)
    d = probe.note_update("panel", 1, "src", 0, "文字")
    probe.end_batch()
    d.state, d.paint_at = "painted", 199.9
    acc = ub.summarize_dispatch(probe)
    assert acc["dispatch_latency"]["panel"]["src"]["n"] == 0
    assert acc["row_first"]["panel"]["src"]["n"] == 0
    scopes = {n["scope"] for n in acc["negative"]}
    assert scopes == {"dispatch", "row"}


def test_suspended_paint_is_ignored():
    """截图（render）会触发绘制，那段不能算进延迟。"""
    probe, rows, labels = _rig()
    probe.begin_batch()
    probe.note_update("panel", 1, "src", 0, "文字")
    probe.end_batch()
    labels[0]._text = "文字"
    probe.suspend()
    probe.eventFilter(labels[0], _Paint())
    assert probe.all[0].state == "open"
    probe.resume()
    probe.eventFilter(labels[0], _Paint())
    assert probe.all[0].state == "painted"


def test_empty_label_paint_is_ignored():
    probe, rows, labels = _rig()
    probe.begin_batch()
    probe.note_update("panel", 1, "src", 0, "文字")
    probe.end_batch()
    labels[0]._text = "   "
    probe.eventFilter(labels[0], _Paint())
    assert probe.paints == 0


# ------------------------------------------------------------ 视口取图
def test_clip_band_skips_blocks_outside_view():
    assert ub.clip_band(0, 40, 0, 600) == (0, 40)
    assert ub.clip_band(100, 40, 200, 600) is None      # 在上面
    assert ub.clip_band(900, 40, 0, 600) is None        # 在下面


def test_clip_band_handles_scroll_beyond_4000px():
    """长历史滚到 4000px 以外，仍要算出正确的视口位置（旧实现会截断）。"""
    assert ub.clip_band(4200, 40, 4100, 600) == (100, 40)
    assert ub.clip_band(4000, 40, 4100, 600) is None
    vy, h = ub.clip_band(4090, 40, 4100, 600)
    assert vy == -10 and h == 40


# ------------------------------------------------------------ 两展示块
def test_multi_block_counts_ticks_with_two_visible():
    """两块同屏的拍数与时长：逐拍数可见段，不靠最大最小值猜。"""
    ts = _ticks(5)
    snaps = [_snap(t, "overlay", 1, 0, "a", "b", shown=2, want=2) for t in ts]
    snaps += [_snap(t, "overlay", 2, 0, "c", "d", shown=2, want=2) for t in ts[2:]]
    mb = ub.multi_block(snaps, ts)
    assert mb["max_simultaneous"] == 2
    assert mb["ticks_2plus"] == 3          # ts[2] 起两段同时在
    assert mb["co_visible_total_s"] == pytest.approx(3 * ub.TICK, abs=1e-6)
    assert mb["trim_ticks"] == 0           # 想要 2 块、实留 2 块


def test_multi_block_reports_height_budget_trim():
    """想要 2 块、实际有 2 行、却只留 1 行 —— 这才是"历史块先退出"。"""
    ts = _ticks(4)
    snaps = [_snap(t, "overlay", 1, 0, "a", "b", shown=1, want=2, avail=2) for t in ts]
    mb = ub.multi_block(snaps, ts)
    assert mb["want_blocks"] == 2
    assert mb["shown_min"] == 1
    assert mb["trim_ticks"] == 4
    assert mb["trim_ratio"] == pytest.approx(1.0)
    assert mb["ticks_2plus"] == 0


def test_single_row_is_not_counted_as_trimmed():
    """只有一句话时 `want=2` 但只有 1 行——那不是被预算裁掉，不能算 trim。"""
    ts = _ticks(3)
    snaps = [_snap(t, "overlay", 1, 0, "a", "b", shown=1, want=2, avail=1) for t in ts]
    mb = ub.multi_block(snaps, ts)
    assert mb["trim_ticks"] == 0
    assert mb["trim_ratio"] == pytest.approx(0.0)
