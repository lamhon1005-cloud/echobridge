"""主控面板：选源、选语言、开停、看延迟、看字幕流。

原则：一屏之内完成所有操作，不设二级设置页。同传是"开会时用"的工具，
任何需要翻菜单才能找到的开关都等于不存在。
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QFontMetrics
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from .. import bench
from .. import capabilities as caps
from ..config import AppConfig, MtConfig
from ..events import Event
from .engines import ENGINE_CHOICES, engine_label
from .textflow import BLOCK_SENTENCES, align_blocks
from .theme import PANEL_QSS, style_all_combos

MODES = [("语音识别", "asr"), ("同声传译", "interp")]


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

    def __init__(self, seg_id: int, font_px: int = 15) -> None:
        super().__init__()
        self.seg_id = seg_id
        self.font_px = max(11, int(font_px))
        self._src_color = ""
        self._dst_color = "#141a23"
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 8, 0, 10)
        lay.setSpacing(6)      # 原文与译文之间留一口气，贴太紧读起来像一段
        self.src = QLabel("")
        self.src.setObjectName("itemSrc")
        self.src.setWordWrap(True)
        self.dst = QLabel("")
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
        line.setStyleSheet("background:#f1f3f7;")
        lay.addWidget(line)
        self.apply_font(self.font_px)
        # 基准探针：只在显式打开时安装（关掉连过滤器都不装，零开销）。
        # 量的是**绘制事件开始**的时刻，不等于屏幕光子——报告里两者分开写。
        if bench.ENABLED:
            self.src.installEventFilter(self)
            self.dst.installEventFilter(self)

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802 (Qt 命名)
        if ev.type() == QEvent.Type.Paint:
            which = "src" if obj is self.src else ("dst" if obj is self.dst else "")
            if which:
                bench.note("paint", row=self.seg_id, which=which)
        return super().eventFilter(obj, ev)

    def apply_font(self, px: int) -> None:
        self.font_px = max(11, min(40, int(px)))
        self._style_src()
        self._style_dst()
        self._fit_key = None        # 字号变了，高度必须重算

    def _style_src(self) -> None:
        color = f"color:{self._src_color};" if self._src_color else ""
        size = max(11, int(round(self.font_px * 0.88)))
        # 字号必须同时落到 QFont 上：`heightForWidth()` 读的是 QFont，
        # 只写 stylesheet 的话它还在按默认字号算行高，算出来偏矮、末行被裁。
        f = QFont(self.src.font())
        f.setPixelSize(size)
        self.src.setFont(f)
        self.src.setStyleSheet(f"{color}font-size:{size}px;")

    def _style_dst(self) -> None:
        f = QFont(self.dst.font())
        f.setPixelSize(self.font_px)
        self.dst.setFont(f)
        self.dst.setStyleSheet(f"color:{self._dst_color};font-size:{self.font_px}px;")

    def fit_height(self, width: int) -> int:
        """按可用宽度把两块标签的高度钉死，返回整块需要的高度。

        `QLabel` 开了 `wordWrap` 之后 `sizeHint()` 只按一行报，
        三行的原文在屏幕上只剩两行（截图里 "of being part of that pool." 就是这么没的）。
        字幕条那边早就用 `heightForWidth` 钉死了，主面板一直漏着。
        """
        inner = max(60, int(width))
        key = (inner, self.src.text(), self.dst.text(), self.font_px)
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
        total = h + self.layout().spacing() + 1 + m.top() + m.bottom()
        if self.height() != total:
            self.setFixedHeight(total)
        return total

    def set_source(self, text: str, placeholder: bool = False) -> None:
        color = "#a9b3c2" if placeholder else ""
        # 重排时大量块的内容其实没变：不比对的话每次都要重设样式、整块重绘
        if self.src.text() == text and self._src_color == color:
            return
        self.src.setText(text)
        # 占位（云端真 final 还没回来）压暗一档：随后会被原文改写
        self._src_color = color
        self._style_src()

    def set_target(self, text: str, draft: bool = False) -> None:
        color = "#7d8b9e" if draft else "#141a23"
        if self.dst.text() == text and self._dst_color == color:
            return
        self.dst.setText(text)
        self._dst_color = color
        self._style_dst()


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


class ControlPanel(QWidget):
    startRequested = Signal()
    stopRequested = Signal()
    sourceChanged = Signal(str)
    deviceChanged = Signal(object)
    modeChanged = Signal()
    engineChanged = Signal()
    theaterRequested = Signal()
    quotaRequested = Signal()
    settingsRequested = Signal()
    logRequested = Signal()

    EMPTY_TIP = "点「开始同传」，字幕会出现在这里和悬浮窗。"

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
        self._dst_raw: dict[int, tuple[str, bool]] = {}
        self._last_error = ""
        # 字幕流显示参数：字号、每块最多几行。块数上限只做内存保护，
        # 留足历史便于回看溯源，不暴露给用户。
        self.stream_font_px = max(11, min(40, int(getattr(cfg.ui, "stream_font_px", 15))))
        self.block_lines = max(1, min(6, int(getattr(cfg.ui, "stream_block_lines", 2))))
        self.stream_keep = 400
        # 是否"贴着底看"：用户往上翻就停住，翻回底部才恢复跟随
        self._stick = True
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
        # 攒 50ms 一次：肉眼看不出延迟，重排次数掉一个量级。
        self._dirty: set[int] = set()
        self._dirty_timer = QTimer(self)
        self._dirty_timer.setSingleShot(True)
        self._dirty_timer.setInterval(50)
        self._dirty_timer.timeout.connect(self._flush_dirty)
        # 已经封口的行：迟到的草稿一律不收（引擎那边也会挡，这里是第二道）
        self._sealed: set[int] = set()

        self.setObjectName("root")
        self.setWindowTitle("EchoBridge 同传台")
        self.setStyleSheet(PANEL_QSS)
        self.resize(1180, 780)
        self.setMinimumSize(900, 620)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 14)
        root.setSpacing(12)

        root.addLayout(self._build_header())

        # 左右两栏：左边操作 + 参数（固定宽度，扫一眼能看完），
        # 右边字幕流吃掉剩余空间——开会时这块才是主角。
        body = QHBoxLayout()
        body.setSpacing(14)
        left = QWidget()
        left.setFixedWidth(392)
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.setSpacing(10)
        lv.addWidget(self._build_audio_card())
        lv.addWidget(self._build_mode_card())
        lv.addWidget(self._build_engine_card())
        lv.addWidget(self._build_action())
        lv.addWidget(self._build_metrics())
        lv.addStretch(1)
        body.addWidget(left, 0)
        body.addWidget(self._build_stream(), 1)
        root.addLayout(body, 1)

        root.addLayout(self._build_footer())

        self._sync_from_config()
        style_all_combos(self)

    # ------------------------------------------------------------------ 构建
    def _build_header(self) -> QHBoxLayout:
        h = QHBoxLayout()
        left = QVBoxLayout()
        left.setSpacing(2)
        title = QLabel("EchoBridge 同传台")
        title.setObjectName("title")
        sub = QLabel("实时语音同传 · 本地识别 · 字幕优先")
        sub.setObjectName("sub")
        left.addWidget(title)
        left.addWidget(sub)
        h.addLayout(left)
        h.addStretch(1)
        self.pill = QLabel("就绪")
        self.pill.setObjectName("pill")
        self._dropped_shown = False
        self._set_pill("就绪", "#eef2f8", "#6b7684")
        h.addWidget(self.pill, 0, Qt.AlignmentFlag.AlignTop)
        return h

    def _card(
        self, title: str, action: QWidget | None = None
    ) -> tuple[QFrame, QVBoxLayout]:
        f = QFrame()
        f.setObjectName("card")
        # 卡片样式直接挂在自身上：放进 QScrollArea 后，祖先级 QSS 的
        # QFrame#card 规则在部分平台不生效，实测会出现"卡片透明"
        f.setStyleSheet(
            "QFrame#card { background: #ffffff; border: 1px solid #e6e9ef; border-radius: 12px; }"
        )
        lay = QVBoxLayout(f)
        lay.setContentsMargins(14, 12, 14, 14)
        lay.setSpacing(10)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)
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
        self.btn_loop = QPushButton("系统声音")
        self.btn_mic = QPushButton("麦克风")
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
        self.cmb_dev.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.cmb_dev.currentIndexChanged.connect(self._on_device)
        btn_ref = QPushButton("刷新")
        btn_ref.setObjectName("ghost")
        btn_ref.clicked.connect(self.refresh_devices)
        row2.addWidget(self.cmb_dev, 1)
        row2.addWidget(btn_ref)
        lay.addLayout(row2)
        return card

    def _build_mode_card(self) -> QFrame:
        card, lay = self._card("工作模式")
        row = QHBoxLayout()
        row.setSpacing(8)
        self.grp_mode = QButtonGroup(self)
        self.btn_mode_asr = QPushButton("语音识别")
        self.btn_mode_interp = QPushButton("同声传译")
        for btn, mode in ((self.btn_mode_asr, "asr"), (self.btn_mode_interp, "interp")):
            btn.setObjectName("seg")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _checked=False, m=mode: self._on_mode(m))
            self.grp_mode.addButton(btn)
            row.addWidget(btn)
        lay.addLayout(row)

        # 语言/方向：源语言只列「当前引擎听得懂」的，目标语言只列「当前译文来源
        # 能译成」的。下拉里选不到的东西就是做不到的东西——不再靠红字提醒，
        # 因为红字拦不住一个已经点下去的「开始」。
        lang_row = QHBoxLayout()
        lang_row.setSpacing(6)
        self.cmb_src = QComboBox()
        self.cmb_src.currentIndexChanged.connect(self._on_src)
        self.lab_arrow = QLabel("→")
        self.lab_arrow.setObjectName("sub")
        self.cmb_dst = QComboBox()
        self.cmb_dst.currentIndexChanged.connect(self._on_dst)
        lang_row.addWidget(self.cmb_src, 1)
        lang_row.addWidget(self.lab_arrow)
        lang_row.addWidget(self.cmb_dst, 1)
        lay.addLayout(lang_row)

        # 一句话说明当前引擎的能力边界，选之前就知道它能听什么
        self.lab_lang = QLabel("")
        self.lab_lang.setObjectName("sub")
        self.lab_lang.setWordWrap(True)
        lay.addWidget(self.lab_lang)
        # 引擎和它的状态提示挪到「识别引擎」卡里了（首页直接换引擎）
        return card

    def _build_engine_card(self) -> QFrame:
        card, lay = self._card("识别引擎")
        self.cmb_engine = QComboBox()
        for label, val in ENGINE_CHOICES:
            self.cmb_engine.addItem(label, val)
        self.cmb_engine.currentIndexChanged.connect(self._on_engine)
        lay.addWidget(self.cmb_engine)

        self.lab_engine = QLabel("")
        self.lab_engine.setObjectName("sub")
        self.lab_engine.setWordWrap(True)
        lay.addWidget(self.lab_engine)

        # 翻译引擎也放首页：和识别引擎一样是「随时切」的东西，
        # 藏在设置页里等于每次换都要走三步。
        self.lab_mt_title = QLabel("翻译引擎")
        self.lab_mt_title.setObjectName("sub")
        lay.addWidget(self.lab_mt_title)
        self.cmb_mt = QComboBox()
        for label, val in caps.mt_choices():
            self.cmb_mt.addItem(label, val)
        self.cmb_mt.currentIndexChanged.connect(self._on_mt)
        lay.addWidget(self.cmb_mt)

        # 用量：官方没有额度查询接口，这里显示的是本地累计的送检音频时长
        usage_row = QHBoxLayout()
        usage_row.setSpacing(6)
        self.lab_usage = QLabel("本次 00:00 · 今日 00:00\n累计 00:00")
        self.lab_usage.setObjectName("sub")
        self.lab_usage.setWordWrap(True)
        self.lab_usage.setToolTip(
            "本地累计的「送进识别器的音频时长」，按时长计费的引擎和账单口径一致。\n"
            "各家的剩余额度只能在控制台看，点右边按钮直达。"
        )
        btn_quota = QPushButton("额度")
        btn_quota.setObjectName("ghost")
        btn_quota.setToolTip("打开该引擎的额度页面")
        btn_quota.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_quota.clicked.connect(self.quotaRequested.emit)
        usage_row.addWidget(self.lab_usage, 1)
        usage_row.addWidget(btn_quota)
        lay.addLayout(usage_row)
        return card

    def update_usage(self, text: str) -> None:
        self.lab_usage.setText(text)

    def _build_action(self) -> QWidget:
        self.btn_start = QPushButton("开始同传")
        self.btn_start.setObjectName("primary")
        self.btn_start.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_start.setMinimumHeight(46)
        self.btn_start.clicked.connect(self._on_action)
        return self.btn_start
    def _build_metrics(self) -> QFrame:
        card, lay = self._card("延迟（毫秒）")
        row = QHBoxLayout()
        row.setSpacing(6)
        self.m_first = MetricTile("原文首字")
        self.m_draft = MetricTile("译文首字")
        self.m_final = MetricTile("落句")
        self.m_mt = MetricTile("翻译")
        self.m_e2e = MetricTile("可见")
        for t in (self.m_first, self.m_draft, self.m_final, self.m_mt, self.m_e2e):
            row.addWidget(t)
        lay.addLayout(row)
        return card

    def _build_stream(self) -> QFrame:
        btn = QPushButton("字幕条")
        btn.setObjectName("ghost")
        btn.setToolTip("隐藏主界面，只把字幕条浮在屏幕上（右键字幕条可切回来）")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.clicked.connect(self.theaterRequested.emit)
        card, lay = self._card("字幕流", action=btn)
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
        self.empty.setObjectName("sub")
        self.empty.setWordWrap(True)
        self.stream.insertWidget(0, self.empty)
        return card

    def _build_footer(self) -> QHBoxLayout:
        h = QHBoxLayout()
        h.setSpacing(6)
        h.addStretch(1)

        # 主界面字幕流：字号 + 保留句数。
        # 和右边「字幕条字号」是两套——一个给坐着回看，一个给投出去看。
        lab_sf = QLabel("字幕流字号")
        lab_sf.setObjectName("sub")
        h.addWidget(lab_sf)
        self.sld_stream_font = QSlider(Qt.Orientation.Horizontal)
        self.sld_stream_font.setRange(11, 30)
        self.sld_stream_font.setSingleStep(1)
        self.sld_stream_font.setFixedWidth(96)
        self.sld_stream_font.setToolTip("右侧字幕流的字号；原文按 88% 跟随")
        self.sld_stream_font.valueChanged.connect(self._on_stream_font)
        h.addWidget(self.sld_stream_font)
        self.lab_stream_font = QLabel(str(self.stream_font_px))
        self.lab_stream_font.setObjectName("sub")
        self.lab_stream_font.setMinimumWidth(20)
        self.lab_stream_font.setAlignment(Qt.AlignmentFlag.AlignCenter)
        h.addWidget(self.lab_stream_font)

        lab_lines = QLabel("单句")
        lab_lines.setObjectName("sub")
        h.addWidget(lab_lines)
        self.sld_lines = QSlider(Qt.Orientation.Horizontal)
        self.sld_lines.setRange(1, 6)
        self.sld_lines.setSingleStep(1)
        self.sld_lines.setFixedWidth(64)
        self.sld_lines.setToolTip(
            "没有标点的一长串，每块最多几行——正常句子是完整一块，多高都不拆。\n"
            "每个字幕块固定装一句（iTour 口径）：行只在真句末换行，块边界就落在句号上。\n"
            "只改界面怎么排，识别和翻译完全不受影响。"
        )
        self.sld_lines.valueChanged.connect(self._on_block_lines)
        h.addWidget(self.sld_lines)
        self.lab_lines = QLabel(f"{self.block_lines} 行")
        self.lab_lines.setObjectName("sub")
        self.lab_lines.setMinimumWidth(34)
        h.addWidget(self.lab_lines)

        h.addSpacing(14)
        # 字号用拖动条：加减按钮太小、也不直观，滑一下就知道大小
        lab_cap = QLabel("字幕条字号")
        lab_cap.setObjectName("sub")
        h.addWidget(lab_cap)
        self.sld_font = QSlider(Qt.Orientation.Horizontal)
        self.sld_font.setRange(14, 72)
        self.sld_font.setSingleStep(1)
        self.sld_font.setFixedWidth(120)
        self.sld_font.setToolTip("悬浮字幕条的字号（译文）。原文字号在设置里单独调。")
        self.sld_font.valueChanged.connect(self._on_font)
        h.addWidget(self.sld_font)
        self.lab_font = QLabel("30")
        self.lab_font.setObjectName("sub")
        self.lab_font.setMinimumWidth(26)
        self.lab_font.setAlignment(Qt.AlignmentFlag.AlignCenter)
        h.addWidget(self.lab_font)

        h.addSpacing(10)
        btn_log = QPushButton("日志")
        btn_log.setObjectName("ghost")
        btn_log.setToolTip("打开 logs/app.log，排查看这里")
        btn_log.clicked.connect(self.logRequested.emit)
        h.addWidget(btn_log)
        btn_set = QPushButton("设置")
        btn_set.setObjectName("ghost")
        btn_set.clicked.connect(self.settingsRequested.emit)
        h.addWidget(btn_set)
        self.font_hook = None
        return h

    # ------------------------------------------------------------------ 状态
    def _save_ui(self) -> None:
        """显示类设置延后落盘：拖滑块时不至于每一像素写一次 config.json。"""
        self._save_timer.start()

    def _flush_save(self) -> None:
        try:
            self.cfg.save()
        except Exception:
            pass

    def _on_stream_font(self, px: int) -> None:
        self.stream_font_px = int(px)
        self.lab_stream_font.setText(str(px))
        self.cfg.ui.stream_font_px = self.stream_font_px
        for item in self._flat:
            item.apply_font(self.stream_font_px)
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
        return max(80, int(w) - 18)

    def _measure(self, px: int):
        font = QFont(self.font())
        font.setPixelSize(max(11, int(px)))
        return QFontMetrics(font).horizontalAdvance

    def _block_sentences(self) -> int:
        """每块几句。**固定 1 句**——这是 iTour 的样子，也是"每块都从句首起"的前提。

        以前按源语言给 3 句（拉丁）/ 2 句（中文），前提是"行里装的都是完整句"。
        可识别层拿云端在停顿处补的句号当句末，行本身就被切在半句上，
        再按 3 句分块，一块里就是"两句半 + 下一句的前半截"，怎么排都不齐。

        现在行（RowAssembler）只在真句末换行，这里一句一块，块边界天然落在句号上。
        改 2 或 3 也不会切错句，只是块变高——要更省屏幕再把这里放开。

        值必须和字幕条共用 `textflow.BLOCK_SENTENCES`：两个视图口径不同，
        观众看到的就是"上面一大坨、下面一段段"。
        """
        return BLOCK_SENTENCES

    def _queue_reflow(self, seg_id: int) -> None:
        """把这一行标脏，50ms 后统一重排（逐字 partial 用）。"""
        self._dirty.add(seg_id)
        if not self._dirty_timer.isActive():
            self._dirty_timer.start()

    def _flush_dirty(self) -> None:
        dirty, self._dirty = self._dirty, set()
        for seg_id in dirty:
            self._reflow(seg_id)

    def _reflow(self, seg_id: int) -> None:
        """按当前字号和宽度，把这一段的原文/译文重新摊成若干块。"""
        src, src_ph = self._src_raw.get(seg_id, ("", False))
        dst, dst_draft = self._dst_raw.get(seg_id, ("", False))
        src_chunks, dst_chunks = align_blocks(
            src,
            dst,
            self._measure(round(self.stream_font_px * 0.88)),
            self._measure(self.stream_font_px),
            self._text_width(),
            self.block_lines,
            max_sentences=self._block_sentences(),
        )
        items = self._resize_blocks(seg_id, len(src_chunks))
        w = self._text_width()
        for i, item in enumerate(items):
            item.set_source(src_chunks[i] if i < len(src_chunks) else "", placeholder=src_ph)
            item.set_target(dst_chunks[i] if i < len(dst_chunks) else "", draft=dst_draft)
            # 文本变了就得重算高度：QLabel 的 sizeHint 在 wordWrap 下会少报一行，
            # 三行的原文只显示两行，末行被直接裁掉
            item.fit_height(w)

    def _reflow_all(self) -> None:
        """字号/行数/窗口宽度变了：把所有还在屏幕上的段重排一遍。"""
        if not getattr(self, "_src_raw", None) and not getattr(self, "_dst_raw", None):
            return
        for seg_id in dict.fromkeys([*self._src_raw, *self._dst_raw]):
            self._reflow(seg_id)

    def _resize_blocks(self, seg_id: int, n: int) -> list[SegmentItem]:
        items = self._blocks.setdefault(seg_id, [])
        while len(items) < n:
            item = SegmentItem(seg_id, self.stream_font_px)
            items.append(item)
            self._flat.append(item)
            self.stream.insertWidget(self.stream.count() - 1, item)
        while len(items) > n:
            self._drop(items.pop())
        if n:
            self.empty.hide()
        self._trim_stream()
        return items

    def _drop(self, item: SegmentItem) -> None:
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
                    self._blocks.pop(item.seg_id, None)
                    self._src_raw.pop(item.seg_id, None)
                    self._dst_raw.pop(item.seg_id, None)
            self.stream.removeWidget(item)
            item.deleteLater()

    def _follow_tail(self, _minimum: int, maximum: int) -> None:
        """内容变长时贴着底走；用户翻到上面去了就不动。"""
        if self._stick:
            self.scroll.verticalScrollBar().setValue(maximum)

    def _track_stick(self, value: int) -> None:
        """记住用户是不是还在底部：往上翻看历史时不抢视口。"""
        bar = self.scroll.verticalScrollBar()
        self._stick = value >= bar.maximum() - 8

    def resizeEvent(self, ev) -> None:  # noqa: N802 (Qt 命名)
        super().resizeEvent(ev)
        if getattr(self, "_blocks", None):
            self._reflow_timer.start()

    def _on_font(self, px: int) -> None:
        self.lab_font.setText(str(px))
        if self.font_hook:
            self.font_hook(px)

    def sync_font_px(self, px: int) -> None:
        """外部（右键菜单/设置页）改了字号后，把滑块拨过去。"""
        self.sld_font.blockSignals(True)
        self.sld_font.setValue(int(px))
        self.sld_font.blockSignals(False)
        self.lab_font.setText(str(int(px)))

    def _set_pill(self, text: str, bg: str, fg: str) -> None:
        self.pill.setText(text)
        self.pill.setStyleSheet(f"background:{bg};color:{fg};border-radius:9px;padding:3px 10px;font-size:11px;")

    def _sync_from_config(self) -> None:
        self.btn_loop.setChecked(self.cfg.audio.source == "loopback")
        self.btn_mic.setChecked(self.cfg.audio.source == "mic")
        self.refresh_devices()
        idx = self.cmb_engine.findData(self.cfg.asr.provider)
        if idx >= 0:
            self.cmb_engine.blockSignals(True)
            self.cmb_engine.setCurrentIndex(idx)
            self.cmb_engine.blockSignals(False)
        idx = self.cmb_mt.findData(self.cfg.mt.provider)
        if idx >= 0:
            self.cmb_mt.blockSignals(True)
            self.cmb_mt.setCurrentIndex(idx)
            self.cmb_mt.blockSignals(False)
        (self.btn_mode_asr if self.cfg.mode == "asr" else self.btn_mode_interp).setChecked(True)
        self._fill_langs()
        self.btn_start.setText(f"开始{self._verb()}")
        self.sync_font_px(self.cfg.ui.overlay_font_px)
        for sld, val in (
            (self.sld_stream_font, self.stream_font_px),
            (self.sld_lines, self.block_lines),
        ):
            sld.blockSignals(True)
            sld.setValue(int(val))
            sld.blockSignals(False)
        self.lab_stream_font.setText(str(self.stream_font_px))
        self.lab_lines.setText(f"{self.block_lines} 行")

    def refresh_devices(self) -> None:
        from ..audio.devices import list_devices_threaded

        self.cmb_dev.blockSignals(True)
        self.cmb_dev.clear()
        try:
            devs = [
                d
                for d in list_devices_threaded()
                if (d.kind == "loopback") == (self.cfg.audio.source == "loopback")
            ]
        except Exception as e:
            self.cmb_dev.addItem(f"设备枚举失败: {e}", None)
            self.cmb_dev.blockSignals(False)
            return
        if not devs:
            self.cmb_dev.addItem("没有可用设备", None)
        for d in devs:
            self.cmb_dev.addItem(d.label(), d.id)
        self.cmb_dev.blockSignals(False)
        if self.cfg.audio.device:
            idx = self.cmb_dev.findData(self.cfg.audio.device)
            if idx >= 0:
                self.cmb_dev.setCurrentIndex(idx)

    def _on_source(self, src: str) -> None:
        self.cfg.audio.source = src
        self.cfg.audio.device = None
        self.sourceChanged.emit(src)
        self.refresh_devices()

    def _on_device(self, _idx: int) -> None:
        dev = self.cmb_dev.currentData()
        if dev:
            self.cfg.audio.device = dev
            self.deviceChanged.emit(dev)

    def _verb(self) -> str:
        return "识别" if self.cfg.mode == "asr" else "同传"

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
        self.btn_mode_interp.setEnabled(self._can_interp())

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
        self.lab_arrow.setVisible(not is_asr)
        self.cmb_dst.setVisible(not is_asr)
        if is_asr:
            self.cfg.mt.target_lang = src

        self._fill_targets()
        self._sync_lang_hint()
        # 识别器自带译文、或当前是识别模式时，翻译引擎选了也不生效。
        # 置灰但保留当前值，换回只识别的引擎时能立刻接着用。
        builtin = caps.has_builtin_translation(provider)
        can_pick = (not builtin) and self.cfg.mode != "asr"
        self.cmb_mt.setEnabled(can_pick)
        self.cmb_mt.setToolTip(
            "当前识别引擎自带译文，翻译引擎不生效"
            if builtin
            else ("识别模式没有译文" if self.cfg.mode == "asr" else "")
        )
        # 设置页把翻译层改成"不翻译"时，上面可能已经把模式掰回识别，
        # 按钮文案要跟着变，否则会显示"开始同传"却只做识别。
        if not self.running:
            self.btn_start.setText(f"开始{self._verb()}")
        self._apply_mode(silent=True)

    def _fill_targets(self) -> None:
        """目标语言只列当前译文来源真能译成的，并排除与源语言相同的项。"""
        src = self.cfg.mt.source_lang
        if self.cfg.mode == "asr":
            # 识别模式没有"目标语言"这回事：保持 target == source，
            # 否则 engine._source_lang() 会读到一个不一致的值。
            self.cmb_dst.blockSignals(True)
            self.cmb_dst.clear()
            self.cmb_dst.blockSignals(False)
            self.cfg.mt.target_lang = src
            return
        targets = [
            t for t in caps.targets_of(self.cfg.asr.provider, self.cfg.mt.provider)
            if t != src
        ]
        self.cmb_dst.blockSignals(True)
        self.cmb_dst.clear()
        for code in targets:
            self.cmb_dst.addItem(caps.label(code), code)
        want = (
            self.cfg.mt.target_lang if self.cfg.mt.target_lang in targets
            else (targets[0] if targets else None)
        )
        if want is not None:
            self.cmb_dst.setCurrentIndex(max(0, self.cmb_dst.findData(want)))
            self.cfg.mt.target_lang = self.cmb_dst.currentData()
        self.cmb_dst.blockSignals(False)
        self.cmb_dst.setEnabled(bool(targets))

    def _sync_lang_hint(self) -> None:
        provider = self.cfg.asr.provider
        names = "、".join(caps.label(c) for c in caps.langs_of(provider))
        can_interp = self._can_interp()
        # 同传按钮置灰时必须说明为什么，否则用户只会觉得"点了没反应"
        self.btn_mode_interp.setToolTip(
            "" if can_interp
            else "还没接翻译引擎：到「设置 → 翻译」选一个，或换「Azure 识别+翻译一体」"
        )
        self.lab_lang.setStyleSheet("")
        if self.cfg.mode == "interp" and can_interp:
            if caps.has_builtin_translation(provider):
                cap = caps.cap_of(provider)
                if cap is not None and cap.auto_source:
                    # 这类引擎的源语言是服务端自己听的：左边那栏不影响识别，
                    # 只改本地断句节奏。设反方向的用户全栽在这里，必须写明白。
                    self.lab_lang.setText(
                        "译文由识别引擎直接给出，源语言自动检测——左边的语言只决定断句节奏，"
                        "右边的目标语言才是输出语种（要英文字幕就把右边选「英文」）"
                    )
                else:
                    self.lab_lang.setText(f"译文由识别引擎直接给出 · 可听：{names}")
            else:
                self.lab_lang.setText(f"本引擎可听：{names} · 译文由翻译层生成")
            return
        if not can_interp:
            self.lab_lang.setStyleSheet("color:#b06a00;font-size:12px;")
            self.lab_lang.setText(f"本引擎可听：{names}；同传要先在「设置 → 翻译」接一个翻译引擎")
            return
        self.lab_lang.setText(f"本引擎可听：{names}")

    def _on_engine(self, _idx: int) -> None:
        val = self.cmb_engine.currentData()
        if not val or val == self.cfg.asr.provider:
            return
        self.cfg.asr.provider = val
        # 引擎换了，语言可能已经听不了：_fill_langs 会落到该引擎的默认语言，
        # 而不是保留一个非法值继续跑（那正是"空白结果"的来源）。
        self._fill_langs()
        self.engineChanged.emit()

    def _on_mt(self, _idx: int) -> None:
        """首页切翻译引擎。和识别引擎一样：换完就重启，不重启等于没换。"""
        val = self.cmb_mt.currentData()
        if not val or val == self.cfg.mt.provider:
            return
        self.cfg.mt.provider = val
        # 翻译层换了，目标语种列表要重建（各家支持的语言不一样）；
        # 当前目标若不在新列表里，_fill_targets 会自动落到第一个
        self._fill_targets()
        self._sync_lang_hint()
        self._apply_mode()      # 内部 emit modeChanged → 主窗口保存配置并重启引擎

    def _on_mode(self, mode: str) -> None:
        if self.cfg.mode == mode:
            return
        if mode == "interp" and not self._can_interp():
            # 按钮本身已置灰，这里兜住键盘/代码触发的情况
            self.btn_mode_asr.setChecked(True)
            self._sync_lang_hint()
            return
        self.cfg.mode = mode
        self._fill_langs()
        self.btn_start.setText(("停止" if self.running else "开始") + self._verb())
        self.modeChanged.emit()

    def _on_src(self, _idx: int) -> None:
        code = self.cmb_src.currentData()
        if code:
            self.cfg.mt.source_lang = code
        if self.cfg.mode == "asr":
            self.cfg.mt.target_lang = self.cfg.mt.source_lang
        # 源语言变了，目标列表要去掉新源，否则会出现"中译中"
        self._fill_targets()
        self._sync_lang_hint()
        self._apply_mode()

    def _on_dst(self, _idx: int) -> None:
        code = self.cmb_dst.currentData()
        if code:
            self.cfg.mt.target_lang = code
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
        self._fill_langs()

    def _refresh_hint(self) -> None:
        provider = self.cfg.asr.provider
        name = engine_label(provider)
        src = self.cfg.mt.source_lang
        dst = self.cfg.mt.target_lang
        src_name = caps.label(src)
        dst_name = caps.label(dst)
        if provider == "aliyun" and not self.cfg.aliyun.resolved_app_key():
            # 中文、英文是两个独立项目。缺哪个就明确说哪个，别等点了开始才报错
            need = "英文" if src.startswith("en") else "中文"
            self.lab_engine.setStyleSheet("color:#c22f34;font-size:12px;")
            self.lab_engine.setText(
                f"⚠ 阿里云还没填「{need}」项目的 AppKey，"
                "中英是两个项目、两个 Appkey，请到设置里补齐"
            )
            return
        if self.cfg.mode != "asr" and src == dst:
            # 目标下拉已经排除了与源相同的项，走到这里只可能是手改了配置
            self.lab_engine.setStyleSheet("color:#c22f34;font-size:12px;")
            self.lab_engine.setText(
                f"⚠ 源语言和目标语言都是{src_name}，不会有译文。请换一个目标语言"
            )
            return
        self.lab_engine.setStyleSheet("")
        if self.cfg.mode == "asr":
            self.lab_engine.setText(f"引擎：{name} · 只出原文（{src_name}）")
            return
        if caps.has_builtin_translation(provider):
            cap = caps.cap_of(provider)
            # 自动检测源语言的引擎，把左边那栏写成"自动检测"，
            # 否则会显示成「英文→中文」这种用户根本没选过的组合
            head = "自动检测" if (cap is not None and cap.auto_source) else src_name
            self.lab_engine.setText(
                f"引擎：{name} · {head}→{dst_name}（识别器自带译文）"
            )
            return
        mt, mt_ok = self._mt_status()
        self.lab_engine.setText(f"引擎：{name} · {src_name}→{dst_name} → {mt}")
        if not mt_ok:
            self.lab_engine.setStyleSheet("color:#c22f34;font-size:12px;")
            self.lab_engine.setText(
                f"⚠ 翻译引擎{mt}还没配好，只会出原文——"
                "到「设置 → 翻译」填账号，或换成大模型翻译"
            )

    def _mt_status(self) -> tuple[str, bool]:
        """翻译层当前是谁、能不能用。识别器自带译文的不走这里。"""
        p = self.cfg.mt.provider
        if p == "passthrough":
            return "未接翻译引擎", False
        if p == "baidu":
            return "百度翻译", bool(self.cfg.fanyi.ready())
        return p, True

    def _on_action(self) -> None:
        if self.running:
            self.stopRequested.emit()
        else:
            self.startRequested.emit()

    def set_running(self, running: bool, note: str = "") -> None:
        self.running = running
        self.btn_start.setText(("停止" if running else "开始") + self._verb())
        self.btn_start.setObjectName("danger" if running else "primary")
        self.btn_start.style().unpolish(self.btn_start)
        self.btn_start.style().polish(self.btn_start)
        if running:
            self._set_pill("运行中", "#e8f3ec", "#1a7f45")
            self._dropped_shown = False
        elif note == "error":
            self._set_pill("异常", "#fdecec", "#c22f34")
        else:
            self._set_pill("就绪", "#eef2f8", "#6b7684")

    # ------------------------------------------------------------------ 事件
    def apply_event(self, ev: Event) -> None:
        if ev.kind in ("partial", "final"):
            # final 可能是"占位"（云端真 final 还没回来），压暗一档区分
            self._src_raw[ev.seg_id] = (
                ev.text,
                ev.kind == "final" and bool(ev.meta.get("placeholder")),
            )
            if ev.kind == "partial":
                self._queue_reflow(ev.seg_id)
            else:
                self._dirty.discard(ev.seg_id)
                self._reflow(ev.seg_id)
        elif ev.kind in ("translation", "draft_translation"):
            if ev.seg_id not in self._src_raw:
                return
            # 已经有定稿译文了，迟到的草稿一律不许覆盖。
            # 慢接口（百度 0.5–2.3s）下草稿排队很久才回来，回来时这句早就定稿了；
            # 原来照样写入，译文就从黑字退回灰字、内容还变了——用户说的
            # "译文一直定不下来"有一半是这个。定稿是终态，草稿只是过程。
            prev = self._dst_raw.get(ev.seg_id)
            if ev.kind == "draft_translation" and (
                (prev is not None and not prev[1]) or ev.seg_id in self._sealed
            ):
                return
            self._dst_raw[ev.seg_id] = (ev.text, ev.kind == "draft_translation")
            self._dirty.discard(ev.seg_id)
            self._reflow(ev.seg_id)
        elif ev.kind == "sealed":
            # 这一行不会再变了：记下来，迟到的草稿到此为止
            self._sealed.add(ev.seg_id)
            if len(self._sealed) > 2000:      # 长时间开着也不会无限长
                self._sealed = set(sorted(self._sealed)[-1000:])
            self._dirty.discard(ev.seg_id)
            self._reflow(ev.seg_id)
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
            self._set_pill("异常", "#fdecec", "#c22f34")
            # 错误原文要看得见：以前只变个红点，用户根本不知道是鉴权失败还是网络断了
            scope = {"asr": "识别", "mt": "翻译", "capture": "音频"}.get(
                ev.meta.get("scope", ""), ""
            )
            self._last_error = f"{scope + '：' if scope else ''}{ev.text}"
            self.empty.setText(f"⚠ {self._last_error}")
            self.empty.setStyleSheet("color:#c22f34;font-size:12px;")
            self.empty.show()
        elif ev.kind == "status" and ev.text == "running":
            # 丢音只有真的发生时才提示：<200ms 用户感觉不到，不值得抢注意力。
            # 这个数以前只存在于引擎内部，出了"字幕少一句"根本没人能归因。
            dropped = float(ev.meta.get("dropped_ms") or 0)
            if dropped >= 200:
                self._set_pill(f"丢音 {dropped / 1000:.1f}s", "#fff4e5", "#b26a00")
                self.pill.setToolTip(
                    f"队列/未连接共丢掉 {dropped / 1000:.1f} 秒音频。\n"
                    "偶发一次多半是设备抖动；持续增长说明送不进识别服务。"
                )
                self._dropped_shown = True
            elif self._dropped_shown:
                self._set_pill("运行中", "#e8f3ec", "#1a7f45")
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
            self.empty.setText("⚠ " + tip)
            self.empty.setStyleSheet("color:#b26a00;font-size:12px;")
            self.empty.show()
        elif ev.kind == "status" and ev.text == "asr_fallback":
            # 引擎自动降级：不说明的话，用户会以为"百度能用"，其实早换人了
            frm = ev.meta.get("from", "?")
            to = ev.meta.get("to", "?")
            reason = f"\n原因：{self._last_error}" if self._last_error else ""
            self.empty.setText(
                f"⚠ {engine_label(frm)} 不可用，已自动切到「{engine_label(to)}」。"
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
        self.empty.setText(self.EMPTY_TIP)
        self.empty.show()

    def clear_stream(self) -> None:
        for w in self._flat:
            self.stream.removeWidget(w)
            w.deleteLater()
        self._flat.clear()
        self._blocks.clear()
        self._src_raw.clear()
        self._dst_raw.clear()
        self._stick = True
        self.clear_notice()
