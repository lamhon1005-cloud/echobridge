"""Record the first actual Qt paints of audited translations in each window.

Hot-path paint callbacks only enqueue timestamps and ids to MtAudit (zero disk I/O
and zero text duplication). Background flushing is owned by MtAudit.
"""
from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import QLabel

from .overlay import SubtitleRow
from .panel import SegmentItem


class MtPaintAudit(QObject):
    def __init__(self, application, ledger, panel, overlay):
        super().__init__(application)
        self.ledger = ledger
        self.windows = (panel, overlay)
        self.active_rows = set()
        self.first = set()
        self.finals = {}
        self.part_finals = {}
        self.seen = set()
        self.seen_parts = set()
        self._run_no = None
        application.installEventFilter(self)

    def close(self):
        self.parent().removeEventFilter(self)
        self.ledger.flush()
        self.deleteLater()

    def observe(self, event):
        meta = event.meta or {}
        if meta.get("run") is not None:
            try:
                self._run_no = int(meta["run"])
            except (TypeError, ValueError):
                pass
        if event.kind == "retract" and event.seg_id:
            self.active_rows.discard(event.seg_id)
            self.finals.pop(event.seg_id, None)
            self.part_finals = {k: v for k, v in self.part_finals.items() if k[0] != event.seg_id}
            return
        if event.kind not in ("translation", "draft_translation") or not event.text:
            return
        if len(self.active_rows) >= 512 and event.seg_id not in self.active_rows:
            retained = set(self.windows[0]._blocks) | set(self.windows[1]._blocks)
            self.active_rows.intersection_update(retained)
            self.first = {k for k in self.first if k[1] in retained}
            self.seen = {k for k in self.seen if k[1] in retained}
            self.seen_parts = {k for k in self.seen_parts if k[1] in retained}
            self.finals = {k: v for k, v in self.finals.items() if k in retained}
            self.part_finals = {k: v for k, v in self.part_finals.items() if k[0] in retained}
        self.active_rows.add(event.seg_id)
        if event.kind == "translation":
            rev = meta.get("cover_rev", meta.get("rev"))
            prev = self.finals.get(event.seg_id)
            if prev is None or rev is None or prev[0] is None or int(rev) >= int(prev[0]):
                self.finals[event.seg_id] = (rev, " ".join(event.text.split()))
            self.ledger.note(
                "paint_observed",
                run=self._run_no,
                row=event.seg_id,
                rev=rev,
                final=True,
                panel_hidden=not self.windows[0].isVisible(),
                overlay_hidden=not self.windows[1].isVisible(),
            )
        elif meta.get("caption_only") and meta.get("caption_committed"):
            idx = meta.get("caption_index", 0)
            rev = meta.get("cover_rev", meta.get("rev"))
            self.part_finals[(event.seg_id, idx)] = (rev, " ".join(event.text.split()))

    def eventFilter(self, obj, event):
        if event.type() != QEvent.Type.Paint or not isinstance(obj, QLabel):
            return False
        row = obj.parentWidget()
        if not isinstance(row, (SegmentItem, SubtitleRow)) or obj is not row.dst:
            return False
        if row.seg_id not in self.active_rows or obj.window() not in self.windows or obj.visibleRegion().isEmpty():
            return False
        text = " ".join(obj.text().split())
        if not text or text == "…":
            return False
        view = "panel" if isinstance(row, SegmentItem) else "overlay"
        key = (view, row.seg_id)
        if key not in self.first:
            self.first.add(key)
            self.ledger.note("first_paint", run=self._run_no, view=view, row=row.seg_id)
        final_style = (row._dst_color == row._DST_FINAL_COLOR if view == "panel"
                       else obj.objectName() == "dst")
        if final_style:
            win = self.windows[0] if view == "panel" else self.windows[1]
            blocks = win._blocks.get(row.seg_id, ())
            try:
                bidx = blocks.index(row)
            except ValueError:
                bidx = -1
            if bidx >= 0 and (row.seg_id, bidx) in self.part_finals:
                p_rev, p_expected = self.part_finals[(row.seg_id, bidx)]
                pkey = (*key, bidx, p_rev)
                if text == p_expected and pkey not in self.seen_parts:
                    self.seen_parts.add(pkey)
                    self.ledger.note(
                        "part_final_paint", run=self._run_no, view=view, row=row.seg_id, idx=bidx, rev=p_rev
                    )
            rev, expected = self.finals.get(row.seg_id, (None, None))
            if expected is not None and (*key, rev) not in self.seen:
                matched = text == expected
                if not matched and len(blocks) > 1:
                    all_final = all(
                        (b._dst_color == b._DST_FINAL_COLOR if view == "panel" else b.dst.objectName() == "dst")
                        and " ".join(b.dst.text().split()) not in ("", "…")
                        for b in blocks
                    )
                    if all_final:
                        joined_sp = " ".join(" ".join(b.dst.text().split()) for b in blocks)
                        joined_tight = "".join("".join(b.dst.text().split()) for b in blocks)
                        expected_tight = "".join(expected.split())
                        matched = (joined_sp == expected) or (joined_tight == expected_tight)
                if matched:
                    self.seen.add((*key, rev))
                    self.ledger.note(
                        "final_paint", run=self._run_no, view=view, row=row.seg_id, rev=rev
                    )
        return False
