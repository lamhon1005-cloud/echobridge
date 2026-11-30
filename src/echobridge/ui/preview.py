"""设置页里的字幕条实时预览。"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QSizePolicy, QSpacerItem, QVBoxLayout, QWidget

from .overlay import overlay_font_sizes, preferred_height, row_gap


class SubtitlePreview(QWidget):
    """一块深色字幕条样品。"""

    SAMPLE_SRC = "接下来讨论下个月的重点。"
    SAMPLE_DST = "Next, let's discuss next month's priorities."
    PAD_X = 18
    PAD_TOP = 12
    PAD_BOTTOM = 14

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._width = 1080
        self._alpha = 0.92
        self._show_src = True
        self._height = 0
        self._asr_only = False
        self._source_scale = 100
        self._font_scale = 100
        self._rows = 0
        self._row_gap = 0
        self._resizing = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 4, 0, 2)
        outer.setSpacing(6)

        self.bar = QFrame()
        self.bar.setObjectName("ovPreview")
        inner = QVBoxLayout(self.bar)
        inner.setContentsMargins(self.PAD_X, self.PAD_TOP, self.PAD_X, self.PAD_BOTTOM)
        self.src = QLabel(self.SAMPLE_SRC)
        self.dst = QLabel(self.SAMPLE_DST)
        self._pairs = (
            (QLabel("安全检查已经完成。"), QLabel("The safety inspection is complete.")),
            (self.src, self.dst),
        )
        inner.addStretch(1)
        self._pair_layouts = []
        self._pair_gap = QSpacerItem(0, 0, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        for index, pair in enumerate(self._pairs):
            if index:
                inner.addSpacerItem(self._pair_gap)
            group = QVBoxLayout()
            group.setContentsMargins(0, 0, 0, 0)
            for lab in pair:
                lab.setWordWrap(True)
                lab.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignAbsolute)
                group.addWidget(lab)
            inner.addLayout(group)
            self._pair_layouts.append(group)
        inner.addStretch(1)
        inner.setSpacing(0)

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addStretch(1)
        row.addWidget(self.bar)
        row.addStretch(1)
        outer.addLayout(row)

        self.hint = QLabel("")
        self.hint.setObjectName("sub")
        self.hint.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        self.hint.setWordWrap(True)
        outer.addWidget(self.hint)

        self.refresh(self._width, self._height, self._alpha, self._show_src, asr_only=self._asr_only, font_scale=self._font_scale, source_scale=self._source_scale, rows=self._rows, row_gap_px=self._row_gap)

    # ------------------------------------------------------------------ 刷新
    def refresh(
        self, width_px: int, height_px: int, alpha: float, show_src: bool, *, asr_only: bool = False, font_scale: int = 100,
        source_scale: int = 100, rows: int = 0, row_gap_px: int = 0,
    ) -> None:
        self._width = max(320, int(width_px))
        self._alpha = max(0.05, min(1.0, float(alpha)))
        self._show_src = bool(show_src)
        self._height = int(height_px)
        self._asr_only = asr_only
        self._source_scale = source_scale
        self._font_scale = font_scale
        self._rows = max(0, int(rows or 0))
        self._row_gap = max(0, int(row_gap_px or 0))
        height = preferred_height(self._width, self._height)
        base_src, font = overlay_font_sizes(self._width, height, source_scale, font_scale, asr_only)

        avail = max(280, self.width() - 4)
        bar_w = min(avail, self._width)
        scale = bar_w / self._width if self._width else 1.0
        f = max(8, round(font * scale))
        s = max(8, round(base_src * scale))
        pad_x = max(8, round(self.PAD_X * scale))
        pad_top = max(6, round(self.PAD_TOP * scale))
        pad_bottom = max(7, round(self.PAD_BOTTOM * scale))
        radius = max(6, round(14 * scale))

        self.bar.setStyleSheet(
            f"QFrame#ovPreview {{ background: rgba(14,18,26,{self._alpha:.2f});"
            f" border: 1px solid rgba(255,255,255,0.10); border-radius: {radius}px; }}"
        )
        lay = self.bar.layout()
        if lay is not None:
            lay.setContentsMargins(pad_x, pad_top, pad_x, pad_bottom)
            self._pair_gap.changeSize(0, round(row_gap(font, self._row_gap) * scale),
                                      QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        # 字号必须落在 QFont 上：QSS 的 font-size 不进 QFont，
        # heightForWidth() 会按默认字号分行，高度算不准（悬浮窗踩过一模一样的坑）
        f_dst = QFont(self.dst.font())
        f_dst.setPixelSize(f)
        f_dst.setBold(True)
        f_src = QFont(self.src.font())
        f_src.setPixelSize(s)
        f_src.setBold(False)
        for index, ((src, dst), group) in enumerate(zip(self._pairs, self._pair_layouts)):
            group.setSpacing(max(2, round(f * 0.16)))
            src.setFont(f_src)
            dst.setFont(f_dst)
            src.setStyleSheet("color:#aeb9c9;")
            dst.setStyleSheet("color:#ffffff;")
            # 段数设成 1 时只留最新一段：预览要和字幕条一致，
            # 否则用户改完数字回到屏幕上发现"少了一句"。
            hidden = index == 0 and self._rows == 1
            src.setVisible((self._show_src or asr_only) and not hidden)
            dst.setVisible(not asr_only and not hidden)

        bar_h = max(40, round(height * scale))
        self.bar.setFixedSize(bar_w, bar_h)
        self.hint.setText(f"实际尺寸 {self._width} × {height} px")
        self.setFixedHeight(bar_h + self.hint.sizeHint().height() + 12)

    def resizeEvent(self, e) -> None:  # noqa: N802 (Qt 命名)
        super().resizeEvent(e)
        if self._resizing:
            return
        # 窗口一变宽，等比缩放的基准就变了，重新画一遍
        self._resizing = True
        try:
            self.refresh(self._width, self._height, self._alpha, self._show_src, asr_only=self._asr_only, font_scale=self._font_scale, source_scale=self._source_scale, rows=self._rows, row_gap_px=self._row_gap)
        finally:
            self._resizing = False
