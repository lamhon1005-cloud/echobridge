"""右侧伴随术语窗：行位对齐 + 自底向上滚动 + 紧凑流。"""

from __future__ import annotations

import time

from PySide6.QtCore import QEvent, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget,
)

from .motion import enabled as motion_enabled
from ..events import Event
from ..mt import glossary as _glossary
from .icon_library import ui_icon

ROW_GAP = 6
PAD = 10
HEADER_H = 38
HEADER_BTN_H = 24
HEADER_TOP = 8
HEADER_RIGHT = 12


class TermRowWidget(QWidget):
    """某一句命中的术语集合：紧凑竖排，支持单击复制。"""

    clicked = Signal(int)   # seg_id

    def __init__(self, seg_id: int, items: list[dict], cfg, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.seg_id = seg_id
        self.items = items
        self._cfg = cfg
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(PAD, 6, PAD, 6)
        layout.setSpacing(2)
        self._labels: list[QLabel] = []
        self._fit: tuple[int, int] | None = None
        self._build()

    def update_items(self, items: list[dict]) -> None:
        if self.items != items:
            self.items = items
            self._build()

    def apply_style(self) -> None:
        self._build()

    def _build(self) -> None:
        self._fit = None
        layout = self.layout()
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.deleteLater()
        self._labels = []
        terms = self._cfg.terms
        color = terms.panel_color or terms.highlight_color
        show_explain = bool(terms.panel_show_explain)
        font_px = max(12, int(terms.panel_font_px))
        bold = bool(terms.panel_bold)
        for item in self.items or ():
            if not isinstance(item, dict):
                continue
            src = str(item.get("source") or "").strip()
            dst = str(item.get("target") or "").strip()
            line = f"{src}  →  {dst}" if dst else src
            label = QLabel(line, self)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            f = QFont(label.font())
            f.setPixelSize(font_px)
            f.setBold(bold)
            label.setFont(f)
            label.setStyleSheet(f"color:{color}; background:transparent; border:none;")
            layout.addWidget(label)
            self._labels.append(label)
            explain = str(item.get("explain") or "").strip() if show_explain else ""
            if explain:
                el = QLabel(explain, self)
                el.setTextFormat(Qt.TextFormat.PlainText)
                el.setWordWrap(True)
                el.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
                ef = QFont(el.font())
                ef.setPixelSize(max(9, font_px - 4))
                el.setFont(ef)
                ec = QColor(color)
                if not ec.isValid():
                    ec = QColor("#FF6B6B")
                el.setStyleSheet(
                    f"color:rgba({ec.red()},{ec.green()},{ec.blue()},184); background:transparent; border:none;"
                )
                layout.addWidget(el)
                self._labels.append(el)

    def fit_width(self, width: int) -> int:
        """设定文本宽度并返回需要的总高度（不依赖 sizeHint 低估）。"""
        width = max(60, int(width))
        if self._fit is not None and width == self._fit[0]:
            return self._fit[1]
        self.setFixedWidth(width)
        inner = max(40, width - 2 * PAD)
        total = 12
        spacing = 2
        for i, label in enumerate(self._labels):
            label.setFixedWidth(inner)
            h = label.heightForWidth(inner)
            if h <= 0:
                h = label.sizeHint().height()
            label.setFixedHeight(int(h))
            total += int(h)
            if i:
                total += spacing
        self.setFixedHeight(total)
        self._fit = (width, total)
        return total

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.seg_id)
            e.accept()
            return
        super().mousePressEvent(e)


class TermOverlay(QWidget):
    """伴随术语窗。事件来源是 ``Event(kind="terms")``，位置来源是 Overlay 的槽位。"""

    settingsRequested = Signal()

    def __init__(self, cfg, parent=None) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setMouseTracking(True)

        self._overlay = None
        self._items: dict[int, dict[str, dict]] = {}
        self._term_rev: dict[int, int] = {}
        self._rows: dict[int, TermRowWidget] = {}
        self._recent_shown: dict[str, tuple[int, float, str]] = {}
        self._seg_time: dict[int, float] = {}
        self._slots: list[tuple[int, int, int]] = []
        self._slot_history: dict[int, int] = {}
        self._review_scroll = 0
        self._reviewing = False
        self._hovered = False
        self._last_activity = time.monotonic()
        self._anim_rows: dict[int, tuple[int, int]] = {}
        self._fresh_rows: set[int] = set()
        self._docked_side = "right"
        self._click_through = False
        self._resizing = False
        self._drag_start_x = 0
        self._drag_start_width = 0

        self.frame = QFrame(self)
        self.frame.setObjectName("termFrame")
        # 标题与设置入口合并为右上角灰色胶囊按钮：与左侧字幕条右上按钮同字号/同位置
        self.header = QPushButton(ui_icon("app-settings", "#ffffff"), "专业术语", self.frame)
        self.header.setObjectName("termHeader")
        self.header.setToolTip("专业术语设置…")
        self.header.setCursor(Qt.CursorShape.PointingHandCursor)
        self.header.setFixedHeight(HEADER_BTN_H)
        self.header.clicked.connect(self.settingsRequested.emit)
        # 兼容旧属性名（测试/外部脚本按 btn_settings 访问设置入口）
        self.btn_settings = self.header

        self.view = QWidget(self.frame)
        self.view.setObjectName("termView")
        self.review_badge = QPushButton("回看中 · 回最新", self.frame)
        self.review_badge.setObjectName("termBadge")
        self.review_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self.review_badge.clicked.connect(self.scroll_to_latest)
        self.review_badge.hide()

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._maybe_auto_hide)
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(16)
        self._anim_timer.timeout.connect(self._step_anim)
        self._copy_tip_timer = QTimer(self)
        self._copy_tip_timer.setSingleShot(True)
        self._copy_tip_timer.timeout.connect(self._reset_header_text)

        self._resize_handle = QWidget(self)
        self._resize_handle.setCursor(Qt.CursorShape.SizeHorCursor)
        self._resize_handle.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._resize_handle.installEventFilter(self)

        self.apply_settings()

    # ------------------------------------------------------------ 生命周期
    def attach_overlay(self, overlay) -> None:
        self._overlay = overlay
        overlay.installEventFilter(self)
        overlay.rowLayoutUpdated.connect(self.set_slots)
        if hasattr(overlay, "clickThroughChanged"):
            overlay.clickThroughChanged.connect(self._sync_click_through)
            self._sync_click_through(bool(getattr(overlay, "_click_through", False)))
        if hasattr(overlay, "opacityChanged"):
            overlay.opacityChanged.connect(self._sync_opacity)
        self.dock_to_overlay()

    def detach_overlay(self) -> None:
        if self._overlay is not None:
            try:
                self._overlay.removeEventFilter(self)
                self._overlay.rowLayoutUpdated.disconnect(self.set_slots)
                if hasattr(self._overlay, "clickThroughChanged"):
                    self._overlay.clickThroughChanged.disconnect(self._sync_click_through)
                if hasattr(self._overlay, "opacityChanged"):
                    self._overlay.opacityChanged.disconnect(self._sync_opacity)
            except (RuntimeError, TypeError):
                pass
        self._overlay = None

    def _sync_opacity(self, _alpha: float = 0.0) -> None:
        self._apply_style()

    def _sync_click_through(self, on: bool) -> None:
        on = bool(on)
        if on == self._click_through:
            return
        self._click_through = on
        visible = self.isVisible()
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, on)
        if visible:
            self.show()

    def eventFilter(self, obj, event) -> bool:
        if obj is self._resize_handle:
            et = event.type()
            if et == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
                self._begin_resize(event.globalPosition().x())
                event.accept()
                return True
            if et == QEvent.Type.MouseMove and self._resizing:
                self._resize_to(event.globalPosition().x())
                event.accept()
                return True
            if et == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                self._end_resize()
                event.accept()
                return True
        if obj is self._overlay and event.type() in (
            QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.Hide,
        ):
            if event.type() == QEvent.Type.Move:
                self._reposition()
            else:
                self.dock_to_overlay()
        return super().eventFilter(obj, event)

    def clear(self) -> None:
        self._hide_timer.stop()
        self._anim_timer.stop()
        self._items.clear()
        self._term_rev.clear()
        self._slots.clear()
        self._slot_history.clear()
        self._recent_shown.clear()
        self._seg_time.clear()
        for row in self._rows.values():
            row.setParent(None)
            row.deleteLater()
        self._rows.clear()
        self._fresh_rows.clear()
        self._anim_rows.clear()
        self._review_scroll = 0
        self.review_badge.hide()
        self._reviewing = False
        self._copy_tip_timer.stop()
        self.header.setText("专业术语")
        if self.cfg.terms.panel_visibility != "always":
            self.hide()

    def has_items(self) -> bool:
        return bool(self._items)

    def sync_visibility(self) -> None:
        """按 模式 / 展示方式 / 悬浮窗可见性 / 已有条目 统一决定显隐。"""
        allowed = (
            self.cfg.mode != "terms"
            and self.cfg.terms.display_mode in ("panel", "both")
            and self._overlay is not None
            and self._overlay.isVisible()
            and (bool(self._items) or self.cfg.terms.panel_visibility == "always")
        )
        if not allowed:
            self.hide()
            return
        if not self.isVisible():
            self.show()
        self.dock_to_overlay()
        self._relayout()

    # ------------------------------------------------------------ 设置/外观
    def apply_settings(self) -> None:
        terms = self.cfg.terms
        try:
            width = max(220, min(560, int(terms.panel_width)))
        except (TypeError, ValueError):
            width = 320
        self._width = width
        self.setFixedWidth(width)
        self._apply_style()
        for row in self._rows.values():
            row.apply_style()
        # 显隐统一交给 sync_visibility() / _show_if_allowed()：
        # 只有伴随字幕条可见时才允许显示，主界面启动时不能单独冒出术语窗。
        self.dock_to_overlay()
        self._relayout()
        if self.cfg.mode == "terms":
            self.hide()

    def _apply_style(self) -> None:
        alpha = max(0.72, min(1.0, self.cfg.ui.overlay_opacity))
        self.frame.setStyleSheet(
            f"#termFrame{{background:rgba(14,18,26,{alpha:.2f});border:1px solid rgba(255,255,255,0.10);border-radius:14px;}}"
            # 与左侧字幕框右上 ovBtn 完全同款：12px、#eaf1ff、灰色半透明胶囊、hover 加亮
            "#termHeader{color:#eaf1ff;background:rgba(255,255,255,0.14);border:none;border-radius:11px;padding:4px 10px;font-size:12px;}"
            "#termHeader:hover{background:rgba(255,255,255,0.30);}"
            f"#termView{{background:transparent;border:none;}}"
            "#termBadge{color:#0e121a;background:#e8eef7;border:none;border-radius:9px;padding:3px 10px;}"
        )

    def _copy_seg(self, seg_id: int) -> None:
        items = list(self._items.get(seg_id, {}).values())
        lines = []
        for it in items:
            src = str(it.get("source") or "").strip()
            dst = str(it.get("target") or "").strip()
            lines.append(f"{src} — {dst}" if dst else src)
        if lines:
            QApplication.clipboard().setText("\n".join(lines))
            self.header.setText("专业术语 · 已复制")
            self._layout_frame()
            self._copy_tip_timer.start(1200)

    # ------------------------------------------------------------ 数据
    def apply_event(self, ev: Event) -> None:
        if ev.kind == "retract":
            seg_id = int(ev.seg_id)
            self._drop_seg(seg_id)
            self._term_rev.pop(seg_id, None)
            self._slot_history.pop(seg_id, None)
            self._seg_time.pop(seg_id, None)
            self._recent_shown = {
                k: rec for k, rec in self._recent_shown.items() if rec[0] != seg_id
            }
            self._relayout()
            if not self._items and self.cfg.terms.panel_visibility != "always":
                self.hide()
            return
        if ev.kind != "terms":
            return
        seg_id = int(ev.seg_id)
        try:
            rev = int(ev.meta.get("rev") or 0)
        except (TypeError, ValueError):
            rev = 0
        last_rev = self._term_rev.get(seg_id)
        if last_rev is not None and last_rev > 0:
            # 已定稿的行绝不再接受迟到的 rev=0 草稿或更旧版本
            if rev == 0 or rev < last_rev:
                return
        elif rev and last_rev is not None and rev < last_rev:
            return
        if rev:
            self._term_rev[seg_id] = rev
        merge = bool(ev.meta.get("merge"))
        mapping = dict(self._items.get(seg_id, {})) if merge else {}
        now_t = time.monotonic()
        policy = str(getattr(self.cfg.terms, "panel_scroll_policy", "row_synced") or "")
        try:
            dedup_s = int(getattr(self.cfg.terms, "panel_dedup_window_s", 45) or 0)
        except (TypeError, ValueError):
            dedup_s = 45
        dedupe_on = policy == "compact_stream" and dedup_s > 0
        if dedupe_on and self._recent_shown:
            cutoff = now_t - max(300.0, dedup_s * 4.0)
            for k in [k for k, rec in self._recent_shown.items() if rec[1] < cutoff]:
                self._recent_shown.pop(k, None)
        accepted: list[tuple[str, dict]] = []
        for item in ev.meta.get("items") or []:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or item.get("source") or "")
            if not key:
                continue
            if dedupe_on:
                src = str(item.get("source") or "").strip()
                prev = self._recent_shown.get(key)
                if prev is not None and prev[0] != seg_id and now_t - prev[1] < dedup_s:
                    continue  # 同词跨行冷却：只作用于右侧框体，不影响正文行内高亮
                if src and any(
                    rec_seg != seg_id
                    and now_t - rec_ts < dedup_s
                    and len(rec_src) > len(src)
                    and _glossary._contains(rec_src, src)
                    for rec_seg, rec_ts, rec_src in self._recent_shown.values()
                ):
                    continue  # 已展示更长复合词，抑制紧邻行 ASR 残片短词
            mapping[key] = item
            accepted.append((key, item))
        if not merge:
            # 整行改口撤走的词不能继续压住下一行的真实命中。
            for key in self._items.get(seg_id, {}).keys() - mapping.keys():
                prev = self._recent_shown.get(key)
                if prev is not None and prev[0] == seg_id:
                    self._recent_shown.pop(key)
        if mapping:
            self._items[seg_id] = mapping
            self._seg_time[seg_id] = now_t
            if dedupe_on:
                for key, item in accepted:
                    self._recent_shown[key] = (
                        seg_id, now_t, str(item.get("source") or "").strip()
                    )
                self._drop_previous_fragment(seg_id, accepted, now_t)
            self._update_row(seg_id)
        else:
            self._drop_seg(seg_id)
        try:
            max_rows = min(200, max(10, int(getattr(self.cfg.terms, "panel_max_rows", 200))))
        except (TypeError, ValueError):
            max_rows = 200
        while len(self._items) > max_rows:
            self._drop_seg(min(self._items))
        self._last_activity = time.monotonic()
        if self.cfg.terms.panel_visibility == "always" or mapping:
            self._show_if_allowed()
        self._relayout()
        self._arm_auto_hide()

    def _drop_previous_fragment(
        self, seg_id: int, accepted: list[tuple[str, dict]], now_t: float
    ) -> None:
        """紧邻前一行只剩 1 条被新长词包含的短词（<5s）时，温和移除该冗余残词行。"""
        prev = seg_id - 1
        if prev not in self._items:
            return
        prev_items = list(self._items[prev].values())
        if len(prev_items) != 1:
            return
        prev_ts = self._seg_time.get(prev, 0.0)
        if not prev_ts or now_t - prev_ts > 5.0:
            return
        short = str(prev_items[0].get("source") or "").strip()
        if not short:
            return
        for _key, item in accepted:
            long_src = str(item.get("source") or "").strip()
            if len(long_src) > len(short) and _glossary._contains(long_src, short):
                self._drop_seg(prev)
                self._seg_time.pop(prev, None)
                self._recent_shown = {
                    k: rec for k, rec in self._recent_shown.items() if rec[0] != prev
                }
                break

    def _update_row(self, seg_id: int) -> None:
        items = list(self._items[seg_id].values())
        row = self._rows.get(seg_id)
        if row is not None:
            row.update_items(items)
            return
        row = TermRowWidget(seg_id, items, self.cfg, self.view)
        row.clicked.connect(self._copy_seg)
        self._rows[seg_id] = row
        self._fresh_rows.add(seg_id)

    def _drop_seg(self, seg_id: int) -> None:
        self._items.pop(seg_id, None)
        self._seg_time.pop(seg_id, None)
        self._fresh_rows.discard(seg_id)
        self._anim_rows.pop(seg_id, None)
        row = self._rows.pop(seg_id, None)
        if row is not None:
            row.setParent(None)
            row.deleteLater()

    # ------------------------------------------------------------ 槽位对齐
    def set_slots(self, slots) -> None:
        parsed: list[tuple[int, int, int]] = []
        for entry in slots or ():
            try:
                if isinstance(entry, dict):
                    seg = int(entry.get("seg_id"))
                    top = int(entry.get("top", entry.get("y", 0)))
                    height = int(entry.get("height", 0))
                else:
                    seg, top, height = int(entry[0]), int(entry[1]), int(entry[2])
            except (TypeError, ValueError, IndexError):
                continue
            parsed.append((seg, top, height))
        parsed.sort(key=lambda e: e[1])
        for seg, top, _height in parsed:
            self._slot_history[seg] = top
        if len(self._slot_history) > 400:
            for old_seg in list(self._slot_history)[:200]:
                if all(old_seg != seg for seg, _top, _h in parsed):
                    self._slot_history.pop(old_seg, None)
        self._slots = parsed
        self._relayout()

    # ------------------------------------------------------------ 停靠
    def dock_to_overlay(self) -> None:
        ov = self._overlay
        if ov is None or not ov.isVisible():
            return
        screen = QApplication.screenAt(ov.frameGeometry().center()) or QApplication.primaryScreen()
        geo = screen.availableGeometry()
        ovg = ov.frameGeometry()
        width = self._width
        policy = self.cfg.terms.panel_scroll_policy
        right_x = ovg.right() + 8
        left_x = ovg.left() - 8 - width
        right_ok = right_x + width <= geo.right()
        left_ok = left_x >= geo.left()
        prefer_left = str(getattr(self.cfg.terms, "panel_side", "right")) == "left"
        if policy == "row_synced" and (left_ok if prefer_left else right_ok):
            side = "left" if prefer_left else "right"
            x, y, h = (left_x if prefer_left else right_x), ovg.top(), ovg.height()
        elif policy == "row_synced" and (right_ok or left_ok):
            side = "left" if left_ok else "right"
            x, y, h = (left_x if side == "left" else right_x), ovg.top(), ovg.height()
        elif (left_ok if prefer_left else right_ok):
            side = "left" if prefer_left else "right"
            x, y, h = (left_x if prefer_left else right_x), ovg.top(), min(ovg.height(), 320)
        elif right_ok or left_ok:
            side = "left" if left_ok else "right"
            x, y, h = (left_x if side == "left" else right_x), ovg.top(), min(ovg.height(), 320)
        else:
            # 主字幕条接近全屏宽：停到右上方，自动切紧凑向上滚动
            width = min(width, max(220, geo.width() // 4))
            x = max(geo.left(), ovg.right() - width)
            y = max(geo.top(), ovg.top() - 320)
            h = 300
            side = "top"
        self._docked_side = side
        self._width = width
        self.resize(width, max(120, h))
        self.move(int(x), int(y))
        self._layout_frame()

    def _reposition(self) -> None:
        ov = self._overlay
        if ov is None or not ov.isVisible():
            return
        self.dock_to_overlay()

    def _reset_header_text(self) -> None:
        self.header.setText("专业术语")
        self._layout_frame()

    def _layout_frame(self) -> None:
        w, h = self.width(), self.height()
        self.frame.setGeometry(0, 0, w, h)
        self.header.ensurePolished()
        self.header.adjustSize()
        bw = max(24, self.header.width())
        self.header.setFixedHeight(HEADER_BTN_H)
        self.header.setGeometry(max(0, w - HEADER_RIGHT - bw), HEADER_TOP, bw, HEADER_BTN_H)
        self.view.setGeometry(0, HEADER_H, w, max(1, h - HEADER_H))
        self.review_badge.adjustSize()
        self.review_badge.move(PAD, h - self.review_badge.height() - 8)
        edge = 8
        x = 0 if self._docked_side == "left" else max(0, w - edge)
        self._resize_handle.setGeometry(x, 0, edge, h)
        self._resize_handle.raise_()

    # ------------------------------------------------------------ 布局
    def _row_height(self, row: TermRowWidget, width: int) -> int:
        return row.fit_width(width)

    def _relayout(self) -> None:
        self._layout_frame()
        if not self._rows:
            self.review_badge.hide()
            return
        self.review_badge.setVisible(self._reviewing)
        view_h = self.view.height()
        width = self.view.width()
        terms = self.cfg.terms
        policy = terms.panel_scroll_policy
        slots_map = {seg: top for seg, top, _h in self._slots}
        # 覆盖层与术语窗顶边一致时：术语行 y = 槽位 y - view 在窗内的偏移
        if self._docked_side in ("right", "left") and self._overlay is not None:
            view_offset = self.view.mapToGlobal(QPoint(0, 0)).y() - self.mapToGlobal(QPoint(0, 0)).y()
        else:
            view_offset = 0
        ordered = sorted(self._rows.items(), key=lambda kv: kv[0], reverse=True)
        heights = {seg: self._row_height(row, width) for seg, row in ordered}
        # 紧凑模式一律贴底向上排
        use_compact = policy == "compact_stream" or self._reviewing or self._docked_side == "top"
        positions: dict[int, int] = {}
        if use_compact:
            # review_scroll > 0 means scrolled up toward older rows: shift all
            # rows down so earlier lines re-enter from the top.
            y = view_h + self._review_scroll
            for seg, row in ordered:
                h = heights[seg]
                y -= h
                positions[seg] = y
                y -= ROW_GAP
        else:
            next_lower = view_h
            max_slot = max(slots_map) if slots_map else None
            fallback_y = None
            for seg, row in ordered:
                h = heights[seg]
                if seg in slots_map:
                    desired = max(0, slots_map[seg] - view_offset)
                elif seg in self._slot_history:
                    # 已滚出左侧视口的历史术语行：停在最后一次对齐的高度，
                    # 由下方碰撞解算把它挤到视口外，而不是压到新行下面。
                    desired = self._slot_history[seg] - view_offset
                else:
                    if max_slot is not None and seg > max_slot:
                        desired = fallback_y if fallback_y is not None else view_h - h
                    else:
                        desired = next_lower
                y = min(desired, next_lower - h)
                positions[seg] = y
                next_lower = y - ROW_GAP
                if desired == view_h - h:
                    fallback_y = y - ROW_GAP
            # 若最上方的当前可见对齐行被标题栏/碰撞顶出 view 顶部（y < 0），
            # 且下方仍有余量，整体温和下移避免首行被标题栏裁切。
            visible_slotted = [seg for seg, _ in ordered if seg in slots_map]
            if visible_slotted:
                top_seg = visible_slotted[-1]
                if positions[top_seg] < 0:
                    group = [seg for seg, _ in ordered if seg >= top_seg]
                    max_bottom = max(positions[s] + heights[s] for s in group)
                    slack = max(0, view_h - max_bottom)
                    if slack > 0:
                        shift = min(-positions[top_seg], slack)
                        for s in group:
                            positions[s] += shift
        anim_enabled = motion_enabled(self.cfg) and not self._reviewing
        for seg, row in ordered:
            target_y = int(positions[seg])
            geo = row.geometry()
            fresh = seg in self._fresh_rows
            if anim_enabled and not fresh and row.isVisible() and geo.y() != target_y:
                row.setGeometry(0, geo.y(), width, heights[seg])
                self._anim_rows[seg] = (geo.y(), target_y)
            else:
                self._anim_rows.pop(seg, None)
                row.setGeometry(0, target_y, width, heights[seg])
            row.show()
        self._fresh_rows.clear()
        if self._anim_rows:
            if not self._anim_timer.isActive():
                self._anim_timer.start()
        else:
            self._anim_timer.stop()

    def _step_anim(self) -> None:
        done = True
        for seg, (start, target) in list(self._anim_rows.items()):
            row = self._rows.get(seg)
            if row is None:
                self._anim_rows.pop(seg, None)
                continue
            cur = row.y()
            remaining = target - cur
            if abs(remaining) <= 1:
                row.move(0, target)
                self._anim_rows.pop(seg, None)
                continue
            done = False
            # 线性逼近 + 截断，避免越界
            step = int(remaining * 0.35) or (1 if remaining > 0 else -1)
            row.move(0, cur + step)
        if done:
            self._anim_timer.stop()

    # ------------------------------------------------------------ 显隐/回看
    def _show_if_allowed(self) -> None:
        if self.cfg.mode == "terms":
            self.hide()
            return
        if self.cfg.terms.display_mode not in ("panel", "both"):
            self.hide()
            return
        if self._overlay is not None and not self._overlay.isVisible():
            self.hide()
            return
        if (
            not self._items
            and self.cfg.terms.panel_visibility != "always"
        ):
            self.hide()
            return
        if not self.isVisible():
            self.show()
            self.dock_to_overlay()
        self.raise_()

    def _arm_auto_hide(self) -> None:
        terms = self.cfg.terms
        if terms.panel_visibility == "always" or self._hovered:
            self._hide_timer.stop()
            return
        seconds = int(terms.panel_auto_hide_s)
        if seconds <= 0:
            self._hide_timer.stop()
            return
        self._hide_timer.start(seconds * 1000)

    def _maybe_auto_hide(self) -> None:
        if self._hovered or self.cfg.terms.panel_visibility == "always":
            return
        self.hide()

    def enterEvent(self, e) -> None:
        self._hovered = True
        self._hide_timer.stop()
        super().enterEvent(e)

    def leaveEvent(self, e) -> None:
        self._hovered = False
        self._arm_auto_hide()
        super().leaveEvent(e)

    def wheelEvent(self, e) -> None:
        if not self._rows:
            return
        delta = e.angleDelta().y()
        step = 40 if delta > 0 else -40
        if delta > 0:
            history_h = sum(self._row_height(r, self.view.width()) + ROW_GAP for r in self._rows.values())
            limit = max(0, history_h - self.view.height())
            self._review_scroll = min(limit, self._review_scroll + 40)
            if self._review_scroll > 0:
                self._reviewing = True
        else:
            self._review_scroll = max(0, self._review_scroll - 40)
            if self._review_scroll <= 0:
                self._reviewing = False
        self._relayout()
        e.accept()

    def scroll_to_latest(self) -> None:
        self._review_scroll = 0
        self._reviewing = False
        self.review_badge.hide()
        self._relayout()

    def mousePressEvent(self, e) -> None:
        if e.button() == Qt.MouseButton.LeftButton and self._on_outer_edge(e.position().x()):
            self._begin_resize(e.globalPosition().x())
            e.accept()
            return
        if self._reviewing:
            self.scroll_to_latest()
            e.accept()
            return
        super().mousePressEvent(e)

    def mouseMoveEvent(self, e) -> None:
        if self._resizing:
            self._resize_to(e.globalPosition().x())
            e.accept()
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e) -> None:
        if self._resizing and e.button() == Qt.MouseButton.LeftButton:
            self._end_resize()
            e.accept()
            return
        super().mouseReleaseEvent(e)

    # ------------------------------------------------------------ 调整宽度
    def _on_outer_edge(self, x: float) -> bool:
        edge = 8
        if self._docked_side == "left":
            return float(x) <= edge
        return float(x) >= self.width() - edge

    def _begin_resize(self, global_x: float) -> None:
        self._resizing = True
        self._drag_start_x = float(global_x)
        self._drag_start_width = int(self._width)

    def _resize_to(self, global_x: float) -> None:
        delta = float(global_x) - self._drag_start_x
        if self._docked_side == "left":
            width = self._drag_start_width - delta
        else:
            width = self._drag_start_width + delta
        width = int(max(220, min(560, round(width))))
        if width == self._width:
            return
        self._width = width
        self.setFixedWidth(width)
        self.dock_to_overlay()
        self._relayout()

    def _end_resize(self) -> None:
        if not self._resizing:
            return
        self._resizing = False
        try:
            self.cfg.terms.panel_width = int(self._width)
            self.cfg.save()
        except Exception:
            pass
