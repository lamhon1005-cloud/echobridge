"""UI 基线的指标算法。**不需要 Qt**——纯函数先钉死口径，再谈界面好不好。"""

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
    """正常出字：新文本以旧文本开头 → 只算追加，改写量为 0。"""
    assert ub.classify_change("各位同事", "各位同事今天上午") == ("append", 0, 4)


def test_shrink_counts_deleted_chars():
    assert ub.classify_change("各位同事今天上午", "各位同事") == ("shrink", 4, 0)


def test_middle_revision_counts_replaced_chars():
    """改写：公共前缀之后的旧字被换掉，changed 就是那截的长度。"""
    kind, changed, added = ub.classify_change(
        "我们会看到一个比较好的监察机会", "我们会看到一个比较好的建仓的机会"
    )
    assert kind == "rewrite"
    assert changed == 4          # 监察机会 → 建仓的机会（旧字 4 个被换）
    assert added == 5


def test_identical_text_is_same():
    assert ub.classify_change("一样", "一样") == ("same", 0, 0)


def test_common_prefix_handles_empty_and_prefix():
    assert ub.common_prefix("", "abc") == 0
    assert ub.common_prefix("abc", "abcd") == 3
    assert ub.common_prefix("abc", "abd") == 2


# ------------------------------------------------------------------ 汇总口径
def _snap(t, view, seg, idx, src, dst, y=0, clip=False, outside=False, overlap=False):
    return {
        "t": t, "view": view, "seg": seg, "idx": idx,
        "text": f"{src}\u0001{dst}", "src": src, "dst": dst,
        "y": y, "h": 40, "w": 600,
        "clip": clip, "outside": outside, "overlap": overlap,
        "visible": True, "is_mt": bool(dst),
    }


TICKS = [0.0, 0.04, 0.08, 0.12]


def test_growth_and_translation_are_separated():
    """原文只会长、译文晚到：原文改写必须是 0，译文改写单独算。"""
    snaps = [
        _snap(0.0, "panel", 1, 0, "各位同事", ""),
        _snap(0.04, "panel", 1, 0, "各位同事今天", ""),
        _snap(0.08, "panel", 1, 0, "各位同事今天上午", "Colleagues"),
        _snap(0.12, "panel", 1, 0, "各位同事今天上午", "Colleagues, this morning"),
    ]
    m = ub.summarize(snaps, TICKS, [])
    p = m["panel"]
    assert p["src"]["rewrite"] == 0, p["src"]
    assert p["src"]["added_chars"] == 4          # "今天" + "上午" 各 2 字，只加不换
    assert p["dst"]["added_chars"] == 24   # 先 10 字，再补 14 字
    assert p["dst"]["rewrite"] == 0


def test_rewrite_chars_are_counted_on_the_right_channel():
    snaps = [
        _snap(0.0, "panel", 1, 0, "我们会看到一个比较好的监察机会", ""),
        _snap(0.04, "panel", 1, 0, "我们会看到一个比较好的建仓的机会", "We see a window"),
        _snap(0.08, "panel", 1, 0, "我们会看到一个比较好的建仓的机会", "We see a good window"),
    ]
    m = ub.summarize(snaps, TICKS, [])
    assert m["panel"]["src"]["rewrite"] == 1
    assert m["panel"]["src"]["rewrite_chars"] >= 3
    assert m["panel"]["dst"]["rewrite"] == 1
    assert m["panel"]["dst"]["max_rewrite_chars"] >= 5


def test_position_jump_only_counts_when_text_is_unchanged():
    """文本没变、位置变了才算"被顶动"；文本自己在长导致的高度变化不算。"""
    snaps = [
        _snap(0.0, "panel", 1, 0, "第一句。", "", y=0),
        _snap(0.04, "panel", 1, 0, "第一句。", "", y=40),      # 被顶动 → 计 1 次
        _snap(0.08, "panel", 1, 0, "第一句。第二句。", "", y=80),  # 文本变了 → 不计
    ]
    m = ub.summarize(snaps, TICKS, [])
    assert m["panel"]["jump_count"] == 1
    assert m["panel"]["jump_max_px"] == 40


def test_clip_and_outside_rates():
    snaps = [
        _snap(0.0, "overlay", 1, 0, "a", "b", clip=True),
        _snap(0.04, "overlay", 1, 0, "a", "b", clip=False, outside=True),
        _snap(0.08, "overlay", 2, 0, "c", "d"),
        _snap(0.12, "overlay", 2, 0, "c", "d"),
    ]
    m = ub.summarize(snaps, TICKS, [])
    assert m["overlay"]["clip_rate"] == pytest.approx(0.25)
    assert m["overlay"]["outside_rate"] == pytest.approx(0.25)


def test_occlusion_counts_history_missing_from_overlay():
    """主面板有 2 段、字幕条只显示最新 1 段 → 历史遮挡 1 段。"""
    snaps = [
        _snap(0.0, "panel", 1, 0, "一。", ""), _snap(0.0, "overlay", 1, 0, "一。", ""),
        _snap(0.04, "panel", 1, 0, "一。", ""), _snap(0.04, "overlay", 2, 0, "二。", ""),
        _snap(0.08, "panel", 2, 0, "二。", ""), _snap(0.08, "overlay", 2, 0, "二。", ""),
        _snap(0.12, "panel", 2, 0, "二。", ""), _snap(0.12, "overlay", 2, 0, "二。", ""),
    ]
    m = ub.summarize(snaps, TICKS, [])
    assert m["occlusion"]["hidden_max"] >= 1


def test_latency_uses_first_event_per_segment_only():
    """同一段后面的 partial 不该把延迟摊薄。"""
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
    assert m["ui_latency"]["first_src"]["n"] == 1
    assert m["ui_latency"]["first_src"]["p50_ms"] == pytest.approx(0.0)
    assert m["ui_latency"]["first_mt"]["p50_ms"] == pytest.approx(0.0)


def test_no_change_means_zero_rewrites():
    """一整段没有任何变化时不能凭空报出改写量（防止指标虚高）。"""
    snaps = [_snap(t, "panel", 1, 0, "稳定的一句。", "A stable line.") for t in TICKS]
    m = ub.summarize(snaps, TICKS, [])
    for ch in ("src", "dst"):
        assert m["panel"][ch]["rewrite"] == 0
        assert m["panel"][ch]["added_chars"] == 0
    assert m["panel"]["jump_count"] == 0


def test_summary_is_json_serialisable():
    """结果要能直接落盘给下一轮对比。"""
    import json

    snaps = [_snap(0.0, "panel", 1, 0, "一句。", "One line.")]
    json.dumps(ub.summarize(snaps, [0.0], []), ensure_ascii=False)
