"""悬浮字幕术语高亮：默认译文非粗体、双边同步、裁切/克隆同步、terms 模式屏蔽整句。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from echobridge.config import AppConfig
from echobridge.events import Event
from echobridge.ui import overlay as O


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _ov(qapp, mode: str = "interp", display: str = "both") -> O.Overlay:
    cfg = AppConfig()
    cfg.mode = mode
    cfg.asr.provider = "baidu"
    cfg.mt.provider = "baidu"
    cfg.mt.source_lang, cfg.mt.target_lang = "en", "zh"
    cfg.ui.overlay_width = 760
    cfg.ui.overlay_height = 320
    cfg.ui.motion = "off"
    cfg.terms.display_mode = display
    ov = O.Overlay(cfg)
    ov.show()
    qapp.processEvents()
    return ov


def _item(src="KV Cache", dst="KV 缓存"):
    return {
        "key": src.lower(), "source": src, "target": dst, "explain": "",
        "category": "term", "origin": "glossary",
        "src_surfaces": [src], "dst_surfaces": [dst], "repeated": False,
    }


def _terms(seg: int, items: list[dict], *, merge: bool = False, rev: int = 1) -> Event:
    return Event("terms", seg, "", meta={"run": 1, "rev": rev, "merge": merge, "items": items})


def test_overlay_dst_default_not_bold_and_both_sides_highlight(qapp):
    cfg = AppConfig()
    assert cfg.ui.overlay_dst_bold is False
    ov = _ov(qapp)
    try:
        ov.apply_event(Event("final", 1, "KV Cache is fast", meta={"rev": 1, "vid": 1, "seq": 1}))
        ov.apply_event(Event("translation", 1, "KV 缓存很快", meta={"rev": 1, "src_rev": 1, "attach_rev": 1, "seq": 2}))
        ov._flush_dirty()
        ov._flush_layout()
        qapp.processEvents()
        rows = ov._blocks[1]
        assert len(rows) == 1
        row = rows[0]
        assert row.dst.font().bold() is False
        # L1 先到
        ov.apply_event(_terms(1, [_item()], merge=True, rev=1))
        ov._flush_layout()
        qapp.processEvents()
        assert row.src.highlights()
        assert row.dst.highlights()
        assert row.src.text() == "KV Cache is fast"
        # L2 后到同一行（merge）不丢 L1
        ov.apply_event(_terms(1, [{
            "key": "fast", "source": "fast", "target": "快", "explain": "",
            "category": "term", "origin": "ai", "src_surfaces": ["fast"],
            "dst_surfaces": ["快"], "repeated": False,
        }], merge=True, rev=2))
        ov._flush_layout()
        qapp.processEvents()
        assert len(row.src.highlights()) >= 2
    finally:
        ov.close()


def test_overlay_stale_terms_rev_ignored_and_clear(qapp):
    ov = _ov(qapp)
    try:
        ov.apply_event(Event("final", 1, "KV Cache", meta={"rev": 1, "vid": 1, "seq": 1}))
        ov._flush_dirty()
        ov._flush_layout()
        row = ov._blocks[1][0]
        ov.apply_event(_terms(1, [_item()], merge=True, rev=5))
        ov._flush_layout()
        assert row.src.highlights()
        # 旧版本不得覆盖
        ov.apply_event(_terms(1, [{
            "key": "other", "source": "KV Cache", "target": "旧译", "explain": "",
            "category": "term", "origin": "ai", "src_surfaces": ["KV Cache"],
            "dst_surfaces": ["旧译"], "repeated": False,
        }], merge=False, rev=3))
        ov._flush_layout()
        assert row.src.highlights()
        assert ov._row_terms[1]["kv cache"]["target"] == "KV 缓存"
        # 空事件清除高亮，但 rev 记录保留（迟到的旧版本仍然被挡住）
        ov.apply_event(_terms(1, [], merge=False, rev=6))
        ov._flush_layout()
        assert row.src.highlights() == ()
        ov.apply_event(_terms(1, [_item()], merge=True, rev=4))
        ov._flush_layout()
        assert row.src.highlights() == ()
    finally:
        ov.close()


def test_overlay_clone_and_trim_keep_valid_spans(qapp):
    ov = _ov(qapp)
    try:
        ov.apply_event(Event("final", 1, "Line one\nLine two\nKV Cache final", meta={"rev": 1, "vid": 1, "seq": 1}))
        ov._flush_dirty()
        ov._flush_layout()
        qapp.processEvents()
        row = ov._blocks[1][0]
        ov.apply_event(_terms(1, [_item()], merge=True, rev=1))
        ov._flush_layout()
        qapp.processEvents()
        assert row.src.highlights()
        # 克隆保留 spans
        clones = ov._clone_rows([row])
        assert clones
        c = clones[0]
        assert c.src.highlights() == row.src.highlights()
        assert c.dst.highlights() == row.dst.highlights()
        # 裁切后 spans 不越界（全部落在当前文本长度内）
        budget = max(row.dst.fontMetrics().lineSpacing(), row.src.fontMetrics().lineSpacing()) + 12
        ov._trim_top_lines(row, budget)
        for start, length, *_ in row.src.highlights():
            assert start >= 0 and start + length <= len(row.src.text())
        for start, length, *_ in row.dst.highlights():
            assert start >= 0 and start + length <= len(row.dst.text())
        for cl in clones:
            cl.setParent(None)
            cl.deleteLater()
    finally:
        ov.close()


def test_overlay_terms_mode_blocks_sentence_and_renders_terms_bottom_up(qapp):
    ov = _ov(qapp, mode="terms", display="both")
    try:
        # 整句事件在 terms 模式下必须被屏蔽
        ov.apply_event(Event("partial", 1, "hello world", meta={"rev": 1, "seq": 1}))
        ov.apply_event(Event("final", 1, "hello world", meta={"rev": 1, "vid": 1, "seq": 1}))
        ov.apply_event(Event("translation", 1, "你好世界", meta={"rev": 1, "src_rev": 1, "seq": 2}))
        ov._flush_dirty()
        ov._flush_layout()
        qapp.processEvents()
        assert not ov._blocks
        # 术语流自底向上
        ov.apply_event(_terms(1, [_item()], merge=False, rev=1))
        ov.apply_event(_terms(2, [_item("GPU", "GPU")], merge=False, rev=1))
        ov._flush_layout()
        qapp.processEvents()
        assert set(ov._blocks) == {1, 2}
        assert ov._blocks[2][0].src.highlights() == ()
        texts = [r.view.src.text() if hasattr(r, "view") else r.src.text() for r in ov._flat]
        assert any("KV Cache" in t for t in texts)
        assert any("GPU" in t for t in texts)
        assert all("hello world" not in t for t in texts)
    finally:
        ov.close()


def test_overlay_terms_rejects_late_zero_rev_and_keeps_all_rows_for_inline(qapp):
    ov = _ov(qapp)
    try:
        segs = range(1, 6)
        for seg in segs:
            ov.apply_event(Event("final", seg, "心肌梗死会导致室颤", meta={"rev": 1, "vid": 1, "seq": 1}))
            ov.apply_event(Event("translation", seg, "Myocardial infarction can cause ventricular fibrillation",
                                 meta={"rev": 1, "src_rev": 1, "attach_rev": 1, "seq": 2}))
        ov._flush_dirty()
        ov._flush_layout()
        for seg in segs:
            ov.apply_event(_terms(seg, [_item("心肌梗死", "myocardial infarction")], merge=False, rev=1))
        ov._flush_layout()
        qapp.processEvents()
        # 主字幕条行内高亮：5 句全部保留（与右侧框体去重解耦）
        assert set(ov._row_terms) == set(segs)
        assert all(ov._row_terms[s] for s in segs)
        # 已定稿行迟到的 rev=0 草稿不得覆盖
        ov.apply_event(_terms(1, [{
            "key": "心肌", "source": "心肌", "target": "myocardium", "explain": "",
            "category": "term", "origin": "ai", "src_surfaces": ["心肌"],
            "dst_surfaces": ["myocardium"], "repeated": False,
        }], merge=False, rev=0))
        assert set(ov._row_terms[1]) == {"心肌梗死"}
    finally:
        ov.close()
