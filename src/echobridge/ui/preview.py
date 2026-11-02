"""设置页里的字幕条实时预览。

和悬浮字幕用同一组参数（字号 / 宽度 / 不透明度 / 原文开关），
按预览区可用宽度等比缩小——所以"字在条里占多大"是真的，
只是整体按比例缩了。改一个数字立刻能看到差别，不用跑到屏幕上试。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QVBoxLayout, QWidget


class SubtitlePreview(QWidget):
    """一块深色字幕条样品。"""

    SAMPLE_SRC = "各位同事，今天上午我们讨论三件事：安全检查结果、整改完成率、下月重点。"
    SAMPLE_DST = (
        "Good morning. Three things today: inspection results, "
        "rectification completion rate, and priorities for next month."
    )
    PAD_X = 18
    PAD_TOP = 12
    PAD_BOTTOM = 14

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._font = 30
        self._width = 1080
        self._alpha = 0.92
        self._show_src = True
        self._src_px = 0
        self._resizing = False

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 4, 0, 2)
        outer.setSpacing(6)

        self.bar = QFrame()
        self.bar.setObjectName("ovPreview")
        inner = QVBoxLayout(self.bar)
        inner.setContentsMargins(self.PAD_X, self.PAD_TOP, self.PAD_X, self.PAD_BOTTOM)
        inner.setSpacing(3)
        self.src = QLabel(self.SAMPLE_SRC)
        self.src.setWordWrap(True)
        self.dst = QLabel(self.SAMPLE_DST)
        self.dst.setWordWrap(True)
        for lab in (self.src, self.dst):
            # 和真实字幕条一致：顶对齐，超长时裁句尾而不是上下各裁一半
            lab.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        inner.addWidget(self.src)
        inner.addWidget(self.dst)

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

        self.refresh(self._font, self._width, self._alpha, self._show_src, self._src_px)

    # ------------------------------------------------------------------ 刷新
    def refresh(
        self, font_px: int, width_px: int, alpha: float, show_src: bool, src_px: int = 0
    ) -> None:
        self._font = int(font_px)
        self._width = max(320, int(width_px))
        self._alpha = max(0.05, min(1.0, float(alpha)))
        self._show_src = bool(show_src)
        self._src_px = int(src_px or 0)

        avail = max(280, self.width() - 4)
        bar_w = min(avail, self._width)
        scale = bar_w / self._width if self._width else 1.0
        f = max(10, round(self._font * scale))
        base_src = self._src_px if self._src_px > 0 else self._font * 0.70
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
        # 字号必须落在 QFont 上：QSS 的 font-size 不进 QFont，
        # heightForWidth() 会按默认字号分行，高度算不准（悬浮窗踩过一模一样的坑）
        f_dst = QFont(self.dst.font())
        f_dst.setPixelSize(f)
        f_dst.setBold(True)
        self.dst.setFont(f_dst)
        f_src = QFont(self.src.font())
        f_src.setPixelSize(s)
        f_src.setBold(False)
        self.src.setFont(f_src)
        self.src.setStyleSheet("color:#aeb9c9;")
        self.dst.setStyleSheet("color:#ffffff;")
        self.src.setVisible(self._show_src)

        inner_w = max(40, bar_w - pad_x * 2)
        h_src = self.src.heightForWidth(inner_w) if self._show_src else 0
        h_dst = self.dst.heightForWidth(inner_w)
        # 高度上限按"4 行译文 + 2 行原文"算，和真实字幕条超限裁句尾的行为一致
        cap = pad_top + pad_bottom + int(f * 1.45 * 4) + (int(s * 1.45 * 2) if self._show_src else 0)
        need = pad_top + pad_bottom + h_src + (3 if self._show_src else 0) + h_dst
        bar_h = max(pad_top + pad_bottom + f, min(need, cap))
        self.bar.setFixedSize(bar_w, bar_h)

        pct = f"（预览缩放 {scale:.0%}）" if scale < 0.999 else "（1:1 实际大小）"
        self.hint.setText(
            f"实际 {self._width}px 宽 · {self._font}px 字 · {int(self._alpha * 100)}% 不透明 {pct}"
        )
        self.setFixedHeight(bar_h + self.hint.sizeHint().height() + 12)

    def resizeEvent(self, e) -> None:  # noqa: N802 (Qt 命名)
        super().resizeEvent(e)
        if self._resizing:
            return
        # 窗口一变宽，等比缩放的基准就变了，重新画一遍
        self._resizing = True
        try:
            self.refresh(self._font, self._width, self._alpha, self._show_src, self._src_px)
        finally:
            self._resizing = False
