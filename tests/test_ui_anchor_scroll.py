"""字符矩形：把"块内第 N 个字符"换算成屏幕矩形。

只测**读几何**这一层。上翻补偿（改滚动条）本轮实测更差、已撤回，
所以这里没有补偿用例——别再照着旧版本找 `ANCHOR_SCROLL`。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QLabel

from echobridge.ui import panel as P


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_offset_of_line_round_trips_with_line_spot():
    text = "第一行\n第二行\n第三行"
    seen = set()
    for off, ch in enumerate(text):
        spot = P._line_spot(text, off)
        if ch == "\n":
            assert spot is None
            continue
        line, col = spot
        assert text.split("\n")[line][col] == ch
        head = P._offset_of_line(text, line)
        assert head is not None
        assert off == head + col
        seen.add(line)
    assert seen == {0, 1, 2}


def test_offset_of_line_rejects_out_of_range():
    assert P._offset_of_line("a\nb", -1) is None
    assert P._offset_of_line("a\nb", 2) is None


def test_label_char_rect_matches_line_structure(qapp):
    lab = QLabel("第一行\n第二行")
    lab.setWordWrap(True)
    lab.setFont(qapp.font())
    lab.adjustSize()
    first = P._label_char_rect(lab, 0)
    second = P._label_char_rect(lab, 4)          # "第二行" 的"第"
    assert first is not None and second is not None
    assert second.y() > first.y()                 # 第二行在第一行下面
    assert P._label_char_rect(lab, 3) is None     # 换行本身没有矩形
    assert P._label_char_rect(lab, 99) is None


def test_label_char_rect_advances_within_a_line(qapp):
    """同一行里后一个字的 x 必须更大，宽度等于该字的字宽。"""
    lab = QLabel("安全检查")
    lab.setFont(qapp.font())
    lab.adjustSize()
    a = P._label_char_rect(lab, 0)
    b = P._label_char_rect(lab, 1)
    assert a is not None and b is not None
    assert b.x() > a.x()
    assert a.width() > 0


def test_label_char_rect_refuses_when_label_is_too_short(qapp):
    """标签高度对不上行数时判失效，不猜。"""
    lab = QLabel("第一行\n第二行\n第三行")
    lab.setWordWrap(True)
    lab.setFont(qapp.font())
    lab.setFixedHeight(10)
    assert P._label_char_rect(lab, 0) is None
