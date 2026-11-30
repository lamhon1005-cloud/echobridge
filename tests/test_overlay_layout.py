"""悬浮字幕条的整体版式：靠左、加宽内容列、字号跟着窗口缩放。

四条不变量：
1. 内容列宽度按 `content_ratio`（默认 0.95）计算，受左右边距约束；
2. 内容块在条内**纵向居中**（手动拉高时不留"上半截、底下全空"）；
3. 字号随窗格宽高实时缩放；
4. 长句按设定字号折行，极小窗格仍在内容区内显示。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt
from PySide6.QtWidgets import QApplication

from echobridge.config import AppConfig
from echobridge.events import Event
from echobridge.ui import overlay as O

SHORT = "第一句讲的是安全检查。"


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _board(qapp, width: int = 1536, height: int = 267, ratio: float | None = None) -> O.Overlay:
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.ui.overlay_width = width
    cfg.ui.overlay_height = height
    cfg.ui.history_lines = 1
    if ratio is not None:
        cfg.ui.content_ratio = ratio
    ov = O.Overlay(cfg)
    ov.show()
    qapp.processEvents()
    return ov


def _say(ov: O.Overlay, qapp, seg: int, src: str, dst: str = "") -> None:
    ov.apply_event(Event("final", seg, src, meta={"rev": 1, "vid": 1, "seq": 1}))
    if dst:
        ov.apply_event(
            Event("translation", seg, dst, meta={"rev": 1, "src_rev": 1, "attach_rev": 1, "seq": 2})
        )
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()


def _visible(ov: O.Overlay) -> list:
    return [r for r in ov._flat if id(r) in ov._visible_ids]


def test_caption_relayout_keeps_buttons_on_top_without_restacking(qapp):
    class StackChanges(QObject):
        count = 0

        def eventFilter(self, widget, event):
            if event.type() == QEvent.Type.ZOrderChange:
                self.count += 1
            return False

    ov = _board(qapp)
    changes = StackChanges()
    try:
        for button in (ov.btn_back, ov.btn_run):
            button.installEventFilter(changes)
        _say(ov, qapp, 1, SHORT, "The first sentence.")
        for button in (ov.btn_back, ov.btn_run):
            assert ov.frame.childAt(button.geometry().center()) is button
        assert changes.count == 0
    finally:
        ov.close()


def test_content_column_is_left_aligned_and_close_to_ninety_five_percent(qapp):
    ov = _board(qapp)
    _say(ov, qapp, 1, SHORT, "The first sentence is about the safety inspection.")
    row = _visible(ov)[0]

    bar_w = ov.frame.width()
    assert abs(row.width() - round(bar_w * 0.95)) <= 2, f"内容列宽 {row.width()} / 条宽 {bar_w}"
    left = row.mapTo(ov, QPoint()).x()
    assert left == 24
    assert all(label.alignment() & Qt.AlignmentFlag.AlignLeft for label in (row.src, row.dst))
    ov._place()
    assert ov.x() - ov.screen().availableGeometry().x() <= 12
    ov.close()


def test_content_ratio_is_configurable(qapp):
    assert AppConfig.from_dict({"ui": {"content_ratio": 0.7}}).ui.content_ratio == 0.95
    assert AppConfig.from_dict({"ui": {"content_ratio": 0.8}}).ui.content_ratio == 0.8
    ov = _board(qapp, width=2000, ratio=0.8)
    _say(ov, qapp, 1, SHORT, "The first sentence is about the safety inspection.")
    row = _visible(ov)[0]
    assert abs(row.width() - round(ov.frame.width() * 0.80)) <= 2
    ov.close()


@pytest.mark.parametrize("width,height", [(320, 80), (800, 200), (1204, 415)])
def test_wide_content_fits_below_the_corner_buttons(qapp, width, height):
    ov = _board(qapp, width=width, height=height)
    _say(ov, qapp, 1, SHORT, "The first sentence is about the safety inspection.")
    row = _visible(ov)[0]
    assert row.width() - 6 >= width * 0.9
    caption = QRect(row.mapTo(ov, QPoint()), row.size())
    for button in (ov.btn_back, ov.btn_run):
        assert not caption.intersects(QRect(button.mapTo(ov, QPoint()), button.size()))
    assert ov.rect().contains(caption)
    ov.close()


def test_block_is_vertically_centered_in_the_bar(qapp):
    """手动拉高之后，内容要在中间——用户原话是"堆在左上角"。"""
    ov = _board(qapp, height=400)
    _say(ov, qapp, 1, SHORT, "The first sentence is about the safety inspection.")
    row = _visible(ov)[0]
    top = row.mapTo(ov, QPoint()).y()
    bottom = ov.frame.height() - (top + row.height())
    assert abs(top - bottom) <= 3, f"上下留白不等：top={top} bottom={bottom}（共 {ov.frame.height()}）"
    assert top > 20, "上边不该贴边"
    ov.close()


def test_font_scales_with_window_width(qapp):
    ov = _board(qapp, width=O.REF_WIDTH)
    ov.cfg.ui.overlay_font_px = 72  # 旧配置不能影响新字号
    ov.apply_ui_settings()
    base = O.BASE_FONT_PX
    assert ov.font_px == base

    ov.resize(1536, ov.height())
    assert ov.font_px == round(base * 1536 / O.REF_WIDTH)
    ov.resize(800, ov.height())
    assert ov.font_px == round(base * 800 / O.REF_WIDTH)
    ov.close()


def test_dragging_height_resizes_both_fonts_in_real_time(qapp):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    ov = _board(qapp, width=O.REF_WIDTH, height=100)
    _say(ov, qapp, 1, SHORT, "This sentence stays on screen.")
    row = _visible(ov)[0]
    small = row.src.font().pixelSize(), row.dst.font().pixelSize()
    x = ov.width() // 2
    QTest.mousePress(ov, Qt.MouseButton.LeftButton, pos=QPoint(x, 98))
    QTest.mouseMove(ov, QPoint(x, 178))
    assert ov.height() == 180
    assert row.src.font().pixelSize() > small[0]
    assert row.dst.font().pixelSize() > small[1]
    QTest.mouseRelease(ov, Qt.MouseButton.LeftButton, pos=QPoint(x, 178))
    assert ov.cfg.ui.overlay_height == 180
    ov.close()


def test_small_window_shows_latest_lines_at_selected_font(qapp):
    ov = _board(qapp, width=320, height=80)
    src = "先检查安全设备和应急出口" * 60 + "。"
    dst = "Check all equipment and exits before we leave " * 20
    _say(ov, qapp, 1, src, dst)
    row = _visible(ov)[0]
    assert ov.height() == 80
    assert row.mapTo(ov, QPoint()).y() + row.height() <= 80
    assert row.src.text().startswith("…") and row.dst.text().startswith("…")
    assert (row.caption[0], row.caption[2]) == (src, dst.strip())
    ov.close()


def test_long_text_stays_inside_the_bar(qapp):
    ov = _board(qapp, height=267)
    long_src = (
        "这一段比较长，是用来验证内容不会越出字幕条的："
        "它会在内容列里折成好几行，但上下留白和边框必须保住。"
    ) * 2
    _say(ov, qapp, 1, long_src, "This is a long translation used to check the layout stays inside.")
    row = _visible(ov)[0]
    top = row.mapTo(ov, QPoint()).y()
    assert top >= 0
    assert ov.height() == 267
    assert top + row.height() <= ov.height() + 1, (
        f"块越出字幕条：{top}+{row.height()} > {ov.height()}"
    )
    ov.close()


def test_long_sentence_keeps_both_fonts_and_latest_lines(qapp):
    ov = _board(qapp, height=267)
    src = (
        "Let me just set the record straight about what happened in the valley "
        "yesterday afternoon, because a lot of people have been asking me about it "
        "ever since the first accounts made their way to the local offices and "
        "the staff began comparing what they heard with their own notes, "
        "and I want to be clear about every detail."
    )
    dst = (
        "我先把昨天下午在山谷里发生的事情说清楚，因为很多人一直在问我这件事，"
        "从第一批消息传到各个办公室开始，工作人员就陆续拿出自己的记录来逐一核对，"
        "我希望把话说得明明白白，不要有任何含糊的地方。"
    )
    _say(ov, qapp, 1, src, dst)

    row = _visible(ov)[0]
    assert ov.height() == 267, f"条子不该被撑高：{ov.height()}"
    assert (row.src.font().pixelSize(), row.dst.font().pixelSize()) == ov._font_sizes(ov.width(), ov.height())
    top = row.mapTo(ov, QPoint()).y()
    assert top >= 0, f"块顶被裁：{top}"
    assert top + row.height() <= ov.height(), (
        f"块底被裁：{top + row.height()} > {ov.height()}"
    )
    # 两种文字都保留句尾；拉高后能重新展示全文。
    assert "every detail" in " ".join(row.src.text().split())
    assert "含糊的地方" in "".join(row.dst.text().split())
    ov.resize(1536, 680)
    qapp.processEvents()
    assert " ".join(row.src.text().split()) == src
    assert "".join(row.dst.text().split()) == dst
    ov.close()


def test_long_history_yields_space_to_newer_rows(qapp, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(O, "monotonic", lambda: now[0])
    ov = _board(qapp, height=267)
    ov.cfg.ui.motion = "off"
    long_dst = "我先把昨天下午在山谷里发生的事情说清楚，" * 8
    _say(ov, qapp, 1, "Let me just set the record straight about everything.", long_dst)
    font = ov.font_px

    _say(ov, qapp, 2, "Okay.", "好。")
    assert [r.seg_id for r in _visible(ov)] == [2]
    now[0] += 1
    _say(ov, qapp, 3, "That is good.", "很好。")
    assert [r.seg_id for r in _visible(ov)] == [2, 3]
    assert all(row.dst.font().pixelSize() == font for row in _visible(ov))
    ov.close()


def test_single_long_sentence_is_not_split_into_several_blocks(qapp):
    """字幕条里一句就是一块：拆块会让后半句把前半句顶掉（history=1 只显示最后一块）。"""
    ov = _board(qapp, height=267)
    sent = "这一句很长，没有任何句号，只有逗号，" * 10 + "到这里才结束。"
    _say(ov, qapp, 1, sent, "One very long sentence without any full stop, " * 8)
    assert len(ov._blocks[1]) == 1, f"一句不该被拆成 {len(ov._blocks[1])} 块"
    row = _visible(ov)[0]
    assert "到这里才结束" in "".join(row.src.text().split()), "整句都要在屏上"
    ov.close()


def test_independent_overlay_fonts_across_menu_settings_and_asr(qapp, tmp_path, monkeypatch):
    from PySide6.QtGui import QContextMenuEvent
    from PySide6.QtWidgets import QMenu
    from echobridge import config
    from echobridge.ui.settings import SettingsDialog

    monkeypatch.setattr(config, "CONFIG_PATH", tmp_path / "config.json")
    cfg = AppConfig.from_dict({"ui": {"overlay_font_scale": 120, "overlay_width": 1200,
                                     "overlay_height": 400}})
    assert cfg.ui.overlay_source_font_scale == 120
    ov = O.Overlay(cfg)
    dlg = SettingsDialog(cfg)
    try:
        ov.show()
        _say(ov, qapp, 1, SHORT, "First sentence.")
        row, = _visible(ov)
        dst = row.dst.font().pixelSize()
        src = row.src.font().pixelSize()

        class SourceMenu(QMenu):
            def exec(self, pos):
                submenu = next(a.menu() for a in self.actions() if a.text().startswith("原文字号"))
                submenu.actions()[0].trigger()

        monkeypatch.setattr(O, "QMenu", SourceMenu)
        ov.contextMenuEvent(QContextMenuEvent(QContextMenuEvent.Reason.Mouse, QPoint(), QPoint()))
        assert row.src.font().pixelSize() > src and row.dst.font().pixelSize() == dst
        restored = AppConfig.load().ui
        assert (restored.overlay_source_font_scale, restored.overlay_font_scale) == (130, 120)

        preview = dlg.preview
        original_src = preview.src.font().pixelSize()
        original_dst = preview.dst.font().pixelSize()
        dlg.sld_ov_font.setValue(190)
        assert preview.src.font().pixelSize() == original_src
        assert preview.dst.font().pixelSize() > original_dst
        dlg.sld_ov_src_font.setValue(170)
        assert preview.src.font().pixelSize() > original_src
        dlg._collect(cfg)
        ov.apply_ui_settings()
        assert row.dst.font().pixelSize() > dst
        assert cfg.ui.overlay_source_font_scale == 170
        cfg.mode = "asr"
        ov.apply_ui_settings()
        asr_size = row.src.font().pixelSize()
        ov.set_font_scale(50)
        assert row.src.font().pixelSize() == asr_size
        ov.set_font_scale(90, source=True)
        assert row.src.font().pixelSize() < asr_size
    finally:
        dlg.close()
        ov.close()
