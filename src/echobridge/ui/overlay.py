"""悬浮字幕窗：无边框、置顶、半透明、可拖动、可点击穿透。

这块是同传的"显示屏"。设计上有三条克制：
  1. 只显示最近 N 句，不做滚动条——看字幕的人不该在开会时操作鼠标；
  2. 原文小、译文大，颜色压暗原文，视线天然落在译文上；
  3. 临时译文用偏灰蓝、定稿转为纯白，靠颜色告诉用户"这句还会变"。
"""

from __future__ import annotations

import os

from PySide6.QtCore import QPoint, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QFont, QFontMetrics, QGuiApplication
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QLabel,
    QMenu,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..config import AppConfig
from ..events import Event
from .textflow import BLOCK_SENTENCES, align_blocks, wrap_lines
from .theme import overlay_qss

#: 手动高度下"内容长高时把窗口跟着长高"。默认开；`EB_UI_FIT_CLIP=0` 回到旧行为
#: （用户设过高度就硬钉住，多出来的行直接裁掉）——这是本次改动的回滚开关。
FIT_CLIP_FIX = os.environ.get("EB_UI_FIT_CLIP", "1") != "0"


class SubtitleRow(QWidget):
    def __init__(self, width: int, font_px: int = 30, seg_id: int = 0) -> None:
        super().__init__()
        self.seg_id = seg_id
        self.chunk = 0
        #: 上一次算高度时的（宽度, 原文, 译文, 字号）。内容没变就不再重排——
        #: 无条件 setFixedHeight 会让整条字幕条抖（"字词上下跳"的一半原因）。
        self._fit_key: tuple | None = None
        self._font_key: tuple = ()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 12)
        lay.setSpacing(2)
        self.src = QLabel("")
        self.src.setObjectName("src")
        self.src.setWordWrap(True)
        self.src.setFixedWidth(width)
        self.dst = QLabel("")
        self.dst.setObjectName("dst")
        self.dst.setWordWrap(True)
        self.dst.setFixedWidth(width)
        # 顶部对齐是硬要求：QLabel 默认垂直居中，一旦文本比可用高度高，
        # 上下会一起被裁，观众看到的是"中间几个字"甚至整块空白。
        # 顶对齐后即使被裁，也是裁掉句尾，句子开头始终在。
        for lab in (self.src, self.dst):
            lab.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.apply_font(font_px)
        self.src.hide()
        lay.addWidget(self.src)
        lay.addWidget(self.dst)
        self.line = QFrame()
        self.line.setFixedHeight(1)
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
        key = (int(width), self.src.text(), self.dst.text(), self.src.isVisible(), self._font_key)
        if self._fit_key == key:
            return self.height()
        self._fit_key = key
        # 先松开上一次钉死的高度：`setFixedHeight()` 会把 QLabel 的
        # `heightForWidth()` 下限也钉住，译文变短时量到的还是旧高度，
        # 窗口就永远缩不回去（迟到译文/下一句会被一条空白窗口顶着）。
        for lab in (self.src, self.dst):
            lab.setMinimumHeight(0)
            lab.setMaximumHeight(16777215)
        h = 0
        if self.src.isVisible() and self.src.text():
            self.src.setFixedHeight(max(1, self.src.heightForWidth(width)))
            h += self.src.height() + 2
        if self.dst.text():
            self.dst.setFixedHeight(max(1, self.dst.heightForWidth(width)))
            h += self.dst.height() + 2
        total = h + 13          # 12 底边距 + 1px 分隔线
        if self.height() != total:
            self.setFixedHeight(total)
        return total

    def apply_font(self, font_px: int, src_px: int | None = None) -> None:
        """字号必须落到 QFont 上，否则 heightForWidth() 算的还是默认字号。

        `src_px` 不传时按 0.52 倍缩小（同传：译文才是主角）。
        识别模式下只有原文，调用方会直接把主字号传进来。
        """
        f = QFont(self.dst.font())
        f.setPixelSize(max(14, int(font_px)))
        f.setBold(True)
        self.dst.setFont(f)
        g = QFont(self.src.font())
        g.setPixelSize(max(12, int(src_px if src_px else font_px * 0.70)))
        g.setBold(False)
        self.src.setFont(g)
        self._font_key = (int(font_px), int(src_px if src_px else 0))
        self._fit_key = None        # 字号变了，高度必须重算

    def set_source(self, text: str, draft: bool = False, visible: bool = True) -> None:
        # 文本始终存着：关掉"显示原文"只是隐藏，重新打开时不用等下一句才回来
        self.src.setText(text)
        self.src.setVisible(visible and bool(text))
        # 占位（云端真 final 还没回来）压暗一档：随后会被原文改写，
        # 用同样亮度会让人误以为已经定稿了
        name = "srcDraft" if draft else "src"
        if self.src.objectName() != name:
            self.src.setObjectName(name)
            self.src.style().unpolish(self.src)
            self.src.style().polish(self.src)

    def set_source_visible(self, on: bool) -> None:
        self.src.setVisible(on and bool(self.src.text()))

    def set_target(self, text: str, draft: bool = False) -> None:
        self.dst.setText(text)
        self.dst.setObjectName("dstDraft" if draft else "dst")
        self.dst.style().unpolish(self.dst)
        self.dst.style().polish(self.dst)


class Overlay(QWidget):
    backRequested = Signal()   # 「回主界面」：把主窗口叫回来
    runToggled = Signal()      # 「开始 / 暂停」：字幕条上直接控制同传
    fontChanged = Signal(int)  # 字号变了：面板的滑块要跟着动

    def __init__(self, cfg: AppConfig) -> None:
        super().__init__()
        self.cfg = cfg
        self._read_ui()
        # 一个字幕段可能占好几块：每块最多 N 行（与主界面同一个设置）。
        # 块只是显示单位，识别与翻译那边仍是一整段。
        self._blocks: dict[int, list[SubtitleRow]] = {}
        self._flat: list[SubtitleRow] = []          # 全部块，按屏幕顺序
        self._src_raw: dict[int, tuple[str, bool]] = {}
        self._dst_raw: dict[int, tuple[str, bool]] = {}
        # 逐字 partial 每秒 20 次；字幕条只有几行，重排一次也要量字宽。
        # 攒 50ms 合并成一次，视觉上反而更稳（不会一行字左右抖）。
        self._dirty: set[int] = set()
        self._dirty_timer = QTimer(self)
        self._dirty_timer.setSingleShot(True)
        self._dirty_timer.setInterval(50)
        self._dirty_timer.timeout.connect(self._flush_dirty)
        self._sealed: set[int] = set()
        self._visible_ids: set[int] = set()         # 当前真正显示的块
        self._shown = 0                              # 显示几块（高度不够时会减）
        self.active_id: int | None = None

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

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.frame = QFrame()
        self.frame.setObjectName("overlay")
        outer.addWidget(self.frame)

        pad = 22
        self.box = QVBoxLayout(self.frame)
        self.box.setContentsMargins(pad, 16, pad, 18)
        self.box.setSpacing(8)

        # 右上角「回主界面」：进字幕条模式后主窗口是藏起来的，
        # 没有这个按钮就只能去任务栏找，等于把人关在字幕里。
        self.btn_back = QPushButton("主界面", self.frame)
        self.btn_back.setObjectName("ovBtn")
        self.btn_back.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_back.setToolTip("回到主界面")
        self.btn_back.clicked.connect(self.backRequested.emit)
        self.btn_back.adjustSize()
        self.btn_back.raise_()

        # 字幕条上直接开始/暂停：切到字幕条以后主窗口是藏着的，
        # 想停一下还得先回主界面，在会议现场很别扭。
        self.btn_run = QPushButton("开始", self.frame)
        self.btn_run.setObjectName("ovBtn")
        self.btn_run.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_run.setToolTip("开始 / 暂停同传（不用回主界面）")
        self.btn_run.clicked.connect(self.runToggled.emit)
        self.btn_run.adjustSize()
        self.btn_run.raise_()
        self._running = False
        self._style_run_btn()

        self._empty = QLabel("EchoBridge · 待命")
        self._empty.setObjectName("badge")
        self.box.addWidget(self._empty)
        self.box.addStretch(1)

        # 再减 2：QSS 给 #overlay 画了 1px 边框，标签比可用宽度宽 2px 会裁掉行尾
        self._content_width = self.overlay_w - pad * 2 - 2
        # 字幕窗的高度预算：超过这个高度就整行淘汰最旧的一句，
        # 不是把某一句从中间裁断——被裁断的那句等于"看不见了"。
        screen = QGuiApplication.primaryScreen()
        screen_h = screen.availableGeometry().height() if screen else 900
        self.max_h = max(240, int(screen_h * 0.42))
        self._pending = False
        self._last_geo: tuple[int, int] | None = None
        # 不再 setFixedWidth：用户可以直接拖边框改大小
        self.setMinimumSize(320, 56)
        self.resize(self.overlay_w, self.overlay_h or 64)
        self._apply_style()
        self._place()

    def _place_btns(self) -> None:
        if getattr(self, "btn_back", None) is None:
            return
        y = 8
        # 用 max(hint, 实际宽度)：按钮的 padding 来自 QSS，polish 之前 sizeHint
        # 会比真实宽度小一截，只按 hint 摆会把按钮推出窗口右边界。
        bw = max(self.btn_back.sizeHint().width(), self.btn_back.width())
        # 用 self.width() 而不是 frame.width()：resizeEvent 触发时外层布局还没激活，
        # frame 的宽度仍是旧值，按钮会跑到窗口外面去
        bx = max(4, self.width() - bw - 12)
        self.btn_back.move(bx, y)
        self.btn_back.raise_()
        run = getattr(self, "btn_run", None)
        if run is not None:
            rw = max(run.sizeHint().width(), run.width())
            run.move(max(4, bx - rw - 8), y)
            run.raise_()

    def set_running(self, running: bool) -> None:
        """主窗口开始/停止后同步这个按钮：文字、颜色、宽度、位置。"""
        self._running = bool(running)
        self._style_run_btn()
        # 文案长度会变（"启动中…" 比 "开始" 宽），每次都要重新量宽再摆位
        self.btn_run.adjustSize()
        self._place_btns()

    def set_busy(self, busy: bool, text: str = "启动中…") -> None:
        """启动/停止过程中给个反馈：字幕条是唯一可见界面时，按钮没反应最难受。"""
        self.btn_run.setEnabled(not busy)
        if busy:
            self.btn_run.setText(text)
            self.btn_run.adjustSize()
            self._place_btns()
        else:
            self._style_run_btn()

    def _style_run_btn(self) -> None:
        if self._running:
            text, bg, hover = "暂停", "rgba(206,132,36,0.92)", "rgba(232,156,50,0.98)"
        else:
            text, bg, hover = "开始", "rgba(38,150,104,0.92)", "rgba(48,175,122,0.98)"
        self.btn_run.setText(text)
        self.btn_run.setStyleSheet(
            "QPushButton{background:%s;color:#ffffff;border:none;border-radius:11px;"
            "padding:4px 10px;font-size:12px;font-weight:600;}"
            "QPushButton:hover{background:%s;}" % (bg, hover)
        )

    def resizeEvent(self, e) -> None:  # noqa: N802 (Qt 命名)
        super().resizeEvent(e)
        self._place_btns()

    # ------------------------------------------------------------------ 配置
    def _read_ui(self) -> None:
        """把 ui 配置读进实例。构造和"设置页保存"两处共用。"""
        ui = self.cfg.ui
        self.font_px = max(14, min(72, int(ui.overlay_font_px)))
        self.history = max(1, min(8, int(ui.history_lines)))
        self.overlay_w = max(320, int(ui.overlay_width))
        self.overlay_h = max(0, int(getattr(ui, "overlay_height", 0) or 0))
        # 高度是用户手动拉过的（>0）就不再自动伸缩
        self._manual_h = self.overlay_h > 0

    def _src_font_px(self) -> int:
        """原文字号。

        识别模式下屏幕上只有原文，再用 0.52 倍缩小就小得没法看了——
        这时直接用主字号。同传模式仍按 0.52 倍，除非用户单独指定。
        """
        manual = int(getattr(self.cfg.ui, "overlay_src_px", 0) or 0)
        if manual > 0:
            return manual
        if self.cfg.mode == "asr":
            return self.font_px
        # 同传也常要对照原文（听不清、术语、数字都靠它），52% 太小了
        return max(12, int(self.font_px * 0.70))

    def apply_ui_settings(self) -> None:
        """设置页改完字号/宽度/句数/透明度后立即生效，不用重新开始。"""
        old_w = self.width()
        self._read_ui()
        self._content_width = self.overlay_w - 46  # 左右各 22 内边距 + 1px 边框
        self.setMinimumSize(320, 56)
        self.resize(self.overlay_w, self.overlay_h or max(64, self.height()))
        # 字号 / 宽度 / 块数都可能变，全部重新折行；块数调小了当场少显示几块
        for row in self._flat:
            row.set_source_visible(self.cfg.ui.show_source)
        self._apply_style()  # 行宽、字号、底色透明度 + 重新折行
        self._relayout()
        if self.overlay_w != old_w:
            # 宽度变了就保持中心不跑，别让字幕条突然跳到屏幕一边
            cx = self.x() + old_w // 2
            self.move(max(0, cx - self.overlay_w // 2), self.y())
        self.fontChanged.emit(self.font_px)

    # ------------------------------------------------------------------ 外观
    def _apply_style(self) -> None:
        alpha = max(0.72, min(1.0, self.cfg.ui.overlay_opacity))
        self.setStyleSheet(overlay_qss(self.font_px, f"rgba(14,18,26,{alpha:.2f})"))
        for row in self._flat:
            row.src.setFixedWidth(self._content_width)
            row.dst.setFixedWidth(self._content_width)
            row.apply_font(self.font_px, self._src_font_px())
        # 字号/宽度变了，每行能放几个字也变了，必须重新折行
        self._reflow_all()

    def _place(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if not screen:
            return
        geo = screen.availableGeometry()
        self._fit_height()
        x = geo.x() + (geo.width() - self.width()) // 2
        y = geo.y() + geo.height() - self.height() - self.cfg.ui.overlay_bottom_margin
        self.move(max(geo.x(), x), max(geo.y(), y))

    def set_font_delta(self, delta: int) -> None:
        self.set_font_abs(self.font_px + delta)

    def set_font_abs(self, px: int) -> None:
        px = max(14, min(72, int(px)))
        if px == self.font_px:
            return
        self.font_px = px
        self.cfg.ui.overlay_font_px = px
        self._apply_style()
        self.fontChanged.emit(px)

    def set_src_font_delta(self, delta: int) -> None:
        """单独调原文字号。调过一次就变成固定值，不再跟随译文。"""
        cur = self._src_font_px()
        self.cfg.ui.overlay_src_px = max(12, min(72, cur + delta))
        self._apply_style()

    def set_opacity_delta(self, delta: float) -> None:
        # 下限从 0.35 提到 0.72：调太透的时候文字会糊在画面里，还不如不显示
        self.cfg.ui.overlay_opacity = max(0.72, min(1.0, self.cfg.ui.overlay_opacity + delta))
        self._apply_style()

    def set_click_through(self, on: bool) -> None:
        self._click_through = on
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, on)
        self.show()

    # ------------------------------------------------------------------ 事件
    def clear(self) -> None:
        for row in list(self._flat):
            self.box.removeWidget(row)
            row.deleteLater()
        self._blocks.clear()
        self._flat.clear()
        self._src_raw.clear()
        self._dst_raw.clear()
        self._visible_ids.clear()
        self._shown = 0
        self.active_id = None
        self._pending = False
        self._empty.show()
        self._sync_margins()
        self._fit_height()

    def queue_reflow(self, seg_id: int) -> None:
        """标脏，50ms 后统一重排（逐字 partial 走这里）。"""
        self._dirty.add(seg_id)
        if not self._dirty_timer.isActive():
            self._dirty_timer.start()

    def _flush_dirty(self) -> None:
        dirty, self._dirty = self._dirty, set()
        for seg_id in dirty:
            self._reflow(seg_id)

    def apply_event(self, ev: Event) -> None:
        if ev.kind in ("partial", "final"):
            # 空文本不清屏：识别器偶尔回一包空结果，清掉会把已经显示的字抹了
            if not ev.text:
                return
            self._src_raw[ev.seg_id] = (
                ev.text,
                # 占位（云端真 final 还没回来）压暗一档：随后会被改写
                ev.kind == "final" and bool(ev.meta.get("placeholder")),
            )
            self.active_id = ev.seg_id
            if ev.kind == "partial":
                self.queue_reflow(ev.seg_id)
            else:
                self._dirty.discard(ev.seg_id)
                self._reflow(ev.seg_id)
        elif ev.kind in ("draft_translation", "translation"):
            if ev.seg_id not in self._src_raw:
                return
            # 定稿是终态：慢接口回来的草稿不许把已经定下来的译文改回灰字
            prev = self._dst_raw.get(ev.seg_id)
            if ev.kind == "draft_translation" and (
                (prev is not None and not prev[1]) or ev.seg_id in self._sealed
            ):
                return
            self._dst_raw[ev.seg_id] = (ev.text, ev.kind == "draft_translation")
            self._dirty.discard(ev.seg_id)
            self._reflow(ev.seg_id)
        elif ev.kind == "sealed":
            self._sealed.add(ev.seg_id)
            if len(self._sealed) > 2000:
                self._sealed = set(sorted(self._sealed)[-1000:])

    # ------------------------------------------------------------------ 分块
    def _measure(self, px: int, bold: bool):
        # 译文字号是粗体：不按粗体量，算出来的行宽会偏窄，Qt 会多折一行
        f = QFont(self.font())
        f.setPixelSize(max(12, int(px)))
        f.setBold(bold)
        return QFontMetrics(f).horizontalAdvance

    def _wrap(self, text: str, measure) -> str:
        """按宽度折好行再交给 QLabel。

        自己折有三个好处：中文按字断、英文按词断；行尾不会把"。"挤到下一行；
        QLabel 再折一次也不会多出一行（宽度已经留了余量）。
        """
        if not text:
            return ""
        return "\n".join(wrap_lines(text, measure, max(80, self._content_width - 6)))

    def _reflow(self, seg_id: int) -> None:
        """和主面板同一套句界规则：**一句一块**，块长不出来。

        这里原来是「一段一块」——那时候一行就是一句，一段一块刚好等于一句一块。
        后来 `RowAssembler` 把行改成了「连续句子流」（一行可能三句），
        这个假设就错了：字幕条把三句话塞进同一个块，主面板却是三块，
        观众看到的是"上面一大坨、下面一段段"，两边对不上。

        字幕条比主面板更怕读不完，所以切块口径必须完全一致：
        用同一个 `align_blocks`、同样的每块句数、同样"完整句不拆"的规则，
        只是字号和宽度不同（字幕条是投出去看的）。
        """
        src, src_draft = self._src_raw.get(seg_id, ("", False))
        dst, dst_draft = self._dst_raw.get(seg_id, ("", False))
        # 译文还没来时先占一个省略号：字幕条是给观众看的，空着会以为卡住了
        if not dst and src and self.cfg.mode != "asr":
            dst, dst_draft = "…", True

        m_src = self._measure(self._src_font_px(), False)
        m_dst = self._measure(self.font_px, True)
        src_chunks, dst_chunks = align_blocks(
            src,
            dst,
            m_src,
            m_dst,
            max(80, self._content_width - 6),
            max(2, int(getattr(self.cfg.ui, "stream_block_lines", 2))),
            max_sentences=BLOCK_SENTENCES,
        )
        rows = self._resize_blocks(seg_id, len(src_chunks))
        for i, row in enumerate(rows):
            row.set_source(
                self._wrap(src_chunks[i] if i < len(src_chunks) else "", m_src),
                draft=src_draft,
                visible=self.cfg.ui.show_source,
            )
            row.set_target(
                self._wrap(dst_chunks[i] if i < len(dst_chunks) else "", m_dst),
                draft=dst_draft,
            )
        self._relayout()

    def _resize_blocks(self, seg_id: int, n: int) -> list[SubtitleRow]:
        rows = self._blocks.setdefault(seg_id, [])
        while len(rows) < n:
            row = SubtitleRow(self._content_width, self.font_px, seg_id)
            row.apply_font(self.font_px, self._src_font_px())
            # 先藏着，由 _apply_visible 统一决定显示哪几块——否则新块会闪一下
            row.setVisible(False)
            rows.append(row)
            self._flat.append(row)
            self.box.insertWidget(self.box.count() - 1, row)  # stretch 之前
            self._empty.hide()
        while len(rows) > n:
            self._drop(rows.pop())
        self._sync_margins()
        return rows

    def _drop(self, row: SubtitleRow) -> None:
        if row in self._flat:
            self._flat.remove(row)
        self._visible_ids.discard(id(row))
        self.box.removeWidget(row)
        row.deleteLater()

    def _reflow_all(self) -> None:
        for seg_id in dict.fromkeys([*self._src_raw, *self._dst_raw]):
            self._reflow(seg_id)

    def _apply_visible(self) -> None:
        """只显示最近 _shown 块；更旧的隐藏（留在布局里，段内块序才不会乱）。"""
        n = max(1, min(self._shown, len(self._flat))) if self._flat else 0
        tail = self._flat[-n:] if n else []
        ids = {id(r) for r in tail}
        self._visible_ids = ids
        shown = [r for r in self._flat if id(r) in ids]
        last = shown[-1] if shown else None
        for row in self._flat:
            row.setVisible(id(row) in ids)
            row.set_divider(id(row) in ids and row is not last)
        # 更旧的段：**只保留最近 history 段的数据**，再往前才丢。
        # 原来"这一轮不可见就整段删掉"——`_shown` 受窗口高度限制常常是 1，
        # 于是刚说完的两句立刻没了数据，字幕条永远只剩当前一句，
        # 和主面板的字幕流对不上。留几段并不占多少内存，重排时还能回来。
        keep = list(self._blocks)[-max(1, self.history) :]
        for seg_id in list(self._blocks):
            if seg_id in keep:
                continue
            for row in self._blocks[seg_id]:
                self._drop(row)
            self._blocks.pop(seg_id, None)
            self._src_raw.pop(seg_id, None)
            self._dst_raw.pop(seg_id, None)

    def _sync_margins(self) -> None:
        """有字幕时把内容往下让一行：右上角的按钮不许压住第一行字。"""
        self.box.setContentsMargins(22, 40 if self._flat else 16, 22, 18)

    def _relayout(self) -> None:
        """合并同一轮里的多次重排。

        草稿译文每 0.4 秒长一截，每次都 adjustSize() 会让这个无边框半透明窗口
        反复重算尺寸并重绘——看起来就是"闪一下"。攒到下一拍统一做。
        """
        if self._pending:
            return
        self._pending = True
        QTimer.singleShot(16, self._flush_layout)

    def _flush_layout(self) -> None:
        self._pending = False
        self._place_btns()
        self._shown = max(1, min(self.history, len(self._flat))) if self._flat else 0
        self._apply_visible()
        self._trim_rows()
        self._fit_height()
        if self._drag:
            return
        screen = QGuiApplication.primaryScreen()
        if not screen:
            return
        geo = screen.availableGeometry()
        if self.y() + self.height() > geo.y() + geo.height():
            self.move(self.x(), max(geo.y(), geo.y() + geo.height() - self.height() - 40))

    def _row_height(self, row: SubtitleRow) -> int:
        """按实际字宽算这一行要多高，顺带把标签高度钉死。

        不能用控件自己的 sizeHint：QLabel 开了 wordWrap 之后 sizeHint 会低估，
        实测 456 个字符的译文只报 165px（实际要 320px），窗口设小了，
        后半句就被裁掉——"说着说着字幕没了"多半是这里。
        """
        return row.fit_height(self._content_width)

    def _content_height(self) -> int:
        m = self.box.contentsMargins()
        total = m.top() + m.bottom()
        for row in self._flat:
            if id(row) not in self._visible_ids:
                continue
            total += self._row_height(row) + self.box.spacing()
        return total

    def _fit_height(self) -> None:
        # 只剩一句时放宽上限：这时没有"更旧的行"可淘汰，硬压下去
        # 就等于把当前正在说的这句从中间截断——正是要避免的事。
        limit = self.max_h if len(self._visible_ids) > 1 else int(self.max_h * 1.4)
        if self._manual_h and not FIT_CLIP_FIX:
            # 旧行为：用户设过高度就硬钉住，多出来的行直接裁掉。
            return
        # **必须先算 need**：`_content_height()` 顺带把每行标签钉到当前文本的高度。
        # 手动模式 + 只剩一行时，`_trim_rows()` 的 while 条件短路，别处不会调它，
        # 标签就停在上一版的矮高度（实测 152px，实际要 312px），末行直接没了。
        need = self._content_height()
        if self._manual_h:
            # 用户高度当**下限**：内容变长时窗口跟着长高，让这一块的末行显示完整；
            # 内容变短（迟到译文被替换）再回到用户定的高度。
            #
            # **仍受高度预算 `limit` 约束**：窄窗 + 超长译文时 `need > limit`，
            # 窗口停在 limit，末行依旧会被裁——这一层不承诺"内容永远完整可见"，
            # 只保证"标签内部不切半行"。要彻底解决得动展示策略（见 w720 延期项）。
            target = max(self.overlay_h, min(need, limit))
            if self.height() != target:
                self.resize(self.width(), target)
            return
        h = max(64, min(need, limit))
        if self.height() != h:
            self.resize(self.width(), h)

    def _trim_rows(self) -> None:
        """高度超预算就少显示一块：宁可少一块历史，也不切半块。"""
        budget = self.height() if self._manual_h else self.max_h
        while self._shown > 1 and self._content_height() > budget:
            self._shown -= 1
            self._apply_visible()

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
            h = max(56, h)
            self.setGeometry(x, y, w, h)
            self._content_width = w - 46
            for row in self._flat:
                row.src.setFixedWidth(self._content_width)
                row.dst.setFixedWidth(self._content_width)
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
            self._resize_edge = None
            self._resize_origin = None
            self._save_geometry()
            e.accept()
            return
        if self._drag is not None:
            self._drag = None
            geo = QGuiApplication.primaryScreen().availableGeometry()
            self.cfg.ui.overlay_bottom_margin = max(
                0, geo.y() + geo.height() - (self.y() + self.height())
            )
            e.accept()

    def _save_geometry(self) -> None:
        """把用户拖出来的尺寸记进配置，下次启动还是这个大小。"""
        self.cfg.ui.overlay_width = max(320, int(self.width()))
        self.cfg.ui.overlay_height = max(56, int(self.height()))
        self.overlay_w = self.cfg.ui.overlay_width
        self.overlay_h = self.cfg.ui.overlay_height
        self._manual_h = True
        self._content_width = self.overlay_w - 46  # 22 内边距 ×2 + 1px 边框 ×2
        self._apply_style()

    def set_auto_height(self) -> None:
        """恢复「高度跟着内容走」。"""
        self.cfg.ui.overlay_height = 0
        self.overlay_h = 0
        self._manual_h = False
        self._fit_height()

    def contextMenuEvent(self, e) -> None:
        m = QMenu(self)
        m.setStyleSheet(
            "QMenu{background:#1b2130;color:#e8eef7;border:1px solid #2c3547;border-radius:8px;padding:6px;}"
            "QMenu::item{padding:6px 22px;border-radius:6px;}"
            "QMenu::item:selected{background:#2b3546;}"
        )
        act_big = QAction("译文字号 +", self)
        act_small = QAction("译文字号 −", self)
        act_src_big = QAction("原文字号 +", self)
        act_src_small = QAction("原文字号 −", self)
        act_op_up = QAction("更不透明", self)
        act_op_dn = QAction("更透明", self)
        act_auto_h = QAction("高度自动（跟着内容）", self)
        act_click = QAction(("取消点击穿透" if self._click_through else "点击穿透"), self)
        act_run = QAction("暂停同传" if self._running else "开始同传", self)
        act_clear = QAction("清空", self)
        act_hide = QAction("隐藏字幕", self)
        act_run.triggered.connect(self.runToggled.emit)
        act_big.triggered.connect(lambda: self.set_font_delta(2))
        act_small.triggered.connect(lambda: self.set_font_delta(-2))
        act_src_big.triggered.connect(lambda: self.set_src_font_delta(2))
        act_src_small.triggered.connect(lambda: self.set_src_font_delta(-2))
        act_op_up.triggered.connect(lambda: self.set_opacity_delta(0.06))
        act_op_dn.triggered.connect(lambda: self.set_opacity_delta(-0.06))
        act_click.triggered.connect(lambda: self.set_click_through(not self._click_through))
        act_auto_h.triggered.connect(self.set_auto_height)
        act_clear.triggered.connect(self.clear)
        act_hide.triggered.connect(self.hide)
        for a in (act_big, act_small, act_src_big, act_src_small):
            m.addAction(a)
        m.addSeparator()
        m.addAction(act_run)
        m.addSeparator()
        m.addAction(act_auto_h)
        m.addSeparator()
        for a in (act_op_up, act_op_dn, act_click):
            m.addAction(a)
        m.addSeparator()
        m.addAction(act_clear)
        m.addAction(act_hide)
        m.exec(e.globalPos())
