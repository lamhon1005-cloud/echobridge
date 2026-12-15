"""伴随术语窗：槽位对齐、自底向上、超高分页不重叠、左右/上方停靠、回看复原。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QApplication, QWidget

from echobridge.config import AppConfig
from echobridge.events import Event
from echobridge.ui.term_overlay import TermOverlay


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _cfg() -> AppConfig:
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.terms.display_mode = "panel"
    cfg.terms.panel_visibility = "always"
    cfg.terms.panel_scroll_policy = "row_synced"
    cfg.terms.panel_width = 300
    cfg.terms.panel_font_px = 16
    cfg.ui.motion = "off"
    return cfg


def _item(src: str, dst: str) -> dict:
    return {
        "key": src.lower(), "source": src, "target": dst, "explain": "",
        "category": "term", "origin": "ai",
        "src_surfaces": [src], "dst_surfaces": [dst], "repeated": False,
    }


def _terms(seg: int, items: list[dict], *, merge: bool = False, rev: int = 1) -> Event:
    return Event("terms", seg, "", meta={"run": 1, "rev": rev, "merge": merge, "items": items})


def _make(qapp, width=300, height=360) -> TermOverlay:
    to = TermOverlay(_cfg())
    to.resize(width, height)
    to.show()
    qapp.processEvents()
    return to


def test_row_aligned_to_slots_and_bottom_up_fallback(qapp):
    to = _make(qapp)
    try:
        to.apply_event(_terms(1, [_item("Alpha", "甲")]))
        to.set_slots([(1, 20, 40)])
        qapp.processEvents()
        row = to._rows[1]
        assert row.y() == 20
        # 新行按槽位在下方，旧行保留留白位置
        to.apply_event(_terms(2, [_item("Beta", "乙")]))
        to.set_slots([(1, 20, 40), (2, 140, 40)])
        qapp.processEvents()
        assert to._rows[1].y() == 20
        assert to._rows[2].y() == 140
        # 无槽位的新行贴底向上
        to.apply_event(_terms(3, [_item("Gamma", "丙")]))
        qapp.processEvents()
        to.set_slots([(1, 20, 40), (2, 140, 40)])
        assert to._rows[3].y() <= to.view.height()
    finally:
        to.close()


def test_super_tall_rows_do_not_overlap(qapp):
    to = _make(qapp, height=140)
    try:
        items1 = [_item(f"Term{i}", f"术语{i}") for i in range(4)]
        items2 = [_item(f"Other{i}", f"其他{i}") for i in range(4)]
        to.apply_event(_terms(1, items1))
        to.apply_event(_terms(2, items2))
        to.set_slots([(1, 0, 500), (2, 0, 500)])
        qapp.processEvents()
        r1, r2 = to._rows[1], to._rows[2]
        # 两行都超高时不能重叠：较旧行必须整体在较新行上方（含间距）
        assert r1.y() + r1.height() <= r2.y()
    finally:
        to.close()


def test_dock_flips_left_and_top(qapp):
    cfg = _cfg()
    to = TermOverlay(cfg)
    fake = QWidget()
    fake.setWindowFlags(Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
    to._overlay = fake
    screen = QApplication.primaryScreen().availableGeometry()
    try:
        # 靠屏幕右缘：右侧放不下，翻到左边
        w = max(300, screen.width() // 2)
        x = screen.right() - w + 1
        fake.setGeometry(x, 100, w, 200)
        fake.show()
        qapp.processEvents()
        to.resize(300, 200)
        to.show()
        qapp.processEvents()
        to.dock_to_overlay()
        assert to._docked_side == "left"
        assert to.x() < fake.x()
        # 主字幕条几乎占满屏宽：两侧都放不下 → 右上方紧凑
        fake.setGeometry(screen.left(), 400, screen.width(), 200)
        qapp.processEvents()
        to.dock_to_overlay()
        assert to._docked_side == "top"
        assert to.y() < fake.y()
    finally:
        to.close()
        fake.close()


def test_review_scroll_and_restore_latest(qapp):
    to = _make(qapp, height=160)
    try:
        for seg in range(1, 7):
            to.apply_event(_terms(seg, [_item(f"Term{seg}", f"术语{seg}")]))
        qapp.processEvents()
        ev = QWheelEvent(
            QPointF(20, 40), QPointF(20, 40), QPoint(0, 0), QPoint(0, 120),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase, False,
        )
        to.wheelEvent(ev)
        qapp.processEvents()
        assert to._reviewing is True
        assert to._review_scroll > 0
        to.scroll_to_latest()
        qapp.processEvents()
        assert to._reviewing is False
        assert to._review_scroll == 0
    finally:
        to.close()


def test_terms_mode_hides_term_overlay(qapp):
    cfg = _cfg()
    to = TermOverlay(cfg)
    try:
        to.apply_event(_terms(1, [_item("Alpha", "甲")]))
        to.show()
        qapp.processEvents()
        cfg.mode = "terms"
        to.apply_settings()
        assert not to.isVisible()
    finally:
        to.close()


def test_pinned_terms_panel_waits_for_visible_subtitle_overlay(qapp):
    cfg = _cfg()
    to = TermOverlay(cfg)
    fake = QWidget()
    fake.setWindowFlags(Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
    try:
        # 主界面启动时字幕条整体隐藏，哪怕术语窗设为常驻也不能自己冒出来。
        to.apply_settings()
        assert not to.isVisible()
        to._overlay = fake
        fake.show()
        qapp.processEvents()
        to.sync_visibility()
        assert to.isVisible()
        fake.hide()
        to.sync_visibility()
        assert not to.isVisible()
    finally:
        to.close()
        fake.close()


def test_term_row_has_no_category_badge(qapp):
    cfg = _cfg()
    to = TermOverlay(cfg)
    try:
        to.apply_event(_terms(1, [_item("CAD", "冠心病")]))
        qapp.processEvents()
        labels = [lbl.text() for lbl in to._rows[1]._labels]
        assert labels == ["CAD  →  冠心病"]
        assert all("·" not in text and "术语" not in text.replace("CAD", "").replace("冠心病", "") for text in labels)
    finally:
        to.close()


def test_header_is_plain_and_pin_clear_buttons_removed(qapp):
    cfg = _cfg()
    to = TermOverlay(cfg)
    try:
        assert to.header.text() == "专业术语"
        assert "行位同步" not in to.header.text()
        assert not hasattr(to, "btn_pin")
        assert not hasattr(to, "btn_clear")
        to.resize(300, 200)
        to._layout_frame()
        # 只保留右上角设置按钮，且点击会请求打开设置
        assert to.btn_settings.geometry().right() <= to.width()
        fired: list[bool] = []
        to.settingsRequested.connect(lambda: fired.append(True))
        to.btn_settings.click()
        qapp.processEvents()
        assert fired == [True]
    finally:
        to.close()
