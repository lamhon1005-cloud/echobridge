import json
import wave
from datetime import datetime
from types import SimpleNamespace

import numpy as np
import pytest

from echobridge.audio.frame import Frame
from echobridge.config import AppConfig
from echobridge.events import Event
from echobridge import meeting
from echobridge.meeting import MeetingRecording


def test_archive_resume_and_late_translation(tmp_path, monkeypatch):
    wall_start = datetime(2026, 12, 4, 23, 59, 59).timestamp()
    clock = SimpleNamespace(now=100.0)
    clock.time = lambda: wall_start + (clock.now - 100)
    clock.perf_counter = lambda: clock.now
    monkeypatch.setattr(meeting, "time", clock)
    result = []
    rec = MeetingRecording(tmp_path, 16000, "英语 → 中文", result.append)
    pcm = np.full(16000, 0.25, dtype=np.float32)
    try:
        clock.now = 101.0
        rec.feed(Frame(1, 101.0, pcm))
        rec.caption(Event("final", 1, t=101, meta={"t_onset": 100.75}), "Later", "")
        rec.caption(Event("final", 2, t=101, meta={"t_onset": 100.25}), "First", "")
        clock.now = 102.0
        rec.caption(Event("translation", 1, t=102), "Later", "稍后")
        rec.caption(Event("partial", 3, t=101), "Draft", "")
        rec.caption(Event("retract", 3), "", "")
        rec.feed(Frame(2, 101, pcm, drain_padding=True))
        rec.resume()
        clock.now = 501.0
        rec.feed(Frame(1, 501.0, -pcm))
        rec.caption(Event("final", 1, t=501, meta={"t_onset": 500.5}), "Again", "继续")
    finally:
        rec.finish()
        rec.worker.join(5)
    assert result == [""]
    manifest, = tmp_path.glob("*/record.json")
    data = json.loads(manifest.read_text("utf-8"))
    started = datetime.fromtimestamp(wall_start).astimezone()
    assert data["date"] == started.isoformat(timespec="seconds")
    assert manifest.parent.name.startswith(started.strftime("%Y%m%d-%H%M%S-"))
    assert data["duration"] == 2
    assert [(r["seconds"], r["source"], r["translation"]) for r in data["rows"]] == [
        (0.25, "First", ""), (0.75, "Later", "稍后"), (1.5, "Again", "继续"),
    ]
    assert [r["timestamp"] for r in data["rows"]] == [
        datetime.fromtimestamp(wall_start + seconds).astimezone().isoformat(timespec="seconds")
        for seconds in (0.25, 0.75, 400.5)
    ]
    with wave.open(str(manifest.with_name("audio.wav"))) as audio:
        assert (audio.getframerate(), audio.getnchannels(), audio.getsampwidth()) == (16000, 1, 2)
        samples = np.frombuffer(audio.readframes(32000), dtype="<i2")
        expected = (np.concatenate([pcm, -pcm]) * 32767).astype("<i2")
        np.testing.assert_array_equal(samples, expected)


def test_disabling_discards_pending_files(tmp_path):
    result = []
    rec = MeetingRecording(tmp_path, 16000, "英语", result.append)
    rec.feed(Frame(1, 1.0, np.zeros(800, dtype=np.float32)))
    rec.finish(discard=True)
    rec.worker.join(5)
    assert result == [""]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("stored,expected", [(None, False), ("false", False), (True, True)])
def test_history_requires_boolean_opt_in(stored, expected):
    cfg = AppConfig.from_dict({"ui": {"retain_meetings": stored}})
    assert cfg.ui.retain_meetings is expected
