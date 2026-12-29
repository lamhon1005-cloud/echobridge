"""One opt-in meeting. The capture thread only enqueues immutable audio frames."""
from __future__ import annotations

import json
import queue
import struct
import threading
import time
import wave
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import numpy as np

_TIMEOUT_REASONS = frozenset({"deadline_exceeded", "timeout", "shutdown_cancelled"})


def _int_or_none(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@dataclass
class _MeetingRow:
    part: int
    run: int
    row_id: int
    seconds: float
    timestamp: str
    source: str
    confirmed_translation: str = ""
    trusted_prefix: str = ""
    preview_translation: str = ""
    status: str = "pending"
    reason: str = ""
    src_rev: int = 0
    dst_rev: int = 0
    generation: int = 0
    truncated: bool = False
    source_confirmed: bool = True
    has_audio_origin: bool = True
    legacy: bool = False

    def to_manifest_entry(self, duration: float) -> dict:
        seconds = min(duration, self.seconds)
        if self.legacy:
            return {
                "seconds": seconds,
                "timestamp": self.timestamp,
                "source": self.source,
                "translation": self.confirmed_translation,
            }
        status = self.status
        if self.truncated and status == "pending":
            status = "fragment"
        if not self.source_confirmed and status == "confirmed":
            status = "fragment" if self.truncated else "unconfirmed"
        translation = self.confirmed_translation if status == "confirmed" else ""
        entry = {
            "seconds": seconds,
            "timestamp": self.timestamp,
            "source": self.source,
            "translation": translation,
            "status": status,
            "src_rev": self.src_rev,
            "dst_rev": self.dst_rev,
            "part": self.part,
            "run": self.run,
            "row_id": self.row_id,
        }
        if self.reason:
            entry["reason"] = self.reason
        if self.trusted_prefix and status != "confirmed":
            entry["trusted_prefix"] = self.trusted_prefix
        if self.preview_translation and status != "confirmed":
            entry["preview_translation"] = self.preview_translation
        return entry


class MeetingRecording:
    def __init__(self, root: Path, rate: int, direction: str, completed):
        self.root = root
        self.rate = rate
        self.direction = direction
        self.completed = completed
        started = datetime.fromtimestamp(time.time()).astimezone()
        self.date = started.isoformat(timespec="seconds")
        self.id = started.strftime("%Y%m%d-%H%M%S-") + uuid4().hex[:12]
        self._lock = threading.Lock()
        self.rows: dict[tuple[int, int, int], _MeetingRow] = {}
        self._retracted: set[tuple[int, int, int]] = set()
        self._snapshot_rows: tuple[_MeetingRow, ...] | None = None
        self._active_run: int | None = None
        self._min_run: int = 0
        self.origin = None
        self.samples = 0
        self.part = 0
        self.frames = queue.Queue(maxsize=512)
        self.finished = threading.Event()
        self.discarded = threading.Event()
        self.overrun = False
        self.worker = threading.Thread(target=self._write, name="meeting-audio")
        self.worker.start()

    def resume(self, run_no: int | None = None):
        """A resumed engine starts a fresh row-number and capture-clock epoch."""
        with self._lock:
            if self.finished.is_set() or self._snapshot_rows is not None:
                return
            if self._active_run is not None and self._active_run > 0:
                self._min_run = max(self._min_run, self._active_run + 1)
            self.part += 1
            self.origin = None
            new_run = _int_or_none(run_no)
            if new_run is not None:
                self._min_run = max(self._min_run, new_run)
                self._active_run = new_run
            else:
                self._active_run = None

    def feed(self, frame):
        if frame.drain_padding or self.finished.is_set() or self.overrun:
            return
        with self._lock:
            if self.origin is None:
                self.origin = frame.t - (self.samples + frame.pcm.size) / self.rate
        try:
            self.frames.put_nowait(frame.pcm)
            self.samples += frame.pcm.size
        except queue.Full:
            self.overrun = True

    def _compute_timing(self, event) -> tuple[float, str, bool]:
        meta = event.meta or {}
        onset = meta.get("t_onset", event.t)
        wall_time = time.time() - (time.perf_counter() - onset)
        timestamp = datetime.fromtimestamp(wall_time).astimezone().isoformat(timespec="seconds")
        if self.origin is not None:
            return max(0.0, onset - self.origin), timestamp, True
        return 0.0, timestamp, False

    def _valid_caption_revision(self, cap_rev, eff_run: int, seg_id: int, current_rev: int) -> dict | None:
        if not isinstance(cap_rev, dict):
            return None
        cap_run = _int_or_none(cap_rev.get("run"))
        if cap_run is not None and cap_run != eff_run:
            return None
        cap_row = _int_or_none(cap_rev.get("row_id"))
        if cap_row is not None and cap_row != seg_id:
            return None
        to_rev = _int_or_none(cap_rev.get("to_rev"))
        if to_rev is not None and to_rev < current_rev:
            return None
        return cap_rev

    def consume_event(self, event, *, run_no: int = 0, asr_only: bool = False) -> bool:
        """Consume a structured engine Event with revision, run, and draft isolation."""
        kind = getattr(event, "kind", "")
        seg_id = _int_or_none(getattr(event, "seg_id", 0))
        if not seg_id or seg_id <= 0:
            return False
        meta = event.meta or {}
        if kind == "error" and meta.get("scope") != "mt":
            return False
        if kind not in ("partial", "final", "draft_translation", "translation", "sealed", "retract", "error"):
            return False

        with self._lock:
            if self.finished.is_set() or self._snapshot_rows is not None:
                return False

            ev_run = _int_or_none(meta.get("run"))
            param_run = _int_or_none(run_no) or 0
            if ev_run is not None:
                if ev_run < self._min_run:
                    return False
                if param_run > 0 and ev_run != param_run:
                    return False
                if self._active_run is not None and ev_run < self._active_run:
                    return False
                eff_run = ev_run
                if self._active_run is None or eff_run > self._active_run:
                    self._active_run = eff_run
            else:
                eff_run = param_run
                if eff_run > 0:
                    if eff_run < self._min_run:
                        return False
                    if self._active_run is not None and eff_run < self._active_run:
                        return False
                    if self._active_run is None or eff_run > self._active_run:
                        self._active_run = eff_run

            key = (self.part, eff_run, seg_id)
            if key in self._retracted:
                return False

            if kind == "retract":
                self.rows.pop(key, None)
                self._retracted.add(key)
                return True

            ev_rev = _int_or_none(meta.get("rev"))
            ev_src_rev = _int_or_none(meta.get("src_rev"))
            ev_attach_rev = _int_or_none(meta.get("attach_rev"))
            ev_gen = _int_or_none(meta.get("generation"))
            ev_rev_gen = _int_or_none(meta.get("revision_gen"))
            cap_rev_raw = meta.get("caption_revision")
            # 行修订号只由 caption_revision 或显式 revision_gen > 0 产生，绝不混入请求调度号。
            explicit_row_gen = (
                _int_or_none(cap_rev_raw.get("generation"))
                if isinstance(cap_rev_raw, dict)
                else None
            )
            if explicit_row_gen is None and ev_rev_gen is not None and ev_rev_gen > 0:
                explicit_row_gen = ev_rev_gen
            text = str(getattr(event, "text", "") or "")
            row = self.rows.get(key)

            if kind in ("partial", "final"):
                if not text.strip() and row is None:
                    return False
                current_rev = row.src_rev if row is not None else 0
                cap_rev = self._valid_caption_revision(cap_rev_raw, eff_run, seg_id, current_rev)
                if cap_rev_raw is not None and cap_rev is None:
                    return False

                new_rev = ev_rev if ev_rev is not None else (max(1, current_rev) if kind == "final" else current_rev)
                if cap_rev is not None:
                    cap_to_rev = _int_or_none(cap_rev.get("to_rev"))
                    if cap_to_rev is not None:
                        new_rev = max(new_rev, cap_to_rev)

                if row is not None:
                    if ev_rev is not None and ev_rev < row.src_rev:
                        return False
                    if kind == "partial" and row.src_rev > 0 and (ev_rev is None or ev_rev < row.src_rev):
                        return False

                seconds, timestamp, has_origin = self._compute_timing(event)
                origin_val = str(meta.get("origin") or "")
                meta_true_final = meta.get("is_true_server_final")
                src_confirmed = not (
                    meta_true_final is False
                    or origin_val in ("soft_cut", "open_unconfirmed", "stop_placeholder")
                )
                if row is None:
                    truncated = bool(meta.get("truncated", False))
                    init_status = "asr_only" if asr_only else ("fragment" if truncated else ("pending" if src_confirmed else "unconfirmed"))
                    row = _MeetingRow(
                        part=self.part,
                        run=eff_run,
                        row_id=seg_id,
                        seconds=seconds,
                        timestamp=timestamp,
                        source=text,
                        status=init_status,
                        src_rev=new_rev,
                        generation=explicit_row_gen or 0,
                        truncated=truncated,
                        source_confirmed=src_confirmed,
                        has_audio_origin=has_origin,
                        legacy=False,
                    )
                    self.rows[key] = row
                    return True

                # Preserve earliest valid speech timestamp
                if has_origin and (not row.has_audio_origin or seconds < row.seconds):
                    row.seconds = seconds
                    row.timestamp = timestamp
                    row.has_audio_origin = True

                revised = cap_rev is not None or new_rev > row.src_rev
                was_unconfirmed = not row.source_confirmed
                if text:
                    row.source = text
                row.src_rev = max(row.src_rev, new_rev)
                if "is_true_server_final" in meta or origin_val:
                    row.source_confirmed = src_confirmed
                if meta.get("truncated") is True:
                    row.truncated = True
                elif meta_true_final is True:
                    row.truncated = False
                if cap_rev is not None:
                    cap_gen = _int_or_none(cap_rev.get("generation"))
                    if cap_gen is not None:
                        row.generation = max(row.generation, cap_gen)
                    keep_len = _int_or_none(cap_rev.get("keep_target_len")) or 0
                    row.confirmed_translation = ""
                    row.preview_translation = ""
                    row.dst_rev = 0
                    row.reason = ""
                    if keep_len <= 0:
                        row.trusted_prefix = ""
                    else:
                        row.trusted_prefix = row.trusted_prefix[:keep_len].strip()
                    row.status = "asr_only" if asr_only else ("fragment" if row.truncated else "pending")
                elif revised:
                    if row.dst_rev < row.src_rev:
                        row.confirmed_translation = ""
                        row.preview_translation = ""
                        row.dst_rev = 0
                        row.reason = ""
                        row.trusted_prefix = ""
                        row.status = "asr_only" if asr_only else ("fragment" if row.truncated else ("pending" if row.source_confirmed else "unconfirmed"))
                elif was_unconfirmed and row.source_confirmed and not asr_only:
                    if row.confirmed_translation and row.dst_rev >= row.src_rev and not row.truncated:
                        row.status = "confirmed"
                        row.preview_translation = ""
                        row.reason = ""
                    else:
                        row.status = "fragment" if row.truncated else "pending"
                if asr_only:
                    row.status = "asr_only"
                    row.confirmed_translation = ""
                    row.preview_translation = ""
                    row.trusted_prefix = ""
                return True

            if kind == "sealed":
                if row is None:
                    return False
                if ev_rev is not None and ev_rev < row.src_rev:
                    return False
                if text and (ev_rev is None or ev_rev >= row.src_rev):
                    row.source = text
                if meta.get("truncated") is True:
                    row.truncated = True
                return True

            if kind == "draft_translation":
                if asr_only or row is None or meta.get("stream_end"):
                    return False
                target_src_rev = ev_src_rev if ev_src_rev is not None else ev_rev
                if ev_attach_rev is not None and target_src_rev is not None and ev_attach_rev != target_src_rev:
                    return False
                if target_src_rev is not None and row.src_rev > 0 and target_src_rev < row.src_rev:
                    return False
                if target_src_rev is not None and row.src_rev > 0 and target_src_rev > row.src_rev:
                    return False
                check_gen = explicit_row_gen if explicit_row_gen is not None else ev_gen
                if check_gen is not None and row.generation > 0 and check_gen < row.generation:
                    return False
                if row.status == "confirmed" and row.dst_rev >= (target_src_rev or row.src_rev):
                    return False
                committed_len = _int_or_none(meta.get("spoken_committed_len")) or 0
                if meta.get("replace_draft"):
                    row.trusted_prefix = text[:committed_len].strip() if committed_len > 0 and text else ""
                elif committed_len > 0 and text:
                    row.trusted_prefix = text[:committed_len].strip()
                return True

            if kind == "translation":
                if asr_only or meta.get("stream_end"):
                    return False
                if not text.strip():
                    return False
                target_src_rev = ev_src_rev if ev_src_rev is not None else ev_rev
                if row is None:
                    # 终译先于原文到达（乱序）：携带自包含原文时直接建行并确认，无需等另一个事件补齐。
                    self_src = str(meta.get("row_source") or meta.get("cover_text") or "").strip()
                    if not self_src:
                        return False
                    seconds, timestamp, has_origin = self._compute_timing(event)
                    rev_val = target_src_rev if target_src_rev is not None else (ev_attach_rev or 1)
                    row = _MeetingRow(
                        part=self.part,
                        run=eff_run,
                        row_id=seg_id,
                        seconds=seconds,
                        timestamp=timestamp,
                        source=self_src,
                        confirmed_translation=text,
                        status="confirmed",
                        src_rev=rev_val,
                        dst_rev=rev_val,
                        generation=explicit_row_gen or 0,
                        has_audio_origin=has_origin,
                        legacy=False,
                    )
                    self.rows[key] = row
                    return True
                if ev_attach_rev is not None and target_src_rev is not None and ev_attach_rev != target_src_rev:
                    return False
                if target_src_rev is not None and row.src_rev > 0 and target_src_rev < row.src_rev:
                    return False
                if target_src_rev is not None and row.src_rev > 0 and target_src_rev > row.src_rev:
                    return False
                check_gen = explicit_row_gen if explicit_row_gen is not None else ev_gen
                if check_gen is not None and row.generation > 0 and check_gen < row.generation:
                    return False
                if cap_rev_raw is not None:
                    cap_rev = self._valid_caption_revision(cap_rev_raw, eff_run, seg_id, row.src_rev)
                    if cap_rev is None:
                        return False
                    cap_to_rev = _int_or_none(cap_rev.get("to_rev"))
                    if cap_to_rev is not None and target_src_rev is not None and cap_to_rev != target_src_rev:
                        return False
                if target_src_rev is not None and target_src_rev < row.dst_rev:
                    return False
                row.confirmed_translation = text
                row.dst_rev = target_src_rev if target_src_rev is not None else row.src_rev
                if explicit_row_gen is not None:
                    row.generation = max(row.generation, explicit_row_gen)
                if not row.source_confirmed or row.truncated:
                    row.preview_translation = text
                    row.status = "fragment" if row.truncated else "unconfirmed"
                    row.reason = "source_unconfirmed"
                else:
                    row.preview_translation = ""
                    row.status = "confirmed"
                    row.reason = ""
                    row.trusted_prefix = ""
                return True

            if kind == "error":
                if asr_only or row is None:
                    return False
                err_rev = ev_src_rev if ev_src_rev is not None else ev_rev
                if err_rev is not None and row.src_rev > 0 and err_rev < row.src_rev:
                    return False
                if ev_gen is not None and row.generation > 0 and ev_gen < row.generation:
                    return False
                if row.status == "confirmed" and err_rev is not None and err_rev < row.dst_rev:
                    return False
                reason = str(meta.get("reason") or "").strip()
                row.confirmed_translation = ""
                row.dst_rev = 0
                row.status = "timeout" if reason in _TIMEOUT_REASONS else "unconfirmed"
                row.reason = reason or ("timeout" if row.status == "timeout" else "mt_error")
                return True

            return False

    def caption(self, event, source, translation):
        """Legacy compatibility API preserved for older tests."""
        with self._lock:
            if self.finished.is_set() or self._snapshot_rows is not None:
                return
            seg_id = _int_or_none(getattr(event, "seg_id", 0)) or 0
            key = (self.part, 0, seg_id)
            if event.kind == "retract":
                self.rows.pop(key, None)
                self._retracted.add(key)
            elif source and self.origin is not None:
                if key in self._retracted:
                    return
                onset = (event.meta or {}).get("t_onset", event.t)
                seconds = max(0.0, onset - self.origin)
                previous = self.rows.get(key)
                if previous is not None and previous.seconds <= seconds:
                    seconds = previous.seconds
                    timestamp = previous.timestamp
                else:
                    # Reconstruct speech time from the capture clock. The replay
                    # offset omits pauses and cannot be used as a wall-clock offset.
                    wall_time = time.time() - (time.perf_counter() - onset)
                    timestamp = datetime.fromtimestamp(wall_time).astimezone().isoformat(timespec="seconds")
                self.rows[key] = _MeetingRow(
                    part=self.part,
                    run=0,
                    row_id=seg_id,
                    seconds=seconds,
                    timestamp=timestamp,
                    source=source,
                    confirmed_translation=translation or "",
                    status="confirmed" if translation else "pending",
                    has_audio_origin=True,
                    legacy=True,
                )

    def finish(self, discard=False):
        if discard:
            self.discarded.set()
        with self._lock:
            if self._snapshot_rows is None:
                self._snapshot_rows = tuple(
                    _MeetingRow(**vars(row))
                    for row in self.rows.values()
                )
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
                with self._lock:
                    snapshot = self._snapshot_rows
                    if snapshot is None:
                        snapshot = tuple(_MeetingRow(**vars(row)) for row in self.rows.values())
                ordered = sorted(snapshot, key=lambda r: (r.seconds, r.part, r.run, r.row_id))
                rows = [row.to_manifest_entry(duration) for row in ordered]
                manifest = dict(date=self.date, direction=self.direction, duration=duration, rows=rows)
                (folder / "record.json").write_text(json.dumps(manifest, ensure_ascii=False), "utf-8")
                folder.rename(self.root / self.id)
        except (OSError, ValueError, struct.error, wave.Error) as exc:
            error = str(exc)
        finally:
            self.finished.set()
            self.completed(error)
