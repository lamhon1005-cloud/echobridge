"""配色与样式。面板走浅色（长时间看不累），悬浮字幕走深色半透明（叠在视频上不刺眼）。"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QAbstractSpinBox, QComboBox, QSlider

ACCENT = "#2155c3"
#: logo 上层主蓝（取自 echobridge.png 顶部实色），设置页模型显示圆点跟它同深度。
LOGO_BLUE = "#0077f7"
ACCENT_DIM = "#7294dc"
TEXT = "#17263b"
TEXT_SUB = "#53637a"
LINE = "#dce4ef"
BG = "#edf2f8"
CARD = "#ffffff"
COMBO_ARROW = Path(__file__).with_name("combo-chevron.png").as_posix()

OVERLAY_BG = "rgba(14,18,26,0.92)"
# 原文是次要信息，但不能暗到看不清——原来 #8e9aab 在亮画面上几乎糊掉
OVERLAY_SRC = "#aeb9c9"
OVERLAY_SRC_DRAFT = "#8b95a5"  # 占位字幕：还没定稿，压暗一档别抢注意力
OVERLAY_DST = "#ffffff"
OVERLAY_DRAFT = OVERLAY_DST

PANEL_QSS = f"""
QWidget#root {{ background: {BG}; }}
QLabel {{ color: {TEXT}; }}
QLabel#title {{ font-size: 23px; font-weight: 700; color: #132849; }}
QLabel#sub {{ color: {TEXT_SUB}; font-size: 12px; }}
QLabel#cardTitle {{ color: {TEXT}; font-size: 13px; font-weight: 600; }}
QLabel#metricValue {{ font-size: 16px; font-weight: 600; }}
QLabel#metricUnit {{ color: {TEXT_SUB}; font-size: 12px; }}
QLabel#emptyState {{ color: {TEXT_SUB}; font-size: 14px; padding: 35px 12px; }}
QFrame#card {{ background: {CARD}; border: 1px solid {LINE}; border-radius: 12px; }}
QComboBox, QLineEdit {{
    background: {CARD}; border: 1px solid {LINE}; border-radius: 8px;
    padding: 6px 10px; min-height: 20px; font-size: 13px; color: {TEXT};
}}
QLabel#modeError {{ color: #ad3339; font-size: 12px; }}
QComboBox#modelChoice[currentIndex="-1"] {{ color: #6f7984; placeholder-text-color: #6f7984; background: #f7f8fa; }}
QComboBox:focus, QLineEdit:focus {{ border-color: {ACCENT}; }}
QComboBox {{ padding-right: 25px; }}
QComboBox::drop-down {{ border: none; width: 22px; }}
QComboBox::down-arrow {{ image: url("{COMBO_ARROW}"); width: 12px; height: 12px; }}
QComboBox:disabled {{ color: {TEXT_SUB}; background: #f5f7fa; }}
/* 下拉列表必须是不透明实体：半透明弹层叠在窗口上看不清字，
   长列表里还会糊成一片。底色、边框、行高全部显式给。 */
QComboBox QAbstractItemView {{
    background: #ffffff;
    border: 1px solid #cfd6e2;
    padding: 4px;
    outline: none;
    color: {TEXT};
    selection-background-color: #e6efff;
    selection-color: {TEXT};
}}
QComboBox QAbstractItemView::item {{
    min-height: 28px;
    padding: 3px 8px;
    color: {TEXT};
}}
QComboBox QAbstractItemView::item:hover {{ background: #eef4ff; }}
QComboBox QAbstractItemView::item:selected {{ background: #e6efff; color: {TEXT}; }}
QPushButton {{
    background: {CARD}; border: 1px solid {LINE}; border-radius: 8px;
    padding: 7px 14px; font-size: 13px; color: {TEXT};
}}
QPushButton:hover {{ border-color: {ACCENT_DIM}; color: {ACCENT}; }}
QPushButton:focus {{ border-color: {ACCENT}; }}
QPushButton#primary {{
    background: {ACCENT}; border: none; color: white; font-size: 14px; font-weight: 600;
    padding: 8px 16px; border-radius: 8px; border: 1px solid {ACCENT};
}}
QPushButton#primary:hover {{ background: #1644a7; }}
QPushButton#primary:focus {{ border-color: #a5bcf2; }}
QPushButton#danger {{ background: #a22c38; border: 1px solid #a22c38; color: white; font-weight: 600; }}
QPushButton#danger:hover {{ background: #87232d; }}
QPushButton#primary:disabled, QPushButton#danger:disabled {{ background: #e4eaf3; border-color: #d2dce9; color: {TEXT_SUB}; }}
QPushButton#seg:disabled, QPushButton#ghost:disabled {{ color: #7b8799; }}
QPushButton#ghost {{ background: transparent; border: none; color: {TEXT_SUB}; padding: 4px 6px; }}
QPushButton#ghost:hover {{ color: {ACCENT}; }}
/* 字号加减按钮要做成"看得见、点得到"的实体按钮：
   原来用 ghost 只有一行小字，实测鼠标点不中。 */
QPushButton#stepper {{
    background: {CARD};
    border: 1px solid {LINE};
    border-radius: 8px;
    min-width: 44px;
    min-height: 30px;
    font-size: 15px;
    font-weight: 600;
    color: {TEXT};
}}
QPushButton#stepper:hover {{ border-color: {ACCENT}; color: {ACCENT}; background: #f5f9ff; }}
QPushButton#stepper:pressed {{ background: #e6efff; }}
/* 滑块必须自己画：默认样式的轨道只有一两个像素，浅色底上基本看不见 */
QSlider {{ min-height: 22px; }}
QSlider::groove:horizontal {{
    height: 6px;
    background: #e3e7ee;
    border-radius: 3px;
}}
QSlider::sub-page:horizontal {{
    background: {ACCENT};
    border-radius: 3px;
}}
QSlider::add-page:horizontal {{
    background: #e3e7ee;
    border-radius: 3px;
}}
QSlider::handle:horizontal {{
    background: #ffffff;
    border: 2px solid {ACCENT};
    width: 14px;
    margin: -6px 0;
    border-radius: 9px;
}}
QSlider::handle:horizontal:hover {{
    background: #eaf1ff;
}}
QSlider::handle:horizontal:pressed {{
    background: {ACCENT};
}}
QPushButton#seg {{ background: {CARD}; border: 1px solid {LINE}; border-radius: 8px; padding: 7px 8px; color: {TEXT_SUB}; }}
QPushButton#seg[modeSegment="true"] {{ padding: 7px 4px; font-size: 12px; }}
QPushButton#seg:checked {{ background: #eaf1ff; border-color: {ACCENT}; color: {ACCENT}; font-weight: 600; }}
QLabel#pill {{ border-radius: 9px; padding: 4px 10px; font-size: 12px; }}
QLabel#itemSrc {{ color: {TEXT_SUB}; font-size: 13px; }}
QLabel#itemDst {{ color: {TEXT}; font-size: 17px; }}
QCheckBox {{ font-size: 13px; color: {TEXT}; spacing: 8px; }}
QCheckBox::indicator {{ width: 16px; height: 16px; border: 1px solid #c8cfda; border-radius: 4px; background: white; }}
QCheckBox::indicator:checked {{ background: {ACCENT}; border-color: {ACCENT}; image: none; }}
QScrollArea {{ border: none; background: transparent; }}
QWidget#scrollBody {{ background: transparent; }}
QScrollBar:vertical {{ background: transparent; width: 8px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: #d4dae4; border-radius: 4px; min-height: 24px; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
QTextBrowser {{ border: none; background: transparent; font-size: 13px; }}
QToolTip {{ background: #1f2632; color: #e9eef6; border: none; padding: 6px 8px; }}
"""


# 下拉弹层单独一套：它是独立顶层窗口，祖先级选择器（QComboBox QAbstractItemView）
# 在部分平台上匹配不到，于是用了系统的半透明浮层——字压在背景上看不清。
# 直接把样式挂到 view 自身上，并关掉窗口透明，才是不依赖平台的做法。
COMBO_POPUP_QSS = """
QAbstractItemView {
    background-color: #ffffff;
    color: #141a23;
    border: 1px solid #cfd6e2;
    padding: 4px;
    outline: 0;
    selection-background-color: #e6efff;
    selection-color: #141a23;
}
QAbstractItemView::item {
    min-height: 30px;
    padding: 4px 10px;
    color: #141a23;
}
QAbstractItemView::item:hover { background-color: #f2f6fd; }
QAbstractItemView::item:selected { background-color: #e6efff; color: #141a23; }
"""


def style_combo(cmb: QComboBox) -> None:
    """让下拉列表真正不透明。设置/面板里所有 QComboBox 都要过一遍。"""
    view = cmb.view()
    if view is None:
        return
    view.setAutoFillBackground(True)
    view.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
    view.setStyleSheet(COMBO_POPUP_QSS)
    # popup 是个独立的顶层容器（QComboBoxPrivateContainer），
    # 它自己的底色如果是透明的，上面那层白也盖不住 —— 一起刷成实色。
    win = view.window()
    if win is not None and win is not cmb.window():
        win.setAutoFillBackground(True)
        win.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        pal = win.palette()
        pal.setColor(QPalette.ColorRole.Window, QColor("#ffffff"))
        pal.setColor(QPalette.ColorRole.Base, QColor("#ffffff"))
        pal.setColor(QPalette.ColorRole.Text, QColor("#141a23"))
        win.setPalette(pal)
        win.setWindowOpacity(1.0)


def style_all_combos(widget) -> None:
    for cmb in widget.findChildren(QComboBox):
        style_combo(cmb)


class _WheelGuard(QObject):
    """滚轮一律不许改值——不管有没有焦点。

    上一版写的是"有焦点才允许滚轮微调"，等于没改：点过下拉之后焦点就留在上面，
    再滚页面照样换引擎。用户的感觉就是"这个改动根本没生效"。
    QSlider 也一样，滚页面路过滑块会把数值拖走。

    要调值请点控件本身（下拉点开选、滑块拖动、数字框用键盘）。
    """

    BLOCKED = (QComboBox, QAbstractSpinBox, QSlider)

    def eventFilter(self, obj, ev) -> bool:
        if ev.type() == QEvent.Type.Wheel and isinstance(obj, self.BLOCKED):
            ev.ignore()
            return True
        return False


def install_wheel_guard(app) -> None:
    guard = _WheelGuard(app)
    app.installEventFilter(guard)
    # 挂到 app 上，别让 Python 把它回收了（否则过滤器静默失效）
    app._wheel_guard = guard


def overlay_qss(opacity_bg: str) -> str:
    return f"""
QWidget#overlay {{
    background: {opacity_bg};
    border: 1px solid rgba(255,255,255,0.10);
    border-radius: 14px;
}}
/* 字号由 SubtitleRow.setFont 显式设定，不写在 QSS 里：
   QSS 的 font-size 不会反映到 QFont 上，QLabel.heightForWidth() 会按默认
   12px 去算行数，字幕窗高度因此少算一半，后半句直接被裁掉。 */
QLabel#src {{ color: {OVERLAY_SRC}; }}
QLabel#srcDraft {{ color: {OVERLAY_SRC_DRAFT}; }}
QLabel#dst {{ color: {OVERLAY_DST}; }}
QLabel#dstDraft {{ color: {OVERLAY_DRAFT}; }}
QLabel#termOverlay {{
    background: {opacity_bg};
    border: 1px solid rgba(255,255,255,0.10);
    border-radius: 14px;
}}
QLabel#badge {{ color: rgba(255,255,255,0.42); font-size: 11px; }}
QPushButton#ovBtn {{
    background: rgba(255,255,255,0.14);
    color: #eaf1ff;
    border: none;
    border-radius: 11px;
    padding: 4px 10px;
    font-size: 12px;
}}
QPushButton#ovBtn:hover {{ background: rgba(255,255,255,0.30); }}
"""
