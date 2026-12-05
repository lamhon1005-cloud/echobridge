"""One opt-in meeting. The capture thread only enqueues immutable audio frames."""
from __future__ import annotations

import json
import queue
import struct
import threading
import time
import wave
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import numpy as np


class MeetingRecording:
    def __init__(self, root: Path, rate: int, direction: str, completed):
        self.root = root
        self.rate = rate
        self.direction = direction
        self.completed = completed
        started = datetime.fromtimestamp(time.time()).astimezone()
        self.date = started.isoformat(timespec="seconds")
        self.id = started.strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:12]
        self.rows = {}
        self.origin = None
        self.samples = 0
        self.part = 0
        self.frames = queue.Queue(maxsize=512)
        self.finished = threading.Event()
        self.discarded = threading.Event()
        self.overrun = False
        self.worker = threading.Thread(target=self._write, name="meeting-audio")
        self.worker.start()

    def resume(self):
        """A resumed engine starts a fresh row-number and capture-clock epoch."""
        self.part += 1
        self.origin = None

    def feed(self, frame):
        if frame.drain_padding or self.finished.is_set() or self.overrun:
            return
        if self.origin is None:
            self.origin = frame.t - (self.samples + frame.pcm.size) / self.rate
        try:
            self.frames.put_nowait(frame.pcm)
            self.samples += frame.pcm.size
        except queue.Full:
            self.overrun = True

    def caption(self, event, source, translation):
        key = (self.part, event.seg_id)
        if event.kind == "retract":
            self.rows.pop(key, None)
        elif source and self.origin is not None:
            onset = event.meta.get("t_onset", event.t)
            seconds = max(0, onset - self.origin)
            previous = self.rows.get(key)
            if previous is not None and previous[0] <= seconds:
                seconds, timestamp, _, _ = previous
            else:
                # Reconstruct speech time from the capture clock. The replay
                # offset omits pauses and cannot be used as a wall-clock offset.
                wall_time = time.time() - (time.perf_counter() - onset)
                timestamp = datetime.fromtimestamp(wall_time).astimezone().isoformat(timespec="seconds")
            self.rows[key] = (seconds, timestamp, source, translation)

    def finish(self, discard=False):
        if discard:
            self.discarded.set()
        self.finished.set()

    def _write(self):
        error = ""
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            # Publish WAV and transcript together. Unfinished folders are private
            # staging areas, never returned by the history window.
            with TemporaryDirectory(prefix=".writing-", dir=self.root) as temp:
                folder = Path(temp) / "meeting"
                folder.mkdir()
                with wave.open(str(folder / "audio.wav"), "wb") as wav:
                    wav.setparams((1, 2, self.rate, 0, "NONE", ""))
                    while not self.discarded.is_set():
                        try:
                            pcm = self.frames.get(timeout=.08)
                        except queue.Empty:
                            if self.finished.is_set():
                                break
                            continue
                        wav.writeframesraw((np.clip(pcm, -1, 1) * 32767).astype("<i2").tobytes())
                    samples = wav.getnframes()
                if self.discarded.is_set():
                    return
                if self.overrun:
                    raise OSError("磁盘写入跟不上采集，本场录音不完整")
                if not samples:
                    return
                duration = samples / self.rate
                rows = [{"seconds": min(duration, seconds), "timestamp": timestamp,
                         "source": src, "translation": dst}
                        for seconds, timestamp, src, dst in sorted(self.rows.values(), key=lambda row: row[0])]
                manifest = dict(date=self.date, direction=self.direction, duration=duration, rows=rows)
                (folder / "record.json").write_text(json.dumps(manifest, ensure_ascii=False), "utf-8")
                folder.rename(self.root / self.id)
        except (OSError, ValueError, struct.error, wave.Error) as exc:
            error = str(exc)
        finally:
            self.finished.set()
            self.completed(error)
