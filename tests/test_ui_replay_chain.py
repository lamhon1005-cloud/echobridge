"""经过**完整投递链**的两个反例：不再直接调 `note_event` / `settle_after`。

A 的实证：在一次刷新前投递两次相同 partial，文字正常绘制，
但主面板延迟样本从 1 条掉到 0 条——第二次"模型未变"把第一次仍等待刷新的登记删掉了。
字幕条在首次刷新前也会被"当前尚未显示"提前取消来源。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import importlib.util
import sys
from pathlib import Path

import pytest
from echobridge import config

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("_ui_baseline_replay", ROOT / "tools" / "ui_baseline.py")
U = importlib.util.module_from_spec(_spec)
sys.modules["_ui_baseline_replay"] = U
_spec.loader.exec_module(U)


@pytest.fixture(scope="module")
def ctx(tmp_path_factory):
    from PySide6.QtCore import QCoreApplication, QEvent

    # processEvents() 不保证处理先前用例的 deleteLater()。在计时前释放那些窗口，
    # 否则首次进入嵌套事件循环可能把整段 600 ms 回放都花在销毁旧控件上。
    if QCoreApplication.instance() is not None:
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    path = tmp_path_factory.mktemp("ui-replay") / "config.json"
    cfg = config.AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "baidu"
    cfg.mt.provider = "baidu"
    cfg.save(path)
    # 此用例验证批处理。Gemini 直通首条原文立即重排，重复事件可以在首绘后到达。
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(config, "CONFIG_PATH", path)
        c = U.make_app()
    c.panel.show()
    c.overlay.show()
    c.app.processEvents()
    yield c
    for widget in (c.panel, c.overlay):
        widget.hide()
        widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _partial(t: float, seg: int, text: str) -> dict:
    return {"t": t, "kind": "partial", "seg_id": seg,
            "text": text, "meta": {"seg": 1}}


def test_repeated_partial_keeps_the_event_source_through_full_replay(ctx):
    """相同 partial 在 50ms 刷新前到达两次，最早的事件来源必须留着。"""
    U.reset(ctx)
    script = [_partial(0.01, 1, "第一句讲安全检查"), _partial(0.01, 1, "第一句讲安全检查")]
    rt = U.replay_realtime(ctx, script, at=0.0, dur=0.6, frames=None)
    assert rt["negative"] == []
    assert rt["row_first"]["panel"]["src"]["n"] >= 1, rt["counts"]
    assert not any(
        s.get("reason") == "model_unchanged" and s["view"] == "panel" and s["ch"] == "src"
        for s in rt["skipped"]
    ), "第二次 partial 撤销了第一次的登记"


def test_new_row_shows_in_overlay_after_first_refresh(ctx):
    """新行的 partial 投递当下字幕条还没显示，刷新后仍应拿到事件来源。"""
    U.reset(ctx)
    script = [_partial(0.01, 7, "新的行第一次出现")]
    rt = U.replay_realtime(ctx, script, at=0.0, dur=0.6, frames=None)
    assert rt["negative"] == []
    assert rt["row_first"]["overlay"]["src"]["n"] >= 1, rt["counts"]
    assert not any(
        s.get("reason") == "not_in_overlay" for s in rt["skipped"]
    ), "投递当下就因为'还没显示'撤掉了登记"


def test_never_shown_overlay_event_is_reported_not_silently_dropped(ctx):
    """始终没显示的段，登记应作为'未消费 + 不可见'报出来，而不是悄悄删掉。"""
    U.reset(ctx)
    probe = U.PaintProbe({"panel": ctx.panel, "overlay": ctx.overlay})
    tok = probe.note_event("overlay", 99, "src", 1.0)
    assert tok is not None
    acc = U.summarize_dispatch(probe, still_visible=lambda v, sg: False)
    assert acc["unconsumed_events"][0]["reason"] == "event_without_update"
    assert acc["unconsumed_events"][0]["still_visible"] is False
