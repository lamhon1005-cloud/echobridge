"""延迟度量：每句话落一条 CSV，同时在内存里留滚动窗口给 UI 显示。

这张表是本项目唯一的验收依据——同传做得好不好，先看数字，再看感觉。
"""

from __future__ import annotations

import csv
import json
import queue
import statistics
import threading
import time
import uuid
from threading import Lock
from collections import deque
from pathlib import Path
from typing import Iterable

from .config import LOG_DIR
from .events import SegmentTiming

HEADER = [
    "seg_id", "wall_time", "chars", "text", "translation",
    "first_partial_ms", "first_draft_ms", "finalize_ms", "exact_ms", "rewrite_ms",
    "mt_ms", "visible_ms",
]


def summarize_audit(records: Iterable[dict]) -> dict:
    """按场次、行号、停止排空后的最新版原文对账汇总（双窗绘制、落盘、失败与段行映射分别列出）。"""
    latest_rev: dict[tuple[int, int], int] = {}
    retracted: set[tuple[int, int]] = set()
    engine_accepted: dict[tuple[int, int], set[int]] = {}
    mt_failed: dict[tuple[int, int], dict[int, str]] = {}
    panel_painted: dict[tuple[int, int], set[int]] = {}
    overlay_painted: dict[tuple[int, int], set[int]] = {}
    panel_hidden: dict[tuple[int, int], set[int]] = {}
    overlay_hidden: dict[tuple[int, int], set[int]] = {}
    meeting_written: dict[tuple[int, int], set[int]] = {}
    seg_to_rows: dict[int, set[int]] = {}
    row_to_segs: dict[int, set[int]] = {}
    recording_enabled: bool | None = None
    session_run = 0

    for rec in records:
        kind = rec.get("kind", "")
        run = rec.get("run")
        if kind == "session" and run is not None:
            try:
                session_run = int(run)
            except (TypeError, ValueError):
                pass
            continue
        if kind == "meeting_state":
            if "recording_enabled" in rec:
                recording_enabled = bool(rec["recording_enabled"])
            continue
        try:
            eff_run = int(run) if run is not None else session_run
        except (TypeError, ValueError):
            eff_run = session_run
        row = rec.get("row")
        seg = rec.get("seg")
        if row is not None and seg is not None:
            try:
                r_i, s_i = int(row), int(seg)
                if r_i > 0 and s_i > 0:
                    seg_to_rows.setdefault(s_i, set()).add(r_i)
                    row_to_segs.setdefault(r_i, set()).add(s_i)
            except (TypeError, ValueError):
                pass
        if row is None:
            continue
        try:
            row_i = int(row)
        except (TypeError, ValueError):
            continue
        if row_i <= 0:
            continue
        key = (eff_run, row_i)
        rev_raw = rec.get("rev")
        rev_i: int | None = None
        if rev_raw is not None:
            try:
                rev_i = int(rev_raw)
            except (TypeError, ValueError):
                rev_i = None

        if kind == "retract":
            retracted.add(key)
            continue
        if kind == "source_final":
            if not rec.get("placeholder"):
                rv = rev_i if rev_i is not None else 1
                if rv >= latest_rev.get(key, 0):
                    latest_rev[key] = rv
        elif kind in ("mt_publish", "asr_publish", "engine_accept"):
            if rev_i is not None:
                engine_accepted.setdefault(key, set()).add(rev_i)
        elif kind in ("mt_fail", "mt_reject"):
            if rev_i is not None:
                mt_failed.setdefault(key, {})[rev_i] = str(rec.get("reason") or kind)
        elif kind == "final_paint":
            view = rec.get("view")
            if rev_i is not None:
                if view == "panel":
                    panel_painted.setdefault(key, set()).add(rev_i)
                elif view == "overlay":
                    overlay_painted.setdefault(key, set()).add(rev_i)
        elif kind == "paint_observed":
            if rev_i is not None and rec.get("final"):
                if rec.get("panel_hidden"):
                    panel_hidden.setdefault(key, set()).add(rev_i)
                if rec.get("overlay_hidden"):
                    overlay_hidden.setdefault(key, set()).add(rev_i)
        elif kind == "meeting_write":
            if "recording_enabled" in rec:
                recording_enabled = bool(rec["recording_enabled"])
            if rec.get("final") and rec.get("ok") and rev_i is not None:
                meeting_written.setdefault(key, set()).add(rev_i)

    active_rows = sorted(k for k in latest_rev if k not in retracted)
    failed_rows: list[dict] = []
    unpainted_panel_rows: list[dict] = []
    unpainted_overlay_rows: list[dict] = []
    hidden_panel_rows: list[dict] = []
    hidden_overlay_rows: list[dict] = []
    unrecorded_rows: list[dict] = []
    engine_ok = panel_ok = overlay_ok = meeting_ok = 0

    for key in active_rows:
        run_i, row_i = key
        rv = latest_rev[key]
        accepted = rv in engine_accepted.get(key, ())
        if accepted:
            engine_ok += 1
        else:
            reason = mt_failed.get(key, {}).get(rv, "missing_final_translation")
            failed_rows.append({"run": run_i, "row": row_i, "rev": rv, "reason": reason})

        if rv in panel_painted.get(key, ()):
            panel_ok += 1
        elif accepted:
            item = {"run": run_i, "row": row_i, "rev": rv}
            if rv in panel_hidden.get(key, ()):
                hidden_panel_rows.append(item)
            else:
                unpainted_panel_rows.append(item)

        if rv in overlay_painted.get(key, ()):
            overlay_ok += 1
        elif accepted:
            item = {"run": run_i, "row": row_i, "rev": rv}
            if rv in overlay_hidden.get(key, ()):
                hidden_overlay_rows.append(item)
            else:
                unpainted_overlay_rows.append(item)

        if recording_enabled is not False:
            if rv in meeting_written.get(key, ()):
                meeting_ok += 1
            elif accepted and recording_enabled is True:
                unrecorded_rows.append({"run": run_i, "row": row_i, "rev": rv})

    return {
        "latest_source_count": len(active_rows),
        "retracted_count": len(retracted),
        "engine_accepted_latest": engine_ok,
        "panel_painted_latest": panel_ok,
        "overlay_painted_latest": overlay_ok,
        "meeting_written_latest": meeting_ok,
        "recording_enabled": recording_enabled,
        "failed_rows": failed_rows,
        "unpainted_panel_rows": unpainted_panel_rows,
        "unpainted_overlay_rows": unpainted_overlay_rows,
        "hidden_panel_rows": hidden_panel_rows,
        "hidden_overlay_rows": hidden_overlay_rows,
        "unrecorded_rows": unrecorded_rows,
        "seg_to_rows": {str(k): sorted(v) for k, v in sorted(seg_to_rows.items())},
        "row_to_segs": {str(k): sorted(v) for k, v in sorted(row_to_segs.items())},
    }


class MtAudit:
    """翻译逐版本对账。热路径只做非阻塞单调时钟入队，后台线程与收尾负责异步写盘。"""

    def __init__(
        self,
        directory: Path,
        provider: str,
        run: int,
        *,
        prefix: str = "mai-mt",
        asr: str = "",
        enabled: bool = True,
        clock=time.perf_counter,
        async_writer: bool = True,
    ) -> None:
        self.enabled = bool(enabled)
        self._clock = clock
        session = uuid.uuid4().hex[:12]
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.path = directory / f"{prefix}-{stamp}-{session}.jsonl"
        self.records: queue.SimpleQueue = queue.SimpleQueue()
        self._writer = Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        if self.enabled and async_writer:
            self._thread = threading.Thread(
                target=self._writer_loop, name=f"mt-audit-{session[:6]}", daemon=True
            )
            self._thread.start()
        meta: dict[str, object] = dict(provider=provider, run=run, wall_time=time.time())
        if asr:
            meta["asr"] = asr
        self.note("session", **meta)

    def note(self, kind: str, **fields) -> None:
        if not self.enabled:
            return
        self.records.put(dict(kind=kind, t=self._clock(), **fields))
        self._wake.set()

    def _writer_loop(self) -> None:
        while not self._stop.is_set():
            self._wake.wait(timeout=0.2)
            self._wake.clear()
            if not self.records.empty():
                with self._writer:
                    self._write_pending()
        with self._writer:
            self._write_pending()

    def flush(self) -> None:
        if not self.enabled:
            return
        with self._writer:
            self._write_pending()

    def close(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self.flush()

    def summarize(self) -> dict:
        self.flush()
        if not self.path.exists():
            return summarize_audit(())
        recs: list[dict] = []
        try:
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    recs.append(json.loads(line))
        except (OSError, json.JSONDecodeError):
            return summarize_audit(recs)
        return summarize_audit(recs)

    def _write_pending(self) -> None:
        if self.records.empty():
            return
        batch: list[str] = []
        while not self.records.empty():
            record = self.records.get_nowait()
            batch.append(json.dumps(record, ensure_ascii=False) + "\n")
        if not batch:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as stream:
                stream.writelines(batch)
        except OSError as exc:
            print(f"[MT Audit] audit unavailable ({type(exc).__name__})", flush=True)


class LatencyLog:
    def __init__(self, path: Path | None = None, window: int = 50) -> None:
        self.path = path or (LOG_DIR / f"latency_{time.strftime('%Y%m%d')}.csv")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._window: deque[dict[str, float]] = deque(maxlen=window)
        self._inited = False

    def _ensure(self) -> None:
        if self._inited or not self.path.exists() or self.path.stat().st_size == 0:
            if not self.path.exists() or self.path.stat().st_size == 0:
                with self.path.open("w", newline="", encoding="utf-8-sig") as f:
                    csv.writer(f).writerow(HEADER)
        self._inited = True

    def record(self, seg: SegmentTiming) -> dict[str, float]:
        s = seg.snapshot()
        self._window.append(s)
        self._ensure()
        with self.path.open("a", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerow([
                seg.seg_id,
                time.strftime("%H:%M:%S"),
                seg.chars,
                seg.text,
                seg.translation,
                s.get("首字_ms", ""),
                s.get("译文首字_ms", ""),
                s.get("落句_ms", ""),
                s.get("定稿_ms", ""),
                s.get("改写_ms", ""),
                s.get("翻译_ms", ""),
                s.get("可见_ms", ""),
            ])
        return s

    def summary(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for key in ("首字_ms", "译文首字_ms", "落句_ms", "定稿_ms", "改写_ms", "翻译_ms", "可见_ms"):
            vals = [x[key] for x in self._window if key in x]
            if vals:
                out[f"{key}_p50"] = round(statistics.median(vals), 1)
                out[f"{key}_max"] = round(max(vals), 1)
        out["样本"] = float(len(self._window))
        return out
