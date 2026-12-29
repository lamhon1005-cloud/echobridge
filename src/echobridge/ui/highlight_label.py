"""带术语高亮的 QLabel：纯文本 + 内联 span 着色/加粗/字号，换行与高度用同一份 QTextLayout。"""

from __future__ import annotations

import math
import re
import zlib

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QFont, QFontInfo, QFontMetrics, QPalette, QTextCharFormat, QTextLayout, QTextOption
from PySide6.QtWidgets import QLabel


Span = tuple[int, int, str, bool, int, bool]


class HighlightLabel(QLabel):
    """QLabel 变体。TextFormat 固定 PlainText；没有 spans 时走父类原路径。"""

    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__(text, parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self._spans: tuple[Span, ...] = ()
        self._draw_spans: tuple[Span, ...] = ()
        self._layouts_cache: dict = {}

    # --- spans ---------------------------------------------------------
    def setText(self, text: str) -> None:  # noqa: N802
        if text == self.text():
            return
        # 文本变化后旧 spans 的下标不再可信，统一失效。
        if getattr(self, "_spans", ()) or getattr(self, "_draw_spans", ()):
            self._spans = ()
            self._draw_spans = ()
            self._layouts_cache.clear()
            self.updateGeometry()
        super().setText(text)

    def set_highlights(self, spans) -> None:
        normalized: list[Span] = []
        text_len = len(self.text())
        for sp in spans or ():
            try:
                start = int(sp[0]); length = int(sp[1])
                color = str(sp[2] or "")
                bold = bool(sp[3])
                scale = int(sp[4] or 100)
                tint = bool(sp[5])
            except (TypeError, ValueError, IndexError):
                continue
            if length <= 0 or start < 0:
                continue
            if text_len > 0:
                if start >= text_len:
                    continue
                length = min(length, text_len - start)
            normalized.append((start, length, color, bold, scale, tint))
        # 绘制保留调用方层叠顺序（尾区灰字在前、术语高亮在后），避免跨边界术语后半截被灰字覆盖；
        # highlights() 仍返回按 (start, -length) 归一化的有序元组。
        new_draw = tuple(normalized)
        new_sorted = tuple(sorted(normalized, key=lambda s: (s[0], -s[1])))
        if new_draw == self._draw_spans and new_sorted == self._spans:
            return
        self._draw_spans = new_draw
        self._spans = new_sorted
        self._layouts_cache.clear()
        self.updateGeometry()
        self.update()

    def highlights(self) -> tuple[Span, ...]:
        return self._spans

    def draw_highlights(self) -> tuple[Span, ...]:
        return self._draw_spans

    # --- layout --------------------------------------------------------
    def _char_format(self, _, color: str, bold: bool, scale: int, tint: bool) -> QTextCharFormat:
        fmt = QTextCharFormat()
        if color:
            fmt.setForeground(QColor(color))
            if tint:
                bg = QColor(color)
                bg.setAlpha(58)
                fmt.setBackground(bg)
        fmt.setFontWeight(QFont.Weight.Bold if bold else QFont.Weight.Normal)
        if scale and scale != 100:
            font = QFont(self.font())
            base_px = QFontInfo(self.font()).pixelSize()
            if base_px <= 0:
                # offscreen / 未加载字体时 QFontInfo.pixelSize() 返回 -1；
                # 退回 pointSize 换算或字体行高，否则 130% 会被 max(1, -1.3) 压成 1px。
                pt = font.pointSizeF()
                if pt > 0:
                    from PySide6.QtGui import QGuiApplication

                    dpi = 96.0
                    try:
                        screen = QGuiApplication.primaryScreen()
                        if screen is not None:
                            dpi = float(screen.logicalDotsPerInch())
                    except Exception:
                        pass
                    base_px = max(1, int(round(pt * dpi / 72.0)))
                else:
                    base_px = max(1, int(QFontMetrics(font).height()))
            px = max(1, int(round(base_px * scale / 100.0)))
            if px > 0:
                font.setPixelSize(px)
            font.setBold(bool(bold))
            fmt.setFont(font)
        return fmt

    def _pad(self) -> tuple[int, int]:
        m = max(0, int(self.margin()))
        return m, m

    def _available_width(self, width: int) -> int:
        ml, mr = self._pad()
        return max(1, int(width) - ml - mr)

    def _build_layouts(self, width: int):
        text = self.text()
        available = self._available_width(width)
        font = QFont(self.font())
        align = self.alignment()
        key = (available, font.key(), text, int(align), self._draw_spans)
        cached = self._layouts_cache.get(key)
        if cached is not None:
            return cached

        spans = self._draw_spans
        opt = QTextOption()
        opt.setWrapMode(QTextOption.WrapMode.WordWrap)
        layouts = []
        y = 0.0
        base = 0
        parts = text.split("\n")
        for part_index, part in enumerate(parts):
            layout = QTextLayout(part, font)
            layout.setTextOption(opt)
            # spans 映射到本物理行
            ranges = []
            for start, length, color, bold, scale, tint in spans:
                a = max(start, base)
                b = min(start + length, base + len(part))
                if b <= a:
                    continue
                fr = QTextLayout.FormatRange()
                fr.start = a - base
                fr.length = b - a
                fr.format = self._char_format(color, color, bold, scale, tint)
                ranges.append(fr)
            if ranges:
                layout.setFormats(ranges)
            layout.beginLayout()
            height_sum = 0.0
            lines = []
            while True:
                line = layout.createLine()
                if not line.isValid():
                    break
                line.setLineWidth(available)
                lh = line.height()
                lx = 0.0
                if align & Qt.AlignmentFlag.AlignHCenter:
                    lx = max(0.0, (available - line.naturalTextWidth()) / 2.0)
                elif align & Qt.AlignmentFlag.AlignRight:
                    lx = max(0.0, available - line.naturalTextWidth())
                line.setPosition(QPointF(lx, height_sum))
                height_sum += lh
                lines.append(line)
            layout.endLayout()
            if not lines:
                height_sum = QFontMetrics(font).height()
            layouts.append((layout, height_sum))
            y += height_sum
            base += len(part) + 1
        total = y
        if len(self._layouts_cache) >= 16:
            self._layouts_cache.pop(next(iter(self._layouts_cache)))
        self._layouts_cache[key] = (layouts, total)
        return layouts, total

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        if not self._spans:
            return super().heightForWidth(width)
        _, total = self._build_layouts(width)
        mt, mb = self._pad()
        return math.ceil(total) + mt + mb

    def sizeHint(self):  # noqa: N802
        if not self._spans:
            return super().sizeHint()
        from PySide6.QtCore import QSize

        w = self.width() if self.width() > 0 else 0
        if w <= 0:
            w = max(1, self.fontMetrics().horizontalAdvance(self.text()))
        return QSize(w, self.heightForWidth(w))

    def paintEvent(self, event):  # noqa: N802
        if not self._spans:
            super().paintEvent(event)
            return
        from PySide6.QtGui import QPainter

        painter = QPainter(self)
        painter.setPen(self.palette().color(QPalette.ColorRole.WindowText))
        ml, mt = self._pad()
        layouts, _ = self._build_layouts(self.width())
        y = float(mt)
        for layout, h in layouts:
            layout.draw(painter, QPointF(ml, y))
            y += h
        painter.end()


_CJK_RE = re.compile(r"[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff]")
_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def _surface_pattern(surface: str) -> re.Pattern[str] | None:
    text = (surface or "").strip()
    if not text:
        return None
    tokens = [tok for tok in re.split(r"\s+", text) if tok]
    parts: list[str] = []
    for token in tokens:
        if _CJK_RE.search(token):
            parts.append(r"\n?".join(re.escape(ch) for ch in token))
        else:
            parts.append(re.escape(token))
    if not parts:
        return None
    body = r"\s+".join(parts)
    if re.match(r"[A-Za-z0-9]", text[0]):
        body = r"(?<![A-Za-z0-9])" + body
    if re.match(r"[A-Za-z0-9]", text[-1]):
        body = body + r"(?![A-Za-z0-9])"
    try:
        return re.compile(body, re.IGNORECASE)
    except re.error:
        return None


def _term_color(item: dict, terms) -> str:
    default = getattr(terms, "highlight_color", "#FF6B6B") or "#FF6B6B"
    if not _HEX_RE.match(str(default)):
        default = "#FF6B6B"
    if str(getattr(terms, "color_mode", "single") or "single") not in ("paired", "palette"):
        return default
    palette = [c for c in (getattr(terms, "paired_palette", None) or []) if _HEX_RE.match(str(c))]
    if not palette:
        return default
    key = str(item.get("key") or item.get("source") or item.get("target") or "")
    return palette[zlib.crc32(key.encode("utf-8")) % len(palette)]


def spans_for_text(text: str, items, role: str, terms) -> tuple[Span, ...]:
    """把术语条目按匹配面画到一段展示文本上。

    ``role`` 是 ``"src"`` / ``"dst"``；``terms`` 是 TermsConfig。重叠时最长匹配优先。
    """
    if not text:
        return ()
    scope = str(getattr(terms, "inline_scope", "both") or "both")
    if role == "src" and scope in ("target", "dst", "dst_only"):
        return ()
    if role == "dst" and scope in ("source", "src", "src_only"):
        return ()
    bold = bool(getattr(terms, "highlight_bold", True))
    try:
        scale = max(90, min(140, int(getattr(terms, "inline_font_scale", 100))))
    except (TypeError, ValueError):
        scale = 100
    tint = bool(getattr(terms, "inline_bg_tint", False))
    candidates: list[tuple[int, int, dict]] = []
    seen: set[str] = set()
    for item in items or ():
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or item.get("source") or "")
        if key and key in seen:
            continue
        if role == "src":
            surfaces = item.get("src_surfaces") or [item.get("source", "")]
        else:
            surfaces = item.get("dst_surfaces") or [item.get("target", ""), item.get("source", "")]
        for surface in surfaces:
            if not isinstance(surface, str) or not surface.strip():
                continue
            pat = _surface_pattern(surface)
            if pat is None:
                continue
            for m in pat.finditer(text):
                if m.end() > m.start():
                    candidates.append((m.start(), m.end(), item))
        if key:
            seen.add(key)
    if not candidates:
        return ()
    candidates.sort(key=lambda c: (-(c[1] - c[0]), c[0]))
    occupied = bytearray(len(text))
    chosen: list[Span] = []
    for start, end, item in candidates:
        if any(occupied[start:end]):
            continue
        occupied[start:end] = b"\x01" * (end - start)
        chosen.append(
            (start, end - start, _term_color(item, terms), bold, scale, tint)
        )
    chosen.sort(key=lambda sp: sp[0])
    return tuple(chosen)
