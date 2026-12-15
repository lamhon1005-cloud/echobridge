"""代码审核报告（P0-1 ~ P2-5）全部 13 项修复的专项回归单测。"""

from __future__ import annotations

import json
import os
import threading
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QFont
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu, QWidget

from echobridge.config import AppConfig, TermsConfig
from echobridge.events import Event
from echobridge.term_watch import TermWatcher, probe_ai
from echobridge.ui.app import Application
from echobridge.ui.highlight_label import HighlightLabel, spans_for_text
from echobridge.ui.overlay import Overlay
from echobridge.ui.panel import ControlPanel
from echobridge.ui.preview import TermPreview
from echobridge.ui.settings import SettingsDialog
from echobridge.ui.term_overlay import TermOverlay


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _cfg(mode: str = "interp") -> AppConfig:
    cfg = AppConfig()
    cfg.mode = mode
    cfg.asr.provider = "baidu"
    cfg.mt.provider = "baidu"
    cfg.mt.source_lang, cfg.mt.target_lang = "en", "zh"
    cfg.ui.motion = "off"
    cfg.terms.display_mode = "both"
    return cfg


def _item(src: str = "KV Cache", dst: str = "键值缓存", explain: str = "") -> dict:
    return {
        "key": src.lower(),
        "source": src,
        "target": dst,
        "explain": explain,
        "category": "term",
        "origin": "ai",
        "src_surfaces": [src],
        "dst_surfaces": [dst, src],
        "repeated": False,
    }


def _terms_ev(seg: int, items: list[dict], *, merge: bool = False, rev: int = 1) -> Event:
    return Event("terms", seg, "", meta={"run": 1, "rev": rev, "merge": merge, "items": items})


# ------------------------------------------------------------------ P0-1
def test_p0_1_app_start_terms_not_ready_no_crash(qapp):
    cfg = _cfg("terms")
    cfg.terms.source_mode = "ai"
    cfg.terms.ai_provider = "deepseek"
    cfg.terms.ai_api_key = ""
    cfg.terms.glossary_path = ""
    cfg.deepseek.glossary_path = ""
    cfg.mt.glossary_path = ""

    panel = ControlPanel(cfg)
    try:
        # 构造轻量 Application 桩，直接验证 Application.start() 的未就绪拦截路径
        app_stub = object.__new__(Application)
        app_stub.cfg = cfg
        app_stub.panel = panel
        app_stub._close_state = "idle"
        app_stub._starting = False
        app_stub._stopping = False
        app_stub._engine = None

        Application.start(app_stub)
        assert not app_stub._starting
        assert panel.empty.text().startswith("⚠ ")
        assert "专业术语" in panel.empty.text()
        assert not panel.empty.isHidden()
    finally:
        panel.deleteLater()


# ------------------------------------------------------------------ P0-2
def test_p0_2_probe_ai_closes_client_and_settings_test_handles_both_paths(qapp, monkeypatch):
    import echobridge.term_watch as tw

    closed = []

    class _FakeHttpClient:
        def __init__(self, **kw):
            self.kw = kw

        def post(self, url, json=None):
            raise RuntimeError("boom timeout")

        def close(self):
            closed.append(True)

    monkeypatch.setattr(tw.httpx, "Client", _FakeHttpClient)
    cfg = _cfg("interp")
    cfg.terms.ai_provider = "deepseek"
    cfg.terms.ai_api_key = "sk-test-key"
    with pytest.raises(RuntimeError, match="boom timeout"):
        probe_ai(cfg)
    assert closed == [True]

    # 设置页测试按钮：1) 异常不卡死在「测试中…」；2) 正常 src/dst 字段不显示空箭头
    dlg = SettingsDialog(cfg)
    try:
        monkeypatch.setattr(
            tw, "probe_ai", lambda _cfg: (_ for _ in ()).throw(RuntimeError("invalid key"))
        )
        dlg._terms_test_ai()
        deadline = time.time() + 2.0
        while time.time() < deadline and dlg.lab_tr_ai.text() == "测试中…":
            qapp.processEvents()
            time.sleep(0.01)
        assert "测试失败：invalid key" in dlg.lab_tr_ai.text()

        monkeypatch.setattr(
            tw,
            "probe_ai",
            lambda _cfg: [{"src": "KV Cache", "dst": "键值缓存", "category": "term"}],
        )
        dlg._terms_test_ai()
        deadline = time.time() + 2.0
        while time.time() < deadline and dlg.lab_tr_ai.text() == "测试中…":
            qapp.processEvents()
            time.sleep(0.01)
        assert dlg.lab_tr_ai.text() == "抽取到 1 条：KV Cache→键值缓存"
    finally:
        dlg.deleteLater()


# ------------------------------------------------------------------ P0-3
def test_p0_3_overlay_terms_display_mode_syncs_term_overlay_and_engine(qapp):
    cfg = _cfg("interp")
    cfg.terms.display_mode = "off"
    cfg.terms.panel_visibility = "always"
    ov = Overlay(cfg)
    to = TermOverlay(cfg)
    to.attach_overlay(ov)

    reloaded: list[bool] = []
    emitted_modes: list[str] = []

    class _FakeEngine:
        def reload_terms_config(self) -> None:
            reloaded.append(True)

    app_stub = object.__new__(Application)
    app_stub.cfg = cfg
    app_stub.overlay = ov
    app_stub.term_overlay = to
    app_stub._engine = _FakeEngine()

    ov.termsDisplayModeChanged.connect(emitted_modes.append)
    ov.termsDisplayModeChanged.connect(app_stub._on_terms_display_mode_changed)
    try:
        ov.show()
        qapp.processEvents()
        assert not to.isVisible()

        ov.set_terms_display_mode("both")
        qapp.processEvents()
        assert emitted_modes == ["both"]
        assert to.isVisible()
        assert reloaded == [True]
    finally:
        to.detach_overlay()
        to.close()
        ov.close()


# ------------------------------------------------------------------ P1-1
def test_p1_1_highlight_label_preserves_bold_when_scaled_and_caps_cache(qapp):
    label = HighlightLabel("KV Cache latency")
    base_font = QFont("Segoe UI")
    base_font.setPixelSize(16)
    base_font.setBold(False)
    label.setFont(base_font)

    fmt_100 = label._char_format("#FF6B6B", "#FF6B6B", True, 100, False)
    fmt_120 = label._char_format("#FF6B6B", "#FF6B6B", True, 120, False)
    fmt_120_nobold = label._char_format("#FF6B6B", "#FF6B6B", False, 120, False)
    assert fmt_100.fontWeight() >= int(QFont.Weight.Bold)
    assert fmt_120.font().bold() is True
    assert fmt_120.fontWeight() >= int(QFont.Weight.Bold)
    assert fmt_120_nobold.font().bold() is False

    label.set_highlights([(0, 8, "#FF6B6B", True, 120, False)])
    for w in range(100, 350, 10):
        label.heightForWidth(w)
    assert len(label._layouts_cache) <= 16


# ------------------------------------------------------------------ P1-2
def test_p1_2_same_row_id_continuation_partial_still_extracts():
    class _Resp:
        def __init__(self, body: str) -> None:
            self._body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"choices": [{"message": {"content": self._body}}]}

    class _Client:
        def __init__(self, bodies: list[str]) -> None:
            self._bodies = bodies

        def post(self, url: str, json: dict) -> _Resp:
            body = self._bodies.pop(0) if self._bodies else '{"terms":[]}'
            return _Resp(body)

        def close(self) -> None:
            return None

    cfg = _cfg("terms")
    cfg.terms.source_mode = "ai"
    cfg.terms.ai_provider = "deepseek"
    cfg.terms.ai_api_key = "sk-test"
    cfg.terms.ai_min_words_latin = 1

    bodies = [
        json.dumps({"terms": [{"src": "KV Cache", "dst": "键值缓存", "category": "term"}]}),
        json.dumps({"terms": [{"src": "Blackwell", "dst": "Blackwell", "category": "proper_noun"}]}),
    ]
    shared = _Client(bodies)
    got: list[dict] = []
    first_ev = threading.Event()
    cont_ev = threading.Event()

    def on_terms(seg: int, meta: dict, _mode: str) -> None:
        got.append(meta)
        srcs = [it["source"] for it in meta["items"]]
        if "KV Cache" in srcs:
            first_ev.set()
        if "Blackwell" in srcs:
            cont_ev.set()

    w = TermWatcher(cfg, on_terms, client_factory=lambda **_: shared)
    w.start(1)
    try:
        # 首段定稿
        w.submit_final(10, "We optimize KV Cache latency.", 1)
        assert first_ev.wait(2.0)

        # 迟到的短旧草稿必须被忽略
        w.submit_partial(10, "We optimize KV Cache")
        time.sleep(0.05)

        # 同一 row_id 续写第二段更长的草稿：必须放行句中提前抽取
        w.submit_partial(10, "We optimize KV Cache latency. Next we move to Blackwell architecture today.")
        assert cont_ev.wait(2.0)
        assert any(
            it["source"] == "Blackwell" for meta in got for it in meta["items"]
        )
    finally:
        w.stop()


# ------------------------------------------------------------------ P1-3
def test_p1_3_term_overlay_click_copy_top_clamp_width_retract_and_rgba(qapp):
    cfg = _cfg("interp")
    cfg.terms.display_mode = "panel"
    cfg.terms.panel_visibility = "auto"
    cfg.terms.panel_scroll_policy = "row_synced"
    cfg.terms.panel_width = 320
    cfg.terms.panel_show_explain = True

    ov = QWidget()
    ov.setWindowFlags(Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
    ov.setGeometry(100, 100, 600, 260)
    to = TermOverlay(cfg)
    to._overlay = ov
    try:
        ov.show()
        to.resize(320, 260)
        to.move(708, 100)
        to.show()
        qapp.processEvents()

        to.apply_event(_terms_ev(1, [_item("KV Cache", "键值缓存", explain="注意力缓存")]))
        # 主字幕首行 slot_y=6 (< HEADER_H=30)，术语行顶部不得被标题栏裁切到负坐标
        to.set_slots([(1, 6, 48)])
        qapp.processEvents()

        row = to._rows[1]
        assert row.y() >= 0
        # 宽度不再双重扣减 2*PAD
        assert row.width() == to.view.width()
        assert row._labels[0].width() == to.view.width() - 20
        # 释义色使用合法 rgba，不使用无效 opacity:0.72
        explain_ss = row._labels[1].styleSheet()
        assert "opacity" not in explain_ss
        assert "rgba(" in explain_ss and ",184)" in explain_ss

        # 单击术语文字中心即可复制到剪贴板
        QApplication.clipboard().setText("")
        QTest.mouseClick(row, Qt.MouseButton.LeftButton, pos=row._labels[0].geometry().center())
        qapp.processEvents()
        assert QApplication.clipboard().text() == "KV Cache — 键值缓存"
        assert "已复制" in to.header.text()

        # retract 事件移除孤儿术语行并收起 auto 窗
        to.apply_event(Event("retract", 1, "", meta={}))
        qapp.processEvents()
        assert 1 not in to._rows
        assert 1 not in to._items
        assert not to.isVisible()
    finally:
        to.close()
        ov.close()


# ------------------------------------------------------------------ P1-4
def test_p1_4_overlay_terms_mode_uses_panel_style_and_clears_stylesheet_on_switch(qapp):
    cfg = _cfg("terms")
    cfg.terms.highlight_color = "#FF6B6B"
    cfg.terms.highlight_bold = True
    cfg.terms.panel_color = "#4DD0E1"
    cfg.terms.panel_bold = False
    ov = Overlay(cfg)
    try:
        ov.apply_event(_terms_ev(1, [_item("KV Cache", "键值缓存")]))
        ov._flush_layout()
        qapp.processEvents()
        row = ov._blocks[1][0]
        assert "#4DD0E1" in row.src.styleSheet()
        assert "font-weight" not in row.src.styleSheet()
        assert row.src.font().bold() is False

        # 切回同传并重新渲染该行：inline stylesheet 必须清干净
        cfg.mode = "interp"
        ov._render_row(row)
        assert row.src.styleSheet() == ""
        assert row.dst.styleSheet() == ""
    finally:
        ov.close()


# ------------------------------------------------------------------ P1-5
def test_p1_5_alt_dst_improves_parallel_dst_inline_highlight():
    class _Resp:
        def __init__(self, body: str) -> None:
            self._body = body

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {"choices": [{"message": {"content": self._body}}]}

    class _Client:
        def __init__(self, body: str) -> None:
            self._body = body

        def post(self, url: str, json: dict) -> _Resp:
            return _Resp(self._body)

        def close(self) -> None:
            return None

    cfg = _cfg("interp")
    cfg.terms.source_mode = "ai"
    cfg.terms.ai_provider = "deepseek"
    cfg.terms.ai_api_key = "sk-test"
    cfg.terms.ai_min_words_latin = 1

    body = json.dumps(
        {
            "terms": [
                {
                    "src": "Coronary artery disease",
                    "dst": "冠状动脉疾病",
                    "alt_dst": ["冠心病"],
                    "category": "term",
                    "explain": "",
                }
            ]
        },
        ensure_ascii=False,
    )
    got: list[dict] = []
    done = threading.Event()

    def on_terms(_seg: int, meta: dict, _mode: str) -> None:
        got.append(meta)
        done.set()

    w = TermWatcher(cfg, on_terms, client_factory=lambda **_: _Client(body))
    w.start(1)
    try:
        # 主译文尚未到达（并行抽取），AI 返回 alt_dst=["冠心病"]
        w.submit_final(1, "Coronary artery disease affects many patients.", 1)
        assert done.wait(2.0)
        items = got[-1]["items"]
        assert "冠状动脉疾病" in items[0]["dst_surfaces"]
        assert "冠心病" in items[0]["dst_surfaces"]
        # 即使主翻译译成了「冠心病」，译文侧行内高亮仍能命中
        spans = spans_for_text("很多患者患有冠心病。", items, "dst", cfg.terms)
        assert spans and spans[0][:2] == (6, 3)
    finally:
        w.stop()


# ------------------------------------------------------------------ P2-1
def test_p2_1_overlay_opacity_delta_syncs_term_overlay(qapp):
    cfg = _cfg("interp")
    cfg.ui.overlay_opacity = 0.92
    ov = Overlay(cfg)
    to = TermOverlay(cfg)
    to.attach_overlay(ov)
    try:
        ov.set_opacity_delta(-0.10)
        qapp.processEvents()
        expected = f"rgba(14,18,26,{cfg.ui.overlay_opacity:.2f})"
        assert expected in to.frame.styleSheet()
    finally:
        to.detach_overlay()
        to.close()
        ov.close()


# ------------------------------------------------------------------ P2-2
def test_p2_2_panel_apply_terms_style_refreshes_existing_items(qapp):
    cfg = _cfg("terms")
    cfg.terms.panel_color = "#FF6B6B"
    cfg.terms.panel_font_px = 16
    cfg.terms.panel_bold = True
    cfg.terms.panel_show_explain = False

    panel = ControlPanel(cfg)
    try:
        panel.apply_event(_terms_ev(1, [_item("KV Cache", "键值缓存", explain="注意力缓存")]))
        widget = panel._term_widgets[1]
        assert len(widget._labels) == 1
        assert "#FF6B6B" in widget._labels[0].styleSheet()

        cfg.terms.panel_color = "#4DD0E1"
        cfg.terms.panel_font_px = 22
        cfg.terms.panel_bold = False
        cfg.terms.panel_show_explain = True
        panel.apply_terms_style()

        assert len(widget._labels) == 2
        assert "#4DD0E1" in widget._labels[0].styleSheet()
        assert widget._labels[0].font().pixelSize() == 22
        assert widget._labels[0].font().bold() is False
        assert widget._labels[1].text() == "注意力缓存"
    finally:
        panel.deleteLater()


# ------------------------------------------------------------------ P2-3
def test_p2_3_term_preview_respects_display_mode_and_dst_bold(qapp):
    preview = TermPreview()
    try:
        terms = TermsConfig()
        terms.display_mode = "panel"
        preview.refresh(terms, dst_bold=False)
        assert preview.src_label.highlights() == ()
        assert preview.dst_label.highlights() == ()
        assert preview.dst_label.font().bold() is False
        assert not preview.right.isHidden()

        terms.display_mode = "off"
        preview.refresh(terms, dst_bold=True)
        assert preview.src_label.highlights() == ()
        assert preview.dst_label.highlights() == ()
        assert preview.dst_label.font().bold() is True
        assert preview.right.isHidden()

        terms.display_mode = "inline"
        preview.refresh(terms, dst_bold=False)
        assert preview.src_label.highlights()
        assert preview.dst_label.highlights()
        assert preview.right.isHidden()
    finally:
        preview.deleteLater()


# ------------------------------------------------------------------ P2-4
def test_p2_4_overlay_mode_menu_and_context_menu_labels(qapp, monkeypatch):
    cfg = _cfg("terms")
    cfg.mt.provider = "passthrough"
    ov = Overlay(cfg)
    try:
        menu = ov._mode_menu()
        by_text = {a.text(): a for a in menu.actions()}
        assert by_text["同声传译（原文 + 译文）"].isEnabled() is False
        assert by_text["专业术语"].isEnabled() is True
        menu.deleteLater()

        captured: list[list[str]] = []
        import echobridge.ui.overlay as overlay_mod

        class _CaptureMenu(QMenu):
            def exec(self, *_args, **_kwargs):
                captured.append([a.text() for a in self.actions() if a.text()])
                return None

        monkeypatch.setattr(overlay_mod, "QMenu", _CaptureMenu)
        from PySide6.QtGui import QContextMenuEvent

        ov.contextMenuEvent(
            QContextMenuEvent(QContextMenuEvent.Reason.Mouse, QPoint(10, 10), QPoint(10, 10))
        )
        assert captured
        texts = captured[-1]
        assert "开始术语" in texts
        assert any(t.startswith("切换识别语言") for t in texts)
    finally:
        ov.close()


# ------------------------------------------------------------------ P2-5
def test_p2_5_settings_color_sanitization_and_hints(qapp):
    cfg = _cfg("terms")
    cfg.terms.source_mode = "ai"
    cfg.terms.ai_provider = "deepseek"
    cfg.terms.ai_api_key = ""

    dlg = SettingsDialog(cfg)
    try:
        assert dlg.chk_tr_asr.text() == "识别模式下也启用专业术语识别与显示"
        dlg.ed_tr_color.setText("nothex")
        dlg.chk_tr_panel_color_follow.setChecked(False)
        dlg.ed_tr_panel_color.setText("#zzzzzz")
        dlg.ed_tr_palette.setText("#112233, invalid, #abcdef")

        draft = TermsConfig()
        dlg._collect_terms(draft)
        assert draft.highlight_color == TermsConfig().highlight_color
        assert draft.panel_color == ""
        assert draft.paired_palette == ["#112233", "#ABCDEF"]
    finally:
        dlg.deleteLater()

    panel = ControlPanel(cfg)
    try:
        panel._refresh_hint()
        assert "设置 → 专业术语" in panel.lab_engine.text()
        assert "独立" in panel.lab_engine.text()
    finally:
        panel.deleteLater()
