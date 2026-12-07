"""悬浮字幕条的滚轮回看：往上翻能回到之前那一句，翻回去之后不再跟随。

不变量：
1. 滚轮一格翻一句，窗口以锚点行结尾；翻到底（最新一行）自动恢复跟随；
2. 回看期间新字幕照常进内存，但**不上屏**——屏幕钉在锚点那一句；
3. 回看要留得住历史：翻回去的那几段不能已经被裁掉；
4. 隐藏行延迟渲染：缩放窗口不重排隐藏行，滚回到它时再补排。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QWheelEvent
from PySide6.QtWidgets import QApplication

from echobridge.config import AppConfig
from echobridge.events import Event
from echobridge.ui import overlay as O


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _board(qapp, history: int = 2) -> O.Overlay:
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "baidu"
    cfg.mt.provider = "baidu"
    cfg.ui.overlay_width = 900
    cfg.ui.overlay_height = 267
    cfg.ui.motion = "off"        # 断言看终态，不等幕帘
    ov = O.Overlay(cfg)
    ov.history = history
    ov.show()
    qapp.processEvents()
    return ov


@pytest.fixture(autouse=True)
def _no_history_hold(monkeypatch):
    """关掉「等迟译」的保持窗口：否则换句后旧两句会多留 1.4–2.3 秒，
    断言的可见段号就不是终态（那是另一条已覆盖的行为）。"""
    monkeypatch.setattr(O, "HISTORY_WAIT_MS", 0)
    monkeypatch.setattr(O, "HISTORY_READ_MS", 0)


def _say(ov: O.Overlay, qapp, seg: int, text: str | None = None) -> None:
    src = text or f"第{seg}句讲的是设备检查。"
    ov.apply_event(Event("final", seg, src, meta={"rev": 1, "vid": 1, "seq": 1}))
    ov.apply_event(
        Event("translation", seg, f"Sentence {seg} is about the inspection.",
              meta={"rev": 1, "src_rev": 1, "attach_rev": 1, "seq": 2})
    )
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()


def _visible(ov: O.Overlay) -> list:
    return [r for r in ov._flat if id(r) in ov._visible_ids]


def _wheel(ov: O.Overlay, dy: int) -> None:
    ev = QWheelEvent(
        QPointF(20, 20), QPointF(20, 20), QPoint(0, 0), QPoint(0, dy),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase, False,
    )
    ov.wheelEvent(ev)


def _wheel_at(qapp, ov: O.Overlay, pt: QPoint, dy: int) -> None:
    """按真实命中把滚轮投给鼠标下面的控件（内容区是 frame，按钮是 QPushButton）。"""
    target = ov.childAt(pt) or ov
    ev = QWheelEvent(
        QPointF(pt), QPointF(ov.mapToGlobal(pt)), QPoint(0, 0), QPoint(0, dy),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase, False,
    )
    qapp.sendEvent(target, ev)
    qapp.processEvents()


def test_wheel_up_scrolls_back_one_sentence(qapp):
    ov = _board(qapp)
    try:
        for seg in range(1, 5):
            _say(ov, qapp, seg)
        assert [r.seg_id for r in _visible(ov)] == [3, 4]

        _wheel(ov, 120)                      # 往上滚一格 = 往回一句
        assert [r.seg_id for r in _visible(ov)] == [2, 3]
        assert ov._review_anchor is not None
        assert ov._review_badge.isVisible(), "回看要有提示条"
    finally:
        ov.close()


def test_review_does_not_follow_new_sentences(qapp):
    """回看时新句子照常进内存，但屏幕不动。"""
    ov = _board(qapp)
    try:
        for seg in range(1, 5):
            _say(ov, qapp, seg)
        _wheel(ov, 120)
        assert [r.seg_id for r in _visible(ov)] == [2, 3]

        _say(ov, qapp, 5)
        _say(ov, qapp, 6)
        assert [r.seg_id for r in _visible(ov)] == [2, 3], "回看期间不许跟着新句子跑"
        assert 5 in ov._src_raw and 6 in ov._src_raw, "新句子要照常进内存"
        assert ov.active_id == 6
    finally:
        ov.close()


def test_scrolling_back_to_the_bottom_resumes_following(qapp):
    ov = _board(qapp)
    try:
        for seg in range(1, 6):
            _say(ov, qapp, seg)
        _wheel(ov, 240)                      # 往回两句
        assert [r.seg_id for r in _visible(ov)] == [2, 3]

        _wheel(ov, -120)                     # 往下一句
        assert [r.seg_id for r in _visible(ov)] == [3, 4]
        _wheel(ov, -120)                     # 滚到底 = 恢复跟随
        assert ov._review_anchor is None
        assert [r.seg_id for r in _visible(ov)] == [4, 5]
        assert not ov._review_badge.isVisible()

        _say(ov, qapp, 6)
        assert [r.seg_id for r in _visible(ov)] == [5, 6], "恢复跟随后新句子要上屏"
    finally:
        ov.close()


def test_badge_click_returns_to_latest(qapp):
    ov = _board(qapp)
    try:
        for seg in range(1, 5):
            _say(ov, qapp, seg)
        _wheel(ov, 240)
        assert ov._review_anchor is not None
        ov._review_badge.click()
        assert ov._review_anchor is None
        assert [r.seg_id for r in _visible(ov)] == [3, 4]
        assert not ov._review_badge.isVisible()
    finally:
        ov.close()


def test_touchpad_small_deltas_accumulate_into_one_step(qapp):
    """触控板给的是小增量：攒够一格才翻一句，不做半句翻页。"""
    ov = _board(qapp)
    try:
        for seg in range(1, 5):
            _say(ov, qapp, seg)
        _wheel(ov, 60)
        assert [r.seg_id for r in _visible(ov)] == [3, 4], "半格不许动"
        _wheel(ov, 60)
        assert [r.seg_id for r in _visible(ov)] == [2, 3], "攒够一格翻一句"
    finally:
        ov.close()


def test_history_is_kept_for_scrolling_back(qapp):
    """滚回去要翻得到：早期段落不能已经被裁掉。"""
    ov = _board(qapp)
    try:
        for seg in range(1, 31):
            _say(ov, qapp, seg)
        assert 1 in ov._src_raw, "第一句要还留在内存里"
        assert any(r.seg_id == 1 for r in ov._flat)
        _wheel(ov, 120 * 10)
        assert _visible(ov)[0].seg_id <= 20
        _wheel(ov, 120 * 40)                 # 一路翻到最顶
        assert [r.seg_id for r in _visible(ov)] == [1, 2]
    finally:
        ov.close()


def test_hidden_rows_render_lazily_after_resize(qapp):
    """缩放窗口只重排屏幕上的行；滚回隐藏行时再补排，字不能是旧宽度排的。"""
    ov = _board(qapp)
    try:
        for seg in range(1, 5):
            _say(ov, qapp, seg)
        old = next(r for r in ov._flat if r.seg_id == 1)
        assert old.stale is False

        ov.resize(640, 267)
        ov._flush_layout()
        qapp.processEvents()
        assert old.stale is True, "隐藏行不该跟着窗口重排"

        _wheel(ov, 120 * 3)
        assert old in _visible(ov)
        assert old.stale is False
        assert "第1句" in old.src.text().replace("\n", "")
        assert old.height() > 0
    finally:
        ov.close()


def test_clear_resets_review_state(qapp):
    ov = _board(qapp)
    try:
        for seg in range(1, 5):
            _say(ov, qapp, seg)
        _wheel(ov, 120)
        ov.clear()
        qapp.processEvents()
        assert ov._review_anchor is None
        assert not ov._review_badge.isVisible()
        # 清屏后新句子照常上屏
        _say(ov, qapp, 9)
        assert [r.seg_id for r in _visible(ov)] == [9]
    finally:
        ov.close()


def test_scroll_without_rows_is_harmless(qapp):
    ov = _board(qapp)
    try:
        ov.scroll_rows(1)
        ov.scroll_to_latest()
        _wheel(ov, 120)
        assert ov._review_anchor is None
        assert not ov._review_badge.isVisible()
    finally:
        ov.close()


def test_wheel_over_content_and_buttons_reaches_the_overlay(qapp):
    """滚轮落在内容区/按钮上也要能翻：事件目标是 frame / QPushButton，不冒泡。"""
    ov = _board(qapp)
    try:
        for seg in range(1, 5):
            _say(ov, qapp, seg)
        assert [r.seg_id for r in _visible(ov)] == [3, 4]

        _wheel_at(qapp, ov, QPoint(200, 150), 120)          # 内容区
        assert [r.seg_id for r in _visible(ov)] == [2, 3]

        btn = ov.btn_settings
        _wheel_at(qapp, ov, QPoint(btn.x() + 4, btn.y() + 4), 120)   # 右上角按钮
        assert [r.seg_id for r in _visible(ov)] == [1, 2]
    finally:
        ov.close()


def test_touchpad_negative_small_deltas_do_not_jump_early(qapp):
    """触控板向下轻触不足一格不许立刻翻页，也不得留下正向余数。"""
    ov = _board(qapp)
    try:
        for seg in range(1, 5):
            _say(ov, qapp, seg)
        _wheel(ov, 240)
        assert [r.seg_id for r in _visible(ov)] == [1, 2]

        _wheel(ov, -10)
        assert [r.seg_id for r in _visible(ov)] == [1, 2], "负向微增量不得立刻翻页"
        assert ov._wheel_accum == -10

        _wheel(ov, -50)
        assert [r.seg_id for r in _visible(ov)] == [1, 2], "累计 -60 仍不足一格"
        assert ov._wheel_accum == -60

        _wheel(ov, -60)
        assert [r.seg_id for r in _visible(ov)] == [2, 3], "累计满 -120 向下翻一句"
        assert ov._wheel_accum == 0
    finally:
        ov.close()


def test_scroll_to_top_reaches_first_row_when_only_one_row_fits(qapp):
    """小窗口/长句单屏只装得下 1 行时，往上滚必须能看到最顶部的第 1 句。"""
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "baidu"
    cfg.mt.provider = "baidu"
    cfg.ui.overlay_width = 360
    cfg.ui.overlay_height = 170
    cfg.ui.motion = "off"
    ov = O.Overlay(cfg)
    ov.history = 2
    ov.show()
    qapp.processEvents()
    try:
        long_src = "这是一句很长的字幕内容用来把单行撑高到占据几乎整个悬浮条高度的测试句子。"
        long_dst = "This is a long subtitle line designed to make one row occupy almost the entire overlay height."
        for seg in range(1, 4):
            ov.apply_event(Event("final", seg, f"第{seg}句：{long_src}", meta={"rev": 1, "vid": 1, "seq": 1}))
            ov.apply_event(
                Event("translation", seg, f"Line {seg}: {long_dst}",
                      meta={"rev": 1, "src_rev": 1, "attach_rev": 1, "seq": 2})
            )
            ov._flush_dirty()
            ov._flush_layout()
            qapp.processEvents()

        ov.scroll_rows(10)
        assert [r.seg_id for r in _visible(ov)] == [1], "必须能滚看到第 1 句"
    finally:
        ov.close()


def test_local_mt_review_does_not_overlap_review_badge(qapp):
    """本地 MT 下回看时不给最新句留动态折行空间，内容不得压到回看提示条。"""
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "rumble2_flash"
    cfg.mt.provider = "llamacpp"
    cfg.ui.overlay_width = 520
    cfg.ui.overlay_height = 200
    cfg.ui.motion = "off"
    ov = O.Overlay(cfg)
    ov.history = 2
    ov.show()
    qapp.processEvents()
    try:
        for seg in range(1, 5):
            _say(ov, qapp, seg)
        _wheel(ov, 120)
        qapp.processEvents()
        assert ov._review_badge.isVisible()
        assert ov.view.geometry().bottom() <= ov._review_badge.y()
    finally:
        ov.close()


def test_scrollbar_visibility_and_thumb_position_track_scroll(qapp):
    """无可滚历史时隐藏；有历史时显示并按顶部/中部/底部准确移动滑块，回看徽标带位置计数。"""
    ov = _board(qapp, history=2)
    try:
        # 只有 2 句且全部在屏上：无需滚动，指示条隐藏
        _say(ov, qapp, 1)
        _say(ov, qapp, 2)
        assert not ov._scrollbar.isVisible()

        # 凑齐 10 句：出现历史，指示条显示，滑块贴底（非回看态）
        for seg in range(3, 11):
            _say(ov, qapp, seg)
        assert ov._scrollbar.isVisible()
        y_bottom, h_bottom = ov._scrollbar.thumb_span()
        assert y_bottom + h_bottom == pytest.approx(ov._scrollbar.height(), abs=1.0)
        assert ov._scrollbar._reviewing is False

        # 滚到中间：滑块上移且进入回看高亮态，徽标显示准确位置计数且不压住指示条
        ov.scroll_rows(4)
        assert ov._scrollbar._reviewing is True
        y_mid, h_mid = ov._scrollbar.thumb_span()
        assert 0.0 < y_mid < y_bottom
        assert "6/10" in ov._review_badge.text()
        assert ov._review_badge.geometry().right() < ov._scrollbar.geometry().left()

        # 滚到最顶：滑块贴顶
        ov.scroll_rows(20)
        y_top, _ = ov._scrollbar.thumb_span()
        assert y_top == pytest.approx(0.0, abs=0.5)
        assert "2/10" in ov._review_badge.text()

        # 清屏后指示条隐藏
        ov.clear()
        qapp.processEvents()
        assert not ov._scrollbar.isVisible()
    finally:
        ov.close()


def test_scrollbar_click_and_drag_jump_to_target_position(qapp):
    """点击/拖动滚动条可直接跳到顶部、中部，拖回底部自动恢复跟随。"""
    from PySide6.QtTest import QTest

    ov = _board(qapp, history=2)
    try:
        for seg in range(1, 13):
            _say(ov, qapp, seg)
        assert ov._scrollbar.isVisible()
        bar = ov._scrollbar
        cx = bar.width() // 2

        # 点击轨道最顶 → 跳到第 1–2 句
        QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=QPoint(cx, 2))
        QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=QPoint(cx, 2))
        qapp.processEvents()
        assert [r.seg_id for r in _visible(ov)] == [1, 2]
        assert ov._review_anchor is not None

        # 跳到中部（ratio = 0.5）→ 显示中段句子
        ov.scroll_to_ratio(0.5)
        qapp.processEvents()
        mid_segs = [r.seg_id for r in _visible(ov)]
        assert 5 <= mid_segs[-1] <= 8

        # 点击轨道最底 → 恢复跟随最新，徽标隐藏
        QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=QPoint(cx, bar.height() - 2))
        QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=QPoint(cx, bar.height() - 2))
        qapp.processEvents()
        assert ov._review_anchor is None
        assert not ov._review_badge.isVisible()
        assert [r.seg_id for r in _visible(ov)] == [11, 12]
    finally:
        ov.close()
