"""行内术语高亮：纯文本契约、跨换行匹配、最长优先、字号缩放测高、spans 失效。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication

from echobridge.config import TermsConfig
from echobridge.ui.highlight_label import HighlightLabel, spans_for_text


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_spans_for_text_plain_and_newline_and_longest():
    terms = TermsConfig()
    terms.inline_scope = "both"
    items = [
        {"key": "kv", "source": "KV", "src_surfaces": ["KV"]},
        {"key": "kvc", "source": "KV Cache", "src_surfaces": ["KV Cache"], "target": "KV 缓存",
         "dst_surfaces": ["KV 缓存"]},
        {"key": "cn", "source": "术语", "src_surfaces": ["术语"], "target": "术语", "dst_surfaces": ["术语"]},
    ]
    spans = spans_for_text("KV Cache and KV; 术\n语", items, "src", terms)
    # 最长优先：KV Cache 占 0..8，KV 不能重叠
    starts = [(s, l) for s, l, *_ in spans]
    assert (0, 8) in starts
    assert all(not (s == 11 and l == 2) for s, l in starts)
    # 跨 \n 的 CJK 词：术\n语 三个字符作为一个 span
    assert any(s == 17 and l == 3 for s, l in starts)
    # 目标面按 dst_surfaces 匹配
    dspans = spans_for_text("结果：KV 缓存", items, "dst", terms)
    assert any(l == 5 for _, l, *_ in dspans)


def test_scope_and_color_and_bold(qapp):
    terms = TermsConfig()
    terms.highlight_color = "#FF6B6B"
    terms.highlight_bold = False
    terms.inline_scope = "source"
    items = [{"key": "x", "source": "GPU", "target": "GPU", "src_surfaces": ["GPU"], "dst_surfaces": ["GPU"]}]
    src = spans_for_text("GPU is fast", items, "src", terms)
    assert src and src[0][2] == "#FF6B6B"
    assert src[0][3] is False and src[0][4] == 100
    assert spans_for_text("GPU is fast", items, "dst", terms) == ()
    # 配对色板
    terms.inline_scope = "both"
    terms.color_mode = "paired"
    terms.paired_palette = ["#112233", "#445566"]
    pair = spans_for_text("GPU is fast", items, "src", terms)
    assert pair[0][2] in ("#112233", "#445566")


def test_highlight_label_plain_text_and_invalidation(qapp):
    label = HighlightLabel()
    label.setWordWrap(True)
    label.setFont(QFont("Segoe UI", 12))
    label.setText("Hello GPU world")
    assert label.textFormat() == Qt.TextFormat.PlainText
    label.set_highlights(spans_for_text(label.text(), [
        {"key": "g", "source": "GPU", "src_surfaces": ["GPU"]}
    ], "src", TermsConfig()))
    assert label.highlights()
    assert label.text() == "Hello GPU world"
    # 越界 span 被裁掉，不抛错
    label.set_highlights([(999, 5, "#FF0000", True, 100, False)])
    assert label.highlights() == ()
    # 文本变化后旧下标失效
    label.set_highlights([(0, 5, "#FF0000", True, 100, False)])
    label.setText("short")
    assert label.highlights() == ()


def test_font_scale_increases_height(qapp):
    terms = TermsConfig()
    terms.inline_font_scale = 130
    items = [{"key": "t", "source": "Transformer", "src_surfaces": ["Transformer"]}]

    def h(scale: int) -> int:
        t = TermsConfig()
        t.inline_font_scale = scale
        lbl = HighlightLabel()
        lbl.setWordWrap(True)
        font = QFont("Segoe UI")
        font.setPixelSize(16)
        lbl.setFont(font)
        lbl.setText("Transformer 是一个模型")
        lbl.setWindowFlags(Qt.WindowType.Widget)
        lbl.setFixedWidth(160)
        lbl.set_highlights(spans_for_text(lbl.text(), items, "src", t))
        return lbl.heightForWidth(160)

    assert h(130) > h(100)


def test_no_spans_fast_path(qapp):
    label = HighlightLabel("plain text")
    assert label.highlights() == ()
    label.resize(200, 40)
    assert label.heightForWidth(200) > 0
