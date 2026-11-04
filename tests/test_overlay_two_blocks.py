"""P3-B 第三步：两展示块（`history_lines=2`）在真实控件上的行为。

这里是**单变量对照**，不是新产品行为：
- 代码缺省 `history_lines=3`、仓库当前保存配置 `1`，两者本轮都不改（也不必相等）；
  本文件只是用 `AppConfig` 把配置改掉再建控件，验的是"配成 N 就是 N 块"；
- 不新增开关、不改事件契约、不改分块。

用词：**展示块** = 字幕条上一个显示单元（`SubtitleRow`，内部可折成多行文字），
**UI 行** = `seg_id`，**视觉文本行** = 展示块内部被 `\n` 分开的文字行。
本文件说"两块"指两个**展示块**，不说"两句"。

三条要钉住的事：
1. 高度够时两块真的同屏（旧句留在上面，读者有对照）；
2. 高度不够时**历史块先退出**，当前块照常立即显示——不能靠"延迟当前文字"或
   "无限长高"来换同屏；
3. 迟到草稿/定稿在两块模式下同样不覆盖已定稿内容。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QApplication

from echobridge.config import AppConfig
from echobridge.events import Event
from echobridge.ui import overlay as O

#: 短句：两块加起来也不会超预算，用来验"高度够时两块同屏"。
SHORT_A = "第一句讲的是安全检查。"
SHORT_B = "第二句讲的是整改进度。"
#: 长句：单独一块就吃掉大半窗口，用来验"高度不够时历史块退出"。
LONG = (
    "这一段比较长，是用来把字幕条的高度预算吃满的，"
    "它会在窄窗口上折成很多行，从而迫使历史块先退出。"
) * 4


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _board(qapp, history: int, height: int = 400, width: int = 1536) -> O.Overlay:
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.ui.history_lines = history
    cfg.ui.overlay_height = height      # 0 = 自动高度
    cfg.ui.overlay_width = width
    ov = O.Overlay(cfg)
    ov.show()
    qapp.processEvents()
    return ov


def _say(ov: O.Overlay, qapp, seg: int, kind: str, text: str, **meta) -> None:
    ov.apply_event(Event(kind=kind, seg_id=seg, text=text, meta=dict(meta)))
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()


def _visible(ov: O.Overlay) -> list:
    return [r for r in ov._flat if id(r) in ov._visible_ids]


# ---------------------------------------------------------------- 1. 两块同屏
def test_two_blocks_stay_visible_when_height_allows(qapp):
    ov = _board(qapp, history=2, height=400)
    _say(ov, qapp, 1, "final", SHORT_A, rev=1, closed=True)
    _say(ov, qapp, 1, "translation", "The first sentence is about the safety inspection.", rev=1)
    _say(ov, qapp, 2, "final", SHORT_B, rev=1, closed=True)
    _say(ov, qapp, 2, "translation", "The second is about the rectification progress.", rev=1)

    rows = _visible(ov)
    assert ov.history == 2
    assert ov._shown == 2, ov._shown
    assert [r.seg_id for r in rows] == [1, 2]
    # 两块都在窗口内、互不重叠
    ys = [r.mapTo(ov, QPoint(0, 0)).y() for r in rows]
    assert ys == sorted(ys)
    for a, b in zip(rows, rows[1:]):
        top_a = a.mapTo(ov, QPoint(0, 0)).y()
        top_b = b.mapTo(ov, QPoint(0, 0)).y()
        assert top_a + a.height() <= top_b + 1
    assert max(r.mapTo(ov, QPoint(0, 0)).y() + r.height() for r in rows) <= ov.height()
    ov.close()


def test_configured_history_one_shows_single_block(qapp):
    """配成 1 就只有一块（与仓库当前保存配置一致）。

    注意别写成"产品默认值 1"：`AppConfig()` 的缺省值是 **3**，
    `config.json` 里存的是 **1**，两者不必相等，本轮都没改。
    """
    ov = _board(qapp, history=1, height=400)
    _say(ov, qapp, 1, "final", SHORT_A, rev=1, closed=True)
    _say(ov, qapp, 2, "final", SHORT_B, rev=1, closed=True)
    assert ov.history == 1
    assert [r.seg_id for r in _visible(ov)] == [2]
    ov.close()


# ------------------------------------------------- 2. 预算不足：历史块先退出
def test_tight_height_drops_history_block_not_current_text(qapp):
    """高度预算不够时，退的是**历史块**；当前块必须完整、且是立即显示的。"""
    ov = _board(qapp, history=2, height=267, width=720)
    _say(ov, qapp, 1, "final", SHORT_A, rev=1, closed=True)
    _say(ov, qapp, 1, "translation", "The first sentence is about the safety inspection.", rev=1)
    _say(ov, qapp, 2, "final", LONG, rev=1, closed=True)
    _say(ov, qapp, 2, "translation", LONG, rev=1)

    rows = _visible(ov)
    assert ov.history == 2, "配置仍然是两块"
    assert ov._shown == 1, "预算不够就该退到一块"
    assert [r.seg_id for r in rows] == [2], "留下的是当前块，不是历史块"
    # 当前块：标签内部不切（受高度预算约束的是整块是否越界，见 W-01）
    row = rows[0]
    assert row.dst.height() >= row.dst.heightForWidth(row.width()) - 1
    ov.close()


def test_current_text_appears_immediately_under_two_block_mode(qapp):
    """两块模式下也没有"等一等再显示"：事件到就该有字，不等上一块退出。

    注意断言的是"**新块一定在**"，不是"只剩新块"——高度够时两块同屏本来就是
    两块模式想要的效果，把"旧块必须消失"写进断言会与第 1 条用例自相矛盾。
    """
    ov = _board(qapp, history=2, height=267, width=720)
    _say(ov, qapp, 1, "final", SHORT_A, rev=1, closed=True)
    ov.apply_event(Event(kind="final", seg_id=2, text=SHORT_B, meta={"rev": 1, "closed": True}))
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    rows = {r.seg_id: r for r in _visible(ov)}
    assert 2 in rows, rows.keys()
    assert rows[2].src.text().startswith("第二句")
    # 立即显示：不依赖任何待触发的定时器
    assert not ov._pending
    ov.close()


def test_overlay_height_does_not_grow_without_bound(qapp):
    """两块模式下窗口也不能无限长高：仍受 `max_h * 1.4` 的上限约束。"""
    ov = _board(qapp, history=2, height=400, width=720)
    _say(ov, qapp, 1, "final", LONG, rev=1, closed=True)
    _say(ov, qapp, 1, "translation", LONG, rev=1)
    _say(ov, qapp, 2, "final", LONG, rev=1, closed=True)
    _say(ov, qapp, 2, "translation", LONG, rev=1)
    assert ov.height() <= int(ov.max_h * 1.4) + 1, (ov.height(), ov.max_h)
    ov.close()


# ------------------------------------------------------ 3. 迟到草稿 / 定稿
def test_late_draft_does_not_overwrite_sealed_in_two_block_mode(qapp):
    """两块模式下 sealed 语义不变：迟到草稿不许覆盖已定稿译文。"""
    ov = _board(qapp, history=2, height=400)
    _say(ov, qapp, 1, "final", SHORT_A, rev=1, closed=True)
    _say(ov, qapp, 1, "translation", "Final translation for block one.", rev=1)
    _say(ov, qapp, 1, "sealed", "", rev=1)
    _say(ov, qapp, 1, "draft_translation", "(late draft) must not overwrite", rev=0)

    row = [r for r in _visible(ov) if r.seg_id == 1][0]
    assert "Final translation" in row.dst.text()
    assert "late draft" not in row.dst.text()
    ov.close()


def test_late_final_updates_history_block_in_place(qapp):
    """历史块的迟到 final 只改自己那一块，不把当前块挤掉。"""
    ov = _board(qapp, history=2, height=400)
    _say(ov, qapp, 1, "final", SHORT_A, rev=1, closed=True)
    _say(ov, qapp, 2, "final", SHORT_B, rev=1, closed=True)
    _say(ov, qapp, 1, "final", "第一句讲的是安全检查的整改情况。", rev=2, closed=True)

    rows = {r.seg_id: r for r in _visible(ov)}
    assert set(rows) == {1, 2}
    assert "整改情况" in rows[1].src.text()
    assert rows[2].src.text().startswith("第二句")
    ov.close()
