"""悬浮字幕条不得比主面板更"挑"译文。

用户报的现象：Google 做识别时，悬浮字幕条整行 `…`，主面板同一行却有译文。
根因是字幕条在**事件入口**多拦了两道主面板没有的闸：

1. 送译正文（`cover_text`）已经不是当前正文前缀 → 整条丢掉。Google 的中间结果
   会改写正文（人名、数字补齐），译文晚到一步就必然对不上；主面板没有这道闸。
2. 整行译文按句数拆不动（模型合句 / 译文句数和原文对不上）→ 整条丢掉。主面板
   这时会把整行译文单独挂一块，字幕条原来一行都不显示。

两条都在这里钉住：屏上没有可读译文时必须收下，缺的块由整行兜底块补上。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from echobridge.config import AppConfig
from echobridge.events import Event
from echobridge.ui import overlay as O
from echobridge.ui.panel import ControlPanel


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _cfg(mt_provider: str, *, source: str = "en", target: str = "zh") -> AppConfig:
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "google"
    cfg.asr.language = source
    cfg.mt.provider = mt_provider
    cfg.mt.source_lang = source
    cfg.mt.target_lang = target
    cfg.ui.overlay_width = 1200
    cfg.ui.overlay_height = 320
    return cfg


def _board(qapp, cfg: AppConfig) -> tuple[ControlPanel, O.Overlay]:
    panel = ControlPanel(cfg)
    ov = O.Overlay(cfg)
    ov.history = 3
    ov.show()
    qapp.processEvents()
    return panel, ov


def _feed(qapp, panel: ControlPanel, ov: O.Overlay, *events: Event) -> None:
    for ev in events:
        panel.apply_event(ev)
        ov.apply_event(ev)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()


def _shown(ov: O.Overlay) -> list[tuple[str, str]]:
    return [
        (row.caption[0], row.caption[2])
        for row in ov._flat
        if id(row) in ov._visible_ids
    ]


def _panel_texts(panel: ControlPanel) -> list[str]:
    return [" ".join(item.dst.text().split()) for item in panel._flat]


def test_google_deepseek_keeps_unsplittable_row_translation(qapp) -> None:
    """句数对不上的整行终译：主面板有，字幕条也必须有。"""
    cfg = _cfg("deepseek")
    panel, ov = _board(qapp, cfg)
    src = ("We need to look at the safety data. Then we can decide what to do next. "
           "Nobody wants another incident this quarter.")
    dst = "我们需要先看安全数据，然后再决定下一步怎么做。这一季度谁也不想再出事故。"
    _feed(
        qapp, panel, ov,
        Event("final", 1, src, meta={"rev": 1, "seq": 1, "vid": 1, "seg": 1}),
        Event("translation", 1, dst,
              meta={"rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 2,
                    "cover_text": src, "seg": 1}),
    )
    assert ov._dst_raw.get(1, ("",))[0] == dst, "整行译文不得在事件入口被丢掉"
    assert "…" not in "".join(target for _, target in _shown(ov))
    assert "".join(_panel_texts(panel)).replace(" ", "") == dst.replace(" ", "")
    panel.close()
    ov.close()


def test_google_deepseek_falls_back_to_whole_row_block(qapp) -> None:
    """中文一句一块、译文句数对不上：`align_sentences` 给空表时挂整行兜底块。"""
    cfg = _cfg("deepseek", source="zh", target="en")
    panel, ov = _board(qapp, cfg)
    src = "我们先看安全数据。然后再决定下一步怎么做。这一季度谁也不想再出事故。"
    dst = ("Let us look at the safety data first, and then decide what to do next. "
           "Nobody wants another incident this quarter.")
    _feed(
        qapp, panel, ov,
        Event("final", 1, src, meta={"rev": 1, "seq": 1, "vid": 1, "seg": 1}),
        Event("translation", 1, dst,
              meta={"rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 2,
                    "cover_text": src, "seg": 1}),
    )
    shown = _shown(ov)
    assert shown, "字幕条必须有内容"
    assert any(source == "" and target == dst for source, target in shown), \
        f"拆不动时应挂整行兜底块，实际 {shown}"
    panel.close()
    ov.close()


def test_google_keeps_translation_that_arrives_after_a_rewrite(qapp) -> None:
    """Google 改写正文之后译文才到：主面板照常摊开，字幕条不能整行留 `…`。"""
    cfg = _cfg("baidu")
    panel, ov = _board(qapp, cfg)
    old = "we need to look at the safety data"
    new = "we need to look at the safety date"
    dst = "我们需要看看安全数据"
    _feed(
        qapp, panel, ov,
        Event("partial", 1, old, meta={"seg": 1, "vid": 1}),
        Event("partial", 1, new, meta={"seg": 1, "vid": 2}),
        Event("draft_translation", 1, dst,
              meta={"rev": 0, "src_rev": 0, "cover_rev": 0, "attach_rev": 0, "seq": 1,
                    "cover_text": old, "seg": 1}),
    )
    assert " ".join(panel._flat[0].dst.text().split()) == dst
    assert " ".join(_shown(ov)[0][1].split()) == dst, "原文被改写后到达的译文必须上屏"
    panel.close()
    ov.close()


def test_late_preview_for_previous_row_survives_pending_layout(qapp) -> None:
    """上一行的流式预览撞上"布局还没刷新"时不得整条丢掉。

    `_visible_ids` 只在 `_flush_layout`（16ms 定时器）里更新；Google 一句一行，
    上一行的预览经常在新行开口后几十毫秒才到，那时新行刚建、上一行还没登记。
    """
    cfg = _cfg("deepseek")
    panel, ov = _board(qapp, cfg)
    a = "We need to look at the safety data."
    b = "Then we can decide what to do next."
    for seg, text in ((1, a), (2, b)):
        ev = Event("final", seg, text, meta={"rev": 1, "seq": 1, "vid": 1, "seg": seg})
        panel.apply_event(ev)
        ov.apply_event(ev)
    # **故意不刷新布局**：模拟预览正好落在 16ms 窗口里。
    assert ov._layout_timer.isActive() or ov._dirty
    ov.apply_event(Event("draft_translation", 1, "我们需要看看安全数据",
                         meta={"rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 2,
                               "cover_text": a, "stream_preview": 7, "caption_index": 0,
                               "caption_source": a, "seg": 1}))
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert ov._stream_preview is not None, "上一行的流式预览被整条丢掉了"
    row = next(r for r in ov._flat if r.seg_id == 1)
    assert "我们需要看看安全数据" in row.caption[2]
    panel.close()
    ov.close()


def test_readable_block_captions_survive_an_unsplittable_row_translation(qapp) -> None:
    """屏上只有句块译文时，整行译文拆不动也不许把句块译文抹掉。"""
    cfg = _cfg("deepseek", source="zh", target="en")
    panel, ov = _board(qapp, cfg)
    src = "我们先看安全数据。然后再决定下一步怎么做。这一季度谁也不想再出事故。"
    part = "Let us look at the safety data first."
    dst = ("Let us look at the safety data first, and then decide what to do next. "
           "Nobody wants another incident this quarter.")
    _feed(
        qapp, panel, ov,
        Event("final", 1, src, meta={"rev": 1, "seq": 1, "vid": 1, "seg": 1}),
        Event("translation", 1, part,
              meta={"rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 2,
                    "cover_text": src, "caption_index": 0, "caption_source": "我们先看安全数据。",
                    "caption_only": True, "caption_committed": True, "seg": 1}),
        Event("translation", 1, dst,
              meta={"rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 3,
                    "cover_text": src, "seg": 1}),
    )
    shown = [(row.caption[0], row.caption[2]) for row in ov._flat]
    assert any(target == part for _, target in shown), f"句块译文被抹掉了：{shown}"
    assert any(source == "" and target == dst for source, target in shown), \
        f"缺块的行应由整行兜底块补上：{shown}"
    panel.close()
    ov.close()
