"""Record the first actual Qt paints of audited translations in each window."""
from PySide6.QtCore import QEvent, QObject, QTimer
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
        self.flush_timer = QTimer(self)
        self.flush_timer.setSingleShot(True)
        self.flush_timer.timeout.connect(ledger.flush)
        application.installEventFilter(self)

    def close(self):
        self.parent().removeEventFilter(self)
        self.flush_timer.stop()
        self.ledger.flush()
        self.deleteLater()

    def observe(self, event):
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
            self.finals[event.seg_id] = (event.meta.get("cover_rev", event.meta.get("rev")),
                                         " ".join(event.text.split()))
        elif event.meta.get("caption_only") and event.meta.get("caption_committed"):
            idx = event.meta.get("caption_index", 0)
            rev = event.meta.get("cover_rev", event.meta.get("rev"))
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
        wrote = False
        if key not in self.first:
            self.first.add(key)
            self.ledger.note("first_paint", view=view, row=row.seg_id)
            wrote = True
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
                    self.ledger.note("part_final_paint", view=view, row=row.seg_id, idx=bidx, rev=p_rev)
                    wrote = True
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
                        joined = " ".join(" ".join(b.dst.text().split()) for b in blocks)
                        matched = joined == expected
                if matched:
                    self.seen.add((*key, rev))
                    self.ledger.note("final_paint", view=view, row=row.seg_id, rev=rev)
                    wrote = True
        if wrote and not self.flush_timer.isActive():
            self.flush_timer.start(250)
        return False
