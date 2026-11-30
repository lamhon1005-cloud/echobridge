"""主面板字幕流的「贴底跟随」动效。

要钉住四件事：
1. `soft`：贴底时是滑过去的，不是硬跳；滑到终点就是 `maximum`；
2. `off`：行为和加动效之前完全一致（立刻 `setValue(maximum)`）；
3. 用户上翻回看时，新内容不许把视口拽回底部（锚点语义不变）；
4. 动画途中用户一滚，动画立刻停、位置留在用户放下的地方。

动效只动滚动位置：字幕的排版与文本在事件里就已经落好，这里不做任何延迟断言。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QAbstractAnimation
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from echobridge.config import AppConfig
from echobridge.events import Event
from echobridge.ui.panel import ControlPanel


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _pump(qapp, predicate, timeout_ms: int = 2000, step_ms: int = 10) -> bool:
    """等条件成立：轮询 + 上限，不死等一个固定毫秒数。"""
    waited = 0
    while waited <= timeout_ms:
        qapp.processEvents()
        if predicate():
            return True
        QTest.qWait(step_ms)
        waited += step_ms
    return predicate()


def _spin(qapp, predicate, tries: int = 500) -> bool:
    """只转事件循环、不睡眠：抓动画刚起步的中间帧（避免睡过头直接看到终态）。"""
    for _ in range(tries):
        qapp.processEvents()
        if predicate():
            return True
    return predicate()


def _panel(qapp, motion: str = "soft") -> ControlPanel:
    cfg = AppConfig()
    cfg.ui.motion = motion
    panel = ControlPanel(cfg)
    panel.resize(900, 620)
    panel.show()
    qapp.processEvents()
    return panel


def _feed(panel: ControlPanel, qapp, n: int, start: int = 1) -> None:
    """灌够行数，让内容一定超出视口。"""
    for i in range(start, start + n):
        panel.apply_event(
            Event("final", i, f"第{i}条历史字幕，用来把右侧字幕流撑满，方便验证贴底滚动。")
        )
    qapp.processEvents()


def _settle_tail(qapp, panel: ControlPanel):
    """等到「已经贴底、且没有动画在跑」，作为下一步的干净起点。"""
    bar = panel.scroll.verticalScrollBar()
    assert _pump(qapp, lambda: bar.maximum() > 0), "内容没有撑出滚动范围"
    assert _pump(
        qapp,
        lambda: bar.value() == bar.maximum()
        and (
            panel._tail_anim is None
            or panel._tail_anim.state() != QAbstractAnimation.State.Running
        ),
    ), "贴底动画没有在超时内落到 maximum"
    return bar


def test_soft_motion_slides_to_new_maximum(qapp):
    panel = _panel(qapp, "soft")
    try:
        _feed(panel, qapp, 20)
        bar = _settle_tail(qapp, panel)
        before = bar.maximum()

        panel.apply_event(
            Event("final", 99, "最后一条用于把滚动范围再推高一截，触发一次贴底跟随。")
        )
        started = _spin(
            qapp,
            lambda: bar.maximum() > before
            and panel._tail_anim is not None
            and panel._tail_anim.state() == QAbstractAnimation.State.Running,
        )
        assert started, "贴底时应当有动画在跑，而不是硬跳"
        assert panel._tail_anim.endValue() == bar.maximum()
        assert bar.value() < bar.maximum(), "动画刚起步时不该已经贴底"

        assert _pump(qapp, lambda: bar.value() == bar.maximum()), "动画没有落到新底部"
        assert panel._stick is True
    finally:
        panel.close()


def test_motion_off_jumps_immediately(qapp):
    panel = _panel(qapp, "off")
    try:
        _feed(panel, qapp, 20)
        bar = _settle_tail(qapp, panel)
        before = bar.maximum()

        panel.apply_event(Event("final", 99, "关掉动效时，新内容照样立刻贴底。"))
        assert _spin(qapp, lambda: bar.maximum() > before), "滚动范围没有更新"
        assert bar.value() == bar.maximum(), "motion=off 必须与旧行为一致：立即贴底"
        assert panel._tail_anim is None, "关掉动效就不该建动画"
    finally:
        panel.close()


def test_readback_is_not_pulled_back_to_bottom(qapp):
    panel = _panel(qapp, "soft")
    try:
        _feed(panel, qapp, 24)
        bar = _settle_tail(qapp, panel)
        mid = bar.maximum() // 2
        bar.setValue(mid)
        qapp.processEvents()
        assert panel._stick is False, "上翻之后不应再算贴底"

        panel.apply_event(
            Event("final", 99, "回看期间来的新内容不许把视口拽回底部。")
        )
        assert _spin(qapp, lambda: bar.maximum() > mid)
        # 锚点恢复是 16ms 一拍，跑完再看：只允许修正到"同一块还在原地"
        QTest.qWait(80)
        qapp.processEvents()

        assert bar.value() < bar.maximum(), "用户还在回看，视口被拉到最底了"
        assert abs(bar.value() - mid) <= 1, (bar.value(), mid)
        assert (
            panel._tail_anim is None
            or panel._tail_anim.state() != QAbstractAnimation.State.Running
        )
    finally:
        panel.close()


def test_user_scroll_stops_motion_and_keeps_its_position(qapp):
    panel = _panel(qapp, "soft")
    try:
        _feed(panel, qapp, 20)
        bar = _settle_tail(qapp, panel)
        before = bar.maximum()

        panel.apply_event(
            Event("final", 99, "动画途中用户滚动，动画必须立刻让路。")
        )
        assert _spin(
            qapp,
            lambda: bar.maximum() > before
            and panel._tail_anim is not None
            and panel._tail_anim.state() == QAbstractAnimation.State.Running,
        )
        assert bar.value() < bar.maximum()

        user = max(0, bar.maximum() - 150)
        bar.setValue(user)          # 与动画当前帧不同：判定为用户滚动
        qapp.processEvents()
        anim = panel._tail_anim
        assert anim.state() != QAbstractAnimation.State.Running, "用户一滚动画就该停"
        assert abs(bar.value() - user) <= 1, "动画不许把视口拽走"
        assert panel._stick is False

        QTest.qWait(60)             # 后续范围变化也不许再动
        qapp.processEvents()
        assert abs(bar.value() - user) <= 1
    finally:
        panel.close()


def test_subtitle_stream_font_sizes_are_independent(qapp, tmp_path, monkeypatch):
    from echobridge import config

    path = tmp_path / "config.json"
    path.write_text('{"ui":{"stream_font_px":24}}', encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATH", path)
    panel = ControlPanel(AppConfig.load())
    try:
        panel.resize(740, 480)
        panel.show()
        qapp.processEvents()
        assert (panel.sld_source_font.value(), panel.sld_stream_font.value()) == (21, 24)

        def add_row(row):
            panel.apply_event(Event("final", row, "The door is open.", meta={"rev": 1}))
            panel.apply_event(Event("translation", row, "门开着。", meta={"rev": 1, "seq": 1}))
            return panel._blocks[row][0]

        def sizes(item):
            return item.src.font().pixelSize(), item.dst.font().pixelSize()

        existing = add_row(1)
        panel.sld_source_font.setValue(30)
        assert sizes(existing) == (30, 24)
        panel.sld_stream_font.setValue(16)
        assert sizes(existing) == (30, 16)
        assert sizes(add_row(2)) == (30, 16)
        assert _pump(qapp, lambda: AppConfig.load().ui.stream_font_px == 16)
        saved = AppConfig.load().ui
        assert (saved.stream_source_font_px, saved.stream_font_px) == (30, 16)
    finally:
        panel.close()
