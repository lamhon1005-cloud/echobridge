import json
import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import QApplication

from echobridge.config import UiConfig
from echobridge.ui import appearance, history


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def test_system_day_night_and_accent_are_independent(app, monkeypatch):
    settings = {"AppsUseLightTheme": 1, "AccentColor": 0xFFABCDEF}
    monkeypatch.setattr(appearance, "_windows_color_setting", lambda path, key: settings[key])
    ui = UiConfig(appearance_mode="system", accent_source="system")
    assert appearance.colors(ui) == (False, "#efcdab")
    settings["AppsUseLightTheme"] = 0
    assert appearance.colors(ui) == (True, "#efcdab")
    ui.accent_source = "custom"
    assert appearance.colors(ui) == (True, ui.accent_color)
    ui.appearance_mode = "day"
    assert appearance.colors(ui) == (False, ui.accent_color)


def test_history_timestamp_play_pause_and_close(app, tmp_path, monkeypatch):
    folder = tmp_path / "20261204-120000-session"
    folder.mkdir()
    data = dict(date="2026-12-04T12:00:00", direction="英语 → 中文", duration=4,
                rows=[dict(seconds=0, source="First", translation="第一句"),
                      dict(seconds=2, source="<second>", translation="第二句")])
    (folder / "record.json").write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    (folder / "audio.wav").touch()
    dialog = history.MeetingHistory(tmp_path, None)
    commands = []

    def command(text):
        commands.append(text)
        if text.endswith(" position"):
            return "2300"
        if text.endswith(" mode"):
            return "paused"
        return ""

    devices = SimpleNamespace(waveOutGetNumDevs=lambda: 1)
    monkeypatch.setattr(history.ctypes, "windll", SimpleNamespace(winmm=devices), raising=False)
    monkeypatch.setattr(dialog, "command", command)
    dialog.show()
    try:
        assert "<second>" in dialog.text.toPlainText()
        dialog.text.anchorClicked.emit(QUrl("seek:2000"))
        assert commands[-1] == f"play {dialog.alias} from 2000"
        assert dialog.playing and dialog.highlighted == 1
        dialog.play.click()
        assert not dialog.playing and dialog.slider.value() == 2300
        dialog.play.click()
        assert commands[-1] == f"play {dialog.alias} from 2300"
    finally:
        dialog.close()
    assert commands[-1] == f"close {dialog.alias}"
