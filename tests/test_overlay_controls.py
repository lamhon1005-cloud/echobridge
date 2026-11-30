"""悬浮字幕条自带的三个按钮与"拉高看更多段"。

四条不变量：
1. 字幕条上能直接换模式、换语向、开设置（投屏时主界面是藏着的）；
2. 语向按钮左右两边都写着语言，「中 → 英」点一下就变「英 → 中」；
3. 段数随窗口高度变：最矮只剩一段，拉高就多显示几段；
4. 段间距可调，0 = 跟随字号（老观感）。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from echobridge.config import AppConfig
from echobridge.events import Event
from echobridge.ui import overlay as O
from echobridge.ui.panel import ControlPanel

SHORT_A = "第一句讲的是安全检查。"
SHORT_B = "第二句讲的是整改进度。"


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _board(qapp, width: int = 1536, height: int = 267, *, mode: str = "interp") -> O.Overlay:
    cfg = AppConfig()
    cfg.mode = mode
    cfg.mt.provider = "baidu"
    cfg.mt.source_lang, cfg.mt.target_lang = "zh", "en"
    cfg.azure.language = "zh"
    cfg.ui.motion = "off"
    cfg.ui.overlay_width = width
    cfg.ui.overlay_height = height
    ov = O.Overlay(cfg)
    ov.show()
    qapp.processEvents()
    return ov


def _say(ov: O.Overlay, qapp, seg: int, src: str, dst: str = "") -> None:
    ov.apply_event(Event("final", seg, src, meta={"rev": 1, "vid": 1, "seq": 1}))
    if dst:
        ov.apply_event(
            Event("translation", seg, dst,
                  meta={"rev": 1, "src_rev": 1, "attach_rev": 1, "seq": 2, "cover_text": src})
        )
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()


def _visible(ov: O.Overlay) -> list:
    return [r for r in ov._flat if id(r) in ov._visible_ids]


# ---------------------------------------------------------------- 按钮
def test_toolbar_shows_mode_direction_and_settings(qapp):
    ov = _board(qapp)
    try:
        texts = [b.text() for b in ov._toolbar()]
        # `_toolbar()` 是从右往左的摆放顺序：主界面 / 开始 / 设置 / 语向 / 模式
        assert texts == ["主界面", "开始", "设置", "中 → 英", "同传"]
        # 五个按钮都在条内、互不重叠
        boxes = [b.geometry() for b in ov._toolbar()]
        assert all(b.x() >= 0 and b.x() + b.width() <= ov.width() for b in boxes)
        for i, a in enumerate(boxes):
            for b in boxes[i + 1:]:
                assert not a.intersects(b), (a, b)
    finally:
        ov.close()


def test_narrow_bar_keeps_direction_visible(qapp):
    ov = _board(qapp, width=320, height=120)
    try:
        assert ov.btn_lang.text() == "中 → 英"
        boxes = [button.geometry() for button in ov._toolbar()]
        assert all(ov.rect().contains(box) for box in boxes)
        assert all(not a.intersects(b) for i, a in enumerate(boxes) for b in boxes[i + 1:])
        assert ov.btn_settings.toolTip()
    finally:
        ov.close()


def test_settings_button_requests_the_dialog(qapp):
    ov = _board(qapp)
    fired = []
    ov.settingsRequested.connect(lambda: fired.append(True))
    try:
        QTest.mouseClick(ov.btn_settings, Qt.MouseButton.LeftButton)
        assert fired == [True]
        fired.clear()
        QTest.mouseClick(ov.btn_mode, Qt.MouseButton.LeftButton)
        assert fired == []
    finally:
        ov.close()


def test_direction_button_swaps_languages_end_to_end(qapp):
    ov = _board(qapp, width=320)
    panel = ControlPanel(ov.cfg)
    ov.langSwapRequested.connect(panel.swap_languages)
    panel.modeChanged.connect(ov.sync_controls)
    try:
        assert (ov.cfg.mt.source_lang, ov.cfg.mt.target_lang) == ("zh", "en")
        QTest.mouseClick(ov.btn_lang, Qt.MouseButton.LeftButton)
        assert (ov.cfg.mt.source_lang, ov.cfg.mt.target_lang) == ("en", "zh")
        assert ov.btn_lang.text() == "英 → 中"
        # 再点一次换回去，方向不是单向的
        QTest.mouseClick(ov.btn_lang, Qt.MouseButton.LeftButton)
        assert ov.btn_lang.text() == "中 → 英"
        # 面板下拉也要跟着走，否则界面和实际不一致
        assert panel.cmb_src.currentData() == "zh"
        assert panel.cmb_dst.currentData() == "en"
    finally:
        panel.close()
        ov.close()


def test_direction_button_preserves_pair_when_reverse_is_impossible(qapp):
    ov = _board(qapp)
    panel = ControlPanel(ov.cfg)
    try:
        ov.cfg.mt.source_lang, ov.cfg.mt.target_lang = "yue", "en"
        panel._fill_langs()
        ov.sync_controls()
        assert not ov.btn_lang.isEnabled()
        assert ov.btn_lang.text() == "粤 → 英"
        assert "不支持反向" in ov.btn_lang.toolTip()
        changes = []
        panel.modeChanged.connect(lambda: changes.append(True))
        assert panel.swap_languages() is False
        assert (ov.cfg.mt.source_lang, ov.cfg.mt.target_lang) == ("yue", "en")
        assert not changes
    finally:
        panel.close()
        ov.close()


def test_mode_button_toggles_between_interpret_and_transcribe(qapp):
    ov = _board(qapp)
    panel = ControlPanel(ov.cfg)
    try:
        assert panel.toggle_mode() is True
        ov.sync_controls()
        ov.refresh_mode()
        assert ov.cfg.mode == "asr"
        assert ov.btn_mode.text() == "识别"
        # 识别模式没有目标语言：按钮只写听什么
        assert ov.btn_lang.text() == "中文"
        assert panel.toggle_mode() is True
        ov.sync_controls()
        assert ov.cfg.mode == "interp"
        assert ov.btn_mode.text() == "同传"
        assert ov.btn_lang.text() == "中 → 英", "切回同传要恢复上次的方向"
    finally:
        panel.close()
        ov.close()


def test_mode_button_refuses_without_a_translator(qapp):
    ov = _board(qapp)
    panel = ControlPanel(ov.cfg)
    try:
        ov.cfg.mt.provider = "passthrough"
        ov.cfg.mode = "asr"
        panel._fill_langs()
        assert panel.toggle_mode() is False
        assert ov.cfg.mode == "asr", "没有翻译引擎时不许假装切到同传"
        assert "翻译引擎" in panel.lab_engine.text()
    finally:
        panel.close()
        ov.close()


# ---------------------------------------------------------------- 段数
def test_visible_rows_follow_the_bar_height(qapp):
    ov = _board(qapp, height=267)
    try:
        for i, text in enumerate((SHORT_A, SHORT_B, "第三句讲的是下周安排。"), start=1):
            _say(ov, qapp, i, text, f"Sentence {i}.")
        assert ov.history == 2 and ov._shown == 2

        ov.resize(1536, 400)
        ov._flush_layout()
        qapp.processEvents()
        assert ov.history == 3 and ov._shown == 3, "拉高要能多显示一段"

        ov.resize(1536, 640)
        ov._flush_layout()
        qapp.processEvents()
        assert ov.history >= 5

        ov.resize(1536, 80)
        ov._flush_layout()
        qapp.processEvents()
        assert ov.history == 1 and ov._shown == 1, "压到最矮只剩一段"
    finally:
        ov.close()


def test_growing_translation_keeps_selected_fonts_and_recovers_history(qapp):
    ov = _board(qapp, height=440)
    try:
        ov.cfg.ui.overlay_source_font_scale = 120
        ov.cfg.ui.overlay_font_scale = 125
        ov.apply_ui_settings()
        for i in range(1, 4):
            _say(ov, qapp, i, f"设备检查第{i}项。", f"Inspection {i}.")
        assert [r.seg_id for r in _visible(ov)] == [1, 2, 3]
        sizes = ov._font_sizes(ov.width(), ov.height())

        ov.apply_event(Event("translation", 3, "inspection procedure " * 4 + "finished.",
                             meta={"rev": 2, "src_rev": 1, "attach_rev": 1,
                                   "seq": 3, "cover_text": "设备检查第3项。"}))
        ov._flush_dirty()
        ov._flush_layout()
        rows = _visible(ov)
        assert len(rows) < 3 and rows[-1].seg_id == 3
        assert (rows[-1].src.font().pixelSize(), rows[-1].dst.font().pixelSize()) == sizes

        ov.resize(1536, 700)
        qapp.processEvents()
        assert [r.seg_id for r in _visible(ov)] == [1, 2, 3]
        assert all((r.src.font().pixelSize(), r.dst.font().pixelSize()) == sizes for r in _visible(ov))
    finally:
        ov.close()


def test_pinned_row_count_ignores_height(qapp):
    ov = _board(qapp, height=640)
    try:
        ov.cfg.ui.overlay_rows = 2
        ov.apply_ui_settings()
        assert ov.history == 2
        for i, text in enumerate((SHORT_A, SHORT_B, "第三句讲的是下周安排。"), start=1):
            _say(ov, qapp, i, text, f"Sentence {i}.")
        assert ov._shown == 2
    finally:
        ov.close()


def test_history_keeps_enough_rows_to_fill_a_taller_bar(qapp):
    """先把窗口拉高再收紧：留在内存里的旧段要够多，否则拉高也变不出来。"""
    ov = _board(qapp, height=267)
    try:
        for i in range(1, 7):
            _say(ov, qapp, i, f"第{i}句讲的是设备检查。", f"Item {i} is about the inspection.")
        assert len(ov._flat) >= min(6, O.ROWS_KEEP)
        ov.resize(1536, 640)
        ov._flush_layout()
        qapp.processEvents()
        assert ov._shown >= 3
    finally:
        ov.close()


# ---------------------------------------------------------------- 段距
def test_row_gap_setting_changes_the_space_between_blocks(qapp):
    ov = _board(qapp, height=267)
    try:
        _say(ov, qapp, 1, SHORT_A, "The first sentence.")
        _say(ov, qapp, 2, SHORT_B, "The second sentence.")
        auto = ov._sentence_gap()
        first, second = _visible(ov)
        assert second.y() - first.geometry().bottom() - 1 == auto

        ov.cfg.ui.overlay_row_gap = 30
        ov._flush_layout()
        qapp.processEvents()
        first, second = _visible(ov)
        assert ov._sentence_gap() == 30
        assert second.y() - first.geometry().bottom() - 1 == 30
        # 段距变大不能把段挤到条外
        assert second.y() + second.height() <= ov.height()
    finally:
        ov.close()


def test_row_gap_zero_follows_the_font(qapp):
    ov = _board(qapp)
    try:
        assert ov.cfg.ui.overlay_row_gap == 0
        assert ov._sentence_gap() == O.sentence_gap(ov.font_px)
    finally:
        ov.close()
