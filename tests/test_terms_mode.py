"""专业术语模式 v2.0：配置、模式切换、纯术语流、术语框与设置页。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from echobridge.config import AppConfig, TermsConfig
from echobridge.engine import Engine
from echobridge.events import Event
from echobridge.ui.overlay import Overlay
from echobridge.ui.panel import ControlPanel
from echobridge.ui.term_overlay import TermOverlay


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _cfg(mode: str = "interp") -> AppConfig:
    cfg = AppConfig()
    cfg.mode = mode
    cfg.mt.provider = "baidu"
    cfg.mt.source_lang, cfg.mt.target_lang = "zh", "en"
    cfg.azure.language = "zh"
    cfg.ui.motion = "off"
    return cfg


def _term_event(seg: int, items: list[dict], *, merge: bool = False) -> Event:
    return Event(
        "terms", seg, "",
        meta={"run": 1, "rev": 1, "merge": merge, "items": items},
    )


def test_terms_config_roundtrip_and_clean(tmp_path):
    path = tmp_path / "config.json"
    cfg = AppConfig()
    cfg.terms.display_mode = "both"
    cfg.terms.source_mode = "ai"
    cfg.terms.glossary_path = str(tmp_path / "terms.csv")
    cfg.terms.highlight_color = "#abc123"
    cfg.terms.inline_font_scale = 999
    cfg.terms.panel_width = 5
    cfg.terms.panel_side = "middle"
    cfg.terms.color_mode = "paired"
    cfg.terms.paired_palette = ["#112233", "#445566"]
    cfg.save(path)
    loaded = AppConfig.load(path)
    assert loaded.terms.display_mode == "both"
    assert loaded.terms.source_mode == "ai"
    assert loaded.terms.highlight_color == "#ABC123"
    assert loaded.terms.inline_font_scale == 140
    assert loaded.terms.panel_width == 220
    assert loaded.terms.panel_side == "right"
    assert loaded.terms.color_mode == "paired"
    assert loaded.terms.paired_palette == ["#112233", "#445566"]
    assert isinstance(loaded.terms, TermsConfig)


def test_terms_mode_has_three_primary_buttons_in_order(qapp):
    panel = ControlPanel(_cfg())
    try:
        buttons = [panel.btn_mode_asr, panel.btn_mode_interp, panel.btn_mode_terms]
        assert [b.text() for b in buttons] == ["语音识别", "同声传译", "专业术语"]
        panel._on_mode("terms")
        assert panel.cfg.mode == "terms"
        assert panel.btn_mode_terms.isChecked()
        assert panel.cmb_dst.isHidden()
        assert panel.lab_arrow.isHidden()
        assert not panel.cmb_mt.isEnabled()
        assert panel.cfg.mt.source_lang == "zh"
        assert panel.cfg.mt.target_lang == "en"
    finally:
        panel.deleteLater()


def test_terms_mode_single_language_swaps_source_only(qapp):
    cfg = _cfg("terms")
    panel = ControlPanel(cfg)
    try:
        assert "en" in [panel.cmb_src.itemData(i) for i in range(panel.cmb_src.count())]
        panel.cmb_src.setCurrentIndex(panel.cmb_src.findData("en"))
        assert cfg.mt.source_lang == "en"
        assert cfg.mt.target_lang == "zh"
        assert panel.cmb_dst.isHidden()
        assert panel.swap_languages() is True
        assert cfg.mt.source_lang != "en"
        assert cfg.mt.target_lang != cfg.mt.source_lang
    finally:
        panel.deleteLater()


def test_terms_engine_selector_is_independent_and_hot_switches(qapp):
    cfg = _cfg()
    panel = ControlPanel(cfg)
    try:
        assert panel.cmb_terms.accessibleName() == "术语引擎"
        assert panel.cmb_terms.currentData() == "deepseek"
        changed = []
        engine_changed = []
        panel.termsEngineChanged.connect(lambda: changed.append(True))
        panel.engineChanged.connect(lambda: engine_changed.append(True))
        panel.cmb_terms.setCurrentIndex(panel.cmb_terms.findData("custom"))
        assert cfg.terms.ai_provider == "custom"
        assert changed == [True]
        assert engine_changed == []
        # 回到 DeepSeek 只改术语引擎，不触发整机引擎重建
        panel.cmb_terms.setCurrentIndex(panel.cmb_terms.findData("deepseek"))
        assert cfg.terms.ai_provider == "deepseek"
        assert changed == [True, True]
        assert engine_changed == []
    finally:
        panel.deleteLater()


def test_terms_mode_engine_does_not_translate(qapp):
    engine = Engine(_cfg("terms"), lambda *_: None)
    assert engine._translate is False
    interp = Engine(_cfg("interp"), lambda *_: None)
    assert interp._translate is True


def test_panel_terms_mode_only_renders_terms(qapp):
    cfg = _cfg("terms")
    panel = ControlPanel(cfg)
    try:
        panel.apply_event(Event("final", 1, "Transformer 蒸馏提升性能。", meta={"rev": 1}))
        panel.apply_event(Event("translation", 1, "Transformer distillation improves performance.",
                                meta={"rev": 1, "src_rev": 1}))
        assert not panel._term_widgets
        panel.apply_event(_term_event(1, [
            {"key": "transformer", "source": "transformer", "target": "Transformer",
             "category": "proper_noun", "origin": "ai"},
            {"key": "distill", "source": "蒸馏", "target": "distillation", "origin": "glossary"},
        ]))
        assert set(panel._term_widgets) == {1}
        widget = panel._term_widgets[1]
        texts = "\n".join(lbl.text() for lbl in widget._labels)
        assert "transformer  →  Transformer" in texts
        assert "蒸馏  →  distillation" in texts
        # 右侧术语流只保留词条与译名，不再追加「· 术语 / · 专名 / · 术语表」标记
        assert "· 术语" not in texts and "· 专名" not in texts and "术语表" not in texts
    finally:
        panel.deleteLater()


def test_overlay_terms_mode_hides_subtitles_and_renders_term_rows(qapp):
    cfg = _cfg("terms")
    ov = Overlay(cfg)
    try:
        ov.apply_event(Event("final", 1, "Transformer 蒸馏提升性能。", meta={"rev": 1}))
        ov._flush_dirty()
        ov._flush_layout()
        assert not ov._blocks.get(1)
        ov.apply_event(_term_event(1, [
            {"key": "transformer", "source": "transformer", "target": "Transformer"},
        ]))
        assert ov._blocks.get(1)
        src = ov._blocks[1][0].caption[0]
        assert "transformer" in src
    finally:
        ov.deleteLater()


def test_overlay_inline_highlight_and_panel_display_mode(qapp):
    cfg = _cfg("interp")
    cfg.terms.display_mode = "inline"
    cfg.terms.highlight_color = "#FF6B6B"
    ov = Overlay(cfg)
    try:
        ov.apply_event(Event("final", 1, "The transformer model runs fast.", meta={"rev": 1}))
        ov.apply_event(Event("translation", 1, "Transformer 模型运行很快。",
                             meta={"rev": 1, "src_rev": 1, "attach_rev": 1}))
        ov.apply_event(_term_event(1, [
            {"key": "transformer", "source": "transformer", "target": "Transformer",
             "src_surfaces": ["transformer"], "dst_surfaces": ["Transformer"]},
        ]))
        ov._flush_dirty()
        ov._flush_layout()
        row = ov._blocks[1][0]
        assert row.src.highlights()
        assert row.dst.highlights()

        cfg2 = _cfg("interp")
        cfg2.terms.display_mode = "panel"
        term_ov = TermOverlay(cfg2)
        term_ov.apply_event(_term_event(3, [
            {"key": "x", "source": "x", "target": "y"},
        ]))
        assert term_ov._items.get(3)
        term_ov.apply_event(_term_event(3, [
            {"key": "x", "source": "x", "target": "y2"},
        ], merge=True))
        assert term_ov._items[3]["x"]["target"] == "y2"
        term_ov.sync_visibility()
        assert not term_ov.isVisible()
    finally:
        ov.deleteLater()


def test_settings_terms_page_loads_and_collects(qapp):
    from echobridge.ui.settings import SettingsDialog

    cfg = _cfg()
    cfg.terms.display_mode = "both"
    cfg.terms.panel_width = 360
    dlg = SettingsDialog(cfg)
    try:
        assert dlg.cmb_tr_display.currentData() == "both"
        assert dlg.spn_tr_width.value() == 360
        dlg.cmb_tr_display.setCurrentIndex(dlg.cmb_tr_display.findData("panel"))
        dlg.spn_tr_width.setValue(420)
        draft = AppConfig()
        dlg._collect_terms(draft.terms)
        assert draft.terms.display_mode == "panel"
        assert draft.terms.panel_width == 420
    finally:
        dlg.deleteLater()


def test_engine_partial_event_feeds_term_watch():
    engine = Engine(_cfg("terms"), lambda *_: None)
    calls: list[tuple[int, str]] = []

    class _Watch:
        def submit_partial(self, row_id: int, text: str) -> None:
            calls.append((row_id, text))

    engine._term_watch = _Watch()
    engine._emit(Event("partial", 4, "Coronary artery disease is", meta={"vid": 1}))
    assert calls == [(4, "Coronary artery disease is")]
    # 其他类型事件不走句中草稿入口
    engine._emit(Event("status", 0, "running", meta={}))
    assert len(calls) == 1


def test_settings_dialog_can_open_directly_on_terms_page(qapp):
    from echobridge.ui.settings import SettingsDialog

    cfg = _cfg()
    dlg = SettingsDialog(cfg, initial_page="terms")
    try:
        assert dlg.pages.currentWidget() is dlg._page_widgets["terms"]
        # 不传 initial_page 时仍落在默认页，不受影响
        dlg2 = SettingsDialog(cfg)
        try:
            assert dlg2.pages.currentWidget() is not dlg2._page_widgets["terms"]
        finally:
            dlg2.deleteLater()
    finally:
        dlg.deleteLater()
