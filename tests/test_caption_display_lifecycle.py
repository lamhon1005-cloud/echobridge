"""Regressions for stale captions and repeated updates in the desktop views."""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QApplication

from echobridge.config import AppConfig
from echobridge.events import Event
from echobridge.ui.app import Application
from echobridge.ui.event_order import SessionEventFilter
from echobridge.ui.overlay import Overlay
from echobridge.ui.panel import ControlPanel
from echobridge.ui.term_overlay import TermOverlay


@pytest.fixture(scope="module", autouse=True)
def qapp():
    return QApplication.instance() or QApplication([])


def term(row=1, run=1, rev=1, target="旧术语"):
    return Event("terms", row, "", meta={
        "run": run, "rev": rev, "items": [{"key": "alpha", "source": "Alpha", "target": target}],
    })


def test_terms_are_scoped_to_session_and_retracted_row():
    events = SessionEventFilter()
    assert not events.allow(term(run=1), active_run=2)
    assert events.allow(term(run=2), active_run=2)
    assert events.allow(Event("retract", 1, "", meta={"run": 2}), active_run=2)
    assert not events.allow(term(run=2, rev=2), active_run=2)
    assert events.allow(Event("status", 0, "started", meta={"run": 3}), active_run=3)
    assert events.allow(term(run=3), active_run=3)


def test_retract_removes_terms_from_both_caption_views():
    cfg = AppConfig()
    cfg.mode = "terms"
    panel, overlay = ControlPanel(cfg), Overlay(cfg)
    try:
        for event in (term(), term(row=2, target="保留术语")):
            panel.apply_event(event)
            overlay.apply_event(event)
        removed = Event("retract", 1, "", meta={"run": 1})
        panel.apply_event(removed)
        overlay.apply_event(removed)
        assert set(panel._term_widgets) == set(overlay._blocks) == {2}
    finally:
        panel.deleteLater()
        overlay.deleteLater()


def test_home_mode_button_refreshes_hidden_overlay(qapp, monkeypatch):
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.mt.provider = "deepseek"
    monkeypatch.setattr(AppConfig, "save", lambda *args, **kwargs: None)
    monkeypatch.setattr("echobridge.ui.app.install_wheel_guard", lambda _app: None)
    desktop = Application(cfg)
    try:
        event = Event("final", 1, "This sentence belongs to the old mode.", meta={"rev": 1})
        desktop._on_event(event)
        assert 1 in desktop.overlay._blocks
        desktop.panel.btn_mode_terms.click()
        desktop._to_theater()
        qapp.processEvents()
        assert desktop.cfg.mode == "terms"
        assert not desktop.overlay._visible_rows()
    finally:
        qapp.styleHints().colorSchemeChanged.disconnect(desktop._update_theme)
        qapp.aboutToQuit.disconnect(desktop._on_quit)
        desktop.term_overlay.detach_overlay()
        for view in (desktop.panel, desktop.overlay, desktop.term_overlay):
            view.hide()
            view.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_term_revision_keeps_live_widget_and_latest_text(qapp):
    cfg = AppConfig()
    cfg.terms.display_mode = "panel"
    cfg.terms.panel_visibility = "always"
    overlay = TermOverlay(cfg)
    overlay.show()
    try:
        overlay.apply_event(term())
        row = overlay._rows[1]
        overlay.apply_event(term())
        assert overlay._rows[1] is row
        overlay.apply_event(term(rev=2, target="新术语"))
        assert overlay._rows[1] is row
        assert [label.text() for label in row._labels] == ["Alpha  →  新术语"]
        qapp.processEvents()
        assert [label.text() for label in row.findChildren(type(row._labels[0])) if label.isVisible()] == [
            "Alpha  →  新术语"
        ]
    finally:
        overlay.close()


def test_term_review_cancels_pending_movement():
    cfg = AppConfig()
    cfg.terms.display_mode = "panel"
    cfg.terms.panel_visibility = "always"
    cfg.ui.motion = "soft"
    overlay = TermOverlay(cfg)
    overlay.resize(320, 260)
    overlay.show()
    try:
        overlay.apply_event(term())
        overlay.set_slots([(1, 50, 40)])
        assert 1 in overlay._anim_rows
        overlay._reviewing = True
        overlay._review_scroll = 36
        overlay._relayout()
        review_position = overlay._rows[1].y()
        overlay._step_anim()
        assert overlay._rows[1].y() == review_position
        assert not overlay._anim_rows
    finally:
        overlay.close()
