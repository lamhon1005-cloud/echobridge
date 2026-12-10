"""两句字幕条的显示、译文留读和主面板历史回看。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QAbstractAnimation, QPoint, QRect, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from echobridge.config import AppConfig
from echobridge.events import Event
from echobridge.ui import overlay as O
from echobridge.ui.panel import ControlPanel

SHORT_A = "第一句讲的是安全检查。"
SHORT_B = "第二句讲的是整改进度。"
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
    cfg.mt.provider = "baidu"
    cfg.ui.history_lines = history
    # 本文件断言的是「两块之间」的配对与留读，段数必须固定成 2：
    # 段数现在默认随高度自动（400px 高会显示 3 段），那属于版式用例的范围。
    cfg.ui.overlay_rows = 2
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
    assert _wait(qapp, lambda: not ov._wipe_busy)


def _visible(ov: O.Overlay) -> list:
    return [r for r in ov._flat if id(r) in ov._visible_ids]


def _wait(qapp, predicate, timeout_ms: int = 2000, step_ms: int = 20) -> bool:
    """等条件成立，而不是死等一个固定毫秒数。

    重排是定时器驱动的（攒批 50ms + 布局），机器一忙，`qWait(100)` 到点时
    定时器可能还没跑；断言就会随机失败，且失败位置随负载漂移。这里只把
    "等"改成有界轮询，断言本身不变。
    """
    waited = 0
    while waited <= timeout_ms:
        qapp.processEvents()
        if predicate():
            return True
        QTest.qWait(step_ms)
        waited += step_ms
    return predicate()


@pytest.mark.parametrize("history", [1, 2])
def test_both_legacy_settings_show_previous_and_current_sentences(qapp, history):
    ov = _board(qapp, history=history, height=267)
    _say(ov, qapp, 1, "final", SHORT_A)
    _say(ov, qapp, 2, "final", SHORT_B)
    rows = _visible(ov)
    assert ov._shown == 2
    assert [r.seg_id for r in rows] == [1, 2]
    assert rows[0].caption[0] == SHORT_A and rows[1].caption[0] == SHORT_B
    assert rows[1].y() - rows[0].geometry().bottom() - 1 == ov._sentence_gap() == 22
    ov.close()


def test_short_mandarin_recovery_stays_visible_with_its_own_translation(qapp):
    ov = _board(qapp, history=2, height=415, width=1204)
    ov.cfg.asr.provider, ov.cfg.google.model = "google", "short"
    ov.cfg.mt.provider = "tencent_mt"
    ov.cfg.mt.source_lang, ov.cfg.mt.target_lang = "zh", "en"
    ov.cfg.ui.motion = "off"
    try:
        _say(ov, qapp, 1, "final", "我们认为。但是。", rev=1, placeholder=True)
        next_source = "对方表示同意。我还有疑问。"
        _say(ov, qapp, 2, "partial", next_source)
        recovered = ("讨论开始的时候每个人都有自己的看法，我们认为大家应该把证据说清楚，"
                     "但是有一种情况需要仔细解释，只有这样大家才听得明白。")
        target = "We think the evidence should be clear. One situation deserves an explanation."
        _say(ov, qapp, 1, "final", recovered, rev=2)
        _say(ov, qapp, 1, "translation", target, cover_rev=2, cover_text=recovered)
        prev, current = _visible(ov)
        assert (prev.seg_id, prev.caption[0], prev.caption[2]) == (1, recovered, target)
        assert (current.seg_id, current.caption[0], current.caption[2]) == (2, next_source, "…")
    finally:
        ov.close()


def test_azure_final_replaces_a_removed_visible_block_in_the_same_layout(qapp, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(O, "monotonic", lambda: now[0])
    ov = _board(qapp, history=2)
    ov.cfg.asr.provider = "azure_translate"
    ov.cfg.azure.language = ov.cfg.mt.source_lang = "en"
    ov.cfg.mt.target_lang = "zh"
    ov.cfg.ui.motion = "off"
    parts = [
        ("The first topic is the inspection.", "第一项是设备检查。"),
        ("We have already checked every sensor.", "我们已经检查所有传感器。"),
        ("The team can now publish the report.", "团队现在可以发布报告。"),
    ]
    for end in range(1, len(parts) + 1):
        now[0] += 2.0
        source = " ".join(text for text, _ in parts[:end])
        target = "".join(text for _, text in parts[:end])
        _say(ov, qapp, 1, "partial", source)
        _say(ov, qapp, 1, "draft_translation", target, cover_text=source)

    assert [r.caption[0] for r in _visible(ov)] == [parts[1][0], parts[2][0]]
    ov.apply_event(Event("final", 1, source))
    final_target = parts[0][1] + "所有传感器检查完毕，报告现在可以发布。"
    ov.apply_event(Event("translation", 1, final_target, meta={"cover_text": source}))
    assert [r.caption[2] for r in _visible(ov)] == [
        parts[0][1], "所有传感器检查完毕，报告现在可以发布。",
    ]
    ov.close()


@pytest.mark.parametrize("arrives", [True, False])
def test_previous_caption_has_a_bounded_wait_and_read_time(qapp, monkeypatch, arrives):
    now = [100.0]
    monkeypatch.setattr(O, "monotonic", lambda: now[0])
    ov = _board(qapp, history=1, height=267)
    ov.cfg.ui.motion = "off"
    first = "The previous inspection is complete."
    _say(ov, qapp, 1, "final", first, rev=1)
    _say(ov, qapp, 2, "final", SHORT_B, rev=1)
    _say(ov, qapp, 3, "final", "第三句讲的是下周安排。", rev=1)
    assert [r.seg_id for r in _visible(ov)] == [1, 2]
    now[0] += O.HISTORY_WAIT_MS / 1000 - 0.1
    if arrives:
        _say(ov, qapp, 1, "draft_translation", "上一轮检查", stream_preview=1, seq=2, cover_text=first)
        assert _visible(ov)[0].caption[2] == "上一轮检查"
        now[0] += 0.25
        _say(ov, qapp, 1, "translation", "上一轮检查已完成。", rev=1, seq=3, cover_text=first)
        _say(ov, qapp, 1, "draft_translation", "", stream_end=1)
        assert [r.caption[2] for r in _visible(ov)] == ["上一轮检查已完成。", "…"]
        now[0] = 100.0 + (O.HISTORY_WAIT_MS + O.HISTORY_READ_MS) / 1000 - 0.05
        ov._flush_layout()
        assert [r.seg_id for r in _visible(ov)] == [1, 2]
    now[0] += 0.2
    ov._flush_layout()
    assert [r.seg_id for r in _visible(ov)] == [2, 3]
    assert all(r.caption[2] == "…" for r in _visible(ov))
    ov.close()


def test_short_window_fits_the_current_sentence(qapp):
    ov = _board(qapp, history=2, height=80, width=320)
    _say(ov, qapp, 1, "final", SHORT_A, rev=1, closed=True)
    _say(ov, qapp, 1, "translation", "The first sentence is about the safety inspection.", rev=1)
    _say(ov, qapp, 2, "final", LONG, rev=1, closed=True)
    _say(ov, qapp, 2, "translation", LONG, rev=1)

    rows = _visible(ov)
    assert ov._shown == 1
    assert [r.seg_id for r in rows] == [2], "留下的是当前块，不是历史块"
    # 当前块：标签内部不切（受高度预算约束的是整块是否越界，见 W-01）
    row = rows[0]
    assert row.dst.height() >= row.dst.heightForWidth(row.width()) - 1
    ov.close()


def test_current_sentence_appears_immediately_when_motion_is_off(qapp):
    ov = _board(qapp, history=2, height=267, width=720)
    ov.cfg.ui.motion = "off"
    _say(ov, qapp, 1, "final", SHORT_A, rev=1, closed=True)
    ov.apply_event(Event(kind="final", seg_id=2, text=SHORT_B, meta={"rev": 1, "closed": True}))
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    rows = {r.seg_id: r for r in _visible(ov)}
    assert 2 in rows, rows.keys()
    assert rows[2].src.text().startswith("第二句")
    # 立即显示：不依赖任何待触发的定时器
    assert not ov._layout_timer.isActive()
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
    assert list(rows) == [1, 2]
    assert "整改情况" in rows[1].src.text()
    assert rows[2].src.text().startswith("第二句")
    ov.close()


@pytest.mark.parametrize("history", [1, 2])
def test_late_final_cannot_reorder_or_revive_an_old_row(qapp, history):
    ov = _board(qapp, history=history, width=720)
    panel = ControlPanel(ov.cfg)
    for ev in (
        Event("final", 10, SHORT_A, meta={"rev": 1}),
        Event("final", 11, SHORT_B, meta={"rev": 1}),
        Event("final", 10, SHORT_A + "第一批设备已经确认。", meta={"rev": 2}),
    ):
        panel.apply_event(ev)
        ov.apply_event(ev)
        QTest.qWait(35)

    assert [r.seg_id for r in panel._flat] == [10, 10, 11]
    assert [r.seg_id for r in _visible(ov)] == [10, 11]
    assert ov.active_id == 11
    panel.close()
    ov.close()


def test_pending_partial_keeps_its_position_before_newer_final(qapp):
    ov = _board(qapp, history=2, width=720)
    panel = ControlPanel(ov.cfg)
    for view in (ov, panel):
        view.apply_event(Event("partial", 10, SHORT_A))
        view.apply_event(Event("final", 11, SHORT_B))

    # 攒批定时器跑完再断言：固定 qWait 在负载下会等不到（失败位置随机漂移）
    assert _wait(qapp, lambda: [r.seg_id for r in panel._flat] == [10, 11])
    assert _wait(qapp, lambda: [r.seg_id for r in ov._flat] == [10, 11])
    panel.close()
    ov.close()


def test_manual_height_does_not_change_when_sentence_changes(qapp):
    ov = _board(qapp, history=2, height=267, width=720)
    _say(ov, qapp, 1, "final", SHORT_A)
    _say(ov, qapp, 1, "translation", "先安全检查并确认应急设备清单" * 30)
    assert ov.height() == 267
    _say(ov, qapp, 2, "final", SHORT_B)
    assert ov.height() == 267
    assert [r.seg_id for r in _visible(ov)] == [2]
    ov.close()


def test_width_only_drag_keeps_the_manual_height_budget(qapp, monkeypatch):
    monkeypatch.setattr(O, "FIT_CLIP_FIX", True)
    ov = _board(qapp, history=2, height=267, width=900)
    _say(ov, qapp, 1, "final", SHORT_A)
    _say(ov, qapp, 1, "translation", LONG * 3)
    # 长句沿用用户字号和窗高。
    assert ov.height() == 267
    assert ov.font_px == O.overlay_font_px(ov.width(), ov.height(), ov.cfg.ui.overlay_font_scale)
    y = ov.height() // 2
    QTest.mousePress(ov, Qt.MouseButton.LeftButton, pos=QPoint(898, y))
    QTest.mouseMove(ov, QPoint(718, y))
    QTest.mouseRelease(ov, Qt.MouseButton.LeftButton, pos=QPoint(718, y))
    QTest.qWait(45)

    assert ov.width() == 720
    assert ov.cfg.ui.overlay_height == ov.overlay_h == 267
    ov.close()


def test_merged_translation_keeps_a_visible_block_of_its_own(qapp):
    ov = _board(qapp, history=1, width=720)
    panel = ControlPanel(ov.cfg)
    src = "The east gate is secure. The west gate is secure. The emergency exit stays open."
    dst = "东西门均已安全关闭。紧急出口保持畅通。"
    ev = Event("final", 20, src, meta={"rev": 1})
    panel.apply_event(ev)
    ov.apply_event(ev)
    assert _wait(
        qapp,
        lambda: bool(_visible(ov))
        and "emergency exit" in " ".join(_visible(ov)[-1].src.text().split()),
    )
    assert _visible(ov)[-1].dst.text() == "…"

    ev = Event("translation", 20, dst, meta={"rev": 1})
    panel.apply_event(ev)
    ov.apply_event(ev)
    # 句数不等时按原文块长度分配译文：3 块、不再多出一个"只有译文"的空块
    assert _wait(qapp, lambda: len(panel._blocks.get(20, [])) == 3)
    pieces = [r.dst.text().replace("\n", "") for r in panel._blocks[20]]
    assert "".join(pieces) == dst, f"译文不能丢字：{pieces}"
    assert all(pieces), "每块都要分到译文"
    assert _wait(
        qapp,
        lambda: len(_visible(ov)) == 2 and _visible(ov)[-1].dst.text() == pieces[-1],
        timeout_ms=2000,
    )
    last = _visible(ov)[-1]
    assert "emergency exit" in " ".join(last.src.text().split())
    assert last.dst.text() == pieces[-1]
    panel.close()
    ov.close()


def test_panel_trims_old_blocks_without_losing_the_translation_tail(qapp):
    panel = ControlPanel(AppConfig())
    panel.stream_keep = 2
    panel.apply_event(Event("final", 20, "东门安全。西门安全。紧急出口保持畅通。"))
    dst = "Both gates are secure. Keep the emergency exit clear."
    panel.apply_event(Event("translation", 20, dst))
    srcs = [r.src.text() for r in panel._flat]
    assert srcs == ["西门安全。", "紧急出口保持畅通。"], srcs
    tail = " ".join(panel._flat[-1].dst.text().split())
    assert "emergency exit" in tail

    panel.apply_event(Event("final", 21, SHORT_A))
    panel.apply_event(Event("final", 22, SHORT_B))
    panel.apply_event(Event("final", 20, "迟到的旧行。"))
    assert [r.seg_id for r in panel._flat] == [21, 22]
    panel.close()


@pytest.mark.parametrize("user_scrolls", [False, True])
def test_late_translation_above_history_keeps_visible_row_in_place(qapp, user_scrolls):
    cfg = AppConfig()
    cfg.mode = "interp"
    panel = ControlPanel(cfg)
    panel.resize(1180, 650)
    panel.show()
    for i in range(1, 35):
        panel.apply_event(Event("final", i, f"历史条目{i}，设备检查结束。"))
    # 贴底现在是 240ms 平滑滚动：等它走完再手动定位，否则会被动画拽回底部
    _wait(
        qapp,
        lambda: panel._tail_anim is None
        or panel._tail_anim.state() != QAbstractAnimation.State.Running,
        timeout_ms=1500,
    )
    QTest.qWait(50)
    bar = panel.scroll.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    viewport = panel.scroll.viewport()
    anchor = next(
        item for item in panel._flat
        if 35 <= item.mapTo(viewport, QPoint()).y() < viewport.height()
    )
    y = anchor.mapTo(viewport, QPoint()).y()

    panel.apply_event(Event("translation", 2, "需要再次核对会议纪要和设备检查结果" * 14 + "。"))
    if user_scrolls:
        manual_value = bar.value() - 37
        bar.setValue(manual_value)
    QTest.qWait(50)
    # 锚点恢复是 16ms 的定时器：等它真的跑完再断言。原来固定 qWait(50)，
    # 机器一忙定时器就晚到，这条用例会随机失败（锚点还没恢复就量位置）。
    _wait(qapp, lambda: not panel._history_anchor_timer.isActive(), timeout_ms=800)
    qapp.processEvents()

    if user_scrolls:
        assert bar.value() == manual_value
    else:
        assert abs(anchor.mapTo(viewport, QPoint()).y() - y) <= 1
    panel.close()


def test_growing_source_keeps_translation_on_screen(qapp):
    """原文只是变长时，已有译文留在屏上；被改写才清掉。

    云端每 0.5–1 秒重发整句全文，原文升版就清译文的话，屏幕上大半时间
    是没有译文的空白——这是 11-09 之后最明显的回退。
    """
    ov = _board(qapp, 1)
    _say(ov, qapp, 1, "final", "The valve stays", rev=1, vid=1, seq=1)
    _say(ov, qapp, 1, "translation", "阀门保持开启", rev=1, src_rev=1, seq=2)
    assert ov._dst_raw.get(1, ("",))[0] == "阀门保持开启"

    # 续写：同一条字幕又长了 → 旧译文保留
    _say(ov, qapp, 1, "final", "The valve stays open.", rev=2, vid=2, seq=3)
    assert 1 in ov._dst_raw, "原文只是变长，旧译文应保留到新版到达"

    # 改写：句首补了条件 → 旧译文对应不上，清掉等新版
    _say(
        ov, qapp, 1, "final",
        "Only if the alarm clears, the valve stays open.",
        rev=3, vid=3, seq=4,
    )
    assert 1 not in ov._dst_raw, "原文被改写后旧译文必须清掉"
    ov.close()


def test_sealed_row_reopens_for_drafts_when_source_grows(qapp):
    """封口只封"这一版"，原文又长时草稿要能重新上屏。"""
    ov = _board(qapp, 1)
    _say(ov, qapp, 1, "final", "The valve stays", rev=1, vid=1, seq=1)
    _say(ov, qapp, 1, "translation", "阀门保持", rev=1, src_rev=1, seq=2)
    _say(ov, qapp, 1, "sealed", "The valve stays", rev=1, seq=2)
    assert 1 in ov._sealed

    # 原文继续长 → 解封，草稿可上屏
    _say(ov, qapp, 1, "final", "The valve stays open.", rev=2, vid=2, seq=3)
    assert 1 not in ov._sealed, "行还在长，不该保持封口"
    _say(ov, qapp, 1, "draft_translation", "阀门保持开启", rev=2, src_rev=2, seq=4)
    # 译文只是把上一版终译往后接 → 保留终译样式，不闪灰；内容必须已更新
    assert ov._dst_raw[1][0] == "阀门保持开启"

def test_google_late_draft_and_shorter_committed_prefix_leave_both_finals_intact(qapp):
    ov = _board(qapp, history=2)
    ov.cfg.asr.provider = "google"
    ov.cfg.mt.provider = "tencent_mt"
    ov.cfg.mt.source_lang, ov.cfg.mt.target_lang = "en", "zh"
    ov.cfg.ui.motion = "off"
    first = "The inspection is complete."
    second = "The next speaker has arrived."
    try:
        _say(ov, qapp, 1, "final", first, rev=1)
        _say(ov, qapp, 2, "final", second, rev=1)
        for row, source, target in ((1, first, "检查已完成。"), (2, second, "下一位发言人已到。")):
            _say(ov, qapp, row, "translation", target, rev=1, seq=2, cover_text=source)
        _say(ov, qapp, 1, "draft_translation", "检查",
             caption_only=True, caption_index=0, caption_source="The inspection",
             caption_committed=True, seq=3)
        _say(ov, qapp, 1, "draft_translation", "检查已完成。下一条",
             stream_preview=5, caption_index=0, caption_source=first, seq=4)
        assert [row.caption[2] for row in _visible(ov)] == ["检查已完成。", "下一位发言人已到。"]
    finally:
        ov.close()


def test_rumble_shows_readable_history_beside_a_pending_multisentence_segment(qapp):
    ov = _board(qapp, history=2)
    ov.cfg.asr.provider, ov.cfg.mt.provider = "rumble2_flash", "llamacpp"
    ov.cfg.ui.motion = "off"
    old = "We finished the inspection."
    current = "The next meeting is today. It starts at noon."
    try:
        _say(ov, qapp, 1, "final", old, rev=1)
        _say(ov, qapp, 1, "translation", "检查已结束。", seq=2, cover_text=old)
        _say(ov, qapp, 2, "partial", current)
        previous, pending = _visible(ov)
        assert previous.caption[2] == "检查已结束。"
        assert pending.caption[:3] == ("It starts at noon.", False, "…")
        _say(ov, qapp, 2, "translation", "下一次会议在今天。正午开始。", seq=3, cover_text=current)
        assert [r.caption[2] for r in _visible(ov)] == ["下一次会议在今天。", "正午开始。"]
    finally:
        ov.close()


def test_renamed_source_word_keeps_the_translation_on_screen(qapp):
    """识别器把正文改了个把字，译文不能整块变 `…`（主面板那边是有的）。

    实测英医学素材：`Kapetsky` 被识别器改成 `Kepetsky`，行级 `extends` 认为
    这是同一句、译文留着；但"块内文字是译文原文的逐字前缀"这条核对一定失败，
    整块就只剩 `…`，直到下一次译文回来（0.5–1.2 秒）。用户看到的就是
    「悬浮条空了、主页面有译文」。
    """
    ov = _board(qapp, history=1)
    cfg = ov.cfg
    cfg.asr.provider = "rumble2_flash"
    cfg.mt.provider = "deepseek"
    cfg.mt.source_lang, cfg.mt.target_lang = "en", "zh"
    first = "I'm Dr. Stephen Kapetsky, the cardiologist at Mayo Clinic."
    # 用 partial（不带 rev）：行级"版本变旧就清译文"不参与，
    # 单独钉住显示层这条判据。
    ov.apply_event(Event("partial", 1, first))
    ov.apply_event(Event("translation", 1, "我是 Stephen Kapetsky 医生，Mayo 的心脏科医生。",
                         meta={"cover_text": first}))
    ov._flush_layout()
    qapp.processEvents()
    assert "Kapetsky" in " ".join(_visible(ov)[-1].dst.text().split())

    # 识别器改字 + 继续往下说：这条译文仍属于本行，必须继续挂在块上。
    grown = "I'm Dr. Stephen Kepetsky, the cardiologist at Mayo Clinic. In this video,"
    ov.apply_event(Event("partial", 1, grown))
    ov._flush_layout()
    qapp.processEvents()
    shown = _visible(ov)
    assert shown and shown[0].dst.text().strip() not in ("", "…"), shown[0].dst.text()
    assert "Kapetsky" in " ".join(shown[0].dst.text().split())
    ov.close()



@pytest.mark.parametrize("delivered", [True, False])
def test_mai_waits_for_final_paint_even_with_one_visible_row(qapp, monkeypatch, delivered):
    clock = [100.0]
    monkeypatch.setattr(O, "monotonic", lambda: clock[0])
    ov = _board(qapp, history=1, width=480, height=80)
    ov.cfg.asr.provider, ov.cfg.azure.language, ov.cfg.mt.target_lang = "azure_mai_sdk", "zh", "en"
    ov.cfg.ui.motion = "off"
    try:
        _say(ov, qapp, 1, "final", SHORT_A, rev=1)
        _say(ov, qapp, 1, "draft_translation", "Draft.", src_rev=1)
        clock[0] += 4  # A mature draft must not consume the final's opportunity to paint.
        _say(ov, qapp, 2, "partial", SHORT_B)
        assert [r.seg_id for r in _visible(ov)] == [1]
        clock[0] += 1
        if delivered:
            _say(ov, qapp, 1, "translation", "First complete translation.", src_rev=1, seq=2)
            row, = _visible(ov)
            assert row.seg_id == 1 and row.final_painted_at is not None
            _say(ov, qapp, 2, "draft_translation", "Next caption.", src_rev=0)
        else:
            clock[0] += O.HISTORY_WAIT_MS / 1000
        ov._flush_layout()
        assert [r.seg_id for r in _visible(ov)] == [2]
    finally:
        ov.close()


def test_mai_oversized_final_fits_both_labels_and_restores_type(qapp):
    ov = _board(qapp, history=1, width=1200, height=267)
    ov.cfg.asr.provider, ov.cfg.azure.language, ov.cfg.mt.target_lang = "azure_mai_sdk", "zh", "en"
    ov.cfg.ui.motion = "off"
    source = SHORT_A * 4
    target = " ".join(["Every person in this room has heard the closing statement."] * 7)
    try:
        _say(ov, qapp, 1, "final", source, rev=1)
        _say(ov, qapp, 1, "translation", target, src_rev=1)
        row, = _visible(ov)
        for height in (267, 1000):
            ov.resize(1200, height)
            qapp.processEvents()
            ov._flush_layout()
            assert row.src.text().replace("\n", "") == source
            assert " ".join(row.dst.text().split()) == target
            assert row.dst.visibleRegion().boundingRect().contains(row.dst.rect())
            if height == 267:
                assert row.dst.font().pixelSize() < ov.font_px
            else:
                assert row.dst.font().pixelSize() == ov.font_px
    finally:
        ov.close()
