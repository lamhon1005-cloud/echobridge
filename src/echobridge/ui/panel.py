"""主控面板：选源、选语言、开停、看延迟、看字幕流。

原则：一屏之内完成所有操作，不设二级设置页。同传是"开会时用"的工具，
任何需要翻菜单才能找到的开关都等于不存在。
"""

from __future__ import annotations

import time

from PySide6.QtCore import (
    QAbstractAnimation,
    QEasingCurve,
    QEvent,
    QPoint,
    QPropertyAnimation,
    QRect,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QFont, QFontMetrics, QIcon, QPalette
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QMenu, QWidgetAction,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QStyle,
    QStyleOptionButton,
    QStyleOptionComboBox,
    QStylePainter,
    QVBoxLayout,
    QWidget,
)

from .. import __version__, bench
from .. import capabilities as caps
from ..config import AppConfig, MtConfig, LOCAL_MT_MODELS
from ..model_visibility import asr_key, display_label, hidden_keys, mt_key, ordered_model_keys
from ..events import Event
from .caption import (
    SpokenCaptions,
    CaptionPart, DraftHandoff, PairedCaptions, RowCaption, LocalMtPreviews, caption_target,
    chunk_committed_lengths, display_safe_text, keep_interrupted_caption,
    exact_caption_targets, final_caption_layout, local_caption_groups, store_caption, translation_fits, uses_local_mt,
)
from .highlight_label import HighlightLabel
from .background import run_background
from .event_order import RowOrderGuard, make_event_decision, meta_int
from .icon_library import ui_icon
from .engines import ENGINE_CHOICES, engine_label
from .pricing import PricingDelegate, set_model_item
from ..subtitle import caption_unit_sentences, extends, is_prefix_version, live_caption_units
from .motion import MOTION_MS, enabled
from .textflow import BLOCK_SENTENCES, AzureSentenceEvidence, align_blocks, azure_sentence_pairs, split_sentences, wrap_lines
from .theme import PANEL_QSS, TEXT_SUB, style_all_combos
from .. import term_watch

MODES = [("语音识别", "asr"), ("同声传译", "interp"), ("专业术语", "terms")]
PANEL_TITLE = f"EchoBridge 同传台 v{__version__}"
TERMS_EMPTY_TIP = "专业术语模式 · 仅实时展示专业术语与专有名词"

def _line_spot(text: str, offset: int) -> tuple[int, int] | None:
    """字符在块内的 `(行号, 行内列号)`；越界或落在换行上返回 None。"""
    if not (0 <= offset < len(text)) or text[offset] == "\n":
        return None
    line, acc = 0, 0
    for part in text.split("\n"):
        if offset < acc + len(part):
            return line, offset - acc
        acc += len(part) + 1
        line += 1
    return None


def _offset_of_line(text: str, line: int) -> int | None:
    """块内第 `line` 行第一个字符的偏移。"""
    if line < 0:
        return None
    parts = text.split("\n")
    if line >= len(parts):
        return None
    return sum(len(x) + 1 for x in parts[:line])


def _label_char_rect(label: QLabel, offset: int) -> QRect | None:
    """字符在**标签坐标系**里的矩形。算不出来就 None，不给"差不多"的框。

    行高取 `lineSpacing()`、垂直偏移按 `AlignVCenter` 补——`QLabel` 实际就是这么排的
    （实测 2 行标签高 33，`17 + 16`）。标签高度对不上行数时直接判失效。
    """
    text = label.text()
    spot = _line_spot(text, offset)
    if spot is None:
        return None
    line_idx, col = spot
    lines = text.split("\n")
    fm = QFontMetrics(label.font())
    content = label.contentsRect()

    block_h = fm.lineSpacing() * (len(lines) - 1) + fm.height()
    if block_h > content.height() + 2:
        return None

    align = label.alignment()
    y0 = content.top()
    if align & Qt.AlignmentFlag.AlignVCenter:
        y0 += max(0, (content.height() - block_h) // 2)
    line_w = fm.horizontalAdvance(lines[line_idx])
    x0 = content.left()
    if align & Qt.AlignmentFlag.AlignHCenter:
        x0 += max(0, (content.width() - line_w) // 2)
    elif align & Qt.AlignmentFlag.AlignRight:
        x0 += max(0, content.width() - line_w)

    y = y0 + line_idx * fm.lineSpacing()
    x = x0 + fm.horizontalAdvance(lines[line_idx][:col])
    w = max(1, fm.horizontalAdvance(lines[line_idx][col]))
    if y + fm.height() > label.height() + 2 or x + w > label.width() + 2:
        return None
    return QRect(x, y, w, fm.height())


class SegmentItem(QWidget):
    """一条字幕：原文 + 译文。

    字号不写死——主界面右侧的字幕流可以单独调字号，与悬浮字幕条互不影响。
    颜色和字号必须拼进同一份 stylesheet：Qt 的 setStyleSheet 是整体替换，
    分开设会把上一次的 font-size 冲掉（原来定稿/草稿切换时字号会跳就是这个原因）。
    """

    _SRC_PLACEHOLDER_COLOR = "#a9b3c2"
    _DST_DRAFT_COLOR = "#7d8b9e"
    _DST_FINAL_COLOR = "#141a23"

    def __init__(self, seg_id: int, font_px: int = 15, source_font_px: int = 13) -> None:
        super().__init__()
        self.seg_id = seg_id
        self.group_key: tuple[int, int, int] | None = None
        self.font_px = max(11, int(font_px))
        self._src_color = ""
        self._dst_color = self._DST_FINAL_COLOR
        self._applied_src_style: tuple | None = None
        self._applied_dst_style: tuple | None = None
        self._dst_committed_len: int | None = None
        self._dst_is_draft: bool = False
        self._mt_error_state: str = ""
        self._term_spans: tuple = ()
        lay = QVBoxLayout(self)
        self.timestamp = QLabel(self)
        self.timestamp.setObjectName("sub")
        self.timestamp.setGeometry(0, 2, 48, 20)
        lay.setContentsMargins(55, 2, 0, 3)
        lay.setSpacing(2)      # 原文与译文之间留一口气，贴太紧读起来像一段
        self.src = QLabel("")
        self.src.setObjectName("itemSrc")
        self.src.setWordWrap(True)
        self.dst = HighlightLabel("")
        self.dst.setObjectName("itemDst")
        self.dst.setWordWrap(True)
        #: 上一次算高度时的（宽度, 原文, 译文, 字号）。**内容没变就不再重排**：
        #: 中间结果每 120ms 刷一次，无条件 setFixedHeight 会让整个列表反复重排，
        #: 屏幕上就是"字词上下跳"（这句话其实一个字都没变长）。
        self._fit_key: tuple | None = None
        lay.addWidget(self.src)
        lay.addWidget(self.dst)
        line = QFrame()
        line.setFixedHeight(1)
        line.setObjectName("captionSeparator")
        lay.addWidget(line)
        self.apply_font(self.font_px, source_font_px)
        #: 基准探针：只在显式打开时安装（关掉连过滤器都不装，零开销）。
        #: 量的是**绘制事件开始**的时刻，不等于屏幕光子——报告里两者分开写。
        #: `_probe[which]` = 这一版的身份（rev / 显示版本号 / 全文指纹 / 行级状态）。
        #: 关键：改写关系在**绘制那一刻**、对着**上一次真正画出来的版本**算，
        #: 不能对着"上一次设置过的版本"算——中间那版可能一次都没画出来。
        self._probe: dict[str, dict | None] = {"src": None, "dst": None}
        self._painted: dict[str, tuple[str, str]] = {}
        if bench.ENABLED:
            self.src.installEventFilter(self)
            self.dst.installEventFilter(self)

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802 (Qt 命名)
        if ev.type() == QEvent.Type.Paint:
            if obj is self.src:
                self._note_block_paint("src", (self.src.text(), self._src_color))
            elif obj is self.dst:
                self._note_block_paint("dst", (self.dst.text(), self._dst_color))
        return super().eventFilter(obj, ev)

    def _note_block_paint(self, which: str, appearance: tuple[str, str]) -> None:
        self._painted[which] = appearance
        probe = self._probe[which]
        if probe is None:
            return
        pending = probe["pending"]
        block = id(self)
        if pending.get(block) != appearance:
            return
        del pending[block]
        if not pending:
            self._note_paint(which)

    def _note_paint(self, which: str) -> None:
        """新版需要绘制的块已到齐，与上一条确认过的整行版本比较。"""
        probe = self._probe.get(which)
        if not probe:
            return
        state = probe.get("state")
        if not isinstance(state, dict):
            return
        ver = int(probe.get("v") or 0)
        if not ver or ver == state.get("v"):
            return
        text = probe.get("text", "")
        op = bench.display_op(state.get("text", ""), text)
        state["v"] = ver
        state["text"] = text
        payload = {k: v for k, v in probe.items() if k not in ("state", "text", "pending")}
        # `op="same"` 仍然要记账：草稿定稿化时文本可能一字不差，但 `kind`
        # 从 draft 变成 final——这一版必须能被 L6 按 `kind=final` 配到。
        # 改写率统计会自动剔除 `same`（见 `displayed_rewrite_counts`）。
        bench.note("paint", row=self.seg_id, which=which, op=op, **payload)

    def apply_font(self, px: int, source_px: int) -> None:
        self.source_font_px = max(11, min(40, int(source_px)))
        self.font_px = max(11, min(40, int(px)))
        self._style_src()
        self._style_dst()
        self._apply_dst_highlights()
        # Newly inserted widgets can still have the old stylesheet font until
        # their first paint. Measure this reflow with the selected size.
        for label, size in ((self.src, self.source_font_px), (self.dst, self.font_px)):
            label.ensurePolished()
            if label.font().pixelSize() != size:
                label.style().polish(label)
        self._fit_key = None        # 字号变了，高度必须重算

    def _style_src(self) -> None:
        size = self.source_font_px
        style_key = (self._src_color, size)
        if self._applied_src_style == style_key:
            return
        self._applied_src_style = style_key
        color = f"color:{self._src_color};" if self._src_color else ""
        # 字号必须同时落到 QFont 上：`heightForWidth()` 读的是 QFont，
        # 只写 stylesheet 的话它还在按默认字号算行高，算出来偏矮、末行被裁。
        self.src.setStyleSheet(f"{color}font-size:{size}px;")
        f = QFont(self.src.font())
        f.setPixelSize(size)
        self.src.setFont(f)

    def _style_dst(self) -> None:
        night = bool(self.window().property("nightMode"))
        color = self._dst_color
        if night:
            color = "#f2f3f1" if color == self._DST_FINAL_COLOR else "#b2bcb7"
        style_key = (color, self.font_px, night)
        if self._applied_dst_style == style_key:
            return
        self._applied_dst_style = style_key
        self.dst.setStyleSheet(f"color:{color};font-size:{self.font_px}px;")
        f = QFont(self.dst.font())
        f.setPixelSize(self.font_px)
        self.dst.setFont(f)
        if self._dst_committed_len is not None and 0 < self._dst_committed_len < len(self.dst.text()):
            self._apply_dst_highlights()

    def fit_height(self, width: int) -> int:
        """按可用宽度把两块标签的高度钉死，返回整块需要的高度。

        `QLabel` 开了 `wordWrap` 之后 `sizeHint()` 只按一行报，
        三行的原文在屏幕上只剩两行（截图里 "of being part of that pool." 就是这么没的）。
        字幕条那边早就用 `heightForWidth` 钉死了，主面板一直漏着。
        """
        inner = max(60, int(width))
        dst_spans = self.dst.highlights() if hasattr(self.dst, "highlights") else ()
        night = bool(self.window().property("nightMode"))
        try:
            dpr = round(float(self.devicePixelRatioF()), 2)
        except Exception:
            dpr = 1.0
        key = (
            inner, self.src.text(), self.dst.text(), self.font_px, self.source_font_px,
            dst_spans, night, dpr,
        )
        if self._fit_key == key:
            return self.height()
        self._fit_key = key
        h = 0
        for lab in (self.src, self.dst):
            if not lab.text():
                lab.setFixedHeight(0)
                continue
            lab.setFixedHeight(max(1, lab.heightForWidth(inner)))
            h += lab.height()
        m = self.layout().contentsMargins()
        total = h + 2 * self.layout().spacing() + 1 + m.top() + m.bottom()
        if self.height() != total:
            self.setFixedHeight(total)
        return total

    def set_source(
        self, text: str, placeholder: bool = False, probe: dict | None = None
    ) -> None:
        # 探针身份必须在 setText 之前落位：绘制事件在下一轮事件循环才来，
        # 但窗口被强制重绘时可能紧接着发生。
        self._probe["src"] = probe
        color = self._SRC_PLACEHOLDER_COLOR if placeholder else ""
        # 重排时大量块的内容其实没变：不比对的话每次都要重设样式、整块重绘
        if self.src.text() == text and self._src_color == color:
            return
        self.src.setText(text)
        # 占位（云端真 final 还没回来）压暗一档：随后会被原文改写
        self._src_color = color
        self._style_src()

    def set_dst_term_spans(self, spans) -> None:
        """更新术语高亮 spans，并与亮字锁定后的灰字尾区合并重绘。"""
        self._term_spans = tuple(spans or ())
        self._apply_dst_highlights()

    def _dst_tail_color(self) -> str:
        color = self._DST_DRAFT_COLOR
        if self.window().property("nightMode"):
            color = "#b2bcb7"
        return color

    def _apply_dst_highlights(self) -> None:
        text = self.dst.text()
        merged: list[tuple[int, int, str, bool, int, bool]] = []
        clen = self._dst_committed_len
        if clen is not None and 0 < clen < len(text):
            # 尾区灰字在前、术语高亮在后：setFormats 后者覆盖前者。
            merged.append((clen, len(text) - clen, self._dst_tail_color(), False, 100, False))
        merged.extend(self._term_spans)
        self.dst.set_highlights(tuple(merged))

    def paint_span_state(self) -> dict:
        """返回本块精确的亮灰区间与终稿样式态（绝不把亮前缀+灰尾或报错行误算为整行终稿）。"""
        txt = self.dst.text()
        n = len(txt)
        if n == 0 or self._dst_color == self._DST_DRAFT_COLOR:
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
            and self._dst_color == self._DST_FINAL_COLOR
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
        self, text: str, draft: bool = False, probe: dict | None = None,
        *, committed_len: int | None = None, error_state: str = "",
    ) -> None:
        self._probe["dst"] = probe
        if committed_len is None:
            clen = None
            color = self._DST_DRAFT_COLOR if (draft or error_state) else self._DST_FINAL_COLOR
        else:
            try:
                clen = max(0, min(len(text), int(committed_len)))
            except (TypeError, ValueError):
                clen = 0
            if clen <= 0:
                color = self._DST_DRAFT_COLOR
            else:
                color = self._DST_FINAL_COLOR
        if (
            self.dst.text() == text
            and self._dst_color == color
            and self._dst_committed_len == clen
            and self._dst_is_draft == bool(draft)
            and self._mt_error_state == str(error_state or "")
        ):
            return
        self.dst.setText(text)
        self._dst_color = color
        self._dst_committed_len = clen
        self._dst_is_draft = bool(draft)
        self._mt_error_state = str(error_state or "")
        self._style_dst()
        self._apply_dst_highlights()
        self.dst.update()


class SidebarLinkButton(QPushButton):
    """将图标和汉字的可见字形对齐在同一条水平中线上。"""

    def paintEvent(self, event):
        option = QStyleOptionButton()
        self.initStyleOption(option)
        text = self.text()
        option.text, option.icon = "", QIcon()
        painter = QStylePainter(self)
        painter.drawControl(QStyle.CE_PushButton, option)
        ink = self.fontMetrics().tightBoundingRect(text)
        size = self.iconSize()
        gap = 6
        left = (self.width() - size.width() - gap - ink.width()) // 2
        icon_rect = QRect(QPoint(left, (self.height() - size.height()) // 2), size)
        mode = QIcon.Normal if self.isEnabled() else QIcon.Disabled
        self.icon().paint(painter, icon_rect, Qt.AlignCenter, mode)
        painter.setPen(option.palette.buttonText().color())
        baseline = (self.height() - ink.height()) // 2 - ink.top()
        painter.drawText(QPoint(left + size.width() + gap - ink.left(), baseline), text)


class LanguageComboBox(QComboBox):
    """将当前语言相对整个框居中，保留原生下拉按钮和键盘操作。"""

    def paintEvent(self, event):
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        painter = QStylePainter(self)
        painter.drawComplexControl(QStyle.CC_ComboBox, option)
        arrow = self.style().subControlRect(QStyle.CC_ComboBox, option, QStyle.SC_ComboBoxArrow, self)
        inset = arrow.width() + 2
        bounds = self.rect().adjusted(inset, 0, -inset, 0)
        label = self.fontMetrics().elidedText(self.currentText(), Qt.ElideRight, bounds.width())
        painter.drawItemText(bounds, Qt.AlignCenter, option.palette, self.isEnabled(), label, QPalette.ButtonText)


class MetricTile(QFrame):
    def __init__(self, title: str) -> None:
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(1)
        self.value = QLabel("—")
        self.value.setObjectName("metricValue")
        cap = QLabel(title)
        cap.setObjectName("metricUnit")
        lay.addWidget(self.value)
        lay.addWidget(cap)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set(self, ms: float | None) -> None:
        self.value.setText("—" if ms is None else f"{ms:.0f}")


class TermStreamItem(QWidget):
    """专业术语模式右侧流里的一条（某句命中的全部术语）。"""

    def __init__(self, cfg: AppConfig, seg_id: int, timestamp: float, items: list[dict]) -> None:
        super().__init__()
        self.cfg = cfg
        self.seg_id = seg_id
        self.timestamp = timestamp
        self._items: list[dict] = []
        self._labels: list[QLabel] = []
        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(0, 2, 0, 6)
        self._lay.setSpacing(2)
        self._time = QLabel("", self)
        self._time.setObjectName("metricUnit")
        self._lay.addWidget(self._time)
        self._render(items)

    def _render(self, items: list[dict]) -> None:
        self._items = [it for it in items if isinstance(it, dict)]
        while self._lay.count() > 1:
            item = self._lay.takeAt(1)
            w = item.widget()
            if w is not None:
                w.hide()
                w.deleteLater()
        self._labels = []
        terms = self.cfg.terms
        color = terms.panel_color or terms.highlight_color
        font_px = max(12, int(terms.panel_font_px))
        try:
            stamp = time.strftime("%M:%S", time.localtime(self.timestamp)) if self.timestamp else ""
        except Exception:
            stamp = ""
        self._time.setText(stamp)
        show_explain = bool(terms.panel_show_explain)
        for it in self._items:
            src = str(it.get("source") or "").strip()
            dst = str(it.get("target") or "").strip()
            text = f"{src}  →  {dst}" if dst else src
            label = QLabel(text, self)
            label.setTextFormat(Qt.TextFormat.PlainText)
            label.setWordWrap(True)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            f = QFont(label.font())
            f.setPixelSize(font_px)
            f.setBold(bool(terms.panel_bold))
            label.setFont(f)
            label.setStyleSheet(f"color:{color}; background:transparent;")
            self._lay.addWidget(label)
            self._labels.append(label)
            explain = str(it.get("explain") or "").strip() if show_explain else ""
            if explain:
                el = QLabel(explain, self)
                el.setTextFormat(Qt.TextFormat.PlainText)
                el.setWordWrap(True)
                ef = QFont(el.font())
                ef.setPixelSize(max(9, font_px - 4))
                el.setFont(ef)
                el.setStyleSheet(f"color:{TEXT_SUB}; background:transparent;")
                self._lay.addWidget(el)
                self._labels.append(el)

    def update_items(self, items: list[dict]) -> None:
        if self._items != items:
            self._render(items)

    def apply_style(self) -> None:
        self._render(self._items)


class ControlPanel(QWidget):
    startRequested = Signal()
    stopRequested = Signal()
    pauseRequested = Signal()
    sourceChanged = Signal(str)
    deviceChanged = Signal(object)
    modeChanged = Signal()
    engineChanged = Signal()
    termsEngineChanged = Signal()
    theaterRequested = Signal()
    quotaRequested = Signal()
    settingsRequested = Signal()
    logRequested = Signal()
    historyRequested = Signal()
    retentionChanged = Signal(bool)
    updateRequested = Signal()

    EMPTY_TIP = "开始后，实时字幕会显示在这里。"

    def __init__(self, cfg: AppConfig) -> None:
        super().__init__()
        if cfg.mt.provider == "llm":
            cfg.mt.provider = MtConfig.provider
        self.cfg = cfg
        self.running = False
        # 一个字幕段（seg_id）在界面上可能占好几个块：原文太长时按「每块最多 N 行」
        # 摊开，识别和翻译那边完全不知道这件事。
        self._blocks: dict[int, list[SegmentItem]] = {}
        self._flat: list[SegmentItem] = []          # 按屏幕顺序排的全部块
        self._src_raw: dict[int, tuple[str, bool]] = {}
        self._spoken = SpokenCaptions(enabled=caps.uses_spoken_reading_groups(self.cfg))
        self._dst_raw: dict[int, tuple[str, bool]] = {}
        self._dst_committed: dict[int, int] = {}
        self._row_mt_error: dict[int, tuple[str, int | None]] = {}
        self._row_mt_error_reason: dict[int, str] = {}
        self._last_event_decision: dict = make_event_decision(accepted=False, reject_reason="", run=None, row_id=0)
        self._row_last_decision: dict[int, dict] = {}
        self._render_stats: dict[str, int] = {
            "reflow_calls": 0,
            "measure_hits": 0,
            "measure_misses": 0,
            "fit_skips": 0,
            "coalesced_drafts": 0,
        }
        self._dst_parts: dict[int, dict[int, CaptionPart]] = {}
        self._mt_preview: Event | None = None
        self._term_items: dict[int, dict[str, dict]] = {}
        self._term_widgets: dict[int, TermStreamItem] = {}
        self._term_ts: dict[int, float] = {}
        self._term_rev: dict[int, int] = {}
        self._term_order: list[int] = []
        self._closed_mt_stream = 0
        self._dst_cover: dict[int, str] = {}
        self._azure_evidence: dict[int, AzureSentenceEvidence] = {}
        self._retired_through = -1
        #: 绘制探针的版本台账（只有 bench 打开时才真正写）。
        #: `_src_rev` 来自事件 `meta.rev`（partial 不带 rev，只有 final/译文有）；
        #: `_shown_*` 是上次交给控件的全文；改写以 `_paint_state` 的已确认文本为准。
        #: `_*_ver` 是显示版本序号，同一版本重绘不会加一。
        #: 迟到旧原文/旧译文的拦截台账（主面板与悬浮字幕条共用判据）
        self._order = RowOrderGuard()
        self._src_rev: dict[int, int] = self._order.src_rev
        self._dst_rev: dict[int, int] = {}
        self._dst_src_rev: dict[int, int] = {}
        #: 译文事件的 `seq`：同一 rev 内把它当「这一次输出」的唯一标识
        self._dst_seq: dict[int, int] = self._order.dst_seq
        #: 原文事件的 `vid`：同一行 A→B→A 时区分第几次输出
        self._src_vid: dict[int, int] = self._order.src_vid
        self._shown_src: dict[int, str] = {}
        self._shown_dst: dict[int, str] = {}
        #: 译文当前是草稿还是定稿：草稿转定稿算新的一版，哪怕文本相同
        self._dst_kind: dict[int, str] = {}
        self._src_ver: dict[int, int] = {}
        self._dst_ver: dict[int, int] = {}
        #: 行级绘制水位：`(seg_id, which) -> {"v": 已画版本号, "text": 已画文本}`。
        #: 同一行的所有块共用一份，保证"上一次真正画出来的版本"是全局的，
        #: 而不是每块各记一份。
        self._paint_state: dict[tuple[int, str], dict] = {}
        self._last_error = ""
        #: 由 Application 注入：排空中关窗先等收尾（见 closeEvent）
        self.close_hook = None
        self._devices = []
        self._device_error = ""
        self._enumerating = False
        # 字幕流显示参数：字号、每块最多几行。块数上限只做内存保护，
        # 留足历史便于回看溯源，不暴露给用户。
        self.stream_font_px = cfg.ui.stream_font_px
        self.stream_source_font_px = cfg.ui.stream_source_font_px
        self.block_lines = max(1, min(6, int(getattr(cfg.ui, "stream_block_lines", 2))))
        self._row_clock = {}
        self.started_at = time.perf_counter()
        self.stream_keep = 400
        # 是否"贴着底看"：用户往上翻就停住，翻回底部才恢复跟随
        self._stick = True
        #: 贴底动画（`ui.motion=soft`）。懒建：目标就是滚动条的 `value` 属性，
        #: 父对象是本面板，控件先销毁时 Qt 会自己停掉，不留野指针。
        self._tail_anim: QPropertyAnimation | None = None
        self._history_anchor: tuple[SegmentItem, int, int] | None = None
        self._history_anchor_timer = QTimer(self)
        self._history_anchor_timer.setSingleShot(True)
        # 范围不变的重排也要恢复锚点，给布局留一拍更新子控件的位置。
        self._history_anchor_timer.setInterval(16)
        self._history_anchor_timer.timeout.connect(self._restore_history_anchor)
        # 首译直绘合并定时器（仅首次可读且跟随底部时触发，执行前复核窗口/代号/跟随状态）
        self._stream_gen = 0
        self._closing = False
        self._first_painted_rows: set[int] = set()
        self._pending_first_paint: dict[int, tuple[int, int]] = {}
        self._first_paint_timer = QTimer(self)
        self._first_paint_timer.setSingleShot(True)
        self._first_paint_timer.setInterval(0)
        self._first_paint_timer.timeout.connect(self._flush_first_paint)
        self._measure_cache: dict[tuple[str, int], object] = {}
        # 拖滑块会连发 valueChanged：攒 400ms 再落盘，别一像素写一次配置
        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(400)
        self._save_timer.timeout.connect(self._flush_save)
        # 窗口宽度变了要重新折行：窗口拖拽会连发 resize，攒一下再算
        self._reflow_timer = QTimer(self)
        self._reflow_timer.setSingleShot(True)
        self._reflow_timer.setInterval(120)
        self._reflow_timer.timeout.connect(self._reflow_all)
        # 逐字 partial 每秒来 20 次，每次都重排会让整块字幕抖。
        # 攒 24ms 一次：肉眼看不出延迟，重排次数掉一个量级。
        self._dirty: set[int] = set()
        self._dirty_timer = QTimer(self)
        self._dirty_timer.setSingleShot(True)
        self._dirty_timer.setInterval(24)
        self._dirty_timer.timeout.connect(self._flush_dirty)
        # 已经封口的行：迟到的草稿一律不收（引擎那边也会挡，这里是第二道）
        self._draft_handoff = DraftHandoff(self)
        self._pairs = PairedCaptions()
        self._local_previews = LocalMtPreviews()
        self._sealed: set[int] = set()

        self.setObjectName("root")
        self.setProperty("captionWorkspace", True)
        self.setWindowTitle(PANEL_TITLE)
        self.setStyleSheet(PANEL_QSS)
        self.resize(1060, 690)
        self.setMinimumSize(740, 480)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        body = QHBoxLayout()
        body.setSpacing(0)
        root.addLayout(body)
        rail = QScrollArea()
        rail.setWidgetResizable(True)
        rail.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        rail.setFixedWidth(278)
        left = QWidget()
        left.setObjectName("rail")
        lv = QVBoxLayout(left)
        lv.setContentsMargins(12, 14, 12, 12)
        lv.setSpacing(5)
        brand = QHBoxLayout()
        self.brand_logo = QLabel()
        self.brand_logo.setFixedSize(30, 30)
        brand.addWidget(self.brand_logo)
        title = QLabel("EchoBridge")
        title.setObjectName("title")
        brand.addWidget(title)
        brand.addStretch()
        lv.addLayout(brand)
        lv.addWidget(self._build_audio_card())
        lv.addWidget(self._build_mode_card())
        lv.addWidget(self._build_language_card())
        lv.addWidget(self._build_engine_card())
        meetings, meeting_layout = self._card("会议管理")
        meeting_actions = QHBoxLayout()
        history = QPushButton(ui_icon("view-history"), "会议记录")
        history.clicked.connect(self.historyRequested)
        meeting_actions.addWidget(history, 1)
        self.retain = QCheckBox("启用")
        self.retain.setAccessibleName("启用会议记录")
        self.retain.setChecked(cfg.ui.retain_meetings)
        self.retain.setToolTip("开启后从下一场开始留存，关闭会取消本场留存。")
        self.retain.toggled.connect(self.retentionChanged)
        meeting_actions.addWidget(self.retain)
        meeting_layout.addLayout(meeting_actions)
        lv.addWidget(meetings)
        lv.addStretch(1)
        links = QHBoxLayout()
        for icon, text, signal in (("view-log", "运行日志", self.logRequested),
                                   ("app-settings", "设置", self.settingsRequested)):
            button = SidebarLinkButton(ui_icon(icon), text)
            button.setIconSize(QSize(16, 16))
            button.clicked.connect(signal)
            links.addWidget(button, 1)
        lv.addLayout(links)
        rail.setWidget(left)
        body.addWidget(rail)
        workspace = QVBoxLayout()
        workspace.setContentsMargins(16, 10, 16, 8)
        workspace.setSpacing(6)
        workspace.addLayout(self._build_header())
        workspace.addWidget(self._build_stream(), 1)
        workspace.addWidget(self._build_metrics())
        body.addLayout(workspace, 1)

        self._sync_from_config()
        style_all_combos(self)

    # ------------------------------------------------------------------ 构建
    def _build_header(self) -> QHBoxLayout:
        h = QHBoxLayout()
        h.setSpacing(10)
        self.status_icon = QLabel()
        h.addWidget(self.status_icon)
        self.pill = QLabel("就绪")
        self.pill.setObjectName("pill")
        self._dropped_shown = False
        self._set_pill("就绪", "#eef2f8", "#6b7684", "status-ready")
        h.addWidget(self.pill)
        self.elapsed = QLabel()
        self.elapsed.setObjectName("sub")
        h.addWidget(self.elapsed)
        h.addStretch(1)
        # 发现新版本才出现：平时不占位置，免得一开机就有个按钮催人升级
        self.btn_update = QPushButton(ui_icon("download-package"), "有新版本")
        self.btn_update.setObjectName("ghost")
        self.btn_update.setIconSize(QSize(16, 16))
        self.btn_update.setToolTip("发现新版本，点击查看并更新")
        self.btn_update.clicked.connect(self.updateRequested)
        self.btn_update.hide()
        h.addWidget(self.btn_update)
        self.btn_end = QPushButton("结束会议")
        self.btn_end.setObjectName("ghost")
        self.btn_end.clicked.connect(self.stopRequested)
        self.btn_end.hide()
        h.addWidget(self.btn_end)
        start = self._build_action()
        theater = QPushButton(ui_icon("view-floating-captions"), "悬浮字幕")
        theater.clicked.connect(self.theaterRequested)
        for button in (theater, start):
            button.setFixedSize(122, 38)
            button.setIconSize(QSize(16, 16))
            button.setStyleSheet("font-size:13px;font-weight:400;")
            h.addWidget(button)
        return h

    # ------------------------------------------------------------------ 更新
    def offer_update(self, version: str) -> None:
        """发现新版本时亮出顶栏入口。**只提示，不打断**：更新由用户点开确认。"""
        self.btn_update.setText(f"新版本 v{version}")
        self.btn_update.show()

    def clear_update(self) -> None:
        self.btn_update.hide()

    def _card(
        self, title: str, action: QWidget | None = None, icon: str | None = None
    ) -> tuple[QFrame, QVBoxLayout]:
        f = QFrame()
        f.setObjectName("card")
        # 卡片样式直接挂在自身上：放进 QScrollArea 后，祖先级 QSS 的
        # QFrame#card 规则在部分平台不生效，实测会出现"卡片透明"
        lay = QVBoxLayout(f)
        lay.setContentsMargins(6, 5, 6, 5)
        lay.setSpacing(4)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)
        if icon:
            symbol = QLabel()
            symbol.setPixmap(ui_icon(icon).pixmap(QSize(16, 16), self.devicePixelRatioF()))
            head.addWidget(symbol)
        lab = QLabel(title)
        lab.setObjectName("cardTitle")
        head.addWidget(lab)
        head.addStretch(1)
        if action is not None:
            head.addWidget(action)
        lay.addLayout(head)
        return f, lay

    def _build_audio_card(self) -> QFrame:
        card, lay = self._card("音频来源")
        row = QHBoxLayout()
        row.setSpacing(8)
        self.btn_loop = QPushButton(ui_icon("input-system-audio", TEXT_SUB, checked=True), "系统声音")
        self.btn_mic = QPushButton(ui_icon("input-microphone", TEXT_SUB, checked=True), "麦克风")
        self.grp = QButtonGroup(self)
        for b in (self.btn_loop, self.btn_mic):
            b.setObjectName("seg")
            b.setCheckable(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            self.grp.addButton(b)
            row.addWidget(b)
        self.btn_loop.clicked.connect(lambda: self._on_source("loopback"))
        self.btn_mic.clicked.connect(lambda: self._on_source("mic"))
        lay.addLayout(row)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self.cmb_dev = QComboBox()
        self.cmb_dev.setAccessibleName("音频设备")
        self.cmb_dev.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.cmb_dev.setPlaceholderText("正在检测设备…")
        self.cmb_dev.setEnabled(False)
        self.cmb_dev.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.cmb_dev.currentIndexChanged.connect(self._on_device)
        self.btn_refresh = QPushButton(ui_icon("device-refresh", TEXT_SUB), "刷新")
        self.btn_refresh.setObjectName("ghost")
        self.btn_refresh.setAccessibleName("刷新音频设备")
        self.btn_refresh.clicked.connect(self.refresh_devices)
        row2.addWidget(self.cmb_dev, 1)
        row2.addWidget(self.btn_refresh)
        lay.addLayout(row2)
        return card

    def _build_mode_card(self) -> QFrame:
        card, lay = self._card("工作模式")
        row = QHBoxLayout()
        row.setSpacing(4)
        self.grp_mode = QButtonGroup(self)
        self.btn_mode_asr = QPushButton(ui_icon("mode-transcribe", TEXT_SUB, checked=True), "语音识别")
        self.btn_mode_interp = QPushButton(ui_icon("mode-interpret", TEXT_SUB, checked=True), "同声传译")
        self.btn_mode_terms = QPushButton(ui_icon("mode-terms", TEXT_SUB, checked=True), "专业术语")
        for btn, mode in (
            (self.btn_mode_asr, "asr"),
            (self.btn_mode_interp, "interp"),
            (self.btn_mode_terms, "terms"),
        ):
            btn.setObjectName("seg")
            btn.setProperty("modeSegment", "true")
            btn.setIconSize(QSize(12, 12))
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, m=mode: self._on_mode(m))
            self.grp_mode.addButton(btn)
            row.addWidget(btn)
        lay.addLayout(row)

        return card

    def _build_language_card(self) -> QFrame:
        card, lay = self._card("语言")
        # 语言/方向：源语言只列「当前引擎听得懂」的，目标语言只列「当前译文来源
        # 能译成」的。下拉里选不到的东西就是做不到的东西——不再靠红字提醒，
        # 因为红字拦不住一个已经点下去的「开始」。
        lang_row = QHBoxLayout()
        lang_row.setSpacing(6)
        self.cmb_src = LanguageComboBox()
        self.cmb_src.setAccessibleName("源语言")
        self.cmb_src.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.cmb_src.currentIndexChanged.connect(self._on_src)
        self.lab_arrow = QPushButton(ui_icon("swap-horizontal"), "")
        self.lab_arrow.setToolTip("互换原文和译文语言")
        self.lab_arrow.clicked.connect(self.swap_languages)
        self.lab_arrow.setObjectName("sub")
        self.cmb_dst = LanguageComboBox()
        self.cmb_dst.setAccessibleName("目标语言")
        self.cmb_dst.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.cmb_dst.currentIndexChanged.connect(self._on_dst)
        lang_row.addWidget(self.cmb_src, 1)
        lang_row.addWidget(self.lab_arrow)
        lang_row.addWidget(self.cmb_dst, 1)
        lay.addLayout(lang_row)

        self.lab_engine = QLabel("")
        self.lab_engine.setObjectName("modeError")
        self.lab_engine.setWordWrap(True)
        lay.addWidget(self.lab_engine)
        return card

    def _model_choice(self, layout, title, handler):
        layout.addWidget(QLabel(title))
        combo = QComboBox()
        combo.setAccessibleName(title)
        combo.setObjectName("modelChoice")
        combo.setItemDelegate(PricingDelegate(combo))
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        combo.currentIndexChanged.connect(lambda _: handler(combo.currentData()))
        layout.addWidget(combo)
        return combo

    def _populate_model_combo(self, combo, groups, key_fn):
        combo.blockSignals(True)
        try:
            combo.clear()
            for name, choices in groups:
                if not choices:
                    continue
                combo.addItem(name)
                heading = combo.model().item(combo.count() - 1)
                heading.setFlags(Qt.ItemFlag.NoItemFlags)
                font = combo.font()
                font.setBold(True)
                heading.setFont(font)
                icon = {"本地": "engine-local", "云端": "engine-cloud"}.get(name)
                if icon:
                    heading.setIcon(ui_icon(icon))
                    heading.setData(icon, Qt.UserRole + 1)
                for key, cap in choices:
                    label = display_label(self.cfg, key_fn(key))
                    combo.addItem(label, key)
                    set_model_item(combo, combo.count() - 1, cap, label)
        finally:
            combo.blockSignals(False)
        view = combo.view()
        view.setMinimumWidth(view.sizeHintForColumn(0) + 48)

    def _ordered_asr_choices(self, hidden: set[str], local: bool, *,
                             ignore_hidden: bool = False):
        keys = [
            asr_key(key) for _, key in ENGINE_CHOICES
            if (key in caps.LOCAL_ASR) == local
            and (ignore_hidden or asr_key(key) not in hidden)
        ]
        ordered = ordered_model_keys(
            self.cfg, "asr_local" if local else "asr_cloud", keys,
        )
        out = []
        for model_key in ordered:
            provider = model_key.removeprefix("asr:")
            out.append((provider, caps.ASR_CAPS[provider]))
        return out

    def _ordered_mt_choices(self, hidden: set[str], local: bool):
        if local:
            tags = [
                tag for tag in dict.fromkeys(
                    (*LOCAL_MT_MODELS, *self.cfg.local_mt.profiles, self.cfg.local_mt.model))
                if tag and mt_key("local/" + tag) not in hidden
            ]
            keys = [mt_key("local/" + tag) for tag in tags]
            group = "mt_local"
        else:
            keys = [
                mt_key(key) for _, key in caps.mt_choices()
                if key not in ("llamacpp", "passthrough") and mt_key(key) not in hidden
            ]
            group = "mt_cloud"
        ordered = ordered_model_keys(self.cfg, group, keys)
        out = []
        for model_key in ordered:
            choice = model_key.removeprefix("mt:")
            out.append((choice, caps.mt_choice(choice, self.cfg)))
        return out

    def _rebuild_model_choices(self) -> None:
        """按设置页的勾选/改名/拖动排序重建主页两个模型下拉。"""
        hidden = hidden_keys(self.cfg)
        local_asr = self._ordered_asr_choices(hidden, True)
        cloud_asr = self._ordered_asr_choices(hidden, False)
        if not local_asr and not cloud_asr:
            # 手改配置把所有识别模型都隐藏时仍给一个可用目录，避免下拉全空。
            local_asr = self._ordered_asr_choices(hidden, True, ignore_hidden=True)
            cloud_asr = self._ordered_asr_choices(hidden, False, ignore_hidden=True)
        local_mt = self._ordered_mt_choices(hidden, True)
        cloud_mt = self._ordered_mt_choices(hidden, False)
        self._populate_model_combo(
            self.cmb_engine, [("云端", cloud_asr), ("本地", local_asr)], asr_key,
        )
        self._populate_model_combo(
            self.cmb_mt,
            [("本地", local_mt), ("云端", cloud_mt),
             ("其他", [("passthrough", caps.MT_CAPS["passthrough"])])],
            mt_key,
        )

    def _build_engine_card(self) -> QFrame:
        self.local_mt_light = QLabel()
        self.local_mt_light.hide()
        card, lay = self._card("引擎", action=self.local_mt_light)
        self.cmb_engine = self._model_choice(lay, "识别引擎", self._on_engine)
        self.cmb_mt = self._model_choice(lay, "翻译引擎", self._choose_mt)
        lay.addWidget(QLabel("术语引擎"))
        self.cmb_terms = QComboBox()
        self.cmb_terms.setAccessibleName("术语引擎")
        self.cmb_terms.setObjectName("modelChoice")
        self.cmb_terms.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        for label, value in (
            ("DeepSeek（独立密钥）", "deepseek"),
            ("LLM（跟随翻译配置）", "llm"),
            ("自定义 OpenAI 兼容", "custom"),
        ):
            self.cmb_terms.addItem(label, value)
        self.cmb_terms.setToolTip(
            "术语二次识别与术语翻译使用的模型；独立于识别引擎和翻译引擎。\n"
            "密钥、模型与自定义接口在 设置 → 专业术语 中配置。"
        )
        self.cmb_terms.currentIndexChanged.connect(
            lambda _: self._on_terms_engine(self.cmb_terms.currentData())
        )
        lay.addWidget(self.cmb_terms)
        # 用量：官方没有额度查询接口，这里显示的是本地累计的送检音频时长
        self.cloud_usage = QWidget()
        usage_row = QHBoxLayout(self.cloud_usage)
        usage_row.setContentsMargins(0, 0, 0, 0)
        usage_row.setSpacing(6)
        self.lab_usage = QLabel("本次 00:00 · 今日 00:00\n累计 00:00")
        self.lab_usage.setObjectName("sub")
        self.lab_usage.setWordWrap(True)
        self.lab_usage.setToolTip(
            "本地累计的「送进识别器的音频时长」，按时长计费的引擎和账单口径一致。\n"
            "各家的剩余额度只能在控制台看，点右边按钮直达。"
        )
        btn_quota = QPushButton(ui_icon("view-quota", TEXT_SUB), "额度")
        btn_quota.setObjectName("ghost")
        btn_quota.setToolTip("打开该引擎的额度页面")
        btn_quota.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_quota.clicked.connect(self.quotaRequested.emit)
        usage_row.addWidget(self.lab_usage, 1)
        usage_row.addWidget(btn_quota)
        lay.addWidget(self.cloud_usage)
        return card

    def set_local_mt_light(self, state: str, model: str) -> None:
        if not state:
            self.local_mt_light.hide()
            return
        color = "#187444" if state == "已就绪" else "#b32636"
        self.local_mt_light.setStyleSheet(f"color:{color};font-size:12px;")
        self.local_mt_light.setText(f"● 本地翻译 {state}")
        self.local_mt_light.setAccessibleName(f"本地翻译 {model} {state}")
        self.local_mt_light.setToolTip(f"{model} · {state}")
        self.local_mt_light.show()

    def update_usage(self, text: str) -> None:
        self.lab_usage.setText(text)
        if self.running:
            seconds = max(0,int(time.perf_counter() - self.started_at))
            self.elapsed.setText(f"{seconds//60:02}:{seconds%60:02}")

    def _build_action(self) -> QWidget:
        self.btn_start = QPushButton(ui_icon("session-start", "#ffffff"), "开始同传")
        self.btn_start.setObjectName("primary")
        self.btn_start.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_start.clicked.connect(self._on_action)
        return self.btn_start

    def _build_metrics(self) -> QFrame:
        card = QFrame()
        card.setObjectName("metrics")
        row = QHBoxLayout(card)
        row.setContentsMargins(12, 7, 12, 7)
        row.setSpacing(10)
        unit = QLabel("延迟 / ms")
        unit.setObjectName("cardTitle")
        row.addWidget(unit)
        self.m_first = MetricTile("原文首字")
        self.m_draft = MetricTile("译文首字")
        self.m_final = MetricTile("落句")
        self.m_mt = MetricTile("翻译")
        self.m_e2e = MetricTile("可见")
        for t in (self.m_first, self.m_draft, self.m_final, self.m_mt, self.m_e2e):
            row.addWidget(t)
        reading = QPushButton("阅读设置")
        reading.setObjectName("readingOptions")
        menu = QMenu(reading)
        menu.setObjectName("readingMenu")
        controls = QWidget()
        controls.setLayout(self._build_reading_controls())
        action = QWidgetAction(menu)
        action.setDefaultWidget(controls)
        menu.addAction(action)
        reading.setMenu(menu)
        row.addWidget(reading)
        return card

    def _build_stream(self) -> QFrame:
        card = QFrame()
        card.setObjectName("captionSurface")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(9, 7, 9, 7)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.viewport().setAutoFillBackground(False)
        self.scroll.setStyleSheet("background: transparent; border: none;")
        inner = QWidget()
        inner.setObjectName("scrollBody")
        self.stream = QVBoxLayout(inner)
        self.stream.setContentsMargins(0, 0, 4, 0)
        self.stream.setSpacing(0)
        self.stream.addStretch(1)
        self.scroll.setWidget(inner)
        bar = self.scroll.verticalScrollBar()
        # 不能自己算 maximum()：加完控件后布局还没算，maximum() 还是旧值，
        # 设过去的等于没设。等 Qt 把范围算好会发 rangeChanged，那时再贴底。
        bar.rangeChanged.connect(self._follow_tail)
        bar.valueChanged.connect(self._track_stick)
        lay.addWidget(self.scroll, 1)
        self.empty = QLabel(self.EMPTY_TIP)
        self.empty.setObjectName("emptyState")
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setWordWrap(True)
        self.stream.insertWidget(0, self.empty)
        self.stream.setSpacing(self.cfg.ui.stream_row_gap)
        return card

    def _build_reading_controls(self) -> QGridLayout:
        grid = QGridLayout()
        grid.setContentsMargins(12, 10, 12, 10)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)

        # 主界面字幕流的阅读设置。
        def control(row, title, minimum, maximum):
            label = QLabel(title)
            label.setObjectName("sub")
            grid.addWidget(label, row, 0)
            slider = QSlider(Qt.Orientation.Horizontal)
            slider.setAccessibleName(title)
            slider.setRange(minimum, maximum)
            slider.setFixedWidth(116)
            grid.addWidget(slider, row, 1)
            value = QLabel()
            value.setObjectName("sub")
            value.setMinimumWidth(34)
            value.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            grid.addWidget(value, row, 2)
            return slider, value

        self.sld_source_font, self.lab_source_font = control(0, "原文字号", 11, 40)
        self.sld_stream_font, self.lab_stream_font = control(1, "译文字号", 11, 40)
        self.sld_source_font.valueChanged.connect(self._on_stream_font)
        self.sld_stream_font.valueChanged.connect(self._on_stream_font)
        self.sld_lines, self.lab_lines = control(2, "分块行数", 1, 6)
        self.sld_lines.setAccessibleName("无标点字幕的每块行数")
        self.sld_lines.setToolTip(
            "没有标点的一长串，每块最多几行——正常句子是完整一块，多高都不拆。\n"
            "每个字幕块固定装一句（iTour 口径）：行只在真句末换行，块边界就落在句号上。\n"
            "只改界面怎么排，识别和翻译完全不受影响。"
        )
        self.sld_lines.valueChanged.connect(self._on_block_lines)
        self.lab_lines.setText(f"{self.block_lines} 行")
        gap, gap_value = control(3, "字幕段间距", 0, 32)
        gap.valueChanged.connect(lambda px: gap_value.setText(f"{px} px"))
        gap.setValue(self.cfg.ui.stream_row_gap)
        gap_value.setText(f"{gap.value()} px")
        gap.valueChanged.connect(self._change_gap)
        return grid

    # ------------------------------------------------------------------ 状态
    def _change_gap(self, gap: int) -> None:
        self.cfg.ui.stream_row_gap = gap
        self.stream.setSpacing(gap)
        self._save_ui()

    def _save_ui(self) -> None:
        """显示类设置延后落盘：拖滑块时不至于每一像素写一次 config.json。"""
        self._save_timer.start()

    def _flush_save(self) -> None:
        try:
            self.cfg.save()
        except Exception:
            pass

    def _on_stream_font(self) -> None:
        self.stream_source_font_px = self.sld_source_font.value()
        self.stream_font_px = self.sld_stream_font.value()
        self.lab_source_font.setText(str(self.stream_source_font_px))
        self.lab_stream_font.setText(str(self.stream_font_px))
        self.cfg.ui.stream_source_font_px = self.stream_source_font_px
        self.cfg.ui.stream_font_px = self.stream_font_px
        for item in self._flat:
            item.apply_font(self.stream_font_px, self.stream_source_font_px)
        # 字号变了，一行能放的字数也变了，必须重新折行
        self._reflow_all()
        self._save_ui()

    def _on_block_lines(self, n: int) -> None:
        """每块最多几行。纯界面参数，改完立刻重排，不碰识别器。"""
        self.block_lines = max(1, min(6, int(n)))
        self.cfg.ui.stream_block_lines = self.block_lines
        self.lab_lines.setText(f"{self.block_lines} 行")
        self._reflow_all()
        self._save_ui()

    # -------------------------------------------------------- 字幕流分块
    def _text_width(self) -> int:
        """一块字幕能用的像素宽度（跟着窗口走）。"""
        w = self.scroll.viewport().width() if getattr(self, "scroll", None) else 0
        if w < 80:
            w = 640
        # 减掉滚动条和右边距：宁可早切一行，也不要让 Qt 再折出第三行
        return max(80, int(w) - 18 - 55)

    def render_perf_summary(self) -> dict[str, int]:
        """返回主窗排版/字体测量缓存与跳过统计。"""
        return dict(self._render_stats)

    def _measure(self, px: int):
        size = max(11, int(px))
        try:
            dpr = round(float(self.devicePixelRatioF()), 2)
        except Exception:
            dpr = 1.0
        key = (self.font().family(), size, dpr)
        cached = self._measure_cache.get(key)
        if cached is not None:
            self._render_stats["measure_hits"] += 1
            return cached
        self._render_stats["measure_misses"] += 1
        font = QFont(self.font())
        font.setPixelSize(size)
        fn = QFontMetrics(font).horizontalAdvance
        self._measure_cache[key] = fn
        return fn

    def _block_sentences(self) -> int:
        """每块几句。**英文本 2 句，中文 1 句**（`caption_unit_sentences`）。

        以前按源语言给 3 句（拉丁）/ 2 句（中文），前提是"行里装的都是完整句"；
        可识别层把云端在停顿处补的句号当句末，行本身就被切在半句上，再按 3 句
        分块，一块里就是"两句半 + 下一句的前半截"。后来改成一句一块。

        现在行（`RowAssembler`）只在真句末换行，块边界天然落在句号上，
        按 2 句分块不会切错句，只是块变高——要的就是这个：英文讲者语速快、
        停顿不规律，一句一块会让上一句还没读完就被下一句顶走，接不上上下文。

        值必须和字幕条共用同一个判据（`subtitle.caption_unit_sentences`）：
        两个视图口径不同，观众看到的就是"上面一大坨、下面一段段"。
        """
        return caption_unit_sentences(self.cfg) * BLOCK_SENTENCES

    def _queue_reflow(self, seg_id: int) -> None:
        """把这一行标脏，50ms 后统一重排（逐字 partial 用）。"""
        self._dirty.add(seg_id)
        if not self._dirty_timer.isActive():
            self._dirty_timer.start()

    def _flush_dirty(self) -> None:
        dirty, self._dirty = self._dirty, set()
        for seg_id in dirty:
            self._reflow(seg_id)

    def _caption_blocks(
        self, seg_id: int, src: str, dst: str, draft: bool, preview: Event | None,
    ) -> tuple[list[str], list[str], list[bool]]:
        """Match translations to source units before wrapping them to the panel width."""
        units = live_caption_units(src, self.cfg)
        covered = self._dst_cover.get(seg_id, "")
        covered_units = live_caption_units(covered, self.cfg) if translation_fits(self.cfg, covered, src) else []
        targets = exact_caption_targets(self.cfg, covered_units, dst, partial=draft)
        if (not targets and not draft and dst
                and (caps.uses_caption_zh_audit(self.cfg) or caps.uses_caption_en_audit(self.cfg))
                and translation_fits(self.cfg, covered, src)):
            units, covered_units, targets = final_caption_layout(
                self.cfg, src, covered, dst, units, covered_units, self._dst_parts.get(seg_id, {}),
            )
        src_blocks, dst_blocks, draft_flags = [], [], []
        measure_src = self._measure(self.stream_source_font_px)
        measure_dst = self._measure(self.stream_font_px)
        width = self._text_width()
        for index, unit in enumerate(units):
            target = ""
            if index < len(targets) and translation_fits(self.cfg, covered_units[index], unit):
                target = targets[index]
            target, unit_draft = caption_target(
                self.cfg, index, unit, target, draft, self._order.dst_seq.get(seg_id, 0),
                self._dst_parts.get(seg_id, {}).get(index), preview,
                aligned_final=bool(targets) and not draft,
            )
            sources, translations = align_blocks(unit, target, measure_src, measure_dst, width,
                                                 self.block_lines, max_sentences=max(1, len(split_sentences(unit))))
            src_blocks.extend(sources)
            dst_blocks.extend(translations or [""] * len(sources))
            draft_flags.extend([unit_draft] * len(sources))
        if dst and covered_units and not targets:
            # A whole-row translation without matching sentence boundaries stays together.
            # 按句块补齐后如果每一块都已有可读译文，与悬浮条同口径不再追加重复的无原文整行块。
            if (self.cfg.asr.provider not in ("google", "gemini_transcribe")
                    and not caps.uses_qwen_zh_audit(self.cfg)
                    and not caps.uses_caption_en_audit(self.cfg)) or any(not t.strip() for t in dst_blocks):
                src_blocks.append("")
                dst_blocks.append(dst)
                draft_flags.append(draft)
        return src_blocks, dst_blocks, draft_flags

    def _snap_tail_to_bottom(self) -> None:
        """urgent 首译落位后立即贴底（严格仅在跟随底部且窗口存活时生效，绝不打断历史回看）。"""
        if not self._stick or self._closing:
            return
        bar = self.scroll.verticalScrollBar()
        self._stop_tail_anim()
        try:
            self.stream.activate()
            body = self.scroll.widget()
            need_h = max(self.scroll.viewport().height(), self.stream.minimumSize().height())
            if body.height() != need_h:
                body.resize(body.width(), need_h)
        except Exception:
            pass
        if self._stick and bar.value() != bar.maximum():
            bar.setValue(bar.maximum())

    def _paint_first_translation_soon(self, seg_id: int) -> None:
        """首条可读译文落位后，在事件循环下一拍仅在跟随底部时贴底并 repaint 可见 dst。

        复用单个单次定时器合并冗余调度；执行前复核窗口存活、运行代号、行版本、
        跟随状态与视口可见性，彻底消除回看被拉底与销毁后悬空回调。
        """
        if self._closing or not self._stick:
            return
        self._pending_first_paint[seg_id] = (self._stream_gen, self._order.dst_seq.get(seg_id, 0))
        if not self._first_paint_timer.isActive():
            self._first_paint_timer.start()

    def _flush_first_paint(self) -> None:
        pending, self._pending_first_paint = self._pending_first_paint, {}
        if not pending or self._closing or not self.isVisible():
            return
        # 排队期间若用户已上翻回看历史，立即放弃贴底与重绘，绝不抢回底部或翻回 _stick=True。
        if not self._stick:
            return
        cur_gen = self._stream_gen
        valid_ids: list[int] = []
        for seg_id, (gen, seq) in pending.items():
            if gen != cur_gen or seg_id not in self._blocks:
                continue
            if self._order.dst_seq.get(seg_id, 0) < seq:
                continue
            valid_ids.append(seg_id)
        if not valid_ids:
            return
        self._snap_tail_to_bottom()
        if not self._stick or self._closing:
            return
        vp_rect = self.scroll.viewport().rect()
        for seg_id in valid_ids:
            painted_any = False
            for row in self._blocks.get(seg_id, ()):
                if not row.isVisible() or not row.dst.isVisible():
                    continue
                if row.dst.text().strip() in ("", "…"):
                    continue
                pos = row.mapTo(self.scroll.viewport(), QPoint())
                row_rect = QRect(pos, row.size())
                if row_rect.intersects(vp_rect):
                    row.dst.repaint()
                    painted_any = True
            if painted_any:
                self._first_painted_rows.add(seg_id)

    def _reflow(self, seg_id: int) -> None:
        """按当前字号和宽度，把这一段的原文/译文重新摊成若干块。"""
        if seg_id not in self._src_raw:
            return
        src, src_ph = self._src_raw[seg_id]
        dst, dst_draft = self._dst_raw.get(seg_id, ("", False))
        raw_dst = dst
        # 展示层归一罕见连字符（U+2011 → "-"），见 display_safe_text：
        # 否则 Windows 上第一次同步量它的字宽会卡 ~0.8–1s（round2 S3-zhfin 954.6ms）。
        src = display_safe_text(src)
        dst = display_safe_text(dst)
        preview = self._mt_preview
        if preview is not None and preview.seg_id != seg_id:
            preview = None
        captioned = caps.uses_live_caption_units(self.cfg)
        segment = uses_local_mt(self.cfg)
        reading_first = caps.uses_reading_first_mai_zh(self.cfg)
        if (
            not segment and not captioned and preview is not None
            and ((reading_first and not dst) or len(split_sentences(src)) == 1)
            and is_prefix_version(preview.meta.get("cover_text") or "", src)
            and not self._order.stale_translation(seg_id, preview.meta)
            and (not dst or dst_draft or self._order.newer_than_shown(seg_id, preview.meta))
        ):
            dst, dst_draft = preview.text, True
        azure = self.cfg.asr.provider == "azure_translate"
        dst_chunks = []
        draft_flags = []
        group_ids: list[tuple[int, int, int]] | None = None
        direct = caps.uses_direct_turn_interp(self.cfg)
        spoken = self._spoken.handles(seg_id)
        if direct:
            # 直通路径：1 seg_id = 1 控件（原文在上 + 译文在下），稳定折行不回跳。
            width = self._text_width()
            src_wrapped = "\n".join(wrap_lines(
                src, self._measure(self.stream_source_font_px), width,
                balance_tail=False, han_words=False,
            ))
            dst_wrapped = (
                "\n".join(wrap_lines(
                    dst, self._measure(self.stream_font_px), width,
                    balance_tail=False, han_words=False,
                ))
                if dst.strip() else ""
            )
            src_chunks = [src_wrapped] if (src_wrapped.strip() or dst_wrapped.strip()) else []
            dst_chunks = [dst_wrapped] if src_chunks else []
            draft_flags = [dst_draft] if dst_chunks else []
        elif spoken:
            group_ids, units, targets = self._spoken.groups_with_ids(seg_id, src, dst)
            width = self._text_width()
            src_chunks = ["\n".join(wrap_lines(u, self._measure(self.stream_source_font_px), width,
                                                han_words=caps.uses_gemini_zh_audit(self.cfg)))
                          for u in units]
            dst_chunks = ["\n".join(wrap_lines(t, self._measure(self.stream_font_px), width))
                          for t in targets]
            draft_flags = [dst_draft] * len(targets)
        elif segment:
            preview = self._local_previews.visible(seg_id, self._order.dst_seq.get(seg_id, 0))
            units, targets, dst_draft = local_caption_groups(
                src, self._dst_cover.get(seg_id, ""), dst, dst_draft, preview,
                self._local_previews.confirmed_source.get(seg_id, "") if self.cfg.asr.provider == "google" else None,
                cfg=self.cfg,
            )
            src_chunks = []
            for index, unit in enumerate(units):
                target = targets[index] if index < len(targets) else ""
                sources, translations = align_blocks(
                    unit, target, self._measure(self.stream_source_font_px),
                    self._measure(self.stream_font_px), self._text_width(), self.block_lines,
                    max_sentences=max(1, len(split_sentences(unit))),
                )
                src_chunks.extend(sources)
                dst_chunks.extend(translations or [""] * len(sources))
            dst = " ".join(chunk.strip() for chunk in targets if chunk)
        elif captioned:
            if preview is not None and "caption_index" not in preview.meta and (
                len(split_sentences(preview.meta.get("cover_text") or "")) != 1
                or self._order.stale_translation(seg_id, preview.meta)
            ):
                preview = None
            src_chunks, dst_chunks, draft_flags = self._caption_blocks(seg_id, src, dst, dst_draft, preview)
        elif azure and dst:
            src_chunks, _, dst_chunks = azure_sentence_pairs(
                src, self._dst_cover.get(seg_id, ""), dst, self._azure_evidence.get(seg_id),
                allow_new_cuts=dst_draft, cfg=self.cfg,
            )
        if not direct and not spoken and not captioned and not dst_chunks:
            if caps.uses_reading_first_mai_zh(self.cfg):
                width = self._text_width()
                src_wrapped = "\n".join(wrap_lines(src, self._measure(self.stream_source_font_px), width))
                dst_wrapped = (
                    "\n".join(wrap_lines(dst, self._measure(self.stream_font_px), width))
                    if dst.strip()
                    else ""
                )
                src_chunks = [src_wrapped] if src_wrapped.strip() else []
                dst_chunks = [dst_wrapped] if dst_wrapped else [""] * len(src_chunks)
            else:
                src_chunks, dst_chunks = align_blocks(
                    src,
                    "" if azure else dst,
                    self._measure(self.stream_source_font_px),
                    self._measure(self.stream_font_px),
                    self._text_width(),
                    self.block_lines,
                    max_sentences=self._block_sentences(),
                    # 译文只落到它真翻过的块上：行还在长时多出来的块留空，
                    # 与悬浮字幕条的 `…` 同一个口径（否则一边有字、一边空着）。
                    covered="" if azure else self._dst_cover.get(seg_id, ""),
                    # 草稿还在流：比原文短时只往前发，不把上一句的译文借给新块。
                    partial=dst_draft,
                )
        if direct and self._blocks.get(seg_id) and self._draft_handoff.waiting(seg_id, bool(dst.strip())):
            return
        if (
            (segment or (caps.uses_reading_first_mai_zh(self.cfg) and self._blocks.get(seg_id)))
            and self._draft_handoff.waiting(seg_id, any(c.strip() for c in dst_chunks))
        ):
            return
        audited_zh = caps.uses_caption_zh_audit(self.cfg)
        audited_en = caps.uses_caption_en_audit(self.cfg)
        if (
            not spoken
            and (audited_zh or audited_en)
            and self._blocks.get(seg_id)
        ):
            has_ready = bool(dst_chunks) and (
                all(c.strip() for c in dst_chunks)
                or (bool(dst.strip()) and any(c.strip() for c in dst_chunks))
            )
            if (has_ready and (caps.uses_qwen_zh_audit(self.cfg) or audited_en)
                    and seg_id in self._draft_handoff.timers
                    and not dst.strip() and preview is not None):
                prev_len = sum(len(r.dst.text().strip()) for r in self._blocks.get(seg_id, ()))
                next_len = sum(len(c.strip()) for c in dst_chunks)
                min_prev = 8 if audited_en else 12
                if prev_len >= min_prev and next_len < int(prev_len * 0.75):
                    has_ready = False
            if self._draft_handoff.waiting(seg_id, has_ready):
                return
        paired = None
        if not direct and not spoken and caption_unit_sentences(self.cfg) == 2 and len(src_chunks) == 1:
            target = dst_chunks[0] if dst_chunks else ""
            if target and "".join(target.split()) == "".join(dst.split()):
                target = dst
            cell = RowCaption(src, src_ph, target,
                              draft_flags[0] if draft_flags else dst_draft)
            paired = self._pairs.project(seg_id, cell)
            if paired:
                seg_id, second, cell = paired
                self._resize_blocks(second, 0)
                src, src_ph, dst, dst_draft = cell
                width = self._text_width()
                src_chunks = ["\n".join(wrap_lines(src, self._measure(self.stream_source_font_px), width))]
                dst_chunks = ["\n".join(wrap_lines(dst, self._measure(self.stream_font_px), width))]
                draft_flags = [dst_draft]
        else:
            other = self._pairs.drop(seg_id)
            if other is not None:
                self._queue_reflow(other)
        live_google = segment and self.cfg.asr.provider == "google"
        previous_height = sum(item.height() for item in self._blocks.get(seg_id, ())) if live_google else 0
        self._remember_history_anchor(seg_id)
        keep_ids = group_ids[-self.stream_keep:] if group_ids else None
        items = self._resize_blocks(seg_id, min(len(src_chunks), self.stream_keep), group_ids=keep_ids)
        committed_lengths = chunk_committed_lengths(
            dst if paired else raw_dst, dst_chunks, self._dst_committed.get(seg_id)
        )
        probe_src = probe_dst = None
        # Native row timing joins require an exact row/source identity.
        if bench.ENABLED and not paired and len(items) == len(src_chunks):
            if src_chunks:
                probe_src = self._display_probe(
                    seg_id, "src", src, items, src_chunks,
                    color=SegmentItem._SRC_PLACEHOLDER_COLOR if src_ph else "",
                )
            if dst_chunks and any(dst_chunks):
                if captioned:
                    dst = " ".join(chunk.strip() for chunk in dst_chunks if chunk)
                    dst_draft = any(flag for chunk, flag in zip(dst_chunks, draft_flags) if chunk)
                probe_dst = self._display_probe(
                    seg_id, "dst", dst, items, dst_chunks, draft=dst_draft,
                    color=SegmentItem._DST_DRAFT_COLOR if dst_draft else SegmentItem._DST_FINAL_COLOR,
                    block_colors=[SegmentItem._DST_DRAFT_COLOR if flag else SegmentItem._DST_FINAL_COLOR
                                  for flag in draft_flags],
                )
        w = self._text_width()
        # 历史裁的是最早的块，剩余控件仍然承接这一行的末尾（包括独立译文）。
        for i, item in enumerate(items, start=len(src_chunks) - len(items)):
            if i == 0:
                seconds = max(0,int(self._row_clock.get(seg_id,self.started_at) - self.started_at))
                item.timestamp.setText(f"{seconds//60:02}:{seconds%60:02}")
            else:
                item.timestamp.clear()
            item.set_source(
                src_chunks[i] if i < len(src_chunks) else "",
                placeholder=src_ph,
                probe=probe_src,
            )
            err_state = self._row_mt_error.get(seg_id, ("", None))[0]
            item.set_target(
                dst_chunks[i] if i < len(dst_chunks) else "",
                draft=draft_flags[i] if draft_flags else dst_draft,
                probe=probe_dst,
                committed_len=committed_lengths[i] if i < len(committed_lengths) else None,
                error_state=err_state,
            )
            # 文本变了就得重算高度：QLabel 的 sizeHint 在 wordWrap 下会少报一行，
            # 三行的原文只显示两行，末行被直接裁掉
            item.fit_height(w)
        margins = self.stream.contentsMargins()
        padding = 0
        if live_google and self._stick and self.scroll.verticalScrollBar().maximum() > 0:
            # A shorter final frees space below the live row. Keep it there so
            # earlier sentences stay put, then consume it as the next text grows.
            freed = previous_height - sum(item.height() for item in items)
            padding = min(self.scroll.viewport().height() // 3, max(0, margins.bottom() + freed))
        if margins.bottom() != padding:
            self.stream.setContentsMargins(margins.left(), margins.top(), margins.right(), padding)
        if live_google and self._stick and self.scroll.isVisible():
            # QScrollArea updates its range on the next layout pass. Commit the
            # new content height before the revised labels can paint at the old offset.
            self.stream.activate()
            body = self.scroll.widget()
            body.resize(body.width(), max(self.scroll.viewport().height(), self.stream.minimumSize().height()))
        if self._history_anchor is not None and not self._history_anchor_timer.isActive():
            self._history_anchor_timer.start()

    def _display_probe(
        self, seg_id: int, which: str, text: str,
        items: list[SegmentItem], chunks: list[str], *, color: str, draft: bool = False,
        block_colors: list[str] | None = None,
    ) -> dict:
        """建立行版本和待验证的块。相同外观可沿用该块已有的绘制证据。"""
        shown = (self._shown_src if which == "src" else self._shown_dst)
        vers = (self._src_ver if which == "src" else self._dst_ver)
        prev = shown.get(seg_id, "")
        vid = int(self._src_vid.get(seg_id) or 0) if which == "src" else 0
        # 译文还要看 `kind`：草稿转定稿时文本可能一字不差，但那是**新的一版**
        # （观众看到它从灰变黑）。只看文本会让这一版没有绘制记录，L6 配不上。
        kind = ""
        if which == "dst":
            kind = "draft" if draft else "final"
            if kind != self._dst_kind.get(seg_id, ""):
                self._dst_kind[seg_id] = kind
                vers[seg_id] = vers.get(seg_id, 0) + 1
                shown[seg_id] = text
                prev = text
        if text != prev:
            shown[seg_id] = text
            vers[seg_id] = vers.get(seg_id, 0) + 1
        state = self._paint_state.setdefault((seg_id, which), {"v": 0, "text": ""})
        probe = {
            # 原文用事件带来的 `vid`（引擎按行发的输出序号），没有才退回本地计数。
            # 这样"A→B→A 只画了第三次"时，首条 partial（vid=1）配不上第三次（vid=3）。
            "v": vid or vers.get(seg_id, 0),
            "n": len(text),
            "h": bench.digest(text),
            "text": text,
            "state": state,
            "pending": {
                id(item): (chunk, paint_color)
                for item, chunk, paint_color in zip(items, chunks, block_colors or [color] * len(chunks))
                if chunk and item._painted.get(which) != (chunk, paint_color)
            },
        }
        if which == "src":
            probe["rev"] = int(self._src_rev.get(seg_id) or 0)
            probe["vid"] = vid or None
        else:
            probe["rev"] = int(self._dst_rev.get(seg_id) or 0)
            probe["src_rev"] = int(self._dst_src_rev.get(seg_id) or 0)
            # 同 rev 内 A→B→A 会重译三次，rev+指纹都一样；只有 seq 能分开。
            probe["seq"] = int(self._dst_seq.get(seg_id) or 0)
            # 同 rev 的草稿和定稿必须分开：只看 rev 会把草稿的绘制配给终译。
            # 字段名用 `tkind`：`bench.note(kind, **fields)` 的第一个位置参数
            # 就叫 `kind`，再传 `kind=` 会直接 TypeError。
            probe["tkind"] = "draft" if draft else "final"
        return probe

    def _reflow_all(self) -> None:
        """字号/行数/窗口宽度变了：把所有还在屏幕上的段重排一遍。"""
        if not getattr(self, "_src_raw", None) and not getattr(self, "_dst_raw", None):
            return
        for seg_id in dict.fromkeys([*self._src_raw, *self._dst_raw]):
            self._reflow(seg_id)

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
        items = self._blocks.get(row_id)
        if not items:
            return "offscreen"
        vp = self.scroll.viewport()
        vp_rect = vp.rect()
        any_intersect = False
        any_clipped = False
        for item in items:
            if not item.isVisible():
                continue
            top_left = item.mapTo(vp, QPoint(0, 0))
            rect = QRect(top_left, item.size())
            if rect.intersects(vp_rect):
                any_intersect = True
                if rect.top() < vp_rect.top() or rect.bottom() > vp_rect.bottom():
                    any_clipped = True
        if not any_intersect:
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

    def transcript_row(self, row):
        source = self._src_raw.get(row, ("",False))[0]
        target = self._dst_raw.get(row, ("",False))[0]
        if not target and source:
            parts = self._dst_parts.get(row, {})
            if parts:
                units = live_caption_units(source,self.cfg)
                target = " ".join(part.text for i,part in sorted(parts.items())
                                  if i < len(units) and translation_fits(self.cfg,part.source,units[i]))
        if not target and (paired := self._pairs.translations.get(row)):
            target = paired.text
        return source,target

    def _resize_blocks(
        self, seg_id: int, n: int, *, group_ids: list[tuple[int, int, int]] | None = None,
    ) -> list[SegmentItem]:
        items = self._blocks.setdefault(seg_id, [])
        if group_ids is not None and len(group_ids) == n:
            by_key = {item.group_key: item for item in items if item.group_key is not None}
            if by_key and any(gid in by_key for gid in group_ids):
                keep_set = set(group_ids)
                for item in list(items):
                    if item.group_key is not None and item.group_key not in keep_set:
                        items.remove(item)
                        self._drop(item)
        if len(items) < n:
            insert_at = 0
            for row_id in self._src_raw:
                insert_at += len(self._blocks.get(row_id, ()))
                if row_id == seg_id:
                    break
        while len(items) < n:
            item = SegmentItem(seg_id, self.stream_font_px, self.stream_source_font_px)
            items.append(item)
            self._flat.insert(insert_at, item)
            self.stream.insertWidget(insert_at + 1, item)  # 待命提示占第 0 项
            insert_at += 1
        while len(items) > n:
            self._drop(items.pop())
        if group_ids is not None and len(group_ids) == len(items):
            for item, gid in zip(items, group_ids):
                item.group_key = gid
        if n:
            self.empty.hide()
        self._trim_stream()
        return items

    def _drop(self, item: SegmentItem) -> None:
        item.hide()
        if item in self._flat:
            self._flat.remove(item)
        self.stream.removeWidget(item)
        item.deleteLater()

    def _trim_stream(self) -> None:
        """块数超上限（只是内存保护）就丢最早的块；整块淘汰，不切半块。"""
        while len(self._flat) > self.stream_keep:
            item = self._flat.pop(0)
            items = self._blocks.get(item.seg_id)
            if items:
                if item in items:
                    items.remove(item)
                if not items:
                    other = self._pairs.drop(item.seg_id)
                    if other is not None and not self._blocks.get(other):
                        self._retract(other)
                    self._blocks.pop(item.seg_id, None)
                    self._row_clock.pop(item.seg_id,None)
                    self._src_raw.pop(item.seg_id, None)
                    self._spoken.pop(item.seg_id, None)
                    self._dst_raw.pop(item.seg_id, None)
                    self._dst_committed.pop(item.seg_id, None)
                    self._dst_parts.pop(item.seg_id, None)
                    self._dst_cover.pop(item.seg_id, None)
                    self._azure_evidence.pop(item.seg_id, None)
                    self._retired_through = max(self._retired_through, item.seg_id)
                    # 探针台账随块一起回收：行号可能被复用，残留的 rev/版本号
                    # 会让新行继承上一行的显示版本（配对错位）。
                    self._local_previews.drop(item.seg_id)
                    self._order.drop(item.seg_id)
                    for store in (
                        self._src_rev, self._dst_rev, self._dst_src_rev,
                        self._dst_seq, self._src_vid,
                        self._shown_src, self._shown_dst, self._dst_kind,
                        self._src_ver, self._dst_ver,
                    ):
                        store.pop(item.seg_id, None)
                    self._paint_state.pop((item.seg_id, "src"), None)
                    self._paint_state.pop((item.seg_id, "dst"), None)
            self.stream.removeWidget(item)
            item.hide()
            item.deleteLater()

    def _retract(self, seg_id: int) -> None:
        """撤掉一整行：真定稿证明它只是本段的错误预览（A 的反例）。

        和 `_trim_stream` 的回收口径一致：块、原文/译文缓存、绘制台账、版本台账
        一起清，并把行号标成已退休——迟到事件不再把这一行画回来。
        """
        other = self._pairs.drop(seg_id)
        if other is not None:
            self._queue_reflow(other)
        self._draft_handoff.drop(seg_id)
        self._local_previews.drop(seg_id)
        for item in self._blocks.pop(seg_id, []):
            self._drop(item)
        self._row_clock.pop(seg_id,None)
        self._src_raw.pop(seg_id, None)
        self._spoken.pop(seg_id, None)
        self._dst_raw.pop(seg_id, None)
        self._dst_committed.pop(seg_id, None)
        self._row_mt_error.pop(seg_id, None)
        self._row_mt_error_reason.pop(seg_id, None)
        self._row_last_decision.pop(seg_id, None)
        self._dst_cover.pop(seg_id, None)
        self._dst_parts.pop(seg_id, None)
        self._azure_evidence.pop(seg_id, None)
        self._sealed.discard(seg_id)
        self._dirty.discard(seg_id)
        self._order.drop(seg_id)
        for store in (
            self._src_rev, self._dst_rev, self._dst_src_rev, self._dst_seq,
            self._src_vid, self._shown_src, self._shown_dst, self._dst_kind,
            self._src_ver, self._dst_ver,
        ):
            store.pop(seg_id, None)
        self._paint_state.pop((seg_id, "src"), None)
        self._paint_state.pop((seg_id, "dst"), None)
        self._first_painted_rows.discard(seg_id)
        self._pending_first_paint.pop(seg_id, None)
        self._retired_through = max(self._retired_through, seg_id)
        if not self._flat:
            self.empty.show()

    def _follow_tail(self, _minimum: int, maximum: int) -> None:
        """跟随底部，或在新的滚动范围内保住正在回看的内容。

        贴底时只在 `soft` 下把滚动位置滑过去：块的排版和文本早在事件里落好了，
        动画期间数据一点没等（见 `_animate_tail`）。往上回看时不碰视口。
        """
        if self._stick:
            # HY grows the active row token by token. Let its height and the
            # live viewport settle together instead of chasing each new range.
            live_google = self.cfg.asr.provider == "google" and uses_local_mt(self.cfg)
            if enabled(self.cfg) and self.isVisible() and not live_google:
                self._animate_tail(maximum)
            else:
                # 关掉动效、或窗口根本不可见：和旧行为一样直接贴底，
                # 后台留一段没人看的动画只会变成野指针的温床
                self._stop_tail_anim()
                self.scroll.verticalScrollBar().setValue(maximum)
        elif self._history_anchor is not None:
            self._restore_history_anchor()

    def _animate_tail(self, maximum: int) -> None:
        """把滚动条从当前位置平顺地送到 `maximum`。

        只有一条动画：新内容把终点推得更远时只改终点，不重建、不排队——
        高语速下重建会让动画永远停在第一帧，看起来比硬跳还差。
        """
        bar = self.scroll.verticalScrollBar()
        if bar.value() >= maximum:
            bar.setValue(maximum)
            return
        anim = self._tail_anim
        if anim is None:
            anim = QPropertyAnimation(bar, b"value", self)
            try:
                duration = int(getattr(self.cfg.ui, "motion_ms", MOTION_MS) or MOTION_MS)
            except (TypeError, ValueError):
                duration = MOTION_MS
            anim.setDuration(max(60, min(1600, duration)))
            anim.setEasingCurve(QEasingCurve.Type.OutCubic)
            self._tail_anim = anim
        if anim.state() == QAbstractAnimation.State.Running:
            anim.setEndValue(maximum)
            return
        anim.setStartValue(bar.value())
        anim.setEndValue(maximum)
        anim.start()

    def _stop_tail_anim(self) -> None:
        anim = self._tail_anim
        if anim is not None and anim.state() != QAbstractAnimation.State.Stopped:
            anim.stop()

    def _track_stick(self, value: int) -> None:
        """记住用户是不是还在底部：往上翻看历史时不抢视口。

        动画自己在改滚动位置时不算"用户滚动"：中间帧本来就不在底部，
        照 `valueChanged` 重算会把 `_stick` 打掉，动画下一帧就被自己停掉。
        值不等于动画当前帧，说明是滚轮/拖动/代码改的——立刻交还视口。
        """
        anim = self._tail_anim
        if anim is not None and anim.state() == QAbstractAnimation.State.Running:
            if value == anim.currentValue():
                return
            anim.stop()
        bar = self.scroll.verticalScrollBar()
        self._stick = value >= bar.maximum() - 8

    def _remember_history_anchor(self, changed_row: int) -> None:
        """上翻时取一个未被本次改写的可见块，保留它的视口位置。"""
        if self._history_anchor is not None and self._history_anchor[0].seg_id == changed_row:
            self._history_anchor = None
        if self._stick or self._history_anchor is not None or not self.scroll.isVisible():
            return
        viewport = self.scroll.viewport()
        for item in self._flat:
            if item.seg_id == changed_row or not item.isVisible():
                continue
            y = item.mapTo(viewport, QPoint()).y()
            if -item.height() < y < viewport.height():
                self._history_anchor = (item, y, self.scroll.verticalScrollBar().value())
                return

    def _restore_history_anchor(self) -> None:
        anchor, self._history_anchor = self._history_anchor, None
        self._history_anchor_timer.stop()
        if anchor is None or self._stick:
            return
        item, y, old_value = anchor
        bar = self.scroll.verticalScrollBar()
        if bar.value() != old_value or item not in self._flat:
            return
        target = old_value + item.mapTo(self.scroll.viewport(), QPoint()).y() - y
        if bar.minimum() <= target <= bar.maximum():
            bar.setValue(target)

    def resizeEvent(self, ev) -> None:  # noqa: N802 (Qt 命名)
        super().resizeEvent(ev)
        if getattr(self, "_blocks", None):
            self._reflow_timer.start()

    def showEvent(self, ev) -> None:  # noqa: N802 (Qt 命名)
        super().showEvent(ev)
        if getattr(self, "_dirty", None):
            self._flush_dirty()
        if getattr(self, "_blocks", None):
            self.scroll.viewport().update()

    def hideEvent(self, ev) -> None:  # noqa: N802 (Qt 命名)
        """面板藏起来就收掉贴底动画：没有观众，别让动画在后台空转。"""
        anim = self._tail_anim
        if anim is not None and anim.state() == QAbstractAnimation.State.Running:
            anim.stop()
            if self._stick:
                bar = self.scroll.verticalScrollBar()
                bar.setValue(bar.maximum())
        super().hideEvent(ev)

    def closeEvent(self, ev) -> None:  # noqa: N802 (Qt 命名)
        """关窗交给 Application：排空中要先等收尾，不能直接退。

        钩子返回前已经把 accept/ignore 定好；没有钩子（独立打开面板的脚本）
        就保持原来的默认行为。
        """
        hook = getattr(self, "close_hook", None)
        if hook is not None:
            hook(ev)
            if ev.isAccepted():
                self._closing = True
                self._first_paint_timer.stop()
                self._pending_first_paint.clear()
            return
        self._closing = True
        self._first_paint_timer.stop()
        self._pending_first_paint.clear()
        super().closeEvent(ev)

    def _set_pill(self, text: str, bg: str, fg: str, icon: str) -> None:
        self.status_icon.setPixmap(ui_icon(icon, fg).pixmap(QSize(16, 16), self.devicePixelRatioF()))
        self.pill.setText(text)
        self.pill.setStyleSheet(f"background:{bg};color:{fg};border-radius:9px;padding:3px 10px;font-size:11px;")

    def _sync_from_config(self) -> None:
        self.btn_loop.setChecked(self.cfg.audio.source == "loopback")
        self.btn_mic.setChecked(self.cfg.audio.source == "mic")
        self._rebuild_model_choices()
        self._sync_engine_choices()
        self._mode_button(self.cfg.mode).setChecked(True)
        self._fill_langs()
        self.btn_start.setText(f"开始{self._verb()}")
        for sld, val in (
            (self.sld_source_font, self.stream_source_font_px),
            (self.sld_stream_font, self.stream_font_px),
            (self.sld_lines, self.block_lines),
        ):
            sld.blockSignals(True)
            sld.setValue(int(val))
            sld.blockSignals(False)
        self.lab_source_font.setText(str(self.stream_source_font_px))
        self.lab_stream_font.setText(str(self.stream_font_px))
        self.lab_lines.setText(f"{self.block_lines} 行")

    def _first_model_row(self, combo: QComboBox) -> int:
        for row in range(combo.count()):
            if combo.itemData(row):
                return row
        return -1

    def _sync_engine_choices(self) -> None:
        cap = caps.cap_of(self.cfg.asr.provider)
        self.cmb_engine.setToolTip(cap.pricing_tooltip() if cap else "")
        self.cmb_mt.blockSignals(True)
        for key in ("baidu", "tencent_mt"):
            row = self.cmb_mt.findData(key)
            if row >= 0:
                cap = caps.mt_choice(key, self.cfg)
                set_model_item(
                    self.cmb_mt, row, cap, display_label(self.cfg, mt_key(key)),
                )
        self.cmb_mt.blockSignals(False)
        mt = ("local/" + self.cfg.local_mt.model
              if self.cfg.mt.provider == "llamacpp" else self.cfg.mt.provider)
        for combo, provider in ((self.cmb_engine,self.cfg.asr.provider), (self.cmb_mt,mt)):
            combo.blockSignals(True)
            index = combo.findData(provider)
            if index < 0:
                # 配置里当前选中的模型被隐藏（多半是手改 config）：落到第一个可见项。
                index = self._first_model_row(combo)
                fallback = combo.itemData(index) if index >= 0 else None
                if fallback:
                    if combo is self.cmb_engine:
                        self.cfg.asr.provider = fallback
                    elif fallback.startswith("local/"):
                        self.cfg.mt.provider = "llamacpp"
                        self.cfg.local_mt.model = fallback.removeprefix("local/")
                    else:
                        self.cfg.mt.provider = fallback
            combo.setCurrentIndex(index)
            combo.blockSignals(False)
            # Qt caches property-based style rules, including currentIndex.
            combo.style().unpolish(combo)
            combo.style().polish(combo)
            combo.update()
        terms_choice = self._terms_engine_value()
        self.cmb_terms.blockSignals(True)
        self.cmb_terms.setCurrentIndex(max(0, self.cmb_terms.findData(terms_choice)))
        self.cmb_terms.blockSignals(False)
        self.cmb_terms.style().unpolish(self.cmb_terms)
        self.cmb_terms.style().polish(self.cmb_terms)
        self.cmb_terms.update()

    def refresh_devices(self) -> None:
        if self._enumerating:
            return
        self._enumerating = True
        self.btn_refresh.setEnabled(False)

        def enumerate_devices():
            try:
                from ..audio.devices import list_devices_threaded

                return list_devices_threaded(), ""
            except Exception as exc:
                return [], str(exc) or type(exc).__name__

        run_background(self, enumerate_devices, self._on_devices_loaded)

    def _on_devices_loaded(self, result) -> None:
        self._enumerating = False
        self._devices, self._device_error = result
        self.btn_refresh.setEnabled(True)
        self._show_devices()

    def _show_devices(self) -> None:
        loopback = self.cfg.audio.source == "loopback"
        devices = [d for d in self._devices if (d.kind == "loopback") == loopback]
        self.cmb_dev.blockSignals(True)
        self.cmb_dev.clear()
        self.cmb_dev.setPlaceholderText(
            "正在检测设备…" if self._enumerating else
            "检测失败，请刷新" if self._device_error else "没有可用设备"
        )
        self.cmb_dev.setToolTip(self._device_error)
        if devices:
            self.cmb_dev.addItem("系统默认设备", None)
        for device in devices:
            self.cmb_dev.addItem(device.name, device.id)
        preferred = self.cmb_dev.findData(self.cfg.audio.device)
        self.cmb_dev.setCurrentIndex(max(0, preferred) if devices else -1)
        self.cmb_dev.setEnabled(bool(devices))
        self.cmb_dev.blockSignals(False)

    def _on_source(self, src: str) -> None:
        if self.cfg.audio.source == src:
            return
        self.cfg.audio.source = src
        self.cfg.audio.device = None
        self._show_devices()
        self.sourceChanged.emit(src)

    def _on_device(self, idx: int) -> None:
        dev = self.cmb_dev.currentData()
        if idx >= 0 and dev != self.cfg.audio.device:
            self.cfg.audio.device = dev
            self.deviceChanged.emit(dev)

    def _verb(self) -> str:
        return {"asr": "识别", "interp": "同传", "terms": "术语"}.get(self.cfg.mode, "同传")

    def _mode_button(self, mode: str) -> QPushButton:
        return {
            "asr": self.btn_mode_asr,
            "interp": self.btn_mode_interp,
            "terms": self.btn_mode_terms,
        }.get(mode, self.btn_mode_interp)

    def _placeholder_text(self) -> str:
        return TERMS_EMPTY_TIP if self.cfg.mode == "terms" else self.EMPTY_TIP

    # ---------------------------------------------------------------- 语言联动
    def _can_interp(self) -> bool:
        """同传能不能真的产出译文：识别器自带，或者翻译层不是 passthrough。"""
        return caps.can_interp(self.cfg.asr.provider, self.cfg.mt.provider)

    def _fill_langs(self) -> None:
        """按「模式 + 引擎 + 翻译层」重建语言下拉。

        第 3 级完全由第 2 级生成：引擎听不了的语言不会出现在下拉里，
        所以不存在「选了却跑不出结果」这种状态。
        """
        # 翻译层被改成不翻译、或设置页换成了只识别的引擎时，正在进行的同传
        # 要自动退回识别——否则会产出一份"只有原文的双语字幕"。
        if self.cfg.mode == "interp" and not self._can_interp():
            self.cfg.mode = "asr"
            self.cfg.mt.target_lang = self.cfg.mt.source_lang
            self.btn_mode_asr.setChecked(True)
        can_interp = self._can_interp()
        self.btn_mode_interp.setEnabled(can_interp)
        self.btn_mode_interp.setToolTip("" if can_interp else "请先选择翻译引擎。")
        self.btn_mode_terms.setEnabled(True)

        provider = self.cfg.asr.provider
        langs = caps.langs_of(provider)
        if self.cfg.mt.source_lang not in langs:
            # 换引擎后旧语言这台听不了：落到它的默认语言，并在状态行说明
            self.cfg.mt.source_lang = caps.default_lang(provider)
        src = self.cfg.mt.source_lang

        self.cmb_src.blockSignals(True)
        self.cmb_src.clear()
        for code in langs:
            self.cmb_src.addItem(caps.label(code), code)
        self.cmb_src.setCurrentIndex(max(0, self.cmb_src.findData(src)))
        self.cmb_src.blockSignals(False)

        is_asr = self.cfg.mode == "asr"
        is_terms = self.cfg.mode == "terms"
        single_lang = is_asr or is_terms
        self.lab_arrow.setVisible(not single_lang)
        self.cmb_dst.setVisible(not single_lang)
        if is_asr:
            self.cfg.mt.target_lang = src
        elif is_terms:
            # 跟识别模式一样只选一个语言；术语输出方向沿用已记住的合法方向。
            self.cfg.mt.target_lang = self._terms_target_lang(src)

        self._fill_targets()
        # 识别器自带译文、或当前是识别模式时，翻译引擎选了也不生效。
        # 置灰但保留当前值，换回只识别的引擎时能立刻接着用。
        builtin = caps.has_builtin_translation(provider)
        can_pick = not builtin and not is_terms
        self.cmb_mt.setEnabled(can_pick)
        self.cloud_usage.setVisible(provider not in caps.LOCAL_ASR)
        self.cmb_mt.setToolTip(
            "专业术语模式不翻译整句，术语由上方「术语引擎」独立完成二次识别与翻译"
            if is_terms
            else "当前识别引擎自带译文，翻译引擎不生效"
            if builtin
            else "\n".join(filter(None, (
                "翻译模型将在同传模式下使用" if self.cfg.mode == "asr" else "",
                self.cmb_mt.currentData(Qt.ItemDataRole.ToolTipRole),
            )))
        )
        # 设置页把翻译层改成"不翻译"时，上面可能已经把模式掰回识别，
        # 按钮文案要跟着变，否则会显示"开始同传"却只做识别。
        if not self.running:
            self.btn_start.setText(f"开始{self._verb()}")
        self._apply_mode(silent=True)

    def _fill_targets(self) -> None:
        """目标语言只列当前译文来源真能译成的，并排除与源语言相同的项。"""
        src = self.cfg.mt.source_lang
        if self.cfg.mode in ("asr", "terms"):
            # 识别 / 术语模式没有"目标语言"选择：识别保持 target == source；
            # 术语模式则由已记住的合法方向决定 AI 术语译文语言。
            self.cmb_dst.blockSignals(True)
            self.cmb_dst.clear()
            self.cmb_dst.blockSignals(False)
            self.cfg.mt.target_lang = (
                src if self.cfg.mode == "asr" else self._terms_target_lang(src)
            )
            return
        targets = [
            t for t in caps.targets_of(self.cfg.asr.provider, self.cfg.mt.provider)
            if t != src
        ]
        self.cmb_dst.blockSignals(True)
        self.cmb_dst.clear()
        for code in targets:
            self.cmb_dst.addItem(caps.label(code), code)
        # 识别模式会把 target 掰成和 source 一样；切回同传时优先恢复上次的方向，
        # 而不是每次都退回列表里的第一个（中→英 切到识别再切回来还是 中→英）。
        remembered = (self.cfg.ui.last_target_lang or "").strip()
        want = (
            self.cfg.mt.target_lang if self.cfg.mt.target_lang in targets
            else remembered if remembered in targets
            else (targets[0] if targets else None)
        )
        if want is not None:
            self.cmb_dst.setCurrentIndex(max(0, self.cmb_dst.findData(want)))
            self.cfg.mt.target_lang = self.cmb_dst.currentData()
            if self.cfg.mt.target_lang and self.cfg.mt.target_lang != src:
                self.cfg.ui.last_target_lang = self.cfg.mt.target_lang
        self.cmb_dst.blockSignals(False)
        self.cmb_dst.setEnabled(bool(targets))
        self.lab_arrow.setEnabled(caps.can_reverse_direction(self.cfg.asr.provider, self.cfg.mt.provider, src, self.cfg.mt.target_lang))

    def _on_engine(self, val: str) -> None:
        if not val or val == self.cfg.asr.provider:
            return
        self.cfg.asr.provider = val
        self._sync_engine_choices()
        # 引擎换了，语言可能已经听不了：_fill_langs 会落到该引擎的默认语言，
        # 而不是保留一个非法值继续跑（那正是"空白结果"的来源）。
        self._fill_langs()
        self.engineChanged.emit()

    def _choose_mt(self, choice: str) -> None:
        if not choice:
            return
        if choice.startswith("local/"):
            model = choice.removeprefix("local/")
            changed = self.cfg.local_mt.model != model
            self.cfg.local_mt.model = model
            self._on_mt("llamacpp", model_changed=changed)
        else:
            self._on_mt(choice)

    def _on_mt(self, val: str, *, model_changed: bool = False) -> None:
        if not val or (val == self.cfg.mt.provider and not model_changed):
            return
        self.cfg.mt.provider = val
        self._sync_engine_choices()
        self._fill_langs()
        self.modeChanged.emit()

    def _terms_engine_value(self) -> str:
        value = str(self.cfg.terms.ai_provider or "").strip()
        return "deepseek" if value == "auto" else value

    def _on_terms_engine(self, val: str) -> None:
        if not val or val == self._terms_engine_value():
            return
        self.cfg.terms.ai_provider = val
        self._refresh_hint()
        self.termsEngineChanged.emit()

    def _terms_target_lang(self, src: str) -> str:
        """术语模式隐藏的目标语言：沿用当前 / 上次方向，非法时落中英互补。"""
        for code in (
            (self.cfg.mt.target_lang or "").strip(),
            (self.cfg.ui.last_target_lang or "").strip(),
        ):
            if code and code != src and code in caps.LANG_ORDER:
                return code
        return "en" if src != "en" else "zh"

    def _on_mode(self, mode: str) -> None:
        if self.cfg.mode == mode:
            return
        previous = self.cfg.mode
        if mode == "interp" and not self._can_interp():
            # 按钮本身已置灰，这里兜住键盘/代码触发的情况
            self.btn_mode_asr.setChecked(True)
            return
        self.cfg.mode = mode
        # 代码直接调 `_on_mode`（字幕条上的模式按钮）时，两个分段按钮的
        # 选中态不会自己变——不补这一下，面板上显示的还是上一个模式。
        self._mode_button(mode).setChecked(True)
        if previous == "terms" or mode == "terms":
            self.clear_stream()
        self._fill_langs()
        self.btn_start.setText(("暂停" if self.running else "开始") + self._verb())
        self.modeChanged.emit()

    def toggle_mode(self) -> bool:
        """字幕条上的「同传 ⇄ 识别」。返回是否真的换了模式。"""
        before = self.cfg.mode
        if before == "terms":
            target = "interp" if self._can_interp() else "asr"
        else:
            target = "interp" if before == "asr" else "asr"
        self._on_mode(target)
        if self.cfg.mode == before:
            self.lab_engine.setText(
                "没有可用的翻译引擎，暂时不能切到同传。请先在设置里选一家翻译。"
            )
            self.lab_engine.setVisible(True)
            return False
        return True

    def swap_languages(self) -> bool:
        """同传模式互换源语言和目标语言，识别/术语模式轮换识别语言。"""
        provider = self.cfg.asr.provider
        src = (self.cfg.mt.source_lang or "").strip()
        if self.cfg.mode in ("asr", "terms"):
            # 识别 / 术语模式没有目标语言：在引擎听得懂的语言之间轮换，
            # 让这个按钮在"只识别"时仍然有用（换的是听什么，不是翻成什么）。
            langs = caps.langs_of(provider)
            if len(langs) < 2:
                return False
            index = langs.index(src) if src in langs else -1
            nxt = langs[(index + 1) % len(langs)]
            self.cfg.mt.source_lang = nxt
            self.cfg.mt.target_lang = (
                nxt if self.cfg.mode == "asr" else self._terms_target_lang(nxt)
            )
        else:
            dst = (self.cfg.mt.target_lang or "").strip()
            if not caps.can_reverse_direction(provider, self.cfg.mt.provider, src, dst):
                return False
            self.cfg.mt.source_lang, self.cfg.mt.target_lang = dst, src
            self.cfg.ui.last_target_lang = self.cfg.mt.target_lang
        self._fill_langs()
        self.btn_start.setText(("暂停" if self.running else "开始") + self._verb())
        self.modeChanged.emit()
        return True

    def _on_src(self, _idx: int) -> None:
        code = self.cmb_src.currentData()
        if code:
            self.cfg.mt.source_lang = code
        if self.cfg.mode == "asr":
            self.cfg.mt.target_lang = self.cfg.mt.source_lang
        elif self.cfg.mode == "terms":
            self.cfg.mt.target_lang = self._terms_target_lang(self.cfg.mt.source_lang)
        # 源语言变了，目标列表要去掉新源，否则会出现"中译中"
        self._fill_targets()
        self._apply_mode()

    def _on_dst(self, _idx: int) -> None:
        code = self.cmb_dst.currentData()
        if code:
            self.cfg.mt.target_lang = code
        self.lab_arrow.setEnabled(caps.can_reverse_direction(self.cfg.asr.provider, self.cfg.mt.provider,
                                                             self.cfg.mt.source_lang, self.cfg.mt.target_lang))
        self._apply_mode()

    def _apply_mode(self, silent: bool = False) -> None:
        """把「引擎 + 语言」翻译成各条链路真正读的字段。

        写哪些字段由 capabilities.resolve() 决定，这里不再自己拼一套——
        原来百度用 `17372 if src == "en" else 15372` 兜底，日/韩就被当成中文
        送进中文模型，出来一片乱字却没有任何报错。
        """
        # 只要重算模式/方向，之前的报错就不再适用，先复位。
        self.clear_notice()
        caps.apply_to(
            self.cfg,
            self.cfg.asr.provider,
            self.cfg.mt.source_lang,
            self.cfg.mt.target_lang,
        )
        self._refresh_hint()
        if not silent:
            self.modeChanged.emit()

    def refresh_engine_hint(self) -> None:
        """设置页保存后调用：引擎、翻译层都可能换了，语言下拉要跟着重建。"""
        self.clear_notice()
        self._rebuild_model_choices()
        self._sync_engine_choices()
        self._fill_langs()

    def apply_terms_style(self) -> None:
        """专业术语样式保存后刷新主面板已渲染的术语流条目。"""
        for widget in self._term_widgets.values():
            widget.apply_style()

    def _refresh_hint(self) -> None:
        provider = self.cfg.asr.provider
        src = self.cfg.mt.source_lang
        error = ""
        if provider == "aliyun" and not self.cfg.aliyun.resolved_app_key():
            language = self.cfg.aliyun.project_label()
            error = f"请在设置中填写阿里云{language}项目的 AppKey。"
        elif self.cfg.mode == "terms":
            source_mode = self.cfg.terms.source_mode
            try:
                from ..config import resolved_glossary_path
                has_glossary = bool(resolved_glossary_path(self.cfg))
            except Exception:
                has_glossary = False
            has_ai = term_watch.ai_available(self.cfg)
            if source_mode == "glossary" and not has_glossary:
                error = "请先在设置 → 专业术语中选择本地术语表，或切换为 AI 实时识别。"
            elif source_mode == "ai" and not has_ai:
                error = "请先在设置 → 专业术语中填写独立的 AI 密钥（或切换为跟随当前 LLM 翻译）。"
            elif source_mode == "hybrid" and not has_glossary and not has_ai:
                error = "请先在设置 → 专业术语中导入本地术语表或填写独立的 AI 密钥。"
        elif self.cfg.mode == "interp":
            if src == self.cfg.mt.target_lang:
                error = "源语言和目标语言相同，请更换目标语言。"
            elif not caps.has_builtin_translation(provider):
                mt, ready = self._mt_status()
                if not ready:
                    error = f"请在设置中补全{mt}的账号信息。"
        self.lab_engine.setText(error)
        self.lab_engine.setVisible(bool(error))

    def _mt_status(self) -> tuple[str, bool]:
        """翻译层当前是谁、能不能用。识别器自带译文的不走这里。"""
        p = self.cfg.mt.provider
        if p == "passthrough":
            return "未接翻译引擎", False
        if p == "baidu":
            return "百度翻译", bool(self.cfg.fanyi.ready())
        if p == "llamacpp":
            return self.cfg.local_mt.model, True
        cap = caps.MT_CAPS.get(p)
        return cap.short if cap else p, True

    def _on_action(self) -> None:
        if self.running:
            self.pauseRequested.emit()
        else:
            self.startRequested.emit()

    def set_busy(self, text: str) -> None:
        self.btn_end.setEnabled(False)
        self.btn_start.setEnabled(False)
        self.btn_start.setIcon(ui_icon("status-working", disabled="#2155c3"))
        self.btn_start.setText(text)
        self.btn_start.setToolTip(text)

    def set_running(self, running: bool, note: str = "") -> None:
        foreground = self.property("onAccent") or "#ffffff"
        self.btn_start.setIcon(ui_icon("session-pause" if running else "session-start", foreground))
        self.running = running
        if not running:
            self.elapsed.clear()
        self.btn_end.setVisible(running)
        self.btn_end.setEnabled(True)
        self.btn_start.setText(("暂停" if running else "开始") + self._verb())
        self.btn_start.setToolTip("")
        self.btn_start.setObjectName("danger" if running else "primary")
        self.btn_start.style().unpolish(self.btn_start)
        self.btn_start.style().polish(self.btn_start)
        if running:
            self._set_pill("运行中", "#e8f3ec", "#1a7f45", "status-working")
            self._dropped_shown = False
        elif note == "error":
            self._set_pill("异常", "#fdecec", "#c22f34", "status-error")
        else:
            self._set_pill("就绪", "#eef2f8", "#6b7684", "status-ready")

    # ------------------------------------------------------------------ 事件
    def apply_event(self, ev: Event) -> None:
        if self.cfg.mode == "terms":
            if ev.kind == "terms":
                self._apply_terms_event(ev)
                return
            if ev.kind == "retract":
                self._term_rev.pop(ev.seg_id, None)
                self._drop_term_row(ev.seg_id)
                return
            if ev.meta.get("caption_only"):
                return
            if ev.kind in ("partial", "final", "draft_translation", "translation", "sealed"):
                return
        if ev.meta.get("caption_only") and ev.meta.get("caption_previous"):
            if (not self._order.stale_translation(ev.seg_id, ev.meta)
                    and self._pairs.store_translation(ev, self._src_raw)):
                self._queue_reflow(ev.seg_id)
            return
        if ev.meta.get("caption_only"):
            if ev.kind == "error" and ev.meta.get("scope") == "mt":
                keep_interrupted_caption(self._dst_parts, self.cfg, self._src_raw, self._order, self._mt_preview, ev)
                return
            if ev.kind in ("translation", "draft_translation") and ev.seg_id in self._src_raw:
                audited = caps.uses_caption_zh_audit(self.cfg) or caps.uses_caption_en_audit(self.cfg)
                if audited and not ev.meta.get("caption_committed"):
                    prev = self._dst_raw.get(ev.seg_id)
                    if ev.seg_id in self._sealed or (
                        prev is not None and not prev[1] and not self._order.newer_than_shown(ev.seg_id, ev.meta)
                    ):
                        return
                if store_caption(self._dst_parts, self.cfg, self._src_raw[ev.seg_id][0], ev):
                    if audited and ev.meta.get("caption_committed"):
                        self._dirty.discard(ev.seg_id)
                        self._reflow(ev.seg_id)
                    else:
                        self._queue_reflow(ev.seg_id)
            return
        if ev.meta.get("stream_preview") or ev.meta.get("stream_end"):
            self._apply_mt_preview(ev)
            return
        if ev.kind in ("partial", "final"):
            if ev.seg_id <= self._retired_through and ev.seg_id not in self._src_raw:
                self._record_decision(ev, accepted=False, reject_reason="retired_row")
                return
            # **先全量纯校验，再改状态**：校验场次、修订授权、代次与版本，任一不合法立刻拒绝。
            src_ok, src_reject, cap = self._order.validate_source(ev.seg_id, ev.kind, ev.meta)
            if not src_ok:
                self._record_decision(ev, accepted=False, reject_reason=src_reject)
                return
            # final 可能是"占位"（云端真 final 还没回来），压暗一档区分
            onset = ev.meta.get("t_onset",ev.t)
            self._row_clock[ev.seg_id] = min(onset,self._row_clock.get(ev.seg_id,onset))
            prev_src = self._src_raw.get(ev.seg_id, ("", False))[0]
            cur_dst = self._dst_raw.get(ev.seg_id)
            audited_zh = caps.uses_caption_zh_audit(self.cfg)
            audited_en = caps.uses_caption_en_audit(self.cfg)
            spoken_mode = caps.uses_spoken_reading_groups(self.cfg)
            self._spoken.set_enabled(spoken_mode)
            spoken_row = self._spoken.handles(ev.seg_id) or (spoken_mode and "spoken_source" in ev.meta)
            if cap is not None:
                # 合法事实修订：立即撤下 keep_target_len 之后的矛盾旧译、旧锁、错误态与延迟回填定时器，
                # 登记本窗待消费修订授权；保留用户上翻位置与兄弟行。
                keep_len = int(cap["keep_target_len"])
                self._draft_handoff.drop(ev.seg_id)
                self._local_previews.drop(ev.seg_id)
                self._dst_parts.pop(ev.seg_id, None)
                self._row_mt_error.pop(ev.seg_id, None)
                self._row_mt_error_reason.pop(ev.seg_id, None)
                if self._mt_preview is not None and self._mt_preview.seg_id == ev.seg_id:
                    self._mt_preview = None
                self._sealed.discard(ev.seg_id)
                self._pending_first_paint.pop(ev.seg_id, None)
                if keep_len > 0 and cur_dst is not None and cur_dst[0]:
                    kept = cur_dst[0][:keep_len]
                    self._dst_raw[ev.seg_id] = (kept, True)
                    self._dst_committed[ev.seg_id] = len(kept)
                    self._spoken.revoke_for_revision(ev.seg_id, len(kept))
                else:
                    self._dst_raw.pop(ev.seg_id, None)
                    self._dst_committed.pop(ev.seg_id, None)
                    self._dst_cover.pop(ev.seg_id, None)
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
                    self._queue_reflow(other)
                self._dirty.discard(ev.seg_id)
                self._reflow(ev.seg_id)
                self._record_decision(ev, accepted=True, revision_id=cap["id"])
                return
            if (
                not spoken_row
                and (audited_zh or audited_en)
                and self.cfg.mode == "interp"
                and (
                    not ev.meta.get("placeholder")
                    or caps.uses_google_zh_audit(self.cfg)
                    or (audited_en and self.cfg.asr.provider == "google")
                )
                and not (cur_dst is not None and not cur_dst[1])
                and prev_src
                and self._blocks.get(ev.seg_id)
                and any(row.dst.text().strip() for row in self._blocks.get(ev.seg_id, ()))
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
                    elif audited_zh and caps.uses_qwen_zh_audit(self.cfg):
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
                if any((row._dst_color == row._DST_DRAFT_COLOR or correcting) and row.dst.text()
                       for row in self._blocks.get(ev.seg_id, ())):
                    self._draft_handoff.arm(ev.seg_id)
            paired_azure = self.cfg.asr.provider == "azure_translate" and ev.seg_id in self._dst_raw
            self._spoken.sync_numbers(ev, self._dst_raw)
            self._spoken.note_source(ev, enabled=spoken_mode)
            self._src_raw[ev.seg_id] = (
                # 键存在但值为空串（如 en→zh 首包 preview 为空）时必须回落 ev.text，
                # 与 overlay 同一判据；否则空原文会让行块建不出来、译文挂不上。
                ev.meta.get("spoken_source") or ev.text,
                ev.kind == "final" and bool(ev.meta.get("placeholder")),
            )
            # 版本台账无条件维护：拦旧译、拦旧原文都靠它，不是测量口径。
            # 原文升版后旧译要一并清掉，否则「新原文 + 旧译文」照样错配；
            # 但**单纯变长**不清：云端每秒都给整句全文，清一次就是一段空白。
            drop = self._order.note_source(ev.seg_id, ev.meta, prev_text=prev_src, new_text=ev.text)
            self._order.note_run_and_gen(ev.seg_id, ev.meta)
            if uses_local_mt(self.cfg) and not ev.meta.get("placeholder"):
                covered = self._dst_cover.get(ev.seg_id)
                drop = bool(covered) and not is_prefix_version(covered, ev.text)
            elif drop and cur_dst and cur_dst[1] and not ev.meta.get("placeholder"):
                # 与浮窗一致。若改口只发生在未翻译的后半句，前半句预译仍可用。
                covered = self._dst_cover.get(ev.seg_id)
                if covered and is_prefix_version(covered, ev.text):
                    drop = False
            if drop and not self._spoken.handles(ev.seg_id):
                if (
                    caps.uses_direct_turn_interp(self.cfg)
                    and self.cfg.mode == "interp"
                    and self._blocks.get(ev.seg_id)
                    and any(row.dst.text().strip() for row in self._blocks.get(ev.seg_id, ()))
                ):
                    # 原文从 interim 转 final 被改写：保留当前可读草稿 ≤2.5s，等终译到达。
                    self._draft_handoff.arm(
                        ev.seg_id, reset=ev.kind == "final", timeout_ms=2500,
                    )
                elif (
                    caps.uses_reading_first_mai_zh(self.cfg)
                    and self.cfg.mode == "interp"
                    and not ev.meta.get("placeholder")
                    and self._blocks.get(ev.seg_id)
                    and any(row.dst.text() for row in self._blocks.get(ev.seg_id, ()))
                ):
                    self._draft_handoff.arm(ev.seg_id)
                self._dst_raw.pop(ev.seg_id, None)
                self._dst_committed.pop(ev.seg_id, None)
                self._dst_cover.pop(ev.seg_id, None)
            # 原文又长了 = 这一行重新打开：解除封口，让随后的草稿译文能上屏。
            # 不解除的话，第一次静默 1.5 秒之后这行就永久只剩终译，
            # 长句中间再也没有"边说边译"。
            self._sealed.discard(ev.seg_id)
            other = self._pairs.note_source(ev, self._src_raw)
            if other is not None:
                self._queue_reflow(other)
            if ev.kind == "partial" or paired_azure:
                if (ev.kind == "partial" and ev.seg_id not in self._blocks
                        and caps.uses_direct_turn_interp(self.cfg)):
                    # 直通新行首条 partial：立即重排建块并贴底，不等 24ms 攒批（与悬浮窗一致）。
                    self._dirty.discard(ev.seg_id)
                    self._reflow(ev.seg_id)
                else:
                    self._queue_reflow(ev.seg_id)
            else:
                self._dirty.discard(ev.seg_id)
                self._reflow(ev.seg_id)
            self._record_decision(ev, accepted=True)
        elif ev.kind in ("translation", "draft_translation"):
            # **先全量纯校验，全部通过前绝不修改任何状态！**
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
                ):
                    seed_self_src = self_src
                else:
                    # 2) 直通同传下首译早于首条 partial 时允许空原文建行
                    urgent_meta = bool(ev.meta.get("urgent_paint"))
                    if not (
                        urgent_meta
                        and self.cfg.mode == "interp"
                        and caps.uses_direct_turn_interp(self.cfg)
                        and ev.text.strip() not in ("", "…")
                        and ev.seg_id > self._retired_through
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
            current_src = seed_self_src if seed_self_src else ("" if seed_empty_src else self._src_raw[ev.seg_id][0])
            if cap is None and uses_local_mt(self.cfg) and (covered := ev.meta.get("cover_text")):
                if not is_prefix_version(covered, current_src):
                    self._record_decision(ev, accepted=False, reject_reason="cover_mismatch")
                    return
            azure_source = ""
            if self.cfg.asr.provider == "azure_translate":
                azure_source = ev.meta.get("cover_text") or current_src
                if cap is None and azure_source != current_src and not is_prefix_version(azure_source, current_src):
                    self._record_decision(ev, accepted=False, reject_reason="cover_mismatch")
                    return
            # 终译是终态：**原文没变**时，迟到草稿不许把它改回灰字。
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
            self._spoken.set_enabled(caps.uses_spoken_reading_groups(self.cfg))
            sp_ok, sp_reason = self._spoken.check_accept(
                ev, prev[0] if prev else "", revision=cap, replace_draft=replace_draft
            )
            if not sp_ok:
                self._record_decision(ev, accepted=False, reject_reason=sp_reason)
                return
            # ---- 所有校验已通过，开始提交状态 ----
            if seed_self_src:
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
            self._dst_cover[ev.seg_id] = ev.meta.get("cover_text") or self._src_raw[ev.seg_id][0]
            if azure_source:
                if {self.cfg.azure.language, self.cfg.mt.target_lang} == {"zh", "en"}:
                    evidence = self._azure_evidence.setdefault(ev.seg_id, AzureSentenceEvidence())
                    if ev.kind == "draft_translation":
                        evidence.note(azure_source, ev.text, speech_pause_ms=ev.meta.get("speech_pause_ms", 0))
            # `seq` 无条件跟踪：乱序判断要用它；`rev`/`src_rev` 只作探针
            self._order.note_translation(ev.seg_id, ev.meta, is_final=(ev.kind == "translation"))
            self._order.note_run_and_gen(ev.seg_id, ev.meta)
            if cap is not None:
                self._order.note_revision_consumed(
                    ev.seg_id, cap, is_final=(ev.kind == "translation")
                )
            if bench.ENABLED:
                for key, store in (
                    ("rev", self._dst_rev),
                    ("src_rev", self._dst_src_rev),
                ):
                    if ev.meta.get(key) is not None:
                        try:
                            store[ev.seg_id] = int(ev.meta[key])
                        except (TypeError, ValueError):
                            pass
            urgent_paint = bool(ev.meta.get("urgent_paint")) or cap is not None
            first_readable = (
                urgent_paint
                and ev.text.strip() not in ("", "…")
                and ev.seg_id not in self._first_painted_rows
                and not any(
                    row.dst.text().strip() not in ("", "…")
                    for row in self._blocks.get(ev.seg_id, ())
                )
            )
            if ev.kind == "draft_translation" and not urgent_paint:
                # 一体引擎（Azure/Qwen）的中间译文每秒能来十几次：走 24ms 攒批，
                # 否则每一条都整行重排，字幕条会抖、CPU 也吃不消。
                self._queue_reflow(ev.seg_id)
            else:
                self._dirty.discard(ev.seg_id)
                self._reflow(ev.seg_id)
                if first_readable and self._stick:
                    # 仅在该行首个可读译文且用户仍在跟随底部时安排首绘与贴底；
                    # 回看历史（_stick=False）或后续 urgent 更新只更脏区，绝不抢底。
                    self._paint_first_translation_soon(ev.seg_id)
            self._record_decision(ev, accepted=True, revision_id=cap["id"] if cap else "")
        elif ev.kind == "sealed":
            run_err = self._order.check_run(ev.meta)
            if run_err:
                self._record_decision(ev, accepted=False, reject_reason=run_err)
                return
            # 这一行不会再变了：记下来，迟到的草稿到此为止
            self._sealed.add(ev.seg_id)
            if len(self._sealed) > 2000:      # 长时间开着也不会无限长
                self._sealed = set(sorted(self._sealed)[-1000:])
            self._dirty.discard(ev.seg_id)
            self._reflow(ev.seg_id)
            self._record_decision(ev, accepted=True)
        elif ev.kind == "retract":
            run_err = self._order.check_run(ev.meta)
            if run_err:
                self._record_decision(ev, accepted=False, reject_reason=run_err)
                return
            # 整行都不作数：真定稿证明这一行只是本段的错误预览（上一行收口后
            # 另起的空行）。撤块 + 标退休，迟到事件不再上屏。
            self._retract(ev.seg_id)
            self._record_decision(ev, accepted=True)
        elif ev.kind == "metric":
            m = ev.meta
            if "首字_ms" in m:
                self.m_first.set(m["首字_ms"])
            if "译文首字_ms" in m:
                self.m_draft.set(m["译文首字_ms"])
            if "落句_ms" in m:
                self.m_final.set(m["落句_ms"])
            if "翻译_ms" in m:
                self.m_mt.set(m["翻译_ms"])
            if "可见_ms" in m:
                self.m_e2e.set(m["可见_ms"])
        elif ev.kind == "error":
            if ev.meta.get("scope") == "mt" and ev.seg_id:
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
                self._reflow(ev.seg_id)
                self._record_decision(ev, accepted=True)
            self._set_pill("异常", "#fdecec", "#c22f34", "status-error")
            # 错误原文要看得见：以前只变个红点，用户根本不知道是鉴权失败还是网络断了
            scope = {"asr": "识别", "mt": "翻译", "capture": "音频"}.get(
                ev.meta.get("scope", ""), ""
            )
            self._last_error = f"{scope + '：' if scope else ''}{ev.text}"
            self.empty.setText(self._last_error)
            self.empty.setStyleSheet("color:#c22f34;font-size:12px;")
            self.empty.show()
        elif ev.kind == "status" and ev.text == "started":
            ev_run = meta_int(ev.meta, "run")
            if ev_run is not None:
                self._order.set_run_no(ev_run)
        elif ev.kind == "status" and ev.text == "running":
            # 丢音只有真的发生时才提示：<200ms 用户感觉不到，不值得抢注意力。
            # 这个数以前只存在于引擎内部，出了"字幕少一句"根本没人能归因。
            dropped = float(ev.meta.get("dropped_ms") or 0)
            if dropped >= 200:
                self._set_pill(f"丢音 {dropped / 1000:.1f}s", "#fff4e5", "#b26a00", "status-error")
                self.pill.setToolTip(
                    f"队列/未连接共丢掉 {dropped / 1000:.1f} 秒音频。\n"
                    "偶发一次多半是设备抖动；持续增长说明送不进识别服务。"
                )
                self._dropped_shown = True
            elif self._dropped_shown:
                self._set_pill("运行中", "#e8f3ec", "#1a7f45", "status-working")
                self._dropped_shown = False
        elif ev.kind == "status" and ev.text == "silent_capture":
            # 选错端点/独占模式时，用户看到的只是"一直没字幕"，必须给一句能照着做的话
            src = ev.meta.get("source", "")
            if src == "loopback":
                tip = (
                    "已有 10 秒没听到任何声音。系统声音模式常见原因：会议或播放器的输出走了别的设备、"
                    "对方开了独占模式、或该端点被静音。用上面的设备下拉换到会议正在用的播放设备。"
                )
            else:
                tip = "已有 10 秒没听到任何声音。检查麦克风是否被静音、是否选错输入设备。"
            self.empty.setText("提示：" + tip)
            self.empty.setStyleSheet("color:#b26a00;font-size:12px;")
            self.empty.show()
        elif ev.kind == "status" and ev.text == "asr_fallback":
            # 引擎自动降级：不说明的话，用户会以为"百度能用"，其实早换人了
            frm = ev.meta.get("from", "?")
            to = ev.meta.get("to", "?")
            reason = f"\n原因：{self._last_error}" if self._last_error else ""
            self.empty.setText(
                f"提示：{engine_label(frm)} 不可用，已自动切到「{engine_label(to)}」。"
                f"要修好原引擎请按下面的提示处理，或在设置里手动换回来。{reason}"
            )
            self.empty.setStyleSheet("color:#b26a00;font-size:12px;")
            self.empty.show()

    def clear_notice(self) -> None:
        """把字幕流里那条红字/橙字提示复位。

        这些提示原来只能被下一条字幕顺手 hide 掉，样式和文字从不复位——
        所以换回正确的引擎后，上一台引擎的报错还挂在那儿，
        看着像"改了没用"。换引擎、换方向、重新开始，旧提示就已经不适用了。
        """
        self._last_error = ""
        # 构造期 _apply_mode 可能早于 _build_stream，防一手
        if getattr(self, "empty", None) is None:
            return
        self.empty.setStyleSheet("")
        self.empty.setText(self._placeholder_text())
        self.empty.show()

    def _apply_mt_preview(self, ev: Event) -> None:
        if uses_local_mt(self.cfg):
            source = self._src_raw.get(ev.seg_id)
            if source and self._local_previews.apply(ev, source[0], self._order):
                self._queue_reflow(ev.seg_id)
            return
        previous = self._mt_preview
        if ended := ev.meta.get("stream_end"):
            self._closed_mt_stream = max(self._closed_mt_stream, ended)
            if previous is not None and previous.meta["stream_preview"] == ended:
                self._mt_preview = None
                self._queue_reflow(previous.seg_id)
            return
        stream_id = ev.meta["stream_preview"]
        if stream_id <= self._closed_mt_stream or ev.seg_id not in self._src_raw:
            return
        if "caption_index" in ev.meta:
            units = live_caption_units(self._src_raw[ev.seg_id][0], self.cfg)
            index = ev.meta["caption_index"]
            if not 0 <= index < len(units) or not translation_fits(self.cfg, ev.meta["caption_source"], units[index]):
                return
        if previous is not None and (stream_id, ev.meta["seq"]) <= (
            previous.meta["stream_preview"], previous.meta["seq"],
        ):
            return
        self._mt_preview = ev
        if previous is not None and previous.seg_id != ev.seg_id:
            self._queue_reflow(previous.seg_id)
        self._queue_reflow(ev.seg_id)

    def clear_stream(self) -> None:
        self._stop_tail_anim()
        self._stream_gen += 1
        self._first_paint_timer.stop()
        self._pending_first_paint.clear()
        self._first_painted_rows.clear()
        # 换场/清屏：拦截台账原地清空（外面还持有这些 dict 的别名，不能换对象）
        self._order.reset()
        self.stream.setContentsMargins(0, 0, 4, 0)
        for w in self._flat:
            w.hide()
            self.stream.removeWidget(w)
            w.deleteLater()
        self._flat.clear()
        for w in list(self._term_widgets.values()):
            w.hide()
            self.stream.removeWidget(w)
            w.deleteLater()
        self._term_widgets.clear()
        self._term_items.clear()
        self._term_ts.clear()
        self._term_rev.clear()
        self._term_order.clear()
        self._blocks.clear()
        self._row_clock.clear()
        self._src_raw.clear()
        self._spoken.clear()
        self._dst_raw.clear()
        self._dst_committed.clear()
        self._row_mt_error.clear()
        self._row_mt_error_reason.clear()
        self._row_last_decision.clear()
        self._last_event_decision = make_event_decision(accepted=False, reject_reason="", run=None, row_id=0)
        self._mt_preview = None
        self._closed_mt_stream = 0
        self._dst_cover.clear()
        self._dst_parts.clear()
        self._azure_evidence.clear()
        self._retired_through = -1
        self._history_anchor_timer.stop()
        self._history_anchor = None
        self._dirty_timer.stop()
        self._dirty.clear()
        self._draft_handoff.clear()
        self._pairs.clear()
        self._local_previews.clear()
        self._sealed.clear()
        self._stick = True
        self.clear_notice()

    def _apply_terms_event(self, ev: Event) -> None:
        items = [it for it in (ev.meta.get("items") or []) if isinstance(it, dict)]
        seg = int(ev.seg_id)
        merge = bool(ev.meta.get("merge"))
        try:
            rev = int(ev.meta.get("rev") or 0)
        except (TypeError, ValueError):
            rev = 0
        last_rev = self._term_rev.get(seg)
        if last_rev is not None and last_rev > 0:
            # 已定稿的行绝不再接受迟到的 rev=0 草稿或更旧版本
            if rev == 0 or rev < last_rev:
                return
        elif rev and last_rev is not None and rev < last_rev:
            return
        if rev:
            self._term_rev[seg] = rev
        mapping = dict(self._term_items.get(seg) or {}) if merge else {}
        for it in items:
            key = str(it.get("key") or it.get("source") or "")
            if key:
                mapping[key] = it
        if not mapping:
            self._drop_term_row(seg)
            return
        self._term_items[seg] = mapping
        ts = float(ev.t or 0.0) or time.time()
        if ts > 1e11:
            ts = ts / 1000.0
        if seg in self._term_widgets:
            self._term_widgets[seg].update_items(list(mapping.values()))
        else:
            widget = TermStreamItem(self.cfg, seg, ts, list(mapping.values()))
            self._term_widgets[seg] = widget
            self._term_ts[seg] = ts
            if seg not in self._term_order:
                self._term_order.append(seg)
            self.stream.insertWidget(max(0, self.stream.count() - 1), widget)
        self.empty.hide()
        while len(self._term_order) > 200:
            old = self._term_order[0]
            self._drop_term_row(old)
            self._term_rev.pop(old, None)

    def _drop_term_row(self, seg: int) -> None:
        self._term_items.pop(seg, None)
        self._term_ts.pop(seg, None)
        widget = self._term_widgets.pop(seg, None)
        if widget is not None:
            widget.hide()
            self.stream.removeWidget(widget)
            widget.deleteLater()
            self._term_order.remove(seg)
        if not self._term_order:
            self.empty.setText(self._placeholder_text())
            self.empty.show()
