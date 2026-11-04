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
          op=None, scroll=0, clip=False, outside=False, overlap=False, h=40, w=600):
    return {
        "t": t, "view": view, "seg": seg, "idx": idx, "src": src, "dst": dst,
        "y_view": y_view, "y_content": y_content, "vis": vis, "h": h, "w": w,
        "clip": clip, "outside": outside, "overlap": overlap,
        "active": False, "op": op, "scroll": scroll, "scroll_max": 1000,
        "scroll_visible": True, "text_width": w,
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


class _Paint:
    from PySide6.QtCore import QEvent as _E

    def type(self):
        return self._E.Type.Paint


def _label(owner, name: str, text: str = "文字") -> _Node:
    lab = _Node(name, text)
    lab.setParent(owner)
    return lab


def test_paint_before_expect_is_ignored():
    """预热内容的绘制不该被记到后来某次投递头上。"""
    probe = ub.PaintProbe()
    row = SegmentItem(1)
    lab = _label(row, "itemSrc")
    probe.eventFilter(lab, _Paint())          # 还没登记
    assert probe.pairs == []
    assert probe.ignored >= 1
    probe.expect("panel", 1, "src", 100.0)
    probe.eventFilter(lab, _Paint())
    assert len(probe.pairs) == 1
    assert probe.pairs[0][0] == "panel" and probe.pairs[0][2] == "src"


def test_empty_label_paint_is_ignored():
    """空标签的绘制不算"内容上屏"（字幕条没译文时会先摆一个空标签）。"""
    probe = ub.PaintProbe()
    row = SubtitleRow(2)
    lab = _label(row, "dst", text="   ")
    probe.expect("overlay", 2, "dst", 100.0)
    probe.eventFilter(lab, _Paint())
    assert probe.pairs == []


def test_two_views_pair_separately():
    """同一段在两个视图各画一次，要分别配对，不能互相顶掉。"""
    probe = ub.PaintProbe()
    p_row, o_row = SegmentItem(3), SubtitleRow(3)
    p_lab, o_lab = _label(p_row, "itemDst"), _label(o_row, "dstDraft")
    probe.expect("panel", 3, "dst", 100.0)
    probe.expect("overlay", 3, "dst", 100.0)
    probe.eventFilter(o_lab, _Paint())        # 字幕条先画
    probe.eventFilter(p_lab, _Paint())        # 主面板后画
    views = sorted(p[0] for p in probe.pairs)
    assert views == ["overlay", "panel"]
    assert all(p[2] == "dst" for p in probe.pairs)


def test_draft_label_name_still_matches_channel():
    """字幕条把草稿译文标成 `dstDraft`——只认精确 "dst" 会让它永远配不上。"""
    probe = ub.PaintProbe()
    row = SubtitleRow(4)
    lab = _label(row, "dstDraft")
    probe.expect("overlay", 4, "dst", 100.0)
    probe.eventFilter(lab, _Paint())
    assert len(probe.pairs) == 1


def test_suspended_paint_is_ignored():
    """截图（render）会触发绘制，那段不能算进延迟。"""
    probe = ub.PaintProbe()
    row = SegmentItem(5)
    lab = _label(row, "itemSrc")
    probe.expect("panel", 5, "src", 100.0)
    probe.suspend()
    probe.eventFilter(lab, _Paint())
    assert probe.pairs == []
    probe.resume()
    probe.eventFilter(lab, _Paint())
    assert len(probe.pairs) == 1


def test_negative_latency_is_reported_not_clamped():
    """绘制早于投递 → 配对失败，单独返回，不截零、不混进正常值。"""
    pairs = [("panel", 1, "src", 200.0, 199.9)]     # 早 100µs
    out, fails, negs = ub.pair_latencies(pairs, {})
    assert out["panel"]["src"] == []
    assert len(negs) == 1 and negs[0]["ms"] < 0
    assert fails == []


def test_pending_without_paint_is_a_failure_with_reason():
    pairs = [("panel", 1, "src", 100.000, 100.012)]     # 12ms
    out, fails, negs = ub.pair_latencies(pairs, {("overlay", 1, "dst"): "hidden_before_paint"})
    assert out["panel"]["src"] == [pytest.approx(12.0)]
    assert fails[0]["reason"] == "hidden_before_paint"
    assert negs == []
