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
        # 标题与设置合并为右上角灰色胶囊按钮：与左侧字幕框右上按钮同款字体/位置
        from PySide6.QtWidgets import QPushButton
        assert isinstance(to.header, QPushButton)
        assert to.btn_settings is to.header
        assert not to.header.icon().isNull()
        assert to.header.y() == 8 and to.header.height() == 24
        assert to.header.x() + to.header.width() == to.width() - 12
        css = to.frame.styleSheet()
        assert "#termHeader{color:#eaf1ff;background:rgba(255,255,255,0.14);" in css
        assert "border-radius:11px;padding:4px 10px;font-size:12px;" in css
        assert "#termHeader:hover{background:rgba(255,255,255,0.30);}" in css
        fired: list[bool] = []
        to.settingsRequested.connect(lambda: fired.append(True))
        to.btn_settings.click()
        qapp.processEvents()
        assert fired == [True]
        # 复制提示临时改文案后仍贴右对齐，超时恢复标题
        to.apply_event(_terms(1, [_item("CAD", "冠心病")]))
        to._copy_seg(1)
        assert "已复制" in to.header.text()
        assert to.header.x() + to.header.width() == to.width() - 12
        to._reset_header_text()
        assert to.header.text() == "专业术语"
        assert to.header.x() + to.header.width() == to.width() - 12
    finally:
        to.close()


def test_term_overlay_rejects_late_zero_rev_draft_after_final(qapp):
    to = _make(qapp)
    try:
        to.apply_event(_terms(10, [_item("Alpha", "甲")], merge=False, rev=1))
        qapp.processEvents()
        assert set(to._items[10]) == {"alpha"}
        # 已定稿行迟到的 rev=0 草稿必须被丢弃
        to.apply_event(_terms(10, [_item("Beta", "乙")], merge=False, rev=0))
        qapp.processEvents()
        assert set(to._items[10]) == {"alpha"}
        # 同 rev / 更高 rev 仍可更新（AI 后到的最终快照）
        to.apply_event(_terms(10, [_item("Alpha", "甲"), _item("Beta", "乙")], merge=False, rev=1))
        assert set(to._items[10]) == {"alpha", "beta"}
        to.apply_event(_terms(10, [_item("Gamma", "丙")], merge=False, rev=2))
        assert set(to._items[10]) == {"gamma"}
    finally:
        to.close()


def test_compact_stream_revoked_terms_release_only_their_own_cooldown(qapp):
    to = _make(qapp)
    to.cfg.terms.panel_scroll_policy = "compact_stream"
    gpu = _item("GPU", "图形处理器")
    cpu = _item("CPU", "中央处理器")
    try:
        to.apply_event(_terms(1, [gpu, cpu], rev=0))
        to.apply_event(_terms(1, [cpu], rev=1))
        to.apply_event(_terms(2, [gpu, cpu], rev=0))
        assert list(to._items[2]) == ["gpu"]
        to.apply_event(_terms(2, [], rev=1))
        to.apply_event(_terms(3, [gpu, cpu]))
        assert list(to._items[3]) == ["gpu"]
        assert list(to._items[1]) == ["cpu"]
        assert 2 not in to._items
    finally:
        to.close()


def test_compact_stream_cross_row_dedup_and_fragment_cleanup(qapp):
    from echobridge.config import AppConfig

    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.terms.display_mode = "panel"
    cfg.terms.panel_visibility = "always"
    cfg.terms.panel_scroll_policy = "compact_stream"
    cfg.terms.panel_dedup_window_s = 45
    cfg.terms.panel_width = 300
    cfg.terms.panel_font_px = 16
    cfg.ui.motion = "off"
    to = TermOverlay(cfg)
    to.resize(300, 360)
    to.show()
    qapp.processEvents()
    try:
        # 45 秒内连续 5 句同一术语：右侧框体只展示 1 次
        for seg in range(1, 6):
            to.apply_event(_terms(seg, [_item("心肌梗死", "myocardial infarction")], rev=1))
        qapp.processEvents()
        assert list(to._items) == [1]
        assert set(to._rows) == {1}
        # 同一行自己的更新/改写不受冷却窗限制
        to.apply_event(_terms(1, [_item("心肌梗死", "myocardial infarct")], rev=2))
        assert to._items[1]["心肌梗死"]["target"] == "myocardial infarct"
        # 已展示更长复合词后，紧邻行的孤立残片短词在右侧框体被抑制
        to.apply_event(_terms(6, [_item("心肌", "myocardium")], rev=1))
        qapp.processEvents()
        assert 6 not in to._items and 6 not in to._rows

        # 紧邻前一行只剩 1 条被新长词包含的短词（<5s）→ 温和移除该残词行
        to.clear()
        to.resize(300, 360)
        to.show()
        to.apply_event(_terms(10, [_item("心肌", "myocardium")], rev=1))
        qapp.processEvents()
        assert 10 in to._items
        to.apply_event(_terms(11, [_item("心肌梗死", "myocardial infarction")], rev=1))
        qapp.processEvents()
        assert 10 not in to._items and 10 not in to._rows
        assert 11 in to._items
        # 冷却窗关闭（0）时不做跨行去重
        cfg.terms.panel_dedup_window_s = 0
        to.clear()
        to.apply_event(_terms(20, [_item("Alpha", "甲")], rev=1))
        to.apply_event(_terms(21, [_item("Alpha", "甲")], rev=1))
        assert set(to._items) == {20, 21}
    finally:
        to.close()
