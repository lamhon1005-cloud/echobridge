"""悬浮字幕条并排保留时间相邻的两组原文和译文，向上滚动。"""

from __future__ import annotations

import os
from math import ceil
from time import monotonic

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QPoint,
    QRect,
    QRectF,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QPainter,
)
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QMenu,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..capabilities import (
    LANG_NAME, LANG_SHORT, can_interp, can_reverse_direction, default_lang, langs_of,
    uses_caption_en_audit, uses_caption_zh_audit, uses_direct_turn_interp, uses_gemini_zh_audit,
    uses_google_zh_audit, uses_live_caption_units,
    uses_qwen_zh_audit, uses_reading_first_mai_zh, uses_spoken_reading_groups,
)
from ..config import AppConfig, UiConfig
from ..events import Event
from ..subtitle import caption_unit_sentences, extends, is_prefix_version, live_caption_units, open_tail
from .caption import (
    SpokenCaptions,
    CaptionPart, DraftHandoff, PairedCaptions, RowCaption, LocalMtPreviews, caption_target,
    chunk_committed_lengths, display_safe_text, keep_interrupted_caption,
    exact_caption_targets, final_caption_layout, local_caption_groups, short_caption, store_caption, translation_fits,
    uses_local_mt,
)
from .event_order import RowOrderGuard, make_event_decision, meta_int
from .highlight_label import HighlightLabel, spans_for_text
from .icon_library import ui_icon
from .motion import MOTION_MS
from .motion import enabled as motion_enabled
from .textflow import (
    AzureSentenceEvidence, align_sentences, azure_sentence_pairs, display_units, split_sentences, wrap_lines,
)
from .theme import overlay_qss

# 旧版裁切回归探针使用的开关。
FIT_CLIP_FIX = os.environ.get("EB_UI_FIT_CLIP", "1") != "0"

REF_WIDTH = 1200
REF_HEIGHT = 180
BASE_FONT_PX = 31
MIN_FONT_PX = 9
MIN_HEIGHT = 80
PAD_MIN = 8
SHORT_TAIL_WAIT_MS = 1000
OPEN_TAIL_WAIT_MS = 1500
HISTORY_WAIT_MS = 1400
HISTORY_READ_MS = 900
#: 自动段数的上限。再高就说明窗口已经很高，再多也没人一眼看得过来。
MAX_AUTO_ROWS = 6
#: 内存里至少保留几段，供「拉高窗口」时多显示；不够就变不出旧句子。
ROWS_KEEP = 6
#: 滚轮回看时内存里最多留几段。错过一句要能往回翻——留太少滚两下就到底了。
#: 只影响内存里的行数（隐藏着），不影响屏幕上显示几段。
SCROLLBACK_SEGMENTS = 200
#: 滚轮一格的角度增量（Qt 标准值）。触控板给的是小增量，攒够一格再翻一句。
WHEEL_STEP = 120
#: 工具栏按钮统一高度：不统一时「开始」比另外几个矮 4px，一排看着是歪的。
TOOLBAR_BTN_H = 24
#: 右侧滚动指示条的交互热区宽度（像素）；视觉条居中绘成 4–6px 细胶囊。
SCROLLBAR_W = 10


class _OverlayScrollBar(QWidget):
    """悬浮字幕右侧的垂直滚动位置条：指示当前在历史中的位置，并支持点击/拖动跳转。"""

    ratioRequested = Signal(float)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._total = 0
        self._first = 0
        self._last = 0
        self._reviewing = False
        self._hovered = False
        self._dragging = False
        self._drag_offset = 0.0
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("滚动位置指示条：拖动或点击可跳转历史位置")

    def set_state(self, total: int, first: int, last: int, reviewing: bool) -> None:
        state = (int(total), int(first), int(last), bool(reviewing))
        if state == (self._total, self._first, self._last, self._reviewing):
            return
        self._total, self._first, self._last, self._reviewing = state
        self.update()

    def thumb_span(self) -> tuple[float, float]:
        """返回滑块 (top_y, height)，相对本控件坐标。"""
        h = max(0, self.height())
        if h <= 0 or self._total <= 0:
            return 0.0, 0.0
        span = max(1, self._last - self._first + 1)
        min_thumb = min(h, max(16, min(28, h // 4)))
        thumb_h = max(float(min_thumb), min(float(h), h * span / self._total))
        travel = max(0.0, h - thumb_h)
        if self._last >= self._total - 1 or self._total <= span:
            ratio = 1.0
        else:
            ratio = max(0.0, min(1.0, self._first / max(1, self._total - span)))
        return travel * ratio, thumb_h

    def _emit_for_y(self, y: float, *, offset: float | None = None) -> None:
        h = self.height()
        _, thumb_h = self.thumb_span()
        travel = h - thumb_h
        if travel <= 0:
            self.ratioRequested.emit(1.0)
            return
        top = (y - thumb_h / 2.0) if offset is None else (y - offset)
        ratio = max(0.0, min(1.0, top / travel))
        self.ratioRequested.emit(ratio)

    def enterEvent(self, e) -> None:  # noqa: N802 (Qt 命名)
        self._hovered = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e) -> None:  # noqa: N802 (Qt 命名)
        self._hovered = False
        self.update()
        super().leaveEvent(e)

    def mousePressEvent(self, e) -> None:  # noqa: N802 (Qt 命名)
        if e.button() != Qt.MouseButton.LeftButton:
            return
        y = e.position().y()
        thumb_y, thumb_h = self.thumb_span()
        self._dragging = True
        if thumb_y <= y <= thumb_y + thumb_h:
            self._drag_offset = y - thumb_y
        else:
            self._drag_offset = thumb_h / 2.0
            self._emit_for_y(y, offset=self._drag_offset)
        self.update()
        e.accept()

    def mouseMoveEvent(self, e) -> None:  # noqa: N802 (Qt 命名)
        if self._dragging and (e.buttons() & Qt.MouseButton.LeftButton):
            self._emit_for_y(e.position().y(), offset=self._drag_offset)
            e.accept()
            return
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e) -> None:  # noqa: N802 (Qt 命名)
        if self._dragging and e.button() == Qt.MouseButton.LeftButton:
            self._dragging = False
            self.update()
            e.accept()
            return
        super().mouseReleaseEvent(e)

    def paintEvent(self, _e) -> None:  # noqa: N802 (Qt 命名)
        if self._total <= 0 or self.height() <= 0 or self.width() <= 0:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setPen(Qt.PenStyle.NoPen)
        active = self._hovered or self._dragging
        bar_w = 6.0 if active else 4.0
        x = (self.width() - bar_w) / 2.0
        radius = bar_w / 2.0
        track_alpha = 42 if (active or self._reviewing) else 22
        p.setBrush(QColor(255, 255, 255, track_alpha))
        p.drawRoundedRect(QRectF(x, 0.0, bar_w, float(self.height())), radius, radius)

        thumb_y, thumb_h = self.thumb_span()
        if thumb_h > 0:
            if self._reviewing:
                color = QColor(246, 178, 74, 245) if active else QColor(232, 156, 50, 225)
            else:
                color = QColor(255, 255, 255, 175) if active else QColor(255, 255, 255, 95)
            p.setBrush(color)
            p.drawRoundedRect(QRectF(x, thumb_y, bar_w, thumb_h), radius, radius)


def overlay_font_px(width: int, height: int, scale: int = 100) -> int:
    base = max(12, min(96, round(BASE_FONT_PX * min(width / REF_WIDTH, height / REF_HEIGHT))))
    return max(MIN_FONT_PX, round(base * max(50, min(200, scale)) / 100))


def overlay_font_sizes(width: int, height: int, source_scale: int, target_scale: int,
                       asr_only: bool) -> tuple[int, int]:
    source = overlay_font_px(width, height, source_scale)
    if asr_only:
        return source, source
    return max(8, int(source * 0.70)), overlay_font_px(width, height, target_scale)


def preferred_height(width: int, height: int) -> int:
    return max(MIN_HEIGHT, height or round(REF_HEIGHT * width / REF_WIDTH))


def sentence_gap(font_px: int) -> int:
    return max(6, min(28, round(font_px * 0.55)))


def row_gap(font_px: int, fixed: int = 0) -> int:
    """段与段之间的距离。`fixed` > 0 时用用户设的像素值，0 = 跟随字号。

    只作用在「一段原文译文」与「下一段」之间；段内原文/译文之间的间距
    仍由 `SubtitleRow` 按字号算，两者分开调，互不影响。
    """
    if fixed and fixed > 0:
        return max(0, min(160, int(fixed)))
    return sentence_gap(font_px)


def lang_text(code: str) -> str:
    """语言短名：按钮上只放一个汉字，塞得进窄条。"""
    code = (code or "").strip()
    return LANG_SHORT.get(code) or LANG_NAME.get(code) or (code or "—")[:2]


def auto_rows(avail: int, font_px: int, gap: int) -> int:
    """按可用高度算能放几段（一段 = 一行原文 + 一行译文）。

    这里计算候选段数上限，实际显示数量按设定字号逐段量高。

    系数 2.0 是按实际版式标出来的：1200×180（出厂参考尺寸）在 28px 字下
    正好放两段——和改版前「上一句 + 当前句」的观感一致；再高就多一段。
    """
    unit = max(1, round(font_px * 2.0))
    return max(1, min(MAX_AUTO_ROWS, (max(1, avail) + gap) // (unit + gap)))


class SubtitleRow(QWidget):
    #: 已锁亮字之后、尚未定稿的灰字尾区颜色
    _DST_TAIL_COLOR = "#9FB0C8"

    def __init__(self, width: int, font_px: int = 30, seg_id: int = 0) -> None:
        super().__init__()
        self.seg_id = seg_id
        self.group_key: tuple[int, int, int] | None = None
        self.caption = ("", False, "", False)
        #: 本块正文在整行已锁亮字中的偏移（None = 未提供/对不上，走旧样式）
        self.target_committed: int | None = None
        self._dst_committed_len: int | None = None
        self._dst_is_draft: bool = False
        self._mt_error_state: str = ""
        self._term_spans: tuple = ()
        self.elided_height: int | None = None
        self.translation_shown_at: float | None = None
        self.final_painted_at: float | None = None
        self.compact_height: int | None = None
        #: 上一次算高度时的（宽度, 原文, 译文, 字号）。内容没变就不再重排——
        #: 无条件 setFixedHeight 会让整条字幕条抖（"字词上下跳"的一半原因）。
        self._fit_key: tuple | None = None
        self._font_key: tuple = ()
        self._render_key: tuple | None = None
        #: 窗口缩放后没重排（隐藏行不参与屏幕绘制，滚回来看时再排一次）。
        self.stale = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 4, 0, 4)
        self.src = HighlightLabel("")
        self.src.setObjectName("src")
        self.src.setWordWrap(True)
        self.src.setFixedWidth(width)
        self.dst = HighlightLabel("")
        self.dst.setObjectName("dst")
        self.dst.setWordWrap(True)
        self.dst.setFixedWidth(width)
        # 顶部对齐是硬要求：QLabel 默认垂直居中，一旦文本比可用高度高，
        # 上下会一起被裁，观众看到的是"中间几个字"甚至整块空白。
        # 顶对齐后即使被裁，也是裁掉句尾，句子开头始终在。
        for lab in (self.src, self.dst):
            lab.setTextFormat(Qt.TextFormat.PlainText)
            lab.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignAbsolute)
        self.apply_font(font_px)
        self.src.hide()
        lay.addWidget(self.src)
        lay.addWidget(self.dst)
        self.line = QFrame()
        self.line.setFixedHeight(1)
        self.line.hide()
        self.line.setStyleSheet("background:rgba(255,255,255,0.10);")
        lay.addWidget(self.line)

    def set_divider(self, on: bool) -> None:
        """最后一块不画分隔线：否则字幕条底部多一条横线，像没画完。"""
        self.line.setVisible(on)

    def fit_height(self, width: int) -> int:
        """按当前宽度把每个标签的高度钉死，返回整行需要的高度。

        QLabel 开了 wordWrap 之后 sizeHint 会低估——实测两行字只报一行的高度，
        行高不够时第二行会被直接从下面裁掉（观众看到的就是"话说一半没了"）。
        这里直接用 heightForWidth 的结果，别信 sizeHint。

        **内容没变就直接返回**：中间结果每 120ms 刷一次，无条件 `setFixedHeight`
        会让整条字幕条反复重排，屏幕上就是"字词上下跳"（明明这句话没长）。
        """
        source_on, target_on, divider_on = (
            not self.src.isHidden(), not self.dst.isHidden(), not self.line.isHidden(),
        )
        key = (
            int(width), self.src.text(), self.dst.text(), source_on, target_on, divider_on,
            self._font_key, self.src.highlights(), self.dst.highlights(),
        )
        if self._fit_key == key:
            return self.height()
        self._fit_key = key
        # 先松开上一次钉死的高度：`setFixedHeight()` 会把 QLabel 的
        # `heightForWidth()` 下限也钉住，译文变短时量到的还是旧高度，
        # 窗口就永远缩不回去（迟到译文/下一句会被一条空白窗口顶着）。
        for lab in (self.src, self.dst):
            lab.setMinimumHeight(0)
            lab.setMaximumHeight(16777215)
        layout = self.layout()
        margins = layout.contentsMargins()
        total = margins.top() + margins.bottom() + int(divider_on)
        for lab, visible in ((self.src, source_on), (self.dst, target_on)):
            if visible:
                lab.setFixedHeight(max(1, lab.heightForWidth(width)))
                total += lab.height()
        total += max(0, source_on + target_on + divider_on - 1) * layout.spacing()
        if self.height() != total:
            self.setFixedHeight(total)
        return total

    def target_offset(self) -> int:
        layout = self.layout()
        return layout.contentsMargins().top() + (
            0 if self.src.isHidden() else self.src.height() + layout.spacing()
        )

    def apply_font(self, font_px: int, src_px: int | None = None, dst_bold: bool = False,
                   src_bold: bool = False) -> None:
        """字号直接写到 QFont，供 heightForWidth() 量行高。"""
        key = (font_px, src_px, bool(dst_bold), bool(src_bold))
        if self._font_key == key:
            return
        f = QFont(self.dst.font())
        f.setPixelSize(font_px)
        f.setBold(bool(dst_bold))
        self.dst.setFont(f)
        g = QFont(self.src.font())
        g.setPixelSize(src_px if src_px else max(8, int(font_px * 0.70)))
        g.setBold(bool(src_bold))
        self.src.setFont(g)
        self.layout().setSpacing(max(3, min(12, round(font_px * 0.16))))
        self._font_key = key
        self._fit_key = None        # 字号变了，高度必须重算

    def set_source(self, text: str, draft: bool = False, visible: bool = True) -> None:
        # 文本始终存着：关掉"显示原文"只是隐藏，重新打开时不用等下一句才回来
        if self.src.text() != text:
            self.src.setText(text)
        vis = visible and bool(text)
        if self.src.isVisible() != vis:
            self.src.setVisible(vis)
        # 占位（云端真 final 还没回来）压暗一档：随后会被原文改写，
        # 用同样亮度会让人误以为已经定稿了
        name = "srcDraft" if draft else "src"
        if self.src.objectName() != name:
            self.src.setObjectName(name)
            self.src.style().unpolish(self.src)
            self.src.style().polish(self.src)

    def set_source_visible(self, on: bool) -> None:
        self.src.setVisible(on and bool(self.src.text()))

    def paint_span_state(self) -> dict:
        """返回本块精确的亮灰区间与终稿样式态（绝不把亮前缀+灰尾或报错行误算为整行终稿）。"""
        txt = self.dst.text()
        n = len(txt)
        if n == 0 or self.dst.objectName() == "dstDraft":
            bright = 0
        elif self._dst_committed_len is not None:
            bright = max(0, min(n, int(self._dst_committed_len)))
        else:
            bright = n
        gray = max(0, n - bright)
        is_final_style = bool(
            n > 0
            and not self._dst_is_draft
            and not self._mt_error_state
            and self.dst.objectName() == "dst"
            and gray == 0
        )
        return {
            "text": txt,
            "bright_len": bright,
            "gray_len": gray,
            "committed_len": int(self._dst_committed_len) if self._dst_committed_len is not None else (n if not self._dst_is_draft else 0),
            "is_draft": bool(self._dst_is_draft),
            "error_state": self._mt_error_state,
            "is_final_style": is_final_style,
        }

    def set_target(
        self, text: str, draft: bool = False, *, committed_len: int | None = None, error_state: str = ""
    ) -> None:
        if committed_len is None:
            clen = None
            name = "dstDraft" if (draft or error_state) else "dst"
        else:
            try:
                clen = max(0, min(len(text), int(committed_len)))
            except (TypeError, ValueError):
                clen = 0
            if clen <= 0:
                name = "dstDraft"
            else:
                name = "dst"
        vis = bool(text)
        if (
            self.dst.text() == text
            and self.dst.objectName() == name
            and self._dst_committed_len == clen
            and self._dst_is_draft == bool(draft)
            and self._mt_error_state == str(error_state or "")
            and self.dst.isVisible() == vis
        ):
            return
        if self.dst.text() != text:
            self.dst.setText(text)
        if self.dst.isVisible() != vis:
            self.dst.setVisible(vis)
        self._dst_committed_len = clen
        self._dst_is_draft = bool(draft)
        self._mt_error_state = str(error_state or "")
        if self.dst.objectName() != name:
            self.dst.setObjectName(name)
            self.dst.style().unpolish(self.dst)
            self.dst.style().polish(self.dst)
        self._apply_dst_highlights()
        self.dst.update()

    def set_dst_term_spans(self, spans) -> None:
        """更新当前行的术语高亮 spans，并与亮字锁定后的灰字尾区合并重绘。"""
        self._term_spans = tuple(spans or ())
        self._apply_dst_highlights()

    def _apply_dst_highlights(self) -> None:
        text = self.dst.text()
        merged: list[tuple[int, int, str, bool, int, bool]] = []
        clen = self._dst_committed_len
        if clen is not None and 0 < clen < len(text):
            # 尾区灰字在前、术语高亮在后：setFormats 后者覆盖前者，灰字上的术语仍清晰。
            merged.append((clen, len(text) - clen, self._DST_TAIL_COLOR, False, 100, False))
        merged.extend(self._term_spans)
        self.dst.set_highlights(tuple(merged))


class Overlay(QWidget):
    backRequested = Signal()   # 「回主界面」：把主窗口叫回来
    runToggled = Signal()      # 「开始 / 暂停」：字幕条上直接控制同传
    modeToggled = Signal()     # 「同传 / 识别」：不起主界面就换工作模式
    modeSelected = Signal(str)
    langSwapRequested = Signal()   # 「中 → 英」：互换语向
    settingsRequested = Signal()   # 「设置」：打开设置窗口
    termDisplayRequested = Signal()
    termsDisplayModeChanged = Signal(str)
    #: [(seg_id, y_top_in_overlay, height)]，按屏幕从上到下排列
    rowLayoutUpdated = Signal(list)
    clickThroughChanged = Signal(bool)
    opacityChanged = Signal(float)

    def __init__(self, cfg: AppConfig) -> None:
        super().__init__()
        self.cfg = cfg
        self._read_ui()
        self._blocks: dict[int, list[SubtitleRow]] = {}
        self._flat: list[SubtitleRow] = []          # 全部块，按屏幕顺序
        #: 迟到旧原文/旧译文的拦截台账（与主面板共用同一份判据）
        self._order = RowOrderGuard()
        self._src_raw: dict[int, tuple[str, bool]] = {}
        self._spoken = SpokenCaptions(enabled=uses_spoken_reading_groups(self.cfg))
        self._dst_raw: dict[int, tuple[str, bool]] = {}
        #: 已锁亮字的字符数（亮字锁 + 灰字尾两区渲染；缺省即旧版整串样式）
        self._dst_committed: dict[int, int] = {}
        self._row_mt_error: dict[int, tuple[str, int | None]] = {}
        self._row_mt_error_reason: dict[int, str] = {}
        self._last_event_decision: dict = make_event_decision(accepted=False, reject_reason="", run=None, row_id=0)
        self._row_last_decision: dict[int, dict] = {}
        self._render_stats: dict[str, int] = {
            "render_calls": 0,
            "render_skips": 0,
            "wrap_hits": 0,
            "wrap_misses": 0,
            "measure_hits": 0,
            "measure_misses": 0,
        }
        self._dst_source: dict[int, str] = {}
        self._azure_evidence: dict[int, AzureSentenceEvidence] = {}
        self._dst_parts: dict[int, dict[int, CaptionPart]] = {}
        self._stream_preview: Event | None = None
        self._closed_stream = 0
        self._retired_through = -1
        # 逐字 partial 每秒 20 次；字幕条只有几行，重排一次也要量字宽。
        # 攒 24ms 合并成一次，视觉上反而更稳（不会一行字左右抖）。
        self._dirty: set[int] = set()
        self._dirty_timer = QTimer(self)
        self._dirty_timer.setSingleShot(True)
        self._dirty_timer.setInterval(24)
        self._dirty_timer.timeout.connect(self._flush_dirty)
        self._draft_handoff = DraftHandoff(self)
        self._pairs = PairedCaptions()
        self._local_previews = LocalMtPreviews()
        self._sealed: set[int] = set()
        self._row_terms: dict[int, dict[str, dict]] = {}
        self._term_rev: dict[int, int] = {}
        self._target_positions: dict[SubtitleRow, int] = {}
        self._visible_ids: set[int] = set()         # 当前真正显示的块
        self._shown = 0                              # 显示几块（高度不够时会减）
        self._measure_cache: dict[tuple[str, int, bool], tuple[QFontMetrics, object]] = {}
        self._wrap_cache: dict[tuple, str] = {}
        self._btn_layout_key: tuple | None = None
        self._urgent_flush_count = 0
        self.active_id: int | None = None
        # 固定视口里共用一条滚动轨道，任意一句都只绘制一份。
        self._wipe_anim: QVariantAnimation | None = None
        self._wipe_clones: list[SubtitleRow] = []
        self._wipe_rows: list[tuple[SubtitleRow, int, int]] = []
        self._wipe_busy = False
        self._font_size_key: tuple[int, int, int] | None = None
        # ---- 回看（滚轮翻页）----
        #: 回看时锚定的那一行（窗口以它结尾）。None = 跟随最新。
        self._review_anchor: SubtitleRow | None = None
        #: 锚点行被裁掉/撤回时，按上次的位置夹住，窗口不会跳回直播尾部。
        self._review_hint = 0
        self._wheel_accum = 0

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.NoDropShadowWindowHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setWindowTitle("EchoBridge 字幕")
        self._drag: QPoint | None = None
        self._resize_edge: str | None = None
        self._resize_origin: tuple[QPoint, object] | None = None
        self._click_through = False
        self.setMouseTracking(True)

        self.frame = QFrame(self)
        self.frame.setObjectName("overlay")
        self.frame.setGeometry(self.rect())

        # 兼容位：老代码/探针里有 `overlay.box.activate()`，这里保留一个空的
        # 布局对象，但**不把字幕块交给它**——块的位置全部由 `_place_rows()`
        # 按内容列算。布局管理器在"窗口正在缩放"和"块刚创建"时给出的 y 不可靠。
        self.box = QVBoxLayout(self.frame)
        self.box.setContentsMargins(0, 0, 0, 0)
        self.box.setSpacing(0)

        # 内容窗格：高度 = 本屏内容高，块挂在它里面。它的边界就是幕帘的
        # 裁剪边——Qt 会把子控件裁在父控件矩形内（实测文字像素不会越界）。
        self.view = QWidget(self.frame)
        self.view.setObjectName("ovView")
        self.view.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.view.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.view.setAutoFillBackground(False)

        # 右上角「回主界面」：进字幕条模式后主窗口是藏起来的，
        # 没有这个按钮就只能去任务栏找，等于把人关在字幕里。
        self.btn_back = QPushButton(ui_icon("view-main-panel", "#ffffff"), "主界面", self.frame)
        self.btn_back.setObjectName("ovBtn")
        self.btn_back.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_back.setToolTip("回到主界面")
        self.btn_back.clicked.connect(self.backRequested.emit)
        self.btn_back.adjustSize()

        # 字幕条上直接开始/暂停：切到字幕条以后主窗口是藏着的，
        # 想停一下还得先回主界面，在会议现场很别扭。
        self.btn_run = QPushButton("开始", self.frame)
        self.btn_run.setObjectName("ovBtn")
        self.btn_run.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_run.setToolTip("开始 / 暂停同传（不用回主界面）")
        self.btn_run.clicked.connect(self.runToggled.emit)
        self.btn_run.adjustSize()
        self._running = False
        self._run_text = "开始"
        self._run_icon = "session-start"
        self._style_run_btn()

        # 工作模式 / 语向 / 设置：投屏或全屏看片时主界面是藏着的，
        # 这三件事最常临时改，不给按钮就得切回主界面（画面会断）。
        self.btn_mode = QPushButton(self.frame)
        self.btn_mode.setObjectName("ovBtn")
        self.btn_mode.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_mode.clicked.connect(self._open_mode_menu)
        self.btn_mode.adjustSize()

        self.btn_lang = QPushButton(self.frame)
        self.btn_lang.setObjectName("ovBtn")
        self.btn_lang.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_lang.clicked.connect(lambda: self.langSwapRequested.emit())
        self.btn_lang.adjustSize()

        self.btn_settings = QPushButton(ui_icon("app-settings", "#ffffff"), "设置", self.frame)
        self.btn_settings.setObjectName("ovBtn")
        self.btn_settings.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_settings.setToolTip("打开设置（字幕条、引擎、账号）")
        self.btn_settings.clicked.connect(self.settingsRequested.emit)
        self.btn_settings.adjustSize()
        #: 0 = 全部带文字；1 = 收起主界面和设置文字；2 = 仅保留语向文字
        self._btn_level = -1
        # 回看提示：滚回去之后新字幕还在继续出，得让人一眼看出"现在没在跟随"
        # 并且有路回来（点一下回到最新）。不点也能靠滚轮滚到底。
        self._review_badge = QPushButton(self.frame)
        self._review_badge.setObjectName("ovBtn")
        self._review_badge.setCursor(Qt.CursorShape.PointingHandCursor)
        self._review_badge.setToolTip(
            "正在回看之前的字幕。滚轮上下翻页；点这里（或滚到最底）回到最新一句。"
        )
        self._review_badge.setStyleSheet(
            "QPushButton{background:rgba(206,132,36,0.92);color:#ffffff;border:none;"
            "border-radius:11px;padding:4px 10px;font-size:12px;font-weight:600;}"
            "QPushButton:hover{background:rgba(232,156,50,0.98);}"
        )
        self._review_badge.clicked.connect(self.scroll_to_latest)
        self._review_badge.hide()
        self._scrollbar = _OverlayScrollBar(self.frame)
        self._scrollbar.ratioRequested.connect(self.scroll_to_ratio)
        self._scrollbar.hide()
        self.sync_controls()

        self._empty = QLabel("EchoBridge · 待命", self.frame)
        self._empty.setObjectName("badge")
        self._empty.adjustSize()
        # Captions are children of view. The buttons only need to be stacked
        # above that view and the idle badge once, when all siblings exist.
        for button in (self.btn_back, self.btn_run, self.btn_settings,
                       self.btn_lang, self.btn_mode, self._scrollbar):
            button.raise_()
        # 滚轮多半落在内容区或按钮上——事件目标是 frame / QPushButton，它们
        # 不处理滚轮也就不会冒泡到字幕条。不装过滤器的话"鼠标在字幕上滚没反应"。
        for widget in (self.frame, *self.frame.findChildren(QWidget)):
            widget.installEventFilter(self)

        # 内容列宽度由 `content_ratio` 决定。
        # 具体值每次排版都由 `_content_rect_now()` 重算，这里只是初始值。
        self._content_width = max(120, int(round(self.overlay_w * self._content_ratio())))
        # 自动高度的屏幕预算。手动高度由用户决定。
        screen = QGuiApplication.primaryScreen()
        screen_h = screen.availableGeometry().height() if screen else 900
        self.max_h = max(240, int(screen_h * 0.42))
        self._layout_timer = QTimer(self)
        self._layout_timer.setSingleShot(True)
        self._layout_timer.setInterval(16)
        self._layout_timer.timeout.connect(self._flush_layout)
        self._short_tail: tuple[SubtitleRow, str] | None = None
        self._short_tail_timer = QTimer(self)
        self._short_tail_timer.setSingleShot(True)
        self._short_tail_timer.setInterval(SHORT_TAIL_WAIT_MS)
        self._short_tail_timer.timeout.connect(self._flush_layout)
        self._history_hold: tuple[SubtitleRow, float] | None = None
        self._history_timer = QTimer(self)
        self._history_timer.setSingleShot(True)
        self._history_timer.timeout.connect(self._flush_layout)
        # 不再 setFixedWidth：用户可以直接拖边框改大小
        self.setMinimumSize(320, MIN_HEIGHT)
        # 样式先上：按钮的 padding 来自 QSS，polish 之前量出来的宽度偏窄，
        # 先摆位会把「设置/语向」叠在一起（第一帧就能看见）。
        self._apply_style()
        self.resize(self.overlay_w, self._preferred_height(self.overlay_w))
        self._place_btns()
        self._sync_metrics()
        self._place()
        if uses_gemini_zh_audit(self.cfg) or uses_reading_first_mai_zh(self.cfg):
            self._prewarm_zh_word_boundaries()

    @staticmethod
    def _prewarm_zh_word_boundaries() -> None:
        """预热系统 ICU 中文分词（首次 ctypes 加载 icu.dll 约 15–25ms）。

        zh→en 直通路径的首条 urgent 译文带 `spoken_committed_len`，写入时该行会被
        `SpokenCaptions.accept` 记入，随后 `_render_row` 折原文走 `han_words=True` →
        `word_boundaries`。不预热的话这段冷启动会算进第一行首绘（round3 实测首行
        17–28ms，其余行 1–6ms），把整组 Max 顶到 25ms 红线之上。
        """
        try:
            from ..asr.zh_boundary import word_boundaries
            word_boundaries("预热")
        except Exception:
            pass

    # ------------------------------------------------------------------ 工具栏
    def _toolbar(self) -> list[QPushButton]:
        """右上角那一排，从右往左：主界面 / 开始 / 设置 / 语向 / 模式。"""
        out = []
        for name in ("btn_back", "btn_run", "btn_settings", "btn_lang", "btn_mode"):
            button = getattr(self, name, None)
            if button is not None:
                out.append(button)
        return out

    def _btn_texts(self) -> dict[str, tuple[str, str]]:
        """按钮的完整文案与图标。`_apply_btn_text` 按窗口宽度决定要不要收成图标。"""
        mode_text = {"asr": "识别", "interp": "同传", "terms": "术语"}.get(self.cfg.mode, "同传")
        mode_icon = {"asr": "mode-transcribe", "interp": "mode-interpret",
                     "terms": "mode-terms"}.get(self.cfg.mode, "mode-interpret")
        return {
            "btn_back": ("主界面", "view-main-panel"),
            "btn_run": (self._run_text, self._run_icon),
            "btn_settings": ("设置", "app-settings"),
            "btn_lang": (self._lang_caption(), "swap-horizontal"),
            "btn_mode": (mode_text, mode_icon),
        }

    def _apply_btn_text(self, level: int) -> None:
        """按 `level` 决定每个按钮带不带文字，并重新量宽。"""
        for name, (text, icon) in self._btn_texts().items():
            button = getattr(self, name, None)
            if button is None:
                continue
            hide = (level == 2 and name != "btn_lang") or (level == 1 and name in ("btn_back", "btn_settings"))
            button.setText("" if hide else text)
            if name != "btn_run":       # 运行按钮的图标与配色由 _style_run_btn 管
                button.setIcon(ui_icon(icon, "#ffffff"))
            button.adjustSize()
            button.setFixedHeight(TOOLBAR_BTN_H)

    def _place_btns(self) -> None:
        """把工具栏从右往左摆好，优先保留语向文字。

        用 `self.width()` 而不是 `frame.width()`：resizeEvent 触发时外层布局
        还没激活，frame 的宽度仍是旧值，按钮会跑到窗口外面去。
        """
        btns = self._toolbar()
        if not btns:
            return
        w = self.width()
        btn_key = (w, self._btn_level, tuple((id(b), b.text(), b.width()) for b in btns))
        if self._btn_layout_key == btn_key:
            return
        avail = max(60, w - 16)
        for level in (0, 1, 2):
            if level != self._btn_level:
                self._btn_level = level
                self._apply_btn_text(level)
            total = sum(b.width() for b in btns) + 8 * (len(btns) - 1)
            if total <= avail or level == 2:
                break
        x = max(4, w - 12)
        for button in btns:
            x -= button.width()
            nx = max(4, x)
            if button.x() != nx or button.y() != 8:
                button.move(nx, 8)
            x -= 8
        self._btn_layout_key = (w, self._btn_level, tuple((id(b), b.text(), b.width()) for b in btns))

    def _mode_menu(self, parent: QMenu | None = None) -> QMenu:
        menu = QMenu(parent or self)
        menu.setStyleSheet(
            "QMenu{background:#1b2130;color:#e8eef7;border:1px solid #2c3547;border-radius:8px;padding:6px;}"
            "QMenu::item{padding:6px 22px;border-radius:6px;}"
            "QMenu::item:selected{background:#2b3546;}"
        )
        possible_interp = can_interp(self.cfg.asr.provider, self.cfg.mt.provider)
        for mode, label in (("asr", "语音识别（只出原文）"),
                            ("interp", "同声传译（原文 + 译文）"),
                            ("terms", "专业术语")):
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(self.cfg.mode == mode)
            if mode == "interp":
                action.setEnabled(possible_interp)
            action.triggered.connect(lambda checked=False, m=mode: self.modeSelected.emit(m))
        return menu

    def _open_mode_menu(self) -> None:
        menu = self._mode_menu()
        self._mode_menu_obj = menu
        menu.aboutToHide.connect(menu.deleteLater)
        menu.popup(self.btn_mode.mapToGlobal(QPoint(0, self.btn_mode.height() + 2)))

    def _direction(self) -> tuple[str, str]:
        """当前语向。`source_lang` 还是 `auto` 时按引擎默认语言显示。

        主面板会把 `mt.source_lang` 落成具体语言码，但只开字幕条（或刚载入
        配置还没建面板）时它可能仍是 `auto`——按钮不能显示成「au → 中」。
        """
        src = (self.cfg.mt.source_lang or "").strip()
        dst = (self.cfg.mt.target_lang or "").strip()
        if src in ("", "auto"):
            src = (getattr(self.cfg.azure, "language", "") or "").strip()
        if src in ("", "auto"):
            src = default_lang(self.cfg.asr.provider)
        return src, dst

    def _lang_caption(self) -> str:
        """「中 → 英」。识别/术语模式没有目标语言，只显示听什么。"""
        src, dst = self._direction()
        if self.cfg.mode in ("asr", "terms") or not dst or dst == src:
            name = LANG_NAME.get(src, lang_text(src))
            return name if self.cfg.mode in ("asr", "terms") else f"{lang_text(src)} → ?"
        return f"{lang_text(src)} → {lang_text(dst)}"

    def _sync_lang_button(self) -> None:
        src, dst = self._direction()
        source_name = LANG_NAME.get(src, lang_text(src))
        if self.cfg.mode in ("asr", "terms"):
            enabled = len(langs_of(self.cfg.asr.provider)) > 1
            action = "点击切换识别语言。" if enabled else "当前引擎仅支持这一种识别语言。"
            tip = f"术语识别语言：{source_name}。{action}" if self.cfg.mode == "terms" else f"识别语言：{source_name}。{action}"
        else:
            enabled = can_reverse_direction(self.cfg.asr.provider, self.cfg.mt.provider, src, dst)
            action = "点击互换方向。" if enabled else "当前引擎组合不支持反向。"
            tip = f"当前 {source_name} → {LANG_NAME.get(dst, lang_text(dst))}。{action}"
        self.btn_lang.setEnabled(enabled)
        self.btn_lang.setToolTip(tip)

    def sync_controls(self) -> None:
        """按钮文案与 cfg 对齐（模式/语向/引擎在别处改过之后调用）。"""
        if getattr(self, "btn_mode", None) is not None:
            mode = self.cfg.mode if self.cfg.mode in ("asr", "interp", "terms") else "interp"
            possible = can_interp(self.cfg.asr.provider, self.cfg.mt.provider)
            self.btn_mode.setToolTip({
                "asr": "当前：语音识别（只出原文）。点击切换工作模式。",
                "interp": "当前：同声传译（原文 + 译文）。点击切换工作模式。",
                "terms": "当前：专业术语。点击切换工作模式。",
            }.get(mode, ""))
            self.btn_mode.setEnabled(mode != "interp" or possible)
            if not possible:
                self.btn_mode.setToolTip(
                    "术语模式可用；同声传译缺少翻译引擎（请先在设置里选一家）。"
                )
        if getattr(self, "btn_lang", None) is not None:
            self._sync_lang_button()
        self._btn_level = -1
        self._place_btns()

    def refresh_mode(self) -> None:
        """工作模式切换后重画字幕：识别模式没有译文，字号基准也不同。"""
        self._finish_wipe()
        self._font_size_key = None
        self._sync_metrics()
        if self.cfg.mode == "terms":
            self._show_terms_only()
        else:
            if not self._src_raw and self._flat:
                self.clear()
            self._reflow_all()
        self._flush_layout()

    def set_running(self, running: bool) -> None:
        """主窗口开始/停止后同步这个按钮：文字、颜色、宽度、位置。"""
        self._running = bool(running)
        self._style_run_btn()

    def set_busy(self, busy: bool, text: str = "启动中…") -> None:
        """启动/停止过程中给个反馈：字幕条是唯一可见界面时，按钮没反应最难受。"""
        self.btn_run.setEnabled(not busy)
        if busy:
            self._run_text, self._run_icon = text, "status-working"
            self.btn_run.setIcon(ui_icon("status-working", disabled="#ffffff"))
            self._btn_level = -1
            self._place_btns()
        else:
            self._style_run_btn()

    def _style_run_btn(self) -> None:
        if self._running:
            text, icon, bg, hover = "暂停", "session-pause", "rgba(206,132,36,0.92)", "rgba(232,156,50,0.98)"
        else:
            text, icon, bg, hover = "开始", "session-start", "rgba(38,150,104,0.92)", "rgba(48,175,122,0.98)"
        self._run_text, self._run_icon = text, icon
        self.btn_run.setIcon(ui_icon(icon, "#ffffff"))
        self.btn_run.setStyleSheet(
            "QPushButton{background:%s;color:#ffffff;border:none;border-radius:11px;"
            "padding:4px 10px;font-size:12px;font-weight:600;}"
            "QPushButton:hover{background:%s;}" % (bg, hover)
        )
        # 文案长度会变（"启动中…" 比 "开始" 宽），每次都要重新量宽再摆位
        self._btn_level = -1
        self._place_btns()

    def resizeEvent(self, e) -> None:  # noqa: N802 (Qt 命名)
        super().resizeEvent(e)
        self._finish_wipe()
        self._flush_layout()

    def closeEvent(self, e) -> None:  # noqa: N802 (Qt 命名)
        self._finish_wipe()
        self._close_mode_menu()
        super().closeEvent(e)

    def showEvent(self, e) -> None:  # noqa: N802 (Qt 命名)
        super().showEvent(e)
        if getattr(self, "_dirty", None):
            self._flush_dirty()
        if getattr(self, "_blocks", None):
            self._flush_layout(urgent=True)

    def hideEvent(self, e) -> None:  # noqa: N802 (Qt 命名)
        self._finish_wipe()
        self._close_mode_menu()
        super().hideEvent(e)

    def _close_mode_menu(self) -> None:
        menu = getattr(self, "_mode_menu_obj", None)
        self._mode_menu_obj = None
        if menu is not None:
            try:
                menu.close()
                menu.deleteLater()
            except RuntimeError:
                pass

    # ------------------------------------------------------------------ 配置
    def _read_ui(self) -> None:
        ui = self.cfg.ui
        try:
            fixed = int(getattr(ui, "overlay_rows", 0) or 0)
        except (TypeError, ValueError):
            fixed = 0
        self._rows_fixed = max(0, min(MAX_AUTO_ROWS, fixed))
        self._pinned_history = False
        self._history = self._rows_fixed or 2
        self.overlay_w = max(320, int(ui.overlay_width))
        self.overlay_h = max(0, int(ui.overlay_height or 0))
        self._manual_h = self.overlay_h > 0
        self._source_base_px, self.font_px = self._font_sizes(
            self.overlay_w, preferred_height(self.overlay_w, self.overlay_h)
        )

    @property
    def history(self) -> int:
        """当前显示几段（自动值随窗口高度变）。"""
        return self._history

    @history.setter
    def history(self, value: int) -> None:
        """外部写死段数（老用例/探针）：之后不再随高度重算。"""
        self._history = max(1, int(value))
        self._pinned_history = True

    def _gap_setting(self) -> int:
        try:
            return max(0, min(160, int(getattr(self.cfg.ui, "overlay_row_gap", 0) or 0)))
        except (TypeError, ValueError):
            return 0

    def _update_history(self) -> None:
        """按窗口高度重算段数：压到最矮只剩一段，拉高就多显示几段。

        自动档按窗口几何估算上限，排版时再按每段的实际折行高度取舍。
        """
        if self._rows_fixed:
            self._history = self._rows_fixed
            return
        if self._pinned_history:
            return
        rect = self._content_rect_now()
        avail = max(1, rect.height() - self._top_floor(rect) - PAD_MIN)
        font = self._font_sizes(self.width(), self.height())[1]
        gap = row_gap(font, self._gap_setting())
        self._history = auto_rows(avail, font, gap)

    def _font_sizes(self, width: int, height: int) -> tuple[int, int]:
        ui = self.cfg.ui
        return overlay_font_sizes(width, height, ui.overlay_source_font_scale, ui.overlay_font_scale,
                                  self.cfg.mode != "interp")

    def _preferred_height(self, width: int) -> int:
        height = preferred_height(width, self.overlay_h)
        return height if self._manual_h else min(height, int(self.max_h * 1.4))

    def _content_ratio(self) -> float:
        """内容列占字幕条的宽度比例。"""
        try:
            r = float(getattr(self.cfg.ui, "content_ratio", UiConfig.content_ratio) or UiConfig.content_ratio)
        except (TypeError, ValueError):
            r = UiConfig.content_ratio
        return max(0.40, min(1.0, r))

    # ------------------------------------------------------------------ 排版
    def _content_rect_now(self) -> QRect:
        """从左内边距排字幕，右上角按钮由纵向排版避让。"""
        fw = max(1, self.frame.width())
        fh = max(1, self.frame.height())
        cw = int(round(fw * self._content_ratio()))
        inset = max(12, min(24, round(fw * 0.02)))
        cw = max(120, min(cw, fw - 2 * inset))
        return QRect(inset, 0, cw, fh)

    def _sync_metrics(self) -> None:
        self.frame.setGeometry(self.rect())
        width = self._content_rect_now().width()
        key = (self.width(), self.height(), width)
        if key == self._font_size_key:
            return
        self._target_positions.clear()
        self._font_size_key = key
        self._content_width = width
        self._source_base_px, self.font_px = self._font_sizes(self.width(), self.height())
        for row in self._flat:
            # 只重排屏幕上的行：回看要留几百段，全部重排会让拖边框明显卡顿。
            # 隐藏行标记为 stale，滚回到它时再排（`_ensure_rendered`）。
            if id(row) in self._visible_ids:
                self._render_row(row)
            else:
                row.stale = True
        self._update_history()

    def _visible_rows(self) -> list[SubtitleRow]:
        return [r for r in self._flat if id(r) in self._visible_ids]

    def _top_floor(self, rect: QRect) -> int:
        """内容不许被右上角按钮压住：只有横向撞上按钮时才往下让。"""
        top = 6
        btns = self._toolbar()
        if not btns:
            return top
        left = min(b.geometry().x() for b in btns)
        if rect.right() >= left - 6:
            bottom = max(b.geometry().y() + b.geometry().height() for b in btns)
            top = max(top, bottom + 6)
        return top

    def _place_rows(self) -> int:
        """把可见块按内容列居中排好，返回内容总高。

        这是**唯一**决定块位置的地方：不走 QVBoxLayout，因此任何时刻
        （块刚创建、窗口正在缩放、动画中）都能算出确定的 y。
        """
        rows = self._visible_rows()
        rect = self._content_rect_now()
        self._content_width = rect.width()
        if not rows:
            self._target_positions.clear()
            self.view.hide()
            self._empty.show()
            self._empty.adjustSize()
            w = min(rect.width(), max(80, self._empty.width()))
            y = max(self._top_floor(rect), (rect.height() - self._empty.height()) // 2)
            self._empty.setGeometry(rect.x(), y, w, self._empty.height())
            self.rowLayoutUpdated.emit([])
            return 0
        self._empty.hide()
        heights = [self._row_height(r, rect.width()) for r in rows]
        gap = self._sentence_gap()
        total = sum(heights) + (len(rows) - 1) * gap
        # 回看提示条占掉的底部高度。**别叫 `reserve`**：下面本地 MT 分支的
        # `reserve` 是"给最新一句留一折行"的高度，含义不同且已经计入 `total`。
        badge_reserve = self._bottom_reserve()
        # 回看的是已落句的历史行，不给"最新一句折行"留动态空档，也不改写直播锚点，
        # 否则会把底部行往下推压到「回看中 · 点此回最新」提示条下面。
        local_live = (
            uses_local_mt(self.cfg) or uses_reading_first_mai_zh(self.cfg)
        ) and self._review_anchor is None
        spoken_live = self._uses_spoken_layout(rows) and self._review_anchor is None
        direct_live = uses_direct_turn_interp(self.cfg) and self._review_anchor is None
        if local_live and len(rows) == 2 and not rows[-1].src.isHidden():
            # Leave room for the newest source to wrap once. Consume that space
            # before moving its translation, even at the upper edge of the window.
            latest = rows[-1]
            two_lines = 2 * latest.src.fontMetrics().lineSpacing()
            floor = self._top_floor(rect)
            reserve = min(two_lines - latest.src.height(), rect.height() - floor - total)
            if latest in self._target_positions:
                first_line = floor + heights[0] + gap + latest.target_offset()
                reserve = min(reserve, self._target_positions[latest] - first_line)
            gap += max(0, reserve)
            total += max(0, reserve)
        if spoken_live or direct_live:
            # 窗口有余量时固定顶部基线，不随总高度反复居中，避免已读译文上下漂移。
            top = self._top_floor(rect)
        else:
            top = rect.top() + max(0, (rect.height() - badge_reserve - total) // 2)
            top = max(top, self._top_floor(rect))
        if local_live:
            # Keep the first line of a retained translation from sliding down
            # when either source wraps, or a shorter HY revision frees space.
            offsets = {}
            offset = 0
            for row, height in zip(rows, heights):
                if row.caption[2] not in ("", "…"):
                    offsets[row] = offset + row.target_offset()
                    if row in self._target_positions:
                        top = min(top, self._target_positions[row] - offsets[row])
                offset += height + gap
            top = max(top, self._top_floor(rect))
            self._target_positions = {row: top + dy for row, dy in offsets.items()}
        elif spoken_live:
            offsets = {}
            offset = 0
            for row, height in zip(rows, heights):
                if row.caption[2] not in ("", "…"):
                    offsets[row] = offset + row.target_offset()
                offset += height + gap
            self._target_positions = {row: top + dy for row, dy in offsets.items()}
        else:
            self._target_positions.clear()
        geo = QRect(rect.x(), top, rect.width(), max(1, total))
        if self.view.geometry() != geo:
            self.view.setGeometry(geo)
        if not self.view.isVisible():
            self.view.show()
        y = 0
        for r, h in zip(rows, heights):
            if r.geometry() != QRect(0, y, rect.width(), h):
                r.setGeometry(0, y, rect.width(), h)
            y += h + gap
        self._emit_row_layout()
        return total

    def _emit_row_layout(self, rows: list[SubtitleRow] | None = None) -> None:
        """把本窗内可见行的槽位快照发给术语栏：(seg_id, top, height)。"""
        if self.cfg.mode == "terms":
            self.rowLayoutUpdated.emit([])
            return
        source = list(rows) if rows is not None else (self._visible_rows() + list(self._wipe_clones))
        entries: list[tuple[int, int, int]] = []
        by_seg: dict[int, list[int]] = {}
        for row in source:
            if row.isHidden():
                continue
            geo = row.geometry()
            if geo.height() <= 0:
                continue
            top = self.view.y() + geo.y()
            span = by_seg.get(row.seg_id)
            if span is None:
                by_seg[row.seg_id] = [top, top + geo.height()]
            else:
                span[0] = min(span[0], top)
                span[1] = max(span[1], top + geo.height())
        for seg_id, (top, bottom) in by_seg.items():
            entries.append((seg_id, top, max(1, bottom - top)))
        entries.sort(key=lambda e: e[1])
        self.rowLayoutUpdated.emit(entries)

    def _sentence_gap(self) -> int:
        return row_gap(self.font_px, self._gap_setting())

    def apply_ui_settings(self) -> None:
        self._finish_wipe()
        self._read_ui()
        self._font_size_key = None
        self.sync_controls()
        self.resize(self.overlay_w, self._preferred_height(self.overlay_w))
        self._apply_style()
        self._place_btns()
        self._sync_metrics()
        self._reflow_all()
        self._flush_layout()

    def _save_cfg(self) -> None:
        """写配置。凭证护栏或磁盘只读都不该把界面打崩，失败只记一行。"""
        try:
            self.cfg.save()
        except Exception as exc:
            print(f"[overlay] 配置未保存：{exc}", flush=True)

    def set_overlay_rows(self, rows: int) -> None:
        """写死显示段数（0 = 随高度自动）。"""
        rows = max(0, min(MAX_AUTO_ROWS, int(rows)))
        self.cfg.ui.overlay_rows = rows
        self._rows_fixed = rows
        self._pinned_history = False
        self._flush_layout()
        self._save_cfg()

    def set_row_gap(self, gap: int) -> None:
        """段与段之间的距离（像素，0 = 跟随字号）。"""
        gap = max(0, min(160, int(gap)))
        self.cfg.ui.overlay_row_gap = gap
        self._flush_layout()
        self._save_cfg()

    def set_terms_display_mode(self, mode: str) -> None:
        """菜单里快速切换术语展示方式（同一份配置也供主面板/设置页读写）。"""
        mode = mode if mode in ("off", "inline", "panel", "both") else "off"
        self.cfg.terms.display_mode = mode
        self._save_cfg()
        self._finish_wipe()
        self._font_size_key = None
        self._sync_metrics()
        self._reflow_all()
        self._flush_layout()
        self.termsDisplayModeChanged.emit(mode)

    def apply_terms_settings(self) -> None:
        """设置页改完术语配置后让已在屏上的行立即重绘。"""
        self._finish_wipe()
        self._font_size_key = None
        self._sync_metrics()
        if self.cfg.mode == "terms":
            for seg_id in sorted(self._row_terms):
                self._render_terms_seg(seg_id)
        self._reflow_all()
        self._flush_layout()

    # ------------------------------------------------------------------ 外观
    def _apply_style(self) -> None:
        alpha = max(0.72, min(1.0, self.cfg.ui.overlay_opacity))
        self.setStyleSheet(overlay_qss(f"rgba(14,18,26,{alpha:.2f})"))
        self.opacityChanged.emit(alpha)

    def _place(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if not screen:
            return
        geo = screen.availableGeometry()
        self._place_rows()
        x = geo.x() + min(12, max(0, geo.width() - self.width()))
        y = geo.y() + geo.height() - self.height() - self.cfg.ui.overlay_bottom_margin
        self.move(max(geo.x(), x), max(geo.y(), y))

    def set_font_scale(self, scale: int, *, source: bool = False) -> None:
        scale = max(50, min(200, scale))
        if source:
            self.cfg.ui.overlay_source_font_scale = scale
        else:
            self.cfg.ui.overlay_font_scale = scale
        self._finish_wipe()
        self._font_size_key = None
        self._sync_metrics()
        self._flush_layout()
        self._save_cfg()

    def set_opacity_delta(self, delta: float) -> None:
        # 下限从 0.35 提到 0.72：调太透的时候文字会糊在画面里，还不如不显示
        self.cfg.ui.overlay_opacity = max(0.72, min(1.0, self.cfg.ui.overlay_opacity + delta))
        self._apply_style()

    def set_click_through(self, on: bool) -> None:
        self._click_through = on
        self.clickThroughChanged.emit(bool(on))
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, on)
        self.show()

    # ------------------------------------------------------------------ 事件
    def clear(self) -> None:
        # 清屏是"跳终态"：旧画面没有任何意义，动画和旧副本一并收掉
        self._finish_wipe()
        for row in list(self._flat):
            row.setParent(None)
            row.deleteLater()
        self._blocks.clear()
        self._flat.clear()
        self._order.reset()
        self._src_raw.clear()
        self._spoken.clear()
        self._dst_raw.clear()
        self._dst_committed.clear()
        self._row_mt_error.clear()
        self._row_mt_error_reason.clear()
        self._row_last_decision.clear()
        self._last_event_decision = make_event_decision(accepted=False, reject_reason="", run=None, row_id=0)
        self._dst_source.clear()
        self._azure_evidence.clear()
        self._dst_parts.clear()
        self._stream_preview = None
        self._closed_stream = 0
        self._retired_through = -1
        self._dirty_timer.stop()
        self._dirty.clear()
        self._draft_handoff.clear()
        self._pairs.clear()
        self._local_previews.clear()
        self._sealed.clear()
        self._row_terms.clear()
        self._term_rev.clear()
        self._target_positions.clear()
        self._visible_ids.clear()
        self._shown = 0
        self.active_id = None
        self._layout_timer.stop()
        self._short_tail_timer.stop()
        self._short_tail = None
        self._history_timer.stop()
        self._history_hold = None
        self._review_anchor = None
        self._review_hint = 0
        self._wheel_accum = 0
        self._place_review_badge()
        self._empty.show()
        self._place_rows()

    def queue_reflow(self, seg_id: int) -> None:
        """标脏，50ms 后统一重排（逐字 partial 走这里）。"""
        self._dirty.add(seg_id)
        if (not self._wipe_busy or uses_direct_turn_interp(self.cfg)) and not self._dirty_timer.isActive():
            self._dirty_timer.start()

    def _flush_dirty(self) -> None:
        if self._wipe_busy:
            if not uses_direct_turn_interp(self.cfg):
                return
            # 直通路径：正在幕帘里的可见行若只是原地长字，允许原地更新，
            # 不打断平滑位移；涉及块增减/换位则留给动画结束统一处理。
            dirty, self._dirty = self._dirty, set()
            for seg_id in dirty:
                self._reflow(seg_id)
            return
        dirty, self._dirty = self._dirty, set()
        for seg_id in dirty:
            self._reflow(seg_id)

    def _is_spoken_row(self, seg_id: int) -> bool:
        spoken = self._spoken
        return spoken.handles(seg_id) if hasattr(spoken, "handles") else (seg_id in spoken)

    def _uses_spoken_layout(self, rows: list[SubtitleRow] | None = None) -> bool:
        if not uses_spoken_reading_groups(self.cfg):
            return False
        if rows is not None:
            return any(self._is_spoken_row(r.seg_id) for r in rows)
        store = getattr(self._spoken, "_store", None)
        return bool(store and store.rows) or bool(self._spoken)

    # ------------------------------------------------------------------ 术语
    def _inline_terms_enabled(self) -> bool:
        terms = self.cfg.terms
        display = str(getattr(terms, "display_mode", "off") or "off")
        if display not in ("inline", "both"):
            return False
        if self.cfg.mode == "asr":
            return bool(getattr(terms, "enable_in_asr_mode", True))
        return self.cfg.mode == "interp"

    def _apply_row_highlights(self, row: SubtitleRow) -> None:
        if self.cfg.mode == "terms" or not self._inline_terms_enabled():
            if row.src.highlights():
                row.src.set_highlights(())
            if row._term_spans:
                row.set_dst_term_spans(())
            return
        items = list(self._row_terms.get(row.seg_id, {}).values())
        terms = self.cfg.terms
        row.src.set_highlights(spans_for_text(row.src.text(), items, "src", terms))
        row.set_dst_term_spans(spans_for_text(row.dst.text(), items, "dst", terms))

    def _apply_terms_event(self, ev: Event) -> None:
        seg_id = ev.seg_id
        items = ev.meta.get("items") or []
        merge = bool(ev.meta.get("merge"))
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
        existing = self._row_terms.get(seg_id, {})
        merged: dict[str, dict] = dict(existing) if merge else {}
        for item in items:
            if not isinstance(item, dict):
                continue
            key = str(item.get("key") or item.get("source") or "")
            if not key:
                continue
            merged[key] = item
        if merged:
            self._row_terms[seg_id] = merged
        else:
            self._row_terms.pop(seg_id, None)
        if self.cfg.mode == "terms":
            self._render_terms_seg(seg_id)
            return
        for row in self._blocks.get(seg_id, ()):
            self._apply_row_highlights(row)
            row._fit_key = None
        if self._blocks.get(seg_id):
            self._flush_layout()

    def _render_terms_seg(self, seg_id: int) -> None:
        items = list(self._row_terms.get(seg_id, {}).values())
        if not items:
            for row in self._blocks.pop(seg_id, []):
                self._drop(row)
            self._flush_layout()
            return
        show_explain = bool(getattr(self.cfg.terms, "panel_show_explain", False))
        src_parts: list[str] = []
        explain_parts: list[str] = []
        for it in items:
            source = str(it.get("source") or "").strip()
            target = str(it.get("target") or "").strip()
            explain = str(it.get("explain") or "").strip() if show_explain else ""
            if not source and not target:
                continue
            line = f"{source}  →  {target}" if target else source
            src_parts.append(line)
            if explain:
                explain_parts.append(explain)
        src_text = "\n".join(p for p in src_parts if p)
        dst_text = "\n".join(p for p in explain_parts if p)
        rows = self._blocks.get(seg_id)
        if not rows:
            row = SubtitleRow(self._content_width, self.font_px, seg_id)
            row.setParent(self.view)
            row.setVisible(False)
            self._blocks[seg_id] = [row]
            self._flat.append(row)
            self._empty.hide()
            rows = self._blocks[seg_id]
        while len(rows) > 1:
            victim = rows.pop()
            self._drop(victim)
        row = rows[0]
        row.caption = (src_text, False, dst_text, False)
        self._render_row(row)
        self.active_id = seg_id
        self._dirty.discard(seg_id)
        self._flush_layout()

    def _show_terms_only(self) -> None:
        """切到术语模式：撤掉整句行，只按已收术语重建术语流。"""
        self._finish_wipe()
        for row in list(self._flat):
            row.setParent(None)
            row.deleteLater()
        self._blocks.clear()
        self._flat.clear()
        self._order.reset()
        self._src_raw.clear()
        self._spoken.clear()
        self._dst_raw.clear()
        self._dst_committed.clear()
        self._row_mt_error.clear()
        self._row_mt_error_reason.clear()
        self._row_last_decision.clear()
        self._last_event_decision = make_event_decision(accepted=False, reject_reason="", run=None, row_id=0)
        self._dst_source.clear()
        self._azure_evidence.clear()
        self._dst_parts.clear()
        self._stream_preview = None
        self._dirty.clear()
        self._sealed.clear()
        self._visible_ids.clear()
        self._shown = 0
        self.active_id = None
        self._target_positions.clear()
        for seg_id in sorted(self._row_terms):
            self._render_terms_seg(seg_id)

    @property
    def last_event_decision(self) -> dict:
        return dict(self._last_event_decision)

    def _record_decision(
        self,
        ev: Event,
        *,
        accepted: bool,
        reject_reason: str = "",
        revision_id: str = "",
    ) -> None:
        meta = ev.meta or {}
        run = meta_int(meta, "run")
        if run is None:
            run = self._order.run_no
        gen = meta_int(meta, "generation")
        if gen is None:
            gen = self._order.row_gen.get(ev.seg_id)
        decision = make_event_decision(
            accepted=accepted,
            reject_reason=reject_reason,
            run=run,
            row_id=ev.seg_id,
            kind=ev.kind,
            src_rev=self._order.src_rev.get(ev.seg_id),
            dst_rev=self._order.dst_src_rev.get(ev.seg_id),
            generation=gen,
            revision_id=revision_id,
        )
        self._last_event_decision = decision
        if ev.seg_id:
            self._row_last_decision[ev.seg_id] = decision

    def _row_visible_state(self, row_id: int) -> str:
        if not self.isVisible():
            return "hidden"
        rows = self._blocks.get(row_id)
        if not rows:
            return "offscreen"
        view_rect = self.view.rect()
        any_visible = False
        any_clipped = False
        for row in rows:
            if id(row) not in self._visible_ids or not row.isVisible():
                continue
            any_visible = True
            rect = row.geometry()
            if (
                row.elided_height is not None
                or rect.top() < view_rect.top()
                or rect.bottom() > view_rect.bottom()
            ):
                any_clipped = True
        if not any_visible:
            return "offscreen"
        return "clipped" if any_clipped else "visible"

    def row_state_snapshot(self, row_id: int) -> dict:
        """返回结构化只读行状态快照（供 F/G 直接核对，不从颜色推测）。"""
        row = int(row_id)
        src_text = self._src_raw.get(row, ("", False))[0]
        dst_entry = self._dst_raw.get(row)
        dst_text = dst_entry[0] if dst_entry is not None else ""
        err_state = self._row_mt_error.get(row, ("", None))[0]
        is_draft = bool(dst_entry[1]) if dst_entry is not None else bool(err_state)
        err_reason = self._row_mt_error_reason.get(row, "")
        if row in self._dst_committed:
            committed_len = int(self._dst_committed[row])
        elif dst_entry is not None and not is_draft and not err_state:
            committed_len = len(dst_text)
        else:
            committed_len = 0
        dec = self._row_last_decision.get(row) or self._last_event_decision
        return {
            "accepted": bool(dec.get("accepted", False)),
            "reject_reason": str(dec.get("reject_reason", "")),
            "run": self._order.run_no,
            "row_id": row,
            "src_rev": self._order.src_rev.get(row),
            "dst_rev": self._order.dst_src_rev.get(row),
            "source": src_text,
            "translation": dst_text,
            "is_draft": is_draft,
            "committed_len": committed_len,
            "error_state": err_state,
            "error_reason": err_reason,
            "visible_state": self._row_visible_state(row),
        }

    def apply_event(self, ev: Event) -> None:
        if self.cfg.mode == "terms":
            if ev.kind == "terms":
                self._apply_terms_event(ev)
            elif ev.kind == "retract":
                self._row_terms.pop(ev.seg_id, None)
                self._term_rev.pop(ev.seg_id, None)
                self._render_terms_seg(ev.seg_id)
            return
        if ev.kind == "terms":
            self._apply_terms_event(ev)
            return
        if (self._wipe_busy
                and (uses_gemini_zh_audit(self.cfg) or uses_spoken_reading_groups(self.cfg))
                and ("spoken_source" in ev.meta or "spoken_breaks" in ev.meta)):
            self._catch_up_wipe()
        if ev.meta.get("caption_only") and ev.meta.get("caption_previous"):
            if (not self._order.stale_translation(ev.seg_id, ev.meta)
                    and self._pairs.store_translation(ev, self._src_raw)):
                self.queue_reflow(ev.seg_id)
            return
        if ev.kind in ("partial", "final"):
            # 空文本不清屏：识别器偶尔回一包空结果，清掉会把已经显示的字抹了
            if not ev.text.strip():
                self._record_decision(ev, accepted=False, reject_reason="empty_source")
                return
            is_new_row = ev.seg_id not in self._src_raw
            if is_new_row:
                # 引擎的行号单调分配。已经移出历史窗口的行不再回到直播尾部。
                if ev.seg_id <= self._retired_through or (
                    self.active_id is not None and ev.seg_id < self.active_id
                ):
                    self._record_decision(ev, accepted=False, reject_reason="retired_row")
                    return
            # **先全量纯校验，再改状态**：与主面板共用同一套场次/版本/代次/修订判据。
            src_ok, src_reject, cap = self._order.validate_source(ev.seg_id, ev.kind, ev.meta)
            if not src_ok:
                self._record_decision(ev, accepted=False, reject_reason=src_reject)
                return
            if is_new_row:
                self.active_id = ev.seg_id
            prev_src = self._src_raw.get(ev.seg_id, ("", False))[0]
            cur_dst = self._dst_raw.get(ev.seg_id)
            audited_zh = uses_caption_zh_audit(self.cfg)
            audited_en = uses_caption_en_audit(self.cfg)
            spoken_mode = uses_spoken_reading_groups(self.cfg)
            self._spoken.set_enabled(spoken_mode)
            spoken_row = self._is_spoken_row(ev.seg_id) or (spoken_mode and "spoken_source" in ev.meta)
            if cap is not None:
                # 合法事实修订：先停旧动画避免旧克隆回画，再立即撤下 keep_target_len 之后的矛盾旧译。
                if self._wipe_busy:
                    self._finish_wipe()
                keep_len = int(cap["keep_target_len"])
                self._draft_handoff.drop(ev.seg_id)
                self._local_previews.drop(ev.seg_id)
                self._dst_parts.pop(ev.seg_id, None)
                self._row_mt_error.pop(ev.seg_id, None)
                self._row_mt_error_reason.pop(ev.seg_id, None)
                if self._stream_preview is not None and self._stream_preview.seg_id == ev.seg_id:
                    self._stream_preview = None
                self._sealed.discard(ev.seg_id)
                if keep_len > 0 and cur_dst is not None and cur_dst[0]:
                    kept = cur_dst[0][:keep_len]
                    self._dst_raw[ev.seg_id] = (kept, True)
                    self._dst_committed[ev.seg_id] = len(kept)
                    self._spoken.revoke_for_revision(ev.seg_id, len(kept))
                else:
                    self._dst_raw.pop(ev.seg_id, None)
                    self._dst_committed.pop(ev.seg_id, None)
                    self._dst_source.pop(ev.seg_id, None)
                    self._spoken.revoke_for_revision(ev.seg_id, 0)
                self._spoken.note_source(ev, enabled=spoken_mode)
                self._src_raw[ev.seg_id] = (
                    ev.meta.get("spoken_source") or ev.text,
                    False,
                )
                self._order.note_source(ev.seg_id, ev.meta, prev_text=prev_src, new_text=ev.text)
                self._order.note_revision_source(ev.seg_id, cap)
                self._order.note_run_and_gen(ev.seg_id, ev.meta)
                other = self._pairs.note_source(ev, self._src_raw)
                if other is not None:
                    self.queue_reflow(other)
                self._dirty.discard(ev.seg_id)
                self._reflow(ev.seg_id, urgent=True)
                self._record_decision(ev, accepted=True, revision_id=cap["id"])
                return
            if (
                not spoken_row
                and (audited_zh or audited_en)
                and self.cfg.mode == "interp"
                and (
                    not ev.meta.get("placeholder")
                    or uses_google_zh_audit(self.cfg)
                    or (audited_en and self.cfg.asr.provider == "google")
                )
                and not (cur_dst is not None and not cur_dst[1])
                and prev_src
                and self._blocks.get(ev.seg_id)
                and any(row.caption[2] not in ("", "…") for row in self._blocks.get(ev.seg_id, ()))
            ):
                old_units = live_caption_units(prev_src, self.cfg)
                new_units = live_caption_units(ev.text, self.cfg)
                units_revised = any(
                    not is_prefix_version(ou, nu) for ou, nu in zip(old_units, new_units)
                ) or len(new_units) < len(old_units)
                if not is_prefix_version(prev_src, ev.text) or units_revised or (
                    ev.kind == "final" and ev.seg_id in self._draft_handoff.timers
                ):
                    if ev.kind == "final":
                        timeout_ms = 2600
                    elif audited_zh and uses_qwen_zh_audit(self.cfg):
                        timeout_ms = 3000
                    elif audited_en:
                        timeout_ms = 2200
                    else:
                        timeout_ms = 2000
                    self._draft_handoff.arm(
                        ev.seg_id,
                        reset=ev.kind == "final",
                        timeout_ms=timeout_ms,
                    )
            if uses_local_mt(self.cfg):
                if self.cfg.asr.provider == "google" and ev.kind == "final" and not ev.meta.get("placeholder"):
                    self._local_previews.confirmed_source[ev.seg_id] = ev.text
                correcting = self._order.same_confirmed_segment(ev.seg_id, ev.meta)
                if any((row.caption[3] or correcting) and row.caption[2] not in ("", "…")
                       for row in self._blocks.get(ev.seg_id, ())):
                    self._draft_handoff.arm(ev.seg_id)
            paired_azure = self.cfg.asr.provider == "azure_translate" and ev.seg_id in self._dst_raw
            self._spoken.sync_numbers(ev, self._dst_raw)
            self._spoken.note_source(ev, enabled=spoken_mode)
            self._src_raw[ev.seg_id] = (
                # 键存在但值为空串（如 en→zh 首包 preview 为空）时必须回落 ev.text：
                # 否则 `_src_raw[seg]=("",)` 会让 `_reflow` 的直通分支得到空 captions
                # （`_resize_blocks(seg, 0)`），把首条 urgent 译文吃掉。
                ev.meta.get("spoken_source") or ev.text,
                # 占位（云端真 final 还没回来）压暗一档：随后会被改写
                ev.kind == "final" and bool(ev.meta.get("placeholder")),
            )
            # 版本台账无条件维护：拦旧译、拦旧原文都靠它，不是测量口径。
            # 原文升版后旧译要一并清掉，否则「新原文 + 旧译文」照样错配；
            # 单纯变长（续写）保留旧译，等新版覆盖——两个界面同一判据。
            if self._order.note_source(
                ev.seg_id, ev.meta, prev_text=prev_src, new_text=ev.text
            ):
                covered = self._dst_source.get(ev.seg_id, "")
                if not self._is_spoken_row(ev.seg_id) and (ev.meta.get("placeholder") or not is_prefix_version(covered, ev.text)):
                    if (
                        uses_direct_turn_interp(self.cfg)
                        and self.cfg.mode == "interp"
                        and self._blocks.get(ev.seg_id)
                        and any(row.caption[2] not in ("", "…") for row in self._blocks.get(ev.seg_id, ()))
                    ):
                        # 原文 interim→final 被改写：保留当前可读草稿 ≤2.5s，等终译到达。
                        self._draft_handoff.arm(
                            ev.seg_id, reset=ev.kind == "final", timeout_ms=2500,
                        )
                    elif (
                        uses_reading_first_mai_zh(self.cfg)
                        and self.cfg.mode == "interp"
                        and not ev.meta.get("placeholder")
                        and self._blocks.get(ev.seg_id)
                        and any(row.caption[2] not in ("", "…") for row in self._blocks.get(ev.seg_id, ()))
                    ):
                        self._draft_handoff.arm(ev.seg_id)
                    self._dst_raw.pop(ev.seg_id, None)
                    self._dst_committed.pop(ev.seg_id, None)
                    self._dst_source.pop(ev.seg_id, None)
            self._order.note_run_and_gen(ev.seg_id, ev.meta)
            # 原文又长了 = 这一行重新打开：解除封口，让随后的草稿译文能上屏。
            # 不解除的话，第一次静默 1.5 秒之后这行就永久只剩终译，
            # 长句中间再也没有"边说边译"。
            self._sealed.discard(ev.seg_id)
            other = self._pairs.note_source(ev, self._src_raw)
            if other is not None:
                self.queue_reflow(other)
            if ev.kind == "partial" or paired_azure:
                if (ev.kind == "partial" and ev.seg_id not in self._blocks
                        and uses_direct_turn_interp(self.cfg)):
                    # 直通路径新行首条 partial：立即重排，不进 24ms dirty 定时器，
                    # 消灭首译比首原文快到而被 if ev.seg_id not in self._src_raw 丢弃的竞态。
                    self._dirty.discard(ev.seg_id)
                    self._reflow(ev.seg_id)
                else:
                    self.queue_reflow(ev.seg_id)
            else:
                self._dirty.discard(ev.seg_id)
                self._reflow(ev.seg_id)
            self._record_decision(ev, accepted=True)
        elif ev.kind in ("draft_translation", "translation"):
            if ev.meta.get("stream_preview") or ev.meta.get("stream_end"):
                self._apply_stream_preview(ev)
                return
            if ev.meta.get("caption_only"):
                self._apply_caption_translation(ev)
                return
            # **先全量纯校验，全部通过前绝不修改任何状态！**
            urgent_meta = bool(ev.meta.get("urgent_paint"))
            seed_empty_src = False
            seed_self_src = ""
            if ev.seg_id not in self._src_raw:
                # 1) 可独立理解的正式终译先于原文事件到达（乱序）：携带自包含原文时直接配对建行
                self_src = str(ev.meta.get("row_source") or ev.meta.get("cover_text") or "").strip()
                if (
                    ev.kind == "translation"
                    and self_src
                    and ev.text.strip() not in ("", "…")
                    and ev.seg_id > self._retired_through
                    and (self.active_id is None or ev.seg_id >= self.active_id)
                ):
                    seed_self_src = self_src
                else:
                    # 2) 直通同传下首译早于首条 partial 时允许空原文建行
                    if not (
                        urgent_meta
                        and self.cfg.mode == "interp"
                        and uses_direct_turn_interp(self.cfg)
                        and ev.text.strip() not in ("", "…")
                        and ev.seg_id > self._retired_through
                        and (self.active_id is None or ev.seg_id >= self.active_id)
                    ):
                        self._record_decision(ev, accepted=False, reject_reason="unknown_row")
                        return
                    seed_empty_src = True
            prev = self._dst_raw.get(ev.seg_id)
            has_final_dst = prev is not None and not prev[1]
            ev_rev_chk = meta_int(ev.meta, "attach_rev")
            if ev_rev_chk is None:
                ev_rev_chk = meta_int(ev.meta, "src_rev")
            if ev_rev_chk is None:
                ev_rev_chk = meta_int(ev.meta, "rev")
            cur_src_rev_chk = self._order.src_rev.get(ev.seg_id)
            replace_draft = (
                bool(ev.meta.get("replace_draft"))
                and not has_final_dst
                and (cur_src_rev_chk is None or ev_rev_chk is None or ev_rev_chk >= cur_src_rev_chk)
            )
            tr_ok, tr_reject, cap = self._order.validate_translation(
                ev.seg_id, ev.kind, ev.meta, has_final_dst=has_final_dst
            )
            if not tr_ok:
                self._record_decision(ev, accepted=False, reject_reason=tr_reject)
                return
            covered = ev.meta.get("cover_text")
            current = seed_self_src if seed_self_src else ("" if seed_empty_src else self._src_raw[ev.seg_id][0])
            # Spoken captions retain the first reading even when ASR revises
            # cover_text. The revision ledger above and SpokenCaptions.accept
            # below still enforce event order and append-only translation.
            if cap is None and covered and "spoken_breaks" not in ev.meta and not self._translation_fits(covered, current):
                if (uses_local_mt(self.cfg) or self.cfg.asr.provider == "azure_translate"
                        or uses_live_caption_units(self.cfg)):
                    self._record_decision(ev, accepted=False, reject_reason="cover_mismatch")
                    return
                if self._has_shown_translation(ev.seg_id):
                    self._record_decision(ev, accepted=False, reject_reason="cover_mismatch")
                    return
            if (cap is None and covered and "spoken_breaks" not in ev.meta and self.cfg.mt.provider in ("tencent_mt", "deepseek")
                    and self._dst_raw.get(ev.seg_id)
                    and not (
                        ev.kind == "translation"
                        and (uses_caption_zh_audit(self.cfg) or uses_caption_en_audit(self.cfg))
                    )):
                source_units = (live_caption_units(covered, self.cfg) if uses_live_caption_units(self.cfg)
                                else display_units(covered, self.cfg))
                if len(source_units) > 1:
                    evidence = (split_sentences(covered) if caption_unit_sentences(self.cfg) > 1
                                else source_units)
                    if not align_sentences(evidence, ev.text, strict=True):
                        self._record_decision(ev, accepted=False, reject_reason="sentence_align_mismatch")
                        return
            # 终译是终态：**原文没变**时，慢接口回来的草稿不许把它改回灰字。
            if cap is None and ev.kind == "draft_translation" and (
                (
                    prev is not None
                    and not prev[1]
                    and not self._order.newer_than_shown(ev.seg_id, ev.meta)
                )
                or ev.seg_id in self._sealed
            ):
                self._record_decision(ev, accepted=False, reject_reason="sealed_or_final_locked")
                return
            if (cap is None and ev.kind == "draft_translation" and ev.seg_id in self._row_mt_error
                    and prev and prev[0].strip()):
                _err_kind, err_rev = self._row_mt_error[ev.seg_id]
                ev_rev = meta_int(ev.meta, "rev")
                if ev_rev is None:
                    ev_rev = meta_int(ev.meta, "src_rev")
                if err_rev is None or ev_rev is None or int(ev_rev) <= int(err_rev):
                    self._record_decision(ev, accepted=False, reject_reason="blocked_by_mt_error")
                    return
            self._spoken.set_enabled(uses_spoken_reading_groups(self.cfg))
            sp_ok, sp_reason = self._spoken.check_accept(
                ev, prev[0] if prev else "", revision=cap, replace_draft=replace_draft
            )
            if not sp_ok:
                self._record_decision(ev, accepted=False, reject_reason=sp_reason)
                return
            # ---- 所有校验已通过，开始提交状态 ----
            if seed_self_src:
                self.active_id = ev.seg_id
                self._src_raw[ev.seg_id] = (seed_self_src, False)
                seed_rev = meta_int(ev.meta, "attach_rev")
                if seed_rev is None:
                    seed_rev = meta_int(ev.meta, "src_rev")
                if seed_rev is None:
                    seed_rev = meta_int(ev.meta, "rev")
                self._order.note_source(
                    ev.seg_id,
                    {"rev": seed_rev, "seg": ev.meta.get("seg", ev.seg_id)},
                    prev_text="",
                    new_text=seed_self_src,
                )
            elif seed_empty_src:
                self.active_id = ev.seg_id
                self._src_raw[ev.seg_id] = ("", False)
            # 草稿只是把上一版终译往后接（同一句继续翻）时，保留终译样式；
            # 全亮草稿本身（非续写已终译）绝不算终译！
            draft_flag = ev.kind == "draft_translation"
            if (
                cap is None
                and draft_flag
                and prev is not None
                and not prev[1]
                and extends(prev[0], ev.text)
            ):
                draft_flag = False
            self._spoken.accept(
                ev,
                prev[0] if prev else "",
                source_fallback=self._src_raw[ev.seg_id][0],
                revision=cap,
                replace_draft=replace_draft,
            )
            if ev.kind == "translation" or cap is not None:
                self._row_mt_error.pop(ev.seg_id, None)
                self._row_mt_error_reason.pop(ev.seg_id, None)
            if cap is not None or replace_draft:
                self._draft_handoff.drop(ev.seg_id)
            self._dst_raw[ev.seg_id] = (ev.text, draft_flag)
            if "spoken_committed_len" in ev.meta:
                try:
                    committed = int(ev.meta["spoken_committed_len"])
                except (TypeError, ValueError):
                    committed = 0
                self._dst_committed[ev.seg_id] = max(0, min(len(ev.text), committed))
            else:
                self._dst_committed.pop(ev.seg_id, None)
            self._order.note_translation(ev.seg_id, ev.meta, is_final=(ev.kind == "translation"))
            self._order.note_run_and_gen(ev.seg_id, ev.meta)
            if cap is not None:
                self._order.note_revision_consumed(
                    ev.seg_id, cap, is_final=(ev.kind == "translation")
                )
            if not covered:
                rev = self._order.dst_src_rev.get(ev.seg_id)
                current_rev = self._order.src_rev.get(ev.seg_id)
                if rev is not None and current_rev is not None and rev < current_rev:
                    covered = self._order.src_texts.get(ev.seg_id, {}).get(rev)
                else:
                    covered = self._src_raw[ev.seg_id][0]
            self._dst_source[ev.seg_id] = covered or ""
            if (self.cfg.asr.provider == "azure_translate"
                    and {self.cfg.azure.language, self.cfg.mt.target_lang} == {"zh", "en"}):
                evidence = self._azure_evidence.setdefault(ev.seg_id, AzureSentenceEvidence())
                if ev.kind == "draft_translation" and covered:
                    evidence.note(covered, ev.text, speech_pause_ms=ev.meta.get("speech_pause_ms", 0))
            urgent = bool(ev.meta.get("urgent_paint")) or cap is not None
            if not urgent and self._show_first_mai_target(ev):
                self._record_decision(ev, accepted=True, revision_id=cap["id"] if cap else "")
                return
            if ev.kind == "draft_translation" and not urgent:
                # 与主面板同一口径：中间译文攒 24ms 再重排
                self.queue_reflow(ev.seg_id)
            elif urgent:
                if self._wipe_busy:
                    self._finish_wipe()
                self._dirty.discard(ev.seg_id)
                first_readable = not any(
                    row.caption[2] not in ("", "…") for row in self._blocks.get(ev.seg_id, ())
                )
                self._reflow(ev.seg_id, urgent=True)
                if first_readable:
                    self._paint_first_translation_now(ev.seg_id)
            else:
                self._dirty.discard(ev.seg_id)
                self._reflow(ev.seg_id)
            self._record_decision(ev, accepted=True, revision_id=cap["id"] if cap else "")
        elif ev.kind == "sealed":
            run_err = self._order.check_run(ev.meta)
            if run_err:
                self._record_decision(ev, accepted=False, reject_reason=run_err)
                return
            self._sealed.add(ev.seg_id)
            if len(self._sealed) > 2000:
                self._sealed = set(sorted(self._sealed)[-1000:])
            self._record_decision(ev, accepted=True)
        elif ev.kind == "error":
            if ev.meta.get("scope") == "mt" and ev.seg_id:
                if ev.meta.get("caption_only"):
                    keep_interrupted_caption(self._dst_parts, self.cfg, self._src_raw, self._order, self._stream_preview, ev)
                    return
                if ev.seg_id not in self._src_raw:
                    self._record_decision(ev, accepted=False, reject_reason="unknown_row")
                    return
                prev_dst = self._dst_raw.get(ev.seg_id)
                err_ok, err_reject = self._order.validate_error(
                    ev.seg_id, ev.meta, has_final_dst=(prev_dst is not None and not prev_dst[1])
                )
                if not err_ok:
                    self._record_decision(ev, accepted=False, reject_reason=err_reject)
                    return
                reason = str(ev.meta.get("reason") or "")
                err_rev = meta_int(ev.meta, "rev")
                if err_rev is None:
                    err_rev = meta_int(ev.meta, "src_rev")
                cur_dst_rev = self._order.dst_src_rev.get(ev.seg_id)
                is_timeout = reason in ("deadline_exceeded", "timeout", "shutdown_cancelled")
                status_kind = "timeout" if is_timeout else "unconfirmed"
                # 翻译失败只记状态。保留当前行已收到的全文和亮灰分界，等有效终译原位覆盖。
                self._row_mt_error[ev.seg_id] = (
                    status_kind,
                    int(err_rev) if err_rev is not None else cur_dst_rev,
                )
                self._row_mt_error_reason[ev.seg_id] = reason
                self._order.note_run_and_gen(ev.seg_id, ev.meta)
                self._dirty.discard(ev.seg_id)
                self._reflow(ev.seg_id, urgent=True)
                self._record_decision(ev, accepted=True)
        elif ev.kind == "retract":
            run_err = self._order.check_run(ev.meta)
            if run_err:
                self._record_decision(ev, accepted=False, reject_reason=run_err)
                return
            # 整行都不作数：真定稿证明它只是本段的错误预览。撤块 + 标退休，
            # 与主面板同一口径；迟到事件不再把这一行画回来。
            self._retract(ev.seg_id)
            self._record_decision(ev, accepted=True)
        elif ev.kind == "status" and ev.text == "started":
            ev_run = meta_int(ev.meta, "run")
            if ev_run is not None:
                self._order.set_run_no(ev_run)

    def _apply_caption_translation(self, ev: Event) -> None:
        if ev.seg_id not in self._src_raw:
            return
        audited = uses_caption_zh_audit(self.cfg) or uses_caption_en_audit(self.cfg)
        if audited and not ev.meta.get("caption_committed"):
            prev = self._dst_raw.get(ev.seg_id)
            if ev.seg_id in self._sealed or (
                prev is not None and not prev[1] and not self._order.newer_than_shown(ev.seg_id, ev.meta)
            ):
                return
        if store_caption(self._dst_parts, self.cfg, self._src_raw[ev.seg_id][0], ev):
            if audited and self._show_first_mai_target(ev):
                return
            if audited and ev.meta.get("caption_committed"):
                self._dirty.discard(ev.seg_id)
                self._reflow(ev.seg_id)
                return
            self.queue_reflow(ev.seg_id)

    def _apply_stream_preview(self, ev: Event) -> None:
        if uses_local_mt(self.cfg):
            source = self._src_raw.get(ev.seg_id)
            if source and self._local_previews.apply(ev, source[0], self._order):
                self.queue_reflow(ev.seg_id)
            return
        previous = self._stream_preview
        ended = ev.meta.get("stream_end")
        if ended:
            self._closed_stream = max(self._closed_stream, ended)
            if previous is not None and previous.meta["stream_preview"] == ended:
                cur_final = self._dst_raw.get(ev.seg_id)
                if ((uses_caption_zh_audit(self.cfg) or uses_caption_en_audit(self.cfg))
                        and not (cur_final is not None and not cur_final[1])
                        and any(row.caption[2] not in ("", "…") for row in self._blocks.get(ev.seg_id, ()))):
                    self._draft_handoff.arm(ev.seg_id, reset=True, timeout_ms=2600)
                self._stream_preview = None
                self.queue_reflow(ev.seg_id)
            return
        caption_index = ev.meta.get("caption_index")
        stream_id = ev.meta["stream_preview"]
        if stream_id <= self._closed_stream or ev.seg_id not in self._src_raw:
            return
        if ev.seg_id != self.active_id:
            i = caption_index if caption_index is not None else 0
            if not self._block_may_show(ev.seg_id, i):
                return
        if previous is not None and stream_id < previous.meta["stream_preview"]:
            return
        if caption_index is None:
            reading_first = uses_reading_first_mai_zh(self.cfg)
            if reading_first and ev.seg_id in self._dst_raw:
                return
            if self._order.stale_translation(ev.seg_id, ev.meta) or (
                not reading_first and len(split_sentences(ev.meta.get("cover_text") or "")) != 1
            ):
                return
        else:
            units = live_caption_units(self._src_raw[ev.seg_id][0], self.cfg)
            if not 0 <= caption_index < len(units) or not self._translation_fits(
                ev.meta["caption_source"], units[caption_index],
            ):
                return
            if uses_caption_zh_audit(self.cfg) or uses_caption_en_audit(self.cfg):
                prev_row = self._dst_raw.get(ev.seg_id)
                if ev.seg_id in self._sealed or (
                    prev_row is not None and not prev_row[1]
                    and not self._order.newer_than_shown(ev.seg_id, ev.meta)
                ):
                    return
                existing_part = self._dst_parts.get(ev.seg_id, {}).get(caption_index)
                if (existing_part is not None and not existing_part.draft
                        and existing_part.source == units[caption_index]):
                    return
        if previous is not None and previous.seg_id == ev.seg_id:
            if ev.meta["seq"] <= previous.meta["seq"]:
                return
        self._stream_preview = ev
        if previous is not None and previous.seg_id != ev.seg_id:
            self.queue_reflow(previous.seg_id)
        if not self._show_first_mai_target(ev):
            self.queue_reflow(ev.seg_id)

    def _show_first_mai_target(self, ev: Event) -> bool:
        """首译只走一次快路径。滚动中的行先在已有的一行占位内显示译文开头。"""
        mai_zh = uses_reading_first_mai_zh(self.cfg)
        audited = uses_caption_zh_audit(self.cfg) or uses_caption_en_audit(self.cfg)
        if not (mai_zh or audited) or not ev.text or self._review_anchor is not None:
            return False
        rows = self._blocks.get(ev.seg_id, ())
        if mai_zh:
            if len(rows) != 1 or rows[0].caption[2] not in ("", "…"):
                return False
            row = rows[0]
            if self._wipe_busy:
                source, draft_source, _, _ = row.caption
                if (id(row) not in self._visible_ids or self._src_raw[ev.seg_id][0] != source
                        or ev.meta.get("caption_index") is not None):
                    return False
                # 保持轨道、字号、行高与离场副本不动。完整文本在幕帘结束后正常重排。
                first = self._wrap(ev.text, row.dst.fontMetrics().horizontalAdvance).partition("\n")[0]
                row.caption = (source, draft_source, first, True)
                row.target_committed = None
                row.set_target(first, draft=True)
                self.queue_reflow(ev.seg_id)
            else:
                self._dirty.discard(ev.seg_id)
                self._reflow(ev.seg_id)
                self._flush_layout()
            return True
        idx = ev.meta.get("caption_index")
        row_idx = int(idx) if idx is not None else 0
        if not 0 <= row_idx < len(rows) or rows[row_idx].caption[2] not in ("", "…"):
            return False
        row = rows[row_idx]
        if self._wipe_busy:
            if id(row) not in self._visible_ids:
                return False
            source, draft_source, _, _ = row.caption
            first = self._wrap(ev.text, row.dst.fontMetrics().horizontalAdvance).partition("\n")[0]
            row.caption = (source, draft_source, first, True)
            row.target_committed = None
            row.set_target(first, draft=True)
            self.queue_reflow(ev.seg_id)
        else:
            self._dirty.discard(ev.seg_id)
            self._reflow(ev.seg_id)
            self._flush_layout()
        return True

    def _retract(self, seg_id: int) -> None:
        other = self._pairs.drop(seg_id)
        if other is not None:
            self.queue_reflow(other)
        self._draft_handoff.drop(seg_id)
        self._local_previews.drop(seg_id)
        if self._stream_preview is not None and self._stream_preview.seg_id == seg_id:
            self._stream_preview = None
        was_visible = any(row.seg_id == seg_id for row in self._visible_rows())
        if was_visible or any(row.seg_id == seg_id for row in self._wipe_clones):
            self._finish_wipe()
        for row in self._blocks.pop(seg_id, []):
            self._drop(row)
        self._row_terms.pop(seg_id, None)
        self._term_rev.pop(seg_id, None)
        self._src_raw.pop(seg_id, None)
        self._spoken.pop(seg_id, None)
        self._dst_raw.pop(seg_id, None)
        self._dst_committed.pop(seg_id, None)
        self._row_mt_error.pop(seg_id, None)
        self._row_mt_error_reason.pop(seg_id, None)
        self._row_last_decision.pop(seg_id, None)
        self._dst_source.pop(seg_id, None)
        self._azure_evidence.pop(seg_id, None)
        self._dst_parts.pop(seg_id, None)
        self._sealed.discard(seg_id)
        self._dirty.discard(seg_id)
        self._order.drop(seg_id)
        self._retired_through = max(self._retired_through, seg_id)
        if seg_id == self.active_id:
            self.active_id = max(self._src_raw, default=None)
        if was_visible:
            self._flush_dirty()
            self._flush_layout()
        else:
            self._relayout()

    def render_perf_summary(self) -> dict[str, int]:
        """返回悬浮窗折行/字体测量缓存与未变化块跳过统计。"""
        return dict(self._render_stats)

    # ------------------------------------------------------------------ 分块
    def _font_metrics(self, px: int, bold: bool) -> tuple[QFontMetrics, object]:
        try:
            dpr = round(float(self.devicePixelRatioF()), 2)
        except Exception:
            dpr = 1.0
        key = (self.font().family(), int(px), bool(bold), dpr)
        cached = self._measure_cache.get(key)
        if cached is not None:
            self._render_stats["measure_hits"] += 1
            return cached
        self._render_stats["measure_misses"] += 1
        f = QFont(self.font())
        f.setPixelSize(int(px))
        f.setBold(bool(bold))
        fm = QFontMetrics(f)
        pair = (fm, fm.horizontalAdvance)
        self._measure_cache[key] = pair
        return pair

    def _measure(self, px: int, bold: bool):
        # 译文字号是粗体：不按粗体量，算出来的行宽会偏窄，Qt 会多折一行
        return self._font_metrics(px, bold)[1]

    def _wrap(self, text: str, measure, *, han_words: bool = False) -> str:
        """按宽度折好行再交给 QLabel。

        自己折有三个好处：中文按字断、英文按词断；行尾不会把"。"挤到下一行；
        QLabel 再折一次也不会多出一行（宽度已经留了余量）。
        """
        if not text:
            return ""
        width = max(80, self._content_width - 6)
        try:
            dpr = round(float(self.devicePixelRatioF()), 2)
        except Exception:
            dpr = 1.0
        cache_key = (text, width, id(measure), bool(han_words), dpr)
        cached = self._wrap_cache.get(cache_key)
        if cached is not None:
            self._render_stats["wrap_hits"] += 1
            return cached
        self._render_stats["wrap_misses"] += 1
        safe = display_safe_text(text)
        res = "\n".join(wrap_lines(safe, measure, width, balance_tail=False, han_words=han_words))
        if len(self._wrap_cache) >= 512:
            for k in list(self._wrap_cache)[:256]:
                self._wrap_cache.pop(k, None)
        self._wrap_cache[cache_key] = res
        return res

    def _reflow(self, seg_id: int, *, urgent: bool = False) -> None:
        if seg_id not in self._src_raw:
            return
        if self._wipe_busy:
            if uses_direct_turn_interp(self.cfg):
                rows = self._blocks.get(seg_id, [])
                visible = any(id(r) in self._visible_ids for r in rows)
                if visible and len(rows) == 1:
                    src, src_draft = self._src_raw[seg_id]
                    dst, dst_draft = self._dst_raw.get(seg_id, ("", False))
                    waiting = not dst.strip() and self.cfg.mode == "interp"
                    caption = (src.strip(), src_draft, "…" if waiting else dst.strip(), waiting or dst_draft)
                    row = rows[0]
                    clen = None
                    if not waiting:
                        clen = chunk_committed_lengths(
                            dst, [caption[2]], self._dst_committed.get(seg_id)
                        )[0]
                    if caption != row.caption or clen != row.target_committed:
                        row.caption = caption
                        row.target_committed = clen
                        self._render_row(row)
                        row.fit_height(self._content_width)
                self._dirty.add(seg_id)
                return
            if uses_spoken_reading_groups(self.cfg) and self._is_spoken_row(seg_id):
                # 动画期间同组原文/译文追加就地更新文本，新字无需等动画结束。
                src, src_draft = self._src_raw[seg_id]
                dst, dst_draft = self._dst_raw.get(seg_id, ("", False))
                group_ids, src_chunks, dst_chunks = self._spoken.groups_with_ids(seg_id, src, dst)
                rows = self._blocks.get(seg_id, [])
                if len(rows) == len(src_chunks) and rows:
                    for row, s_txt, d_txt in zip(rows, src_chunks, dst_chunks):
                        s_txt = s_txt.strip()
                        d_txt = d_txt.strip()
                        waiting = not d_txt and self.cfg.mode == "interp"
                        caption = (s_txt, src_draft, "…" if waiting else d_txt, waiting or dst_draft)
                        clen = None
                        if not waiting:
                            clen = chunk_committed_lengths(
                                dst, [caption[2]], self._dst_committed.get(seg_id)
                            )[0]
                        if caption != row.caption or clen != row.target_committed:
                            row.caption = caption
                            row.target_committed = clen
                            self._render_row(row)
                            row.fit_height(self._content_width)
            self._dirty.add(seg_id)
            return

        src, src_draft = self._src_raw[seg_id]
        dst, dst_draft = self._dst_raw.get(seg_id, ("", False))
        covered = self._dst_source.get(seg_id, "")
        captioned = uses_live_caption_units(self.cfg)
        src_chunks = live_caption_units(src, self.cfg) if captioned else display_units(src, self.cfg)
        dst_chunks = []
        covered_chunks = []
        #: 这条译文翻的原文还是现在正文的前缀吗（不是的话仍然照常上屏，
        #: 只是不再逐块核"块内文字逐字对得上"——见下面的 `_translation_fits`）。
        cover_ok = True
        segment = uses_local_mt(self.cfg)
        direct = uses_direct_turn_interp(self.cfg)
        spoken = self._is_spoken_row(seg_id)
        group_ids: list[tuple[int, int, int]] | None = None
        if direct:
            # 直通路径：1 seg_id = 1 块（原文 + 译文），稳定折行不回跳。
            # 原文为空但译文已到（首条 partial 被扣住 / urgent 首译先到）时仍建一块：
            # 不能因为 `src.strip()` 为空就落到 `_resize_blocks(seg, 0)` 把译文吃掉；
            # 原文随后到达时由下一次重排补齐。
            clean_src, clean_dst = src.strip(), dst.strip()
            src_chunks = [clean_src] if (clean_src or clean_dst) else []
            dst_chunks = [clean_dst] if src_chunks else []
        elif spoken:
            group_ids, src_chunks, dst_chunks = self._spoken.groups_with_ids(seg_id, src, dst)
        elif self.cfg.mode == "interp" and self.cfg.asr.provider == "azure_translate" and dst:
            src_chunks, covered_chunks, dst_chunks = azure_sentence_pairs(
                src, covered, dst, self._azure_evidence.get(seg_id),
                allow_new_cuts=dst_draft, cfg=self.cfg,
            )
        elif not segment and self.cfg.mode == "interp" and dst:
            # `cover_ok`：这条译文翻的原文还是现在正文的前缀吗？
            cover_ok = covered == src or is_prefix_version(covered, src)
            if cover_ok:
                covered_chunks = live_caption_units(covered, self.cfg) if captioned else display_units(covered, self.cfg)
            else:
                # 识别器把正文改了个把字（人名 "Kapetsky"→"Kepetsky"、数字补齐），
                # 送译时的原文已经不是现在的正文前缀了。**这条译文仍是本行的**，
                # 按当前正文重新分块摊开就行——不能让整行只剩 `…` 等下一次译文，
                # 主面板同一个块是有的（用户报的"字幕条空了、主页有"就是这一条）。
                covered_chunks = src_chunks
            if captioned:
                dst_chunks = exact_caption_targets(self.cfg, covered_chunks, dst, partial=dst_draft)
                if (not dst_chunks and not dst_draft and cover_ok
                        and (uses_caption_zh_audit(self.cfg) or uses_caption_en_audit(self.cfg))):
                    src_chunks, covered_chunks, dst_chunks = final_caption_layout(
                        self.cfg, src, covered, dst, src_chunks, covered_chunks, self._dst_parts.get(seg_id, {}),
                    )
            else:
                dst_chunks = align_sentences(
                    covered_chunks, dst, strict=self.cfg.mt.provider in ("tencent_mt", "deepseek"),
                    partial=dst_draft,
                )
        preview = self._stream_preview
        if (
            self.cfg.mode != "interp" or preview is None or preview.seg_id != seg_id
            or ("caption_index" not in preview.meta and self._order.stale_translation(seg_id, preview.meta))
        ):
            preview = None

        if segment:
            preview = self._local_previews.visible(seg_id, self._order.dst_seq.get(seg_id, 0))
            src_chunks, dst_chunks, dst_draft = local_caption_groups(
                src, covered, dst, dst_draft, preview,
                self._local_previews.confirmed_source.get(seg_id, "") if self.cfg.asr.provider == "google" else None,
                cfg=self.cfg,
            )
            if self._draft_handoff.waiting(seg_id, any(dst_chunks)):
                return
        elif (
            uses_reading_first_mai_zh(self.cfg)
            and self._blocks.get(seg_id)
            and self._draft_handoff.waiting(seg_id, bool(dst.strip()))
        ):
            return
        if direct and self._blocks.get(seg_id) and self._draft_handoff.waiting(seg_id, bool(dst.strip())):
            return
        visible_before = len(self._visible_ids)
        captions = []
        for i, source in enumerate(src_chunks):
            source = source.strip()
            target = ""
            if segment or spoken:
                target = dst_chunks[i].strip() if i < len(dst_chunks) else ""
            elif i < len(dst_chunks):
                target = dst_chunks[i].strip()
                # 逐块核"块内文字是不是那条译文的逐字前缀"只在原文**没被改字**时做
                # （短句译文挂到更长的原文上必须拦：火山 2 词以内的译文经常是听错
                # 半个词）。改过字的时候这层核对一定失败——识别器把 "Kapetsky" 写成
                # "Kepetsky"，整块就只剩 `…`，主面板同一个块却有译文（实测 0.5–1.2
                # 秒）。"被改写就清译文"的闸门在行级 `note_source`，不靠这里重复把关。
                if target and not direct and cover_ok and not self._translation_fits(covered_chunks[i].strip(), source):
                    target = ""
            if direct or spoken:
                target_draft = dst_draft
            elif segment:
                target_draft = dst_draft
            else:
                target, target_draft = caption_target(
                    self.cfg, i, source, target, dst_draft, self._order.dst_seq.get(seg_id, 0),
                    self._dst_parts.get(seg_id, {}).get(i), preview,
                    aligned_final=bool(dst_chunks) and not dst_draft,
                )
            captions.append(RowCaption(source, src_draft, target, target_draft))
        if (not segment and self.cfg.mode == "interp" and dst.strip() and covered_chunks
                and self.cfg.asr.provider != "azure_translate"
                and not any(dst_chunks) and any(not c[2].strip() for c in captions)):
            # 整行译文拆不动（模型合句 / 句数对不上，`align_sentences` 给了空表）：
            # 主面板这时把整行译文单独挂一块（`_caption_blocks` 的兜底），字幕条
            # 原来什么都不挂——整行只剩 `…`，用户看到的正是"主页有、悬浮条没有"。
            # 已经逐块有可读译文（句块草稿/终稿）时不重复挂，免得白占一格。
            captions.append(RowCaption("", src_draft, dst, dst_draft))
        audited_zh = uses_caption_zh_audit(self.cfg)
        audited_en = uses_caption_en_audit(self.cfg)
        if (
            not spoken
            and (audited_zh or audited_en)
            and self._blocks.get(seg_id)
        ):
            has_ready = bool(captions) and (
                all(c[2].strip() for c in captions)
                or (bool(dst.strip()) and cover_ok and any(c[2].strip() for c in captions))
            )
            if (has_ready and (uses_qwen_zh_audit(self.cfg) or audited_en)
                    and seg_id in self._draft_handoff.timers
                    and not dst.strip() and preview is not None):
                # 原文改字暂留旧译期间，勿让新版流式预览刚吐出的前 1–2 个词把完整旧译闪退变短。
                prev_len = sum(len(r.caption[2].strip()) for r in self._blocks.get(seg_id, ()) if r.caption[2] != "…")
                next_len = sum(len(c[2].strip()) for c in captions)
                min_prev = 8 if audited_en else 12
                if prev_len >= min_prev and next_len < int(prev_len * 0.75):
                    has_ready = False
            if self._draft_handoff.waiting(seg_id, has_ready):
                return
        if not direct and not spoken and caption_unit_sentences(self.cfg) == 2 and len(captions) == 1:
            paired = self._pairs.project(seg_id, captions[0])
            if paired:
                seg_id, second, cell = paired
                self._resize_blocks(second, 0)
                captions = [cell]
        else:
            other = self._pairs.drop(seg_id)
            if other is not None:
                self.queue_reflow(other)
        rows = self._resize_blocks(seg_id, len(captions), group_ids=group_ids)
        raw_dst = (self._dst_raw.get(seg_id) or ("", False))[0]
        committed_offsets = chunk_committed_lengths(
            raw_dst, [cell[2] for cell in captions], self._dst_committed.get(seg_id)
        )
        for i, (row, (source, src_draft, target, target_draft)) in enumerate(zip(rows, captions)):
            waiting = not target and self.cfg.mode == "interp"
            caption = (source, src_draft, "…" if waiting else target, waiting or target_draft)
            clen = None if waiting or i >= len(committed_offsets) else committed_offsets[i]
            if (caption != row.caption or clen != row.target_committed
                    or row._mt_error_state != self._row_mt_error.get(seg_id, ("", None))[0]):
                if (not target or not is_prefix_version(row.caption[0], source)
                    or row.caption[3] and not target_draft):
                    row.translation_shown_at = None
                if row.caption[2:] != caption[2:]:
                    row.final_painted_at = None
                row.caption = caption
                row.target_committed = clen
                self._render_row(row)
        if (segment and self.isVisible()) or len(self._visible_ids) < visible_before and (
            not self._visible_ids or self.cfg.asr.provider == "azure_translate"
            or (self.cfg.asr.provider == "google" and self.cfg.google.model == "short"
                and self.cfg.mt.source_lang == "zh")
        ):
            # 译文回改使块消失时，替补块要在同一次绘制前补上。
            self._flush_layout(urgent=urgent)
        elif urgent:
            # urgent_paint 不进 16ms 布局节拍：立即同步落位（且不播入场幕帘）。
            self._flush_layout(urgent=True)
        else:
            self._relayout()

    def _paint_first_translation_now(self, seg_id: int) -> None:
        """urgent_paint 首译落位后立即把可见 dst 标签绘入后备缓冲。

        普通的 `setText` 只排一次 update，要等下一次事件循环/平台帧节拍才真正
        paint（Windows 真机实测 4–22ms 的抖动大多出自这一拍）；首条可读译文不等。
        """
        if not self.isVisible() or self._review_anchor is not None:
            return
        for row in self._blocks.get(seg_id, ()):
            if (
                id(row) in self._visible_ids
                and row.dst.isVisible()
                and row.caption[2] not in ("", "…")
            ):
                row.dst.repaint()

    def _translation_fits(self, covered: str, source: str) -> bool:
        return translation_fits(self.cfg, covered, source)

    def _has_shown_translation(self, seg_id: int) -> bool:
        """这一行屏幕上是否已经有可读译文（整行译文 / 句块译文 / 流式预览）。"""
        if self._dst_raw.get(seg_id):
            return True
        if self._dst_parts.get(seg_id):
            return True
        preview = self._stream_preview
        return preview is not None and preview.seg_id == seg_id

    def _block_may_show(self, seg_id: int, index: int) -> bool:
        """这一行的第 `index` 块现在（或马上）会不会上屏。

        字幕条只留一个流式预览位，非当前行的预览只在它真能上屏时才接，免得把
        预览位白让给早就滚出屏幕的旧行。但 `_visible_ids` 只在 `_flush_layout`
        里更新（16ms 定时器）：刚建出来的行还没登记，这时判"不可见"会把上一行
        的预览**整条丢掉**——Google 一句一行的节奏下，上一行的流式预览经常在新行
        开口后几十毫秒才到，正好撞上这个窗口（主面板没有这道闸，照收不误）。
        布局/重排还在排队就按"可能上屏"放行，排完由 `_reflow` 决定显示与否。
        """
        rows = self._blocks.get(seg_id, ())
        if 0 <= index < len(rows) and id(rows[index]) in self._visible_ids:
            return True
        if not (not rows or self._wipe_busy or bool(self._dirty)
                or self._layout_timer.isActive()):
            return False
        # 只放行最近几段的挂起预览，防止早已滚出屏幕的历史旧行抢占预览槽位。
        recent = list(self._src_raw)[-max(self.history + 1, 2):]
        return seg_id in recent

    def _short_caption(self, text: str) -> bool:
        return short_caption(self.cfg, text)

    def _render_row(self, row: SubtitleRow, target_px: int | None = None) -> None:
        self._render_stats["render_calls"] += 1
        src, src_draft, dst, dst_draft = row.caption
        err_state = self._row_mt_error.get(row.seg_id, ("", None))[0]
        eff_px = self.font_px if target_px is None else target_px
        try:
            dpr = round(float(self.devicePixelRatioF()), 2)
        except Exception:
            dpr = 1.0
        show_src = self.cfg.mode != "interp" or self.cfg.ui.show_source
        render_key = (
            self.cfg.mode,
            eff_px,
            self._source_base_px,
            self._content_width,
            self.height(),
            bool(self.cfg.ui.overlay_dst_bold),
            show_src,
            src,
            src_draft,
            dst,
            dst_draft,
            row.target_committed,
            row.elided_height,
            row.compact_height,
            err_state,
            dpr,
            self.font().family(),
        )
        if not row.stale and row._render_key == render_key and self.cfg.mode != "terms":
            self._render_stats["render_skips"] += 1
            return
        row.elided_height = None
        row.compact_height = None
        row.stale = False
        if self.cfg.mode == "terms":
            terms = self.cfg.terms
            target_px = max(12, min(40, int(getattr(terms, "panel_font_px", 17) or 17)))
            src_px = target_px
            dst_bold = False
            src_bold = bool(getattr(terms, "panel_bold", True))
            color = (
                str(getattr(terms, "panel_color", "") or "").strip()
                or str(getattr(terms, "highlight_color", "") or "").strip()
                or "#FF6B6B"
            )
            row.src.setStyleSheet(f"color:{color};")
            row.dst.setStyleSheet("color:#9AA4B2;")
        else:
            target_px = self.font_px if target_px is None else target_px
            src_px = max(1, round(self._source_base_px * target_px / self.font_px))
            dst_bold = bool(self.cfg.ui.overlay_dst_bold)
            src_bold = False
            if row.src.styleSheet():
                row.src.setStyleSheet("")
            if row.dst.styleSheet():
                row.dst.setStyleSheet("")
        if row.src.width() != self._content_width:
            row.src.setFixedWidth(self._content_width)
        if row.dst.width() != self._content_width:
            row.dst.setFixedWidth(self._content_width)
        row.apply_font(target_px, src_px, dst_bold=dst_bold, src_bold=src_bold)
        row.set_source(
            self._wrap(src, self._measure(src_px, src_bold),
                       han_words=self._is_spoken_row(row.seg_id) and uses_gemini_zh_audit(self.cfg)),
            draft=src_draft,
            visible=self.cfg.mode != "interp" or self.cfg.ui.show_source,
        )
        wrapped_dst = self._wrap(dst, self._measure(target_px, dst_bold))
        committed = row.target_committed
        if committed is not None and dst:
            # 折行会插入换行/去空白：把未折行文本上的亮字偏移折算到折行后的文本。
            committed = chunk_committed_lengths(dst, [wrapped_dst], committed)[0]
        else:
            committed = None
        row.set_target(wrapped_dst, draft=dst_draft, committed_len=committed, error_state=err_state)
        row._render_key = render_key
        self._apply_row_highlights(row)

    def _resize_blocks(
        self, seg_id: int, n: int, *, group_ids: list[tuple[int, int, int]] | None = None,
    ) -> list[SubtitleRow]:
        rows = self._blocks.setdefault(seg_id, [])
        if group_ids is not None and len(group_ids) == n:
            by_key = {row.group_key: row for row in rows if row.group_key is not None}
            if by_key and any(gid in by_key for gid in group_ids):
                keep_set = set(group_ids)
                for row in list(rows):
                    if row.group_key is not None and row.group_key not in keep_set:
                        rows.remove(row)
                        self._drop(row)
        if len(rows) < n:
            # 按首条原文事件排位，即使旧行变长或 partial 还在批处理。
            insert_at = 0
            for row_id in self._src_raw:
                insert_at += len(self._blocks.get(row_id, ()))
                if row_id == seg_id:
                    break
        while len(rows) < n:
            row = SubtitleRow(self._content_width, self.font_px, seg_id)
            if (uses_reading_first_mai_zh(self.cfg) or uses_caption_zh_audit(self.cfg)
                    or uses_caption_en_audit(self.cfg)):
                row.dst.installEventFilter(self)
            row.setParent(self.view)           # 位置由 _place_rows 算，不进布局
            # 先藏着，由 _apply_visible 统一决定显示哪几块——否则新块会闪一下
            row.setVisible(False)
            rows.append(row)
            self._flat.insert(insert_at, row)
            insert_at += 1
            self._empty.hide()
        dropped_visible = False
        while len(rows) > n:
            victim = rows.pop()
            if id(victim) in self._visible_ids:
                dropped_visible = True
            self._drop(victim)
        if group_ids is not None and len(group_ids) == len(rows):
            for row, gid in zip(rows, group_ids):
                row.group_key = gid
        if dropped_visible and rows and (uses_caption_zh_audit(self.cfg) or uses_caption_en_audit(self.cfg)):
            # 多块合并缩块时（如流式逗号拆块在定稿后合为自然句），把原尾块的可见槽位交接给新尾块，
            # 防止该行在 _flush_layout 前瞬间从 before 消失而跳过终译留读。
            tail_row = rows[-1]
            self._visible_ids.add(id(tail_row))
            tail_row.setVisible(True)
        return rows

    def _drop(self, row: SubtitleRow) -> None:
        # 正在幕帘里的块被删掉，下一帧 move() 就会撞上已销毁的控件
        if self._wipe_busy and any(r is row for r, _start, _end in self._wipe_rows):
            self._finish_wipe()
        row.hide()
        if row in self._flat:
            self._flat.remove(row)
        self._visible_ids.discard(id(row))
        row.setParent(None)
        row.deleteLater()

    def _reflow_all(self) -> None:
        for seg_id in list(self._src_raw):
            self._reflow(seg_id)

    def _apply_visible(self, rows: list[SubtitleRow]) -> None:
        for row in rows:
            self._ensure_rendered(row)
        prev_ids = self._visible_ids
        new_ids = {id(row) for row in rows}
        self._shown = len(rows)
        self._visible_ids = new_ids
        if prev_ids == new_ids:
            for row in rows:
                if not row.isVisible():
                    row.setVisible(True)
                if not row.line.isHidden():
                    row.set_divider(False)
            return
        for row in self._flat:
            rid = id(row)
            want = rid in new_ids
            if want:
                if not row.isVisible():
                    row.setVisible(True)
                if not row.line.isHidden():
                    row.set_divider(False)
            elif rid in prev_ids or row.isVisible():
                row.setVisible(False)
                if not row.line.isHidden():
                    row.set_divider(False)

    def _trim_history(self, shown: list[SubtitleRow]) -> None:
        # 等迟译时正在看的句子都保留；另外多留几段，供「把窗口拉高」时变出来，
        # 以及滚轮回看时能翻回去（`SCROLLBACK_SEGMENTS`）。
        displayed = {row.seg_id for row in shown}
        ordered = list(dict.fromkeys(row.seg_id for row in self._flat))
        keep = max(self.history + 1, ROWS_KEEP, SCROLLBACK_SEGMENTS)
        for seg_id in ordered[:-keep]:
            if seg_id in displayed:
                continue
            other = self._pairs.drop(seg_id)
            if other is not None and not self._blocks.get(other):
                self._retract(other)
            for row in self._blocks.pop(seg_id):
                self._drop(row)
            self._src_raw.pop(seg_id, None)
            self._spoken.pop(seg_id, None)
            self._dst_raw.pop(seg_id, None)
            self._dst_committed.pop(seg_id, None)
            self._dst_source.pop(seg_id, None)
            self._azure_evidence.pop(seg_id, None)
            self._dst_parts.pop(seg_id, None)
            self._sealed.discard(seg_id)
            self._row_terms.pop(seg_id, None)
            self._term_rev.pop(seg_id, None)
            self._local_previews.drop(seg_id)
            self._order.drop(seg_id)
            self._retired_through = max(self._retired_through, seg_id)

    def _relayout(self) -> None:
        """合并同一轮里的多次重排。

        草稿译文每 0.4 秒长一截，每次都 adjustSize() 会让这个无边框半透明窗口
        反复重算尺寸并重绘——看起来就是"闪一下"。攒到下一拍统一做。
        """
        if not self._layout_timer.isActive():
            self._layout_timer.start()

    def _flush_layout(self, *, urgent: bool = False) -> None:
        self._layout_timer.stop()
        if self._wipe_busy:
            return
        if urgent:
            self._urgent_flush_count += 1
        self._place_btns()
        self._sync_metrics()
        # 段数只跟窗口几何走：`_flush_layout` 是拖动/换句的唯一入口，
        # 在这里重算一次，拉高 20px 就能立刻多出一段。
        self._update_history()
        if self.cfg.mode == "terms":
            # 术语行每条单独上屏，不做续写合并，也不走字幕交接/延时。
            self._history_hold = None
            self._history_timer.stop()
            self._short_tail = None
            self._short_tail_timer.stop()
            self._target_positions.clear()
            review = self._review_window()
            source = list(review) if review is not None else list(self._flat)
            target = self._fitting_rows(source)
            self._trim_history(target)
            self._apply_visible(target)
            self._place_rows()
            self._place_review_badge()
            return
        before = self._visible_rows()
        review = self._review_window()
        if review is not None:
            # 回看中：屏幕钉在锚点那一行，新字幕照常进内存但不上屏。
            # 不走延时/幕帘那套——那两条都是为"跟着最新"服务的。
            self._history_hold = None
            self._history_timer.stop()
            self._short_tail = None
            self._short_tail_timer.stop()
            self._target_positions.clear()
            self._trim_history(review)
            self._apply_visible(self._fitting_rows(review))
            self._place_rows()
            self._place_review_badge()
            return
        latest = []
        for row in reversed(self._flat):
            if latest and self._continued_on_new_row(row, latest[-1]):
                continue
            latest.append(row)
            if len(latest) == self.history:
                break
        target = list(reversed(latest))
        # A local audio segment can introduce several source sentences at once.
        # Keep one readable translation beside the newest pending source.
        if (uses_local_mt(self.cfg) and len(target) >= 2
                and all(row.caption[2] in ("", "…") for row in target)):
            # Reflow may already have replaced both visible labels with pending
            # source text. The preceding translated sentence is still in history.
            readable = next((row for row in reversed(self._flat) if row.caption[2] not in ("", "…")), None)
            if readable is not None:
                target = [readable, target[-1]]
        self._note_displayed_translations(before)
        direct = uses_direct_turn_interp(self.cfg)
        spoken = None if direct else self._spoken_handoff(target)
        if direct:
            target = self._fitting_rows(target)
            if self._defer_direct_final(before, target):
                target = self._fitting_rows(before)
        elif spoken is not None:
            target = spoken
        elif (uses_reading_first_mai_zh(self.cfg) or uses_caption_zh_audit(self.cfg)
                or uses_caption_en_audit(self.cfg)):
            target = self._fitting_rows(target)
            if self._defer_mai_final(before, target):
                held = self._fitting_rows(before)
                if ((uses_caption_zh_audit(self.cfg) or uses_caption_en_audit(self.cfg))
                        and self._history_hold is not None
                        and self._history_hold[0] not in held):
                    leaving = self._history_hold[0]
                    held = self._fit_held_pair(leaving, held) or self._fitting_rows([leaving])
                target = held
        else:
            if self._defer_short_tail(before, target) or self._defer_unread_translation(before, target):
                target = before
            target = self._fitting_rows(target)
        animate = (
            not urgent
            and self.isVisible()
            and motion_enabled(self.cfg)
            and not (self._drag or self._resize_edge)
            and before and target
            and (target[-1] not in before or (before[0] not in target and not (direct and target[-1] is before[-1])))
            and not self._continued_on_new_row(before[-1], target[-1])
        )
        old_view = self.view.geometry()
        old_positions = {row: row.y() + old_view.y() for row in before} if animate else {}
        previous_targets = self._target_positions.copy() if animate else {}
        clones = self._clone_rows([row for row in before if row not in target]) if animate else []
        if not (urgent and before and target == before):
            self._trim_history(target)
        self._apply_visible(target)
        self._place_rows()
        if animate:
            for row in target:
                if row in old_positions and row in previous_targets:
                    old_positions[row] = min(old_positions[row], previous_targets[row] - row.target_offset())
            self._start_wipe(clones, old_view, old_positions)
        else:
            self._note_displayed_translations(self._visible_rows())
        self._place_review_badge()

    def _note_displayed_translations(self, rows: list[SubtitleRow]) -> None:
        if not self.isVisible():
            return
        for row in rows:
            if row.translation_shown_at is None and row.caption[2] not in ("", "…"):
                row.translation_shown_at = monotonic()

    def _defer_direct_final(self, before: list[SubtitleRow], target: list[SubtitleRow]) -> bool:
        """直通路径极短保护（≤400ms）：仅当即将离场的旧行尚无任何译文时暂留。"""
        leaving = next((row for row in before if row not in target), None)
        if (leaving is None or not target or not self.isVisible()
                or leaving.caption[2] not in ("", "…")
                or target[-1].caption[2] not in ("", "…")):
            self._history_hold = None
            self._history_timer.stop()
            return False
        now = monotonic()
        if self._history_hold is None or self._history_hold[0] is not leaving:
            self._history_hold = (leaving, now)
        start = self._history_hold[1]
        if now - start < 0.4:
            self._history_timer.start(max(1, ceil((0.4 - (now - start)) * 1000)))
            return True
        self._history_hold = None
        self._history_timer.stop()
        return False

    def _spoken_handoff(self, target: list[SubtitleRow]) -> list[SubtitleRow] | None:
        """Keep a pending source from evicting the last words of a spoken row."""
        spoken = self._spoken
        has_spoken = bool(spoken) or bool(getattr(spoken, "_store", None) and spoken._store.rows)
        if (not has_spoken or not self.isVisible() or not target
                or target[-1].caption[2] not in ("", "…")):
            return None
        last = next((r for r in reversed(self._flat) if r.caption[2] not in ("", "…")), None)
        last_spoken = last is not None and (
            spoken.handles(last.seg_id) if hasattr(spoken, "handles") else (last.seg_id in spoken)
        )
        if not last_spoken or last.seg_id >= target[-1].seg_id:
            return None
        # A readable preview is styled as final even when the engine still
        # owes the rest. Use the actual event status, not the label's color.
        now = monotonic()
        if self._history_hold is None or self._history_hold[0] is not last:
            self._history_hold = (last, now)
        start = self._history_hold[1]
        wait = start + HISTORY_WAIT_MS / 1000
        draft = self._dst_raw.get(last.seg_id, ("", False))[1]
        if draft:
            release = wait
        elif last.final_painted_at is None:
            release = wait + 0.25
        else:
            release = min(last.final_painted_at + HISTORY_READ_MS / 1000,
                          wait + HISTORY_READ_MS / 1000)
        if release <= now:
            # Keep the expired anchor until the next translation arrives.
            self._history_timer.stop()
            return self._fitting_rows(target)
        self._history_timer.start(ceil((release - now) * 1000))
        fitted = self._fitting_rows(target)
        return fitted if last in fitted else self._fitting_rows([last])

    def _defer_mai_final(self, before: list[SubtitleRow], target: list[SubtitleRow]) -> bool:
        """A sealed source can still be waiting for its first complete translation."""
        leaving = next((row for row in before if row not in target), None)
        # A superseded partial has no queued final. Preserve the normal curtain
        # when the successor is already confirmed and the old source never was.
        if (leaving is not None and target and not self._order.src_rev.get(leaving.seg_id)
                and self._order.src_rev.get(target[-1].seg_id)):
            leaving = None
        if self.isVisible() and leaving is not None and target:
            now = monotonic()
            if self._history_hold is None or self._history_hold[0] is not leaving:
                self._history_hold = (leaving, now)
            start = self._history_hold[1]
            release = start + HISTORY_WAIT_MS / 1000
            if leaving.final_painted_at is not None:
                # Keep reading while the successor has only source. As soon as its
                # first translation is ready the outgoing copy can finish the handoff.
                if target[-1].caption[2] not in ("", "…"):
                    release = now
                else:
                    release = leaving.final_painted_at + HISTORY_READ_MS * 1.5 / 1000
            elif (
                (uses_caption_zh_audit(self.cfg) or uses_caption_en_audit(self.cfg))
                and not leaving.caption[3]
                and leaving.caption[2] not in ("", "…")
                and now - start < (HISTORY_WAIT_MS + 250) / 1000
            ):
                # 终译已在幕帘结束当拍写入控件，给 Qt 留出至少 1 帧完成真实绘制。
                release = max(release, now + 0.08)
            if release > now:
                self._history_timer.start(ceil((release - now) * 1000))
                return True
        self._history_hold = None
        self._history_timer.stop()
        return False

    def _defer_unread_translation(self, before: list[SubtitleRow], target: list[SubtitleRow]) -> bool:
        if (
            self.isVisible() and self.cfg.mode == "interp" and len(before) >= 2
            and target and before[0] not in target and target[-1] not in before
        ):
            oldest = before[0]
            now = monotonic()
            if self._history_hold is None or self._history_hold[0] is not oldest:
                self._history_hold = (oldest, now)
            _, start = self._history_hold
            read_ms = HISTORY_READ_MS
            if oldest.translation_shown_at is None:
                release_at = start + HISTORY_WAIT_MS / 1000
            else:
                release_at = min(oldest.translation_shown_at + read_ms / 1000,
                                 start + (HISTORY_WAIT_MS + read_ms) / 1000)
            if release_at > now:
                self._history_timer.start(ceil((release_at - now) * 1000))
                return True
        self._history_hold = None
        self._history_timer.stop()
        return False

    def _defer_short_tail(self, before: list[SubtitleRow], target: list[SubtitleRow]) -> bool:
        if self.cfg.asr.provider == "volc" and before and target and before[-1] is not target[-1]:
            old, new = before[-1], target[-1]
            source, _, translation, _ = new.caption
            if translation in ("", "…") and self._short_caption(source):
                unfinished = open_tail(source)
                # 累积行尾和明显没说完的短句首，等正文、译文或一个有界的确认窗口。
                if old.seg_id == new.seg_id or unfinished:
                    candidate = (new, source)
                    if self._short_tail != candidate:
                        self._short_tail = candidate
                        self._short_tail_timer.start(
                            OPEN_TAIL_WAIT_MS if unfinished else SHORT_TAIL_WAIT_MS
                        )
                    return self._short_tail_timer.isActive()
        self._short_tail = None
        self._short_tail_timer.stop()
        return False

    def _continued_on_new_row(self, old: SubtitleRow, new: SubtitleRow) -> bool:
        if self.cfg.asr.provider != "volc" or old.seg_id == new.seg_id:
            return False
        previous, current = old.caption[0], new.caption[0]
        return (
            not self._short_caption(previous)
            and is_prefix_version(previous, current)
            and not is_prefix_version(current, previous)
        )

    def _ensure_rendered(self, row: SubtitleRow) -> None:
        """隐藏行在缩放后没重排过：要用它的高度/上屏之前先补一次。"""
        if row.stale:
            self._render_row(row)

    def _row_height(self, row: SubtitleRow, width: int | None = None) -> int:
        """按实际字宽算这一行要多高，顺带把标签高度钉死。

        不能用控件自己的 sizeHint：QLabel 开了 wordWrap 之后 sizeHint 会低估，
        实测 456 个字符的译文只报 165px（实际要 320px），窗口设小了，
        后半句就被裁掉——"说着说着字幕没了"多半是这里。
        """
        self._ensure_rendered(row)
        return row.fit_height(self._content_width if width is None else width)

    def _fitting_rows(self, rows: list[SubtitleRow]) -> list[SubtitleRow]:
        if not rows or not FIT_CLIP_FIX:
            return rows
        rect = self._content_rect_now()
        avail = max(1, rect.height() - self._top_floor(rect) - PAD_MIN - self._bottom_reserve())
        spoken_groups = self._uses_spoken_layout(rows)
        latest = rows[-1]
        for row in rows:
            if row.elided_height is not None and (row is not latest or row.elided_height != avail):
                self._render_row(row)
            elif row.compact_height is not None and row.compact_height != avail:
                self._render_row(row)
        if latest.elided_height == avail:
            return [latest]
        remaining = avail - self._row_height(latest)
        if remaining < 0:
            if (not spoken_groups
                    and (self._is_spoken_row(latest.seg_id) or uses_reading_first_mai_zh(self.cfg)
                         or uses_direct_turn_interp(self.cfg)
                         or uses_caption_zh_audit(self.cfg) or uses_caption_en_audit(self.cfg))
                    and not latest.caption[3]
                    and latest.caption[2] and self._fit_full_final(latest, avail)):
                return [latest]
            self._elide_latest(latest, avail)
            latest.elided_height = avail
            return [latest]
        first = len(rows) - 1
        gap = self._sentence_gap()
        while first > 0 and rows[first - 1].elided_height is None:
            prev = rows[first - 1]
            needed = gap + self._row_height(prev)
            if remaining - needed >= 0:
                remaining -= needed
                first -= 1
                continue
            if spoken_groups and self._review_anchor is None:
                budget = remaining - gap
                if self._trim_top_lines(prev, budget):
                    first -= 1
            break
        return rows[first:]

    def _trim_top_lines(self, row: SubtitleRow, budget: int) -> bool:
        """空间不足时按实际行高只从上一组顶部移出必要完整行，保留放得下的末行。"""
        if budget <= 0:
            return False
        min_line = max(row.dst.fontMetrics().lineSpacing(), row.src.fontMetrics().lineSpacing())
        if budget < min_line + 8:
            return False
        # 先按完整内容重排，再自顶向下按行移除溢出
        self._render_row(row)
        if self._row_height(row) <= budget:
            return True
        has_dst = not row.dst.isHidden() and bool(row.dst.text().strip()) and row.caption[2] not in ("", "…")
        if not row.src.isHidden():
            src_lines = row.src.text().splitlines()
            while src_lines and self._row_height(row) > budget:
                src_lines.pop(0)
                if src_lines:
                    head = row.src.fontMetrics().elidedText(
                        "…" + src_lines[0], Qt.TextElideMode.ElideLeft, row.src.width() - 6
                    )
                    row.src.setText("\n".join([head, *src_lines[1:]]))
                else:
                    if has_dst:
                        row.src.hide()
                    else:
                        self._render_row(row)
                        return False
        if self._row_height(row) <= budget:
            self._apply_row_highlights(row)
            row.elided_height = budget
            return True
        if has_dst:
            dst_lines = row.dst.text().splitlines()
            while len(dst_lines) > 1 and self._row_height(row) > budget:
                dst_lines.pop(0)
                head = row.dst.fontMetrics().elidedText(
                    "…" + dst_lines[0], Qt.TextElideMode.ElideLeft, row.dst.width() - 6
                )
                row.dst.setText("\n".join([head, *dst_lines[1:]]))
            if self._row_height(row) <= budget and dst_lines:
                self._apply_row_highlights(row)
                row.elided_height = budget
                return True
        self._apply_row_highlights(row)
        self._render_row(row)
        return False

    def _fit_held_pair(self, leaving: SubtitleRow, tail: list[SubtitleRow]) -> list[SubtitleRow] | None:
        """Keep the already-visible successor on screen while fitting the held outgoing final above it."""
        if not tail or not leaving.caption[2] or leaving.caption[2] == "…":
            return None
        rect = self._content_rect_now()
        avail = max(1, rect.height() - self._top_floor(rect) - PAD_MIN - self._bottom_reserve())
        gap = self._sentence_gap()
        tail_h = sum(self._row_height(row) for row in tail) + gap * len(tail)
        budget = avail - tail_h
        if budget <= 0 or not self._fit_full_final(leaving, budget):
            self._render_row(leaving)
            return None
        return [leaving, *tail]

    def _estimate_row_height_for_size(self, row: SubtitleRow, target_px: int) -> int:
        """纯内存字高估算：用于 _fit_full_final 二分预筛，避免每步改动真实 QLabel 触发 DirectWrite 全重排。"""
        src, _src_draft, dst, _dst_draft = row.caption
        src_px = max(1, round(self._source_base_px * target_px / self.font_px))
        dst_bold = bool(self.cfg.ui.overlay_dst_bold)
        src_visible = (self.cfg.mode != "interp" or self.cfg.ui.show_source) and bool(src)
        dst_visible = bool(dst)
        spacing = max(3, min(12, round(target_px * 0.16)))
        total = 8  # top(4) + bottom(4)
        if src_visible:
            fm_src, m_src = self._font_metrics(src_px, False)
            han_words = self._is_spoken_row(row.seg_id) and uses_gemini_zh_audit(self.cfg)
            src_lines = self._wrap(src, m_src, han_words=han_words).count("\n") + 1
            total += src_lines * max(1, fm_src.lineSpacing())
        if dst_visible:
            fm_dst, m_dst = self._font_metrics(target_px, dst_bold)
            dst_lines = self._wrap(dst, m_dst).count("\n") + 1
            total += dst_lines * max(1, fm_dst.lineSpacing())
        if src_visible and dst_visible:
            total += spacing
        return total

    def _fit_full_final(self, row: SubtitleRow, avail: int) -> bool:
        """Use the largest bilingual type size that fits an oversized final on its own."""
        low, high = min(MIN_FONT_PX, self.font_px), self.font_px - 1
        est_best = None
        while low <= high:
            size = (low + high) // 2
            if self._estimate_row_height_for_size(row, size) <= avail:
                est_best = size
                low = size + 1
            else:
                high = size - 1
        # 用估算结果做至多 2 次真实 QLabel 校验（消除原 5–6 轮全量 Widget 重排的 537ms 热点）。
        best = None
        if est_best is not None:
            cand = est_best
            for _ in range(3):
                if cand < MIN_FONT_PX:
                    break
                self._render_row(row, cand)
                if self._row_height(row) <= avail:
                    best = cand
                    break
                cand -= 1
        if best is None:
            self._render_row(row, None)
            return False
        row.compact_height = avail
        return True

    def _elide_latest(self, row: SubtitleRow, avail: int) -> None:
        """单段也放不下时保留原译文的最新完整行，全文仍保存在 row.caption。"""
        labels = [lab for lab in (row.src, row.dst) if not lab.isHidden()]
        lines = {lab: lab.text().splitlines() for lab in labels}
        while self._row_height(row) > avail and lines:
            lab = max(lines, key=lambda label: len(lines[label]))
            wrapped = lines[lab]
            if len(wrapped) <= 1:
                # 极矮窗口优先留实际译文；等待翻译时保留原文。
                if len(labels) == 2:
                    (row.dst if row.caption[2] == "…" else row.src).hide()
                break
            # 超长句先跳过明显放不下的行，再用 Qt 的真实行高微调。
            keep = max(1, min(len(wrapped) - 1, avail // max(1, lab.fontMetrics().lineSpacing())))
            del wrapped[:-keep]
            head = lab.fontMetrics().elidedText(
                "…" + wrapped[0], Qt.TextElideMode.ElideLeft, lab.width() - 6
            )
            lab.setText("\n".join([head, *wrapped[1:]]))
        self._apply_row_highlights(row)

    # ------------------------------------------------------------------ 幕帘
    # 固定窗格。旧句上行并裁出视口，新句在边界下方上行就位。
    def _motion_ms(self) -> int:
        try:
            v = int(getattr(self.cfg.ui, "motion_ms", MOTION_MS) or MOTION_MS)
        except (TypeError, ValueError):
            v = MOTION_MS
        return max(60, min(1600, v))

    def set_motion(self, mode: str, ms: int | None = None) -> None:
        """切换幕帘动效开关与滚动时长并持久化。"""
        self.cfg.ui.motion = "off" if str(mode).lower() == "off" else "soft"
        if ms is not None:
            self.cfg.ui.motion_ms = max(60, min(1600, int(ms)))
        self._finish_wipe()
        self._save_cfg()

    def _clone_rows(self, rows: list[SubtitleRow]) -> list[SubtitleRow]:
        """只复制要离场的句子，保留的句子继续用原控件滚动。"""
        out: list[SubtitleRow] = []
        for row in rows:
            geo = row.geometry()
            if geo.width() <= 0 or geo.height() <= 0:
                continue
            c = SubtitleRow(geo.width(), self.font_px, row.seg_id)
            c.setParent(self.view)
            c.caption = row.caption
            # 副本沿用旧句离场前的排版。
            c.src.setFont(row.src.font())
            c.dst.setFont(row.dst.font())
            c.layout().setSpacing(row.layout().spacing())
            c.src.setFixedWidth(row.src.width())
            c.dst.setFixedWidth(row.dst.width())
            c.src.setFixedHeight(row.src.height())
            c.dst.setFixedHeight(row.dst.height())
            c.set_source(
                row.src.text(),
                draft=row.src.objectName() == "srcDraft",
                visible=not row.src.isHidden(),
            )
            c.set_target(
                row.dst.text(), draft=row.dst.objectName() == "dstDraft",
                committed_len=getattr(row, "_dst_committed_len", None),
            )
            c._term_spans = row._term_spans
            c.src.set_highlights(row.src.draw_highlights())
            c._apply_dst_highlights()
            c.dst.setVisible(not row.dst.isHidden())
            c.set_divider(row.line.isVisible())
            c.setGeometry(geo)
            out.append(c)
        return out

    def _start_wipe(self, clones: list[SubtitleRow], old_view: QRect,
                    old_positions: dict[SubtitleRow, int]) -> None:
        """在同一个裁剪视口中，旧句退出，保留句上移，新句从下沿进入。"""
        live = self._visible_rows()
        if not live:
            self._drop_clones(clones)
            return
        settled = self.view.geometry()
        clip = old_view.united(settled)
        top = clip.top()
        self._wipe_rows = []
        next_start = clip.bottom() + 1
        for row in live:
            start = old_positions.get(row, next_start)
            self._wipe_rows.append((row, start - top, settled.y() + row.y() - top))
            next_start = max(next_start, start + row.height() + self._sentence_gap())
        if clones:
            distance = old_view.y() + clones[-1].geometry().bottom() + 1 - top
            for clone in clones:
                start = old_view.y() + clone.y() - top
                self._wipe_rows.append((clone, start, start - distance))
                clone.show()
        self._wipe_clones = clones
        self._wipe_busy = True
        self.view.setGeometry(clip)
        anim = QVariantAnimation(self)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setDuration(self._motion_ms())
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        anim.valueChanged.connect(self._apply_wipe_frame)
        anim.finished.connect(self._complete_wipe)
        self._wipe_anim = anim
        self._apply_wipe_frame(0.0)
        anim.start()

    def _catch_up_wipe(self) -> None:
        """已有更新排队时从当前位置加速剩余动效，避免原文等完整个幕帘。"""
        anim = self._wipe_anim
        if (anim is None or anim.state() != QVariantAnimation.State.Running
                or anim.duration() <= MOTION_MS or anim.duration() - anim.currentTime() <= 180):
            return
        current = anim.currentValue()
        anim.stop()
        anim.setStartValue(current)
        anim.setDuration(180)
        anim.start()

    def _apply_wipe_frame(self, value) -> None:
        t = float(value)
        for row, start, end in self._wipe_rows:
            row.move(0, round(start + (end - start) * t))
        self._emit_row_layout()

    def _drop_clones(self, clones: list[SubtitleRow]) -> None:
        for c in clones:
            c.hide()
            c.setParent(None)
            c.deleteLater()

    def _complete_wipe(self) -> None:
        self._finish_wipe()
        self._flush_dirty()
        self._flush_layout()

    def _finish_wipe(self) -> None:
        if not self._wipe_busy:
            return
        anim, self._wipe_anim = self._wipe_anim, None
        if anim is not None:
            anim.stop()
            anim.deleteLater()
        clones, self._wipe_clones = self._wipe_clones, []
        self._wipe_rows = []
        self._wipe_busy = False
        self._drop_clones(clones)
        self._place_rows()
        self._place_scrollbar()
        self._note_displayed_translations(self._visible_rows())
        if self._dirty and not self._dirty_timer.isActive():
            self._dirty_timer.start()

    # ------------------------------------------------------------------ 回看
    # 滚轮往上 = 往回翻一句。翻回去之后不再跟随（新字幕进内存但不上屏），
    # 滚到最底或点右下角提示条就恢复跟随。错过一句时不用再回主界面找。
    def _anchor_index(self) -> int | None:
        row = self._review_anchor
        if row is None:
            return None
        try:
            return self._flat.index(row)
        except ValueError:
            return None

    def _review_window(self) -> list[SubtitleRow] | None:
        """回看时该显示哪几行：以锚点行结尾的 `history` 行。None = 跟随最新。"""
        if self._review_anchor is None:
            return None
        flat = self._flat
        if not flat:
            self._review_anchor = None
            return None
        idx = self._anchor_index()
        if idx is None:
            # 锚点那行被裁掉或撤回了：按上次的位置夹住，别跳回直播尾部。
            idx = max(0, min(len(flat) - 1, self._review_hint))
            self._review_anchor = flat[idx]
        else:
            self._review_hint = idx
        return flat[max(0, idx - self.history + 1): idx + 1]

    def _review_floor(self) -> int:
        """翻到最顶时的锚点下限：尽量保留一屏，同时保证 `flat[0]` 一定看得见。

        窗口较矮或顶部句子较长时，`_fitting_rows(flat[:history])` 可能只装得下
        最后 1 行；把锚点死钉在 `history - 1` 会让 `flat[0]` 永远滚不到。
        """
        flat = self._flat
        limit = min(len(flat), max(1, self.history))
        if limit <= 1 or not FIT_CLIP_FIX:
            return max(0, limit - 1)
        rect = self._content_rect_now()
        badge_h = (TOOLBAR_BTN_H + 8) if getattr(self, "_review_badge", None) is not None else 0
        avail = max(1, rect.height() - self._top_floor(rect) - PAD_MIN - badge_h)
        gap = self._sentence_gap()
        used = 0
        fit = 0
        for row in flat[:limit]:
            if ((row.elided_height is not None and row.elided_height != avail)
                    or (row.compact_height is not None and row.compact_height != avail)):
                self._render_row(row)
            h = self._row_height(row, rect.width())
            needed = h if fit == 0 else gap + h
            if fit > 0 and used + needed > avail:
                break
            used += needed
            fit += 1
        return max(0, fit - 1)

    def scroll_rows(self, steps: int) -> None:
        """往回（`steps` > 0）或往前翻几行。翻到最新一行即恢复跟随。"""
        steps = int(steps)
        if not steps or not self._flat:
            return
        self._finish_wipe()
        self._sync_metrics()
        self._update_history()
        flat = self._flat
        idx = self._anchor_index()
        if idx is None:
            visible = self._visible_rows()
            idx = flat.index(visible[-1]) if visible and visible[-1] in flat else len(flat) - 1
        target = idx - steps
        # 只有逼近顶部时才量顶部实际可同屏行数，避免长历史中段滚动触发隐藏行提前重排。
        upper_floor = max(0, min(len(flat) - 1, self.history - 1))
        floor = self._review_floor() if target < upper_floor else upper_floor
        new = max(floor, min(len(flat) - 1, target))
        self._review_hint = new
        # 滚到底 = 没有更新的句子可看了，回到跟随；触底或触顶停住时清残留滚轮增量。
        if new >= len(flat) - 1:
            self._review_anchor = None
            self._wheel_accum = 0
        else:
            self._review_anchor = flat[new]
            if new == idx:
                self._wheel_accum = 0
        self._flush_layout()

    def scroll_to_latest(self) -> None:
        """回到最新一句并恢复跟随。"""
        self._review_anchor = None
        self._review_hint = 0
        self._wheel_accum = 0
        self._finish_wipe()
        self._flush_layout()

    def scroll_to_ratio(self, ratio: float) -> None:
        """按 0.0（最顶）~ 1.0（最新）直接跳转到对应历史位置。"""
        if not self._flat:
            return
        self._finish_wipe()
        self._sync_metrics()
        self._update_history()
        flat = self._flat
        ratio = max(0.0, min(1.0, float(ratio)))
        if ratio >= 1.0:
            self.scroll_to_latest()
            return
        floor = self._review_floor()
        last = len(flat) - 1
        if last <= floor:
            self.scroll_to_latest()
            return
        target = floor + round(ratio * (last - floor))
        new = max(floor, min(last, target))
        self._review_hint = new
        self._wheel_accum = 0
        if new >= last:
            self._review_anchor = None
        else:
            self._review_anchor = flat[new]
        self._flush_layout()

    def wheelEvent(self, e) -> None:  # noqa: N802 (Qt 命名)
        delta = e.angleDelta().y() or e.angleDelta().x()
        if not delta:
            e.ignore()
            return
        # 触控板/高精度滚轮给的是小增量：攒够一格（120）再翻一句。
        # 用向零截断而不是 `//`：Python 里 `-10 // 120 == -1`，向下轻触就会立刻翻页并留反向余数。
        self._wheel_accum += delta
        steps = int(self._wheel_accum / WHEEL_STEP)
        if steps:
            self._wheel_accum -= steps * WHEEL_STEP
            self.scroll_rows(steps)
        e.accept()

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802 (Qt 命名)
        """内容区/按钮上的滚轮也归字幕条翻页（见 `installEventFilter` 处）。"""
        if ev.type() == QEvent.Type.Paint and isinstance(obj, QLabel):
            row = obj.parentWidget()
            if (isinstance(row, SubtitleRow) and obj is row.dst and row.final_painted_at is None
                    and not row.caption[3] and row.caption[2] and row.elided_height is None
                    and obj.visibleRegion().boundingRect().contains(obj.rect())):
                row.final_painted_at = monotonic()
        if ev.type() == QEvent.Type.Wheel:
            self.wheelEvent(ev)
            return True
        return super().eventFilter(obj, ev)

    def _review_badge_text(self) -> str:
        if self._review_anchor is None or not self._flat:
            return "回看中 · 点此回最新"
        visible = self._visible_rows()
        if visible and visible[-1] in self._flat:
            pos = self._flat.index(visible[-1]) + 1
        else:
            idx = self._anchor_index()
            pos = (idx + 1) if idx is not None else min(len(self._flat), self._review_hint + 1)
        return f"回看 {pos}/{len(self._flat)} · 点此回最新"

    def _bottom_reserve(self) -> int:
        """回看提示占掉的底部高度：内容别被它压住。"""
        if self._review_anchor is None or getattr(self, "_review_badge", None) is None:
            return 0
        return TOOLBAR_BTN_H + 8

    def _place_scrollbar(self) -> None:
        bar = getattr(self, "_scrollbar", None)
        if bar is None:
            return
        flat = self._flat
        visible = self._visible_rows()
        top = 8 + TOOLBAR_BTN_H + 6
        track_h = self.height() - top - 10
        if not flat or not visible or len(flat) <= len(visible) or track_h < 20:
            if bar.isVisible():
                bar.hide()
            return
        first = flat.index(visible[0]) if visible[0] in flat else 0
        last = flat.index(visible[-1]) if visible[-1] in flat else len(flat) - 1
        bar.setGeometry(max(4, self.width() - SCROLLBAR_W - 6), top, SCROLLBAR_W, track_h)
        bar.set_state(len(flat), first, last, self._review_anchor is not None)
        bar.raise_()
        if not bar.isVisible():
            bar.show()

    def _place_review_badge(self) -> None:
        self._place_scrollbar()
        badge = getattr(self, "_review_badge", None)
        if badge is None:
            return
        if self._review_anchor is None or not self._flat:
            if badge.isVisible():
                badge.hide()
            return
        text = self._review_badge_text()
        if badge.text() != text:
            badge.setText(text)
        badge.adjustSize()
        badge.setFixedHeight(TOOLBAR_BTN_H)
        bar = getattr(self, "_scrollbar", None)
        right_margin = (SCROLLBAR_W + 12) if (bar is not None and bar.isVisible()) else 10
        badge.move(max(4, self.width() - badge.width() - right_margin),
                   max(4, self.height() - badge.height() - 8))
        badge.raise_()
        if not badge.isVisible():
            badge.show()

    # ------------------------------------------------------------------ 交互
    EDGE = 10  # 边缘抓取范围（像素）

    _CURSORS = {
        "br": Qt.CursorShape.SizeFDiagCursor, "tl": Qt.CursorShape.SizeFDiagCursor,
        "bl": Qt.CursorShape.SizeBDiagCursor, "tr": Qt.CursorShape.SizeBDiagCursor,
        "r": Qt.CursorShape.SizeHorCursor, "l": Qt.CursorShape.SizeHorCursor,
        "b": Qt.CursorShape.SizeVerCursor, "t": Qt.CursorShape.SizeVerCursor,
    }

    def _edge_at(self, pos: QPoint) -> str:
        """鼠标在哪个边/角上。八个方向都支持，字幕条才能真"随意拉"。"""
        r = self.rect()
        left = pos.x() <= self.EDGE
        right = pos.x() >= r.width() - self.EDGE
        top = pos.y() <= self.EDGE
        bottom = pos.y() >= r.height() - self.EDGE
        if right and bottom:
            return "br"
        if left and bottom:
            return "bl"
        if right and top:
            return "tr"
        if left and top:
            return "tl"
        if right:
            return "r"
        if left:
            return "l"
        if bottom:
            return "b"
        if top:
            return "t"
        return ""

    def mousePressEvent(self, e) -> None:
        if e.button() != Qt.MouseButton.LeftButton:
            return
        edge = self._edge_at(e.position().toPoint())
        if edge:
            self._resize_edge = edge
            self._resize_origin = (e.globalPosition().toPoint(), self.geometry())
            e.accept()
            return
        self._drag = e.globalPosition().toPoint() - self.frameGeometry().topLeft()
        e.accept()

    def mouseMoveEvent(self, e) -> None:
        if self._resize_edge and self._resize_origin is not None:
            gp = e.globalPosition().toPoint()
            origin, geo = self._resize_origin
            dx = gp.x() - origin.x()
            dy = gp.y() - origin.y()
            x, y = geo.x(), geo.y()
            w, h = geo.width(), geo.height()
            if "r" in self._resize_edge:
                w += dx
            if "l" in self._resize_edge:
                x += dx
                w -= dx
            if "b" in self._resize_edge:
                h += dy
            if "t" in self._resize_edge:
                y += dy
                h -= dy
            w = max(320, w)
            h = max(MIN_HEIGHT, h)
            if "l" in self._resize_edge:
                x = geo.x() + geo.width() - w
            if "t" in self._resize_edge:
                y = geo.y() + geo.height() - h
            if not self._manual_h and self._resize_edge in ("l", "r"):
                h = self._preferred_height(w)
            self.setGeometry(x, y, w, h)
            # 尺寸/字号/折行都由 resizeEvent → `_sync_metrics()` 统一重算，
            # 这里只标一次重排（16ms 攒批，拖动时不会每像素都重排）
            self._relayout()
            e.accept()
            return
        if self._drag is not None and e.buttons() & Qt.MouseButton.LeftButton:
            self.move(e.globalPosition().toPoint() - self._drag)
            e.accept()
            return
        self.setCursor(self._CURSORS.get(self._edge_at(e.position().toPoint()), Qt.CursorShape.ArrowCursor))

    def mouseReleaseEvent(self, e) -> None:
        if self._resize_edge:
            origin = self._resize_origin
            height_changed = (
                self._resize_edge not in ("l", "r")
                and origin is not None
                and self.height() != origin[1].height()
            )
            self._resize_edge = None
            self._resize_origin = None
            self._save_geometry(height_changed=height_changed)
            e.accept()
            return
        if self._drag is not None:
            self._drag = None
            geo = QGuiApplication.primaryScreen().availableGeometry()
            self.cfg.ui.overlay_bottom_margin = max(
                0, geo.y() + geo.height() - (self.y() + self.height())
            )
            e.accept()

    def _save_geometry(self, *, height_changed: bool) -> None:
        """把用户拖出来的尺寸记进配置，下次启动还是这个大小。"""
        self.cfg.ui.overlay_width = max(320, int(self.width()))
        if height_changed:
            self.cfg.ui.overlay_height = self.height()
        elif not self._manual_h:
            self.resize(self.width(), self._preferred_height(self.width()))
        self.overlay_w = self.cfg.ui.overlay_width
        self.overlay_h = self.cfg.ui.overlay_height
        self._manual_h = self.overlay_h > 0
        self._sync_metrics()
        self._place_rows()

    def set_auto_height(self) -> None:
        """恢复高度随宽度等比调整。"""
        self.cfg.ui.overlay_height = 0
        self.overlay_h = 0
        self._manual_h = False
        self.resize(self.width(), self._preferred_height(self.width()))
        self._flush_layout()

    def contextMenuEvent(self, e) -> None:
        m = QMenu(self)
        m.setStyleSheet(
            "QMenu{background:#1b2130;color:#e8eef7;border:1px solid #2c3547;border-radius:8px;padding:6px;}"
            "QMenu::item{padding:6px 22px;border-radius:6px;}"
            "QMenu::item:selected{background:#2b3546;}"
        )
        act_op_up = QAction("更不透明", self)
        act_op_dn = QAction("更透明", self)
        act_auto_h = QAction("高度随宽度调整", self)
        act_click = QAction(("取消点击穿透" if self._click_through else "点击穿透"), self)
        verb = {"asr": "识别", "interp": "同传", "terms": "术语"}.get(self.cfg.mode, "同传")
        act_run = QAction(self.btn_run.icon(), f"{'暂停' if self._running else '开始'}{verb}", m)
        act_run.setEnabled(self.btn_run.isEnabled())
        mode_menu = self._mode_menu(m)
        mode_menu.setTitle("工作模式")
        mode_menu.setEnabled(self.btn_mode.isEnabled())
        terms_menu = QMenu(f"术语显示（{ {'off': '关闭', 'inline': '行内高亮', 'panel': '仅右侧术语框', 'both': '行内 + 右侧术语框'}.get(self.cfg.terms.display_mode, '关闭') }）", m)
        for label, value in (("关闭", "off"), ("行内高亮", "inline"), ("仅右侧术语框", "panel"), ("行内 + 右侧术语框", "both")):
            action = terms_menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(self.cfg.terms.display_mode == value)
            action.triggered.connect(lambda checked=False, v=value: self.set_terms_display_mode(v))
        act_terms_settings = terms_menu.addAction("术语设置…")
        act_terms_settings.triggered.connect(self.termDisplayRequested.emit)
        lang_action = "切换识别语言" if self.cfg.mode in ("asr", "terms") else "互换语向"
        act_lang = QAction(f"{lang_action}（{self._lang_caption()}）", m)
        act_lang.setEnabled(self.btn_lang.isEnabled())
        act_lang.setToolTip(self.btn_lang.toolTip())
        act_settings = QAction(ui_icon("app-settings", "#ffffff"), "字幕条设置…", m)
        act_clear = QAction(ui_icon("captions-clear", "#ffffff"), "清空", m)
        act_hide = QAction("隐藏字幕", self)
        act_run.triggered.connect(self.runToggled.emit)
        act_lang.triggered.connect(lambda: self.langSwapRequested.emit())
        act_settings.triggered.connect(self.settingsRequested.emit)
        act_op_up.triggered.connect(lambda: self.set_opacity_delta(0.06))
        act_op_dn.triggered.connect(lambda: self.set_opacity_delta(-0.06))
        act_click.triggered.connect(lambda: self.set_click_through(not self._click_through))
        act_auto_h.triggered.connect(self.set_auto_height)
        act_clear.triggered.connect(self.clear)
        act_hide.triggered.connect(self.hide)
        m.addAction(act_run)
        m.addMenu(mode_menu)
        m.addMenu(terms_menu)
        m.addAction(act_lang)
        m.addSeparator()
        for title, scale, source in (
            ("原文字号", self.cfg.ui.overlay_source_font_scale, True),
            ("译文字号", self.cfg.ui.overlay_font_scale, False),
        ):
            fonts = QMenu(f"{title}（{scale}%）", m)
            fonts.setIcon(ui_icon("captions-font", "#ffffff"))
            m.addMenu(fonts)
            for label, value in (("放大", scale + 10), ("缩小", scale - 10), ("恢复 100%", 100)):
                action = fonts.addAction(label)
                action.setEnabled(max(50, min(200, value)) != scale)
                action.triggered.connect(lambda checked=False, v=value, src=source: self.set_font_scale(v, source=src))
        # 段数与段距：用户要的是"拉高就多几段、段与段之间松一点"，
        # 菜单里给快捷项，精确值在设置页。
        rows_menu = QMenu(f"显示段数（{'随高度' if not self._rows_fixed else self._rows_fixed}）", m)
        m.addMenu(rows_menu)
        for label, value in (("随高度自动", 0), ("1 段", 1), ("2 段", 2), ("3 段", 3), ("4 段", 4)):
            action = rows_menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(self._rows_fixed == value)
            action.triggered.connect(lambda checked=False, v=value: self.set_overlay_rows(v))
        gap_menu = QMenu(f"段间距（{self._gap_setting() or '随字号'}）", m)
        m.addMenu(gap_menu)
        for label, value in (("随字号自动", 0), ("紧凑", 6), ("标准", 16), ("宽松", 28)):
            action = gap_menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(self._gap_setting() == value)
            action.triggered.connect(lambda checked=False, v=value: self.set_row_gap(v))
        cur_motion_on = motion_enabled(self.cfg)
        cur_motion_ms = self._motion_ms()
        motion_tag = "关" if not cur_motion_on else f"{cur_motion_ms}ms"
        motion_menu = QMenu(f"滚动幕帘（{motion_tag}）", m)
        m.addMenu(motion_menu)
        for label, mode, ms in (
            ("关闭（硬切）", "off", None),
            ("较快（450ms）", "soft", 450),
            ("柔和（720ms）", "soft", 720),
            ("缓慢（1000ms）", "soft", 1000),
        ):
            action = motion_menu.addAction(label)
            action.setCheckable(True)
            checked = (not cur_motion_on) if mode == "off" else (cur_motion_on and cur_motion_ms == ms)
            action.setChecked(checked)
            action.triggered.connect(
                lambda checked=False, md=mode, dur=ms: self.set_motion(md, dur)
            )
        m.addAction(act_auto_h)
        m.addSeparator()
        # 回看：滚轮本来就能翻，菜单里再给两个入口（触控板/没滚轮的人）。
        act_back = QAction("回看上一句（滚轮向上）", self)
        act_back.setEnabled(bool(self._flat))
        act_back.triggered.connect(lambda: self.scroll_rows(1))
        act_latest = QAction("回到最新一句", self)
        act_latest.setEnabled(self._review_anchor is not None)
        act_latest.triggered.connect(self.scroll_to_latest)
        m.addAction(act_back)
        m.addAction(act_latest)
        m.addSeparator()
        for a in (act_op_up, act_op_dn, act_click):
            m.addAction(a)
        m.addSeparator()
        m.addAction(act_settings)
        m.addAction(act_clear)
        m.addAction(act_hide)
        m.exec(e.globalPos())
