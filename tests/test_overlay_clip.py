"""P3-B：手动高度下的字幕条末行裁切。

改前（FIT_CLIP_FIX=False）：用户设过高度 + 只剩一行可见时，
`_trim_rows()` 的 while 短路，`_content_height()` 没人调 → 译文标签停在上一版的矮高度，
窗口也硬钉在用户高度上，末行直接被裁掉（t=62.60 实测 152px / 需要 312px）。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, QRect
from PySide6.QtWidgets import QApplication

from echobridge.config import AppConfig
from echobridge.events import Event
from echobridge.ui import overlay as O

LONG = (
    "我能问一下中国吗？这一次。去年，许多人在同一次会议上表示，这是一个很好的机会，"
    "现在仍然是一个好机会。它在结构上看涨。这仍然是一个很好的机会。市场似乎没有反应。"
    "只是你的感觉。如果我们过于悲观？我们只是不够耐心吗？看看中国市场。所以我们明年"
    "就要庆祝了。我们将在香港庆祝40周年。我们在中国成立了一家合资企业已有20多年的历史，"
    "中国正在发生的创新令人惊叹，就像机器人Evon甚至中国的药品管道一样。你现在不应该"
    "参与其中。药物管道中有很大一部分。所以看，我认为在创新方面有巨大的投资机会，"
    "我认为人们有点困惑，因为中国消费者没有消费，美国70%的市场是消费者在消费，消费者"
    "在消费。我认为这就是为什么有人更看跌。但我认为你去了深圳，在香港，人们对香港"
    "非常乐观，因为我认为他们看到了创新。"
)
#: 与实际裁切时刻同一量级（8 行左右），且不触到 `max_h*1.4` 的窗口上限——
#: 上限是另一条约束，不该把"末行恢复"的断言混进来。
LONG = LONG[:250]


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _board(qapp, fix: bool, monkeypatch):
    monkeypatch.setattr(O, "FIT_CLIP_FIX", fix)
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.ui.overlay_height = 267          # >0 → `_manual_h` 为真
    cfg.ui.history_lines = 1             # 只剩一行时 `_trim_rows` 会短路
    ov = O.Overlay(cfg)
    ov.show()
    qapp.processEvents()
    ov.apply_event(Event(kind="final", seg_id=1, text="The question?",
                         meta={"rev": 1, "closed": True}))
    ov.apply_event(Event(kind="translation", seg_id=1, text=LONG, meta={"rev": 1}))
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    return ov


def test_old_behaviour_clipped_the_last_line(qapp, monkeypatch):
    """关掉开关：标签停在矮高度、窗口不跟着长，末行被裁。"""
    ov = _board(qapp, False, monkeypatch)
    row = [r for r in ov._flat if id(r) in ov._visible_ids][0]
    assert ov.height() == 267
    # 位置改成绝对定位后，裁切发生在**窗格边界**而不是把 QLabel 压扁：
    # 块本身保持完整高度（内部不切半行），超出窗口下沿的部分被 frame 裁掉。
    assert row.dst.height() >= row.dst.heightForWidth(row.width()) - 1
    assert row.mapTo(ov, QPoint()).y() + row.height() > ov.frame.height(), "末行应超出窗格，被窗格裁掉"
    ov.close()


def test_long_translation_keeps_font_and_window_size(qapp, monkeypatch):
    """长译文保留最新行，字号和窗高保持稳定。"""
    ov = _board(qapp, True, monkeypatch)
    row = [r for r in ov._flat if id(r) in ov._visible_ids][0]
    assert row.dst.height() >= row.dst.heightForWidth(row.width()) - 1, "标签高度要刷到当前文本"
    assert ov.height() == 267, f"条子应保持用户设的 267，实际 {ov.height()}"
    assert row.dst.font().pixelSize() == O.overlay_font_px(ov.width(), ov.height(), ov.cfg.ui.overlay_font_scale)
    assert row.dst.text().startswith("…")
    assert row.dst.text().endswith(LONG[-1])
    top = row.mapTo(ov, QPoint(0, 0)).y()
    assert top >= 0 and top + row.height() <= ov.height(), "整块（原文+译文）都要在条内"
    ov.close()


def test_shorter_translation_returns_to_user_height(qapp, monkeypatch):
    """内容变短（迟到译文/下一句）要回到用户定的高度和正常字号。"""
    ov = _board(qapp, True, monkeypatch)
    font = ov.font_px
    ov.apply_event(Event(kind="translation", seg_id=1, text="短译文。", meta={"rev": 2}))
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert ov.height() == 267
    assert ov._visible_rows()[-1].dst.text() == "短译文。"
    ov.apply_event(Event(kind="final", seg_id=2, text="The question?", meta={"rev": 1}))
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert ov.font_px == font
    ov.close()


def test_no_overlap_with_buttons_while_grown(qapp, monkeypatch):
    """长句折行之后不能压到右上角按钮，也不能越界。"""
    ov = _board(qapp, True, monkeypatch)
    rows = [r for r in ov._flat if id(r) in ov._visible_ids]
    buttons = [ov.btn_run.geometry().translated(ov.btn_run.mapTo(ov, QPoint(0, 0))),
               ov.btn_back.geometry().translated(ov.btn_back.mapTo(ov, QPoint(0, 0)))]
    for r in rows:
        g = QRect(r.geometry()).translated(r.mapTo(ov, QPoint(0, 0)))
        assert all(not g.intersects(b) for b in buttons)
        assert r.mapTo(ov, QPoint(0, 0)).y() + r.height() <= ov.height()
    ov.close()


def test_auto_height_mode_still_fits(qapp, monkeypatch):
    """没设过高度（自动模式）：上限内照样把末行显示全。"""
    monkeypatch.setattr(O, "FIT_CLIP_FIX", True)
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.ui.overlay_height = 0
    cfg.ui.history_lines = 1
    ov = O.Overlay(cfg)
    ov.show()
    qapp.processEvents()
    ov.apply_event(Event(kind="final", seg_id=1, text="The question?",
                         meta={"rev": 1, "closed": True}))
    ov.apply_event(Event(kind="translation", seg_id=1, text=LONG, meta={"rev": 1}))
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    row = [r for r in ov._flat if id(r) in ov._visible_ids][0]
    assert row.dst.height() >= row.dst.heightForWidth(row.width()) - 1
    assert row.mapTo(ov, QPoint(0, 0)).y() + row.height() <= ov.height()
    ov.close()
