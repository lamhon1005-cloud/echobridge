"""延迟度量：每句话落一条 CSV，同时在内存里留滚动窗口给 UI 显示。

这张表是本项目唯一的验收依据——同传做得好不好，先看数字，再看感觉。
"""

from __future__ import annotations

import csv
import json
import queue
import statistics
import time
import uuid
from threading import Lock
from collections import deque
from pathlib import Path

from .config import LOG_DIR
from .events import SegmentTiming

HEADER = [
    "seg_id", "wall_time", "chars", "text", "translation",
    "first_partial_ms", "first_draft_ms", "finalize_ms", "exact_ms", "rewrite_ms",
    "mt_ms", "visible_ms",
]


class MtAudit:
    """翻译逐版本对账。生产者只入队，翻译线程与排空收尾负责写盘。"""
    def __init__(
        self,
        directory: Path,
        provider: str,
        run: int,
        *,
        prefix: str = "mai-mt",
        asr: str = "",
    ) -> None:
        session = uuid.uuid4().hex[:12]
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.path = directory / f"{prefix}-{stamp}-{session}.jsonl"
        self.records = queue.SimpleQueue()
        self._writer = Lock()
        meta: dict[str, object] = dict(provider=provider, run=run, wall_time=time.time())
        if asr:
            meta["asr"] = asr
        self.note("session", **meta)

    def note(self, kind: str, **fields) -> None:
        self.records.put(dict(kind=kind, t=time.perf_counter(), **fields))

    def flush(self) -> None:
        with self._writer:
            self._write_pending()

    def _write_pending(self) -> None:
        if self.records.empty():
            return
        try:
            with self.path.open("a", encoding="utf-8") as stream:
                while not self.records.empty():
                    record = self.records.get_nowait()
                    stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError as exc:
            while not self.records.empty():
                self.records.get_nowait()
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
