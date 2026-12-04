"""Desktop appearance shared by the panel, settings and history."""
from datetime import datetime
import sys

from PySide6.QtCore import Qt, QTime, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (QApplication, QButtonGroup, QCheckBox, QColorDialog, QFormLayout,
                               QHBoxLayout, QPushButton, QTimeEdit, QWidget, QLabel)

from .theme import COMBO_ARROW


class Choices(QWidget):
    changed = Signal()

    def __init__(self, options, selected):
        super().__init__()
        self.options = options
        self.group = QButtonGroup(self)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(3)
        for index, (caption, value) in enumerate(options):
            button = QPushButton(caption)
            button.setObjectName("seg")
            button.setCheckable(True)
            self.group.addButton(button, index)
            row.addWidget(button)
            button.setChecked(value == selected)
        if self.group.checkedId() == -1:
            self.group.button(0).setChecked(True)
        self.group.idClicked.connect(lambda _: self.changed.emit())

    def setCurrentIndex(self, index):
        self.group.button(index).setChecked(True)

    def currentData(self):
        return self.options[self.group.checkedId()][1]


def _windows_color_setting(path, name):
    if sys.platform == "win32":
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
                value, kind = winreg.QueryValueEx(key, name)
                if kind == winreg.REG_DWORD:
                    return value
        except OSError:
            pass
    return None


def colors(ui):
    app = QApplication.instance()
    mode = ui.appearance_mode
    dark = mode == "night"
    if mode == "system":
        light = _windows_color_setting(
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize", "AppsUseLightTheme"
        )
        dark = light == 0 if light is not None else app.styleHints().colorScheme() == Qt.ColorScheme.Dark
    elif mode == "time":
        now = datetime.now().strftime("%H:%M")
        day, night = ui.day_start, ui.night_start
        dark = not (day <= now < night if day < night else now >= day or now < night)
    accent = QColor(ui.accent_color)
    if ui.accent_source == "system":
        accent = app.palette().color(QPalette.ColorRole.Accent)
        value = _windows_color_setting(r"Software\Microsoft\Windows\DWM", "AccentColor")
        if value is not None:
            accent = QColor(value & 255, (value >> 8) & 255, (value >> 16) & 255)
    if not accent.isValid():
        accent = QColor("#424642")
    return dark, accent.name()


def _mix(base, tint, fraction):
    channels = zip(QColor(base).getRgb()[:3], QColor(tint).getRgb()[:3])
    return QColor(*(round(a + (b - a) * fraction) for a, b in channels)).name()


def apply(window, mode):
    dark, accent = mode
    bg, rail, text, sub, border, selected = (
        ("#191b1c","#252828","#f2f3f1","#b5bdb7","#424844","#363b37") if dark else
        ("#ffffff","#f5f6f3","#202522","#535e56","#dbe0da","#e7ebe5"))
    rgb = QColor(accent).getRgbF()[:3]
    light = sum(w * (v/12.92 if v <= .04045 else ((v+.055)/1.055)**2.4)
                for v,w in zip(rgb,(.2126,.7152,.0722))) > .179
    on_accent = "#000000" if light else "#ffffff"
    canvas = _mix(bg, rail, .62)
    edge = _mix(bg, border, .68)
    hover = _mix(bg, sub, .09)
    halo = _mix(bg, sub, .16)
    focus = _mix(border, text, .48)
    primary_hover = _mix(accent, "#ffffff" if light else "#000000", .12)
    window.setProperty("onAccent", on_accent)
    pal = window.palette()
    for role, value in ((QPalette.Window,bg),(QPalette.Base,bg),(QPalette.Button,rail),
                        (QPalette.Text,text),(QPalette.WindowText,text),(QPalette.ButtonText,text),
                        (QPalette.AlternateBase,selected),(QPalette.Highlight,accent),(QPalette.HighlightedText,on_accent)):
        pal.setColor(role,QColor(value))
    window.setPalette(pal)
    window.setStyleSheet(f"""
    QWidget#root,QFrame#card,QMenu,QMenu QWidget {{background:{bg};color:{text};}}
    QWidget#root[captionWorkspace="true"] {{background:{canvas};}}
    QWidget#rail,QWidget#rail QFrame#card {{background:{rail};}}
    QFrame#captionSurface {{background:{bg};border:1px solid {edge};border-radius:12px;}}
    QFrame#metrics {{background:transparent;}}
    QMenu#readingMenu {{background:{bg};border:1px solid {border};border-radius:9px;padding:3px;}}
    QPushButton#readingOptions::menu-indicator {{image:none;width:0;height:0;}}
    QLabel,QCheckBox,QGroupBox {{color:{text};}}
    QLabel#title {{font-size:21px;font-weight:650;}}
    QLabel#sub,QLabel#metricUnit,QLabel#itemSrc,QLabel#emptyState {{color:{sub};}}
    QLabel#cardTitle,QLabel#metricValue {{font-weight:600;}}
    QLabel#metricUnit,QWidget#rail QLabel {{font-size:12px;}}
    QWidget#rail QLabel#title {{font-size:21px;}}
    QLabel#currentPage {{background:{selected};border-radius:5px;padding:4px 8px;font-weight:600;}}
    QLabel#modeError {{color:{'#f7b5a5' if dark else '#963c24'};}}
    QPushButton,QComboBox,QLineEdit,QSpinBox,QDoubleSpinBox,QTimeEdit {{
      color:{text};background:{bg};border:1px solid {border};border-radius:6px;padding:5px 8px;}}
    QPushButton:enabled:hover,QComboBox:enabled:hover {{border-color:{border};
      background:qradialgradient(cx:0.5,cy:0.5,radius:0.78,fx:0.5,fy:0.5,
                                 stop:0 {hover},stop:0.72 {hover},stop:1 {halo});}}
    QPushButton:checked,QPushButton:checked:hover {{background:{selected};border-color:{border};font-weight:600;}}
    QPushButton:focus,QComboBox:focus,QLineEdit:focus {{border-color:{focus};}}
    QPushButton#primary,QPushButton#danger {{background:{accent};color:{on_accent};font-weight:600;}}
    QPushButton#primary:enabled:hover,QPushButton#danger:enabled:hover {{background:{primary_hover};}}
    QPushButton:disabled,QComboBox:disabled {{color:{sub};background:{rail};}}
    QComboBox::drop-down {{border:none;width:19px;}}
    QComboBox {{padding-right:20px;}}
    QComboBox::down-arrow {{image:url("{COMBO_ARROW}");width:11px;height:11px;}}
    QTreeWidget,QListWidget,QTextBrowser,QAbstractItemView {{background:{bg};color:{text};border:1px solid {border};selection-background-color:{selected};selection-color:{text};}}
    QTreeWidget::item,QListWidget::item {{min-height:28px;padding:2px 5px;}}
    QAbstractItemView::item:selected,QAbstractItemView::item:hover {{background:{selected};color:{text};}}
    QFrame#captionSeparator {{background:{border};}}
    QScrollArea,QWidget#scrollBody {{background:transparent;border:0;}}
    QScrollBar:vertical {{background:transparent;width:8px;}}
    QScrollBar::handle:vertical {{background:{border};min-height:22px;border-radius:3px;}}
    QScrollBar::add-line,QScrollBar::sub-line {{height:0;}}
    QSlider::groove:horizontal {{height:4px;background:{border};border-radius:2px;}}
    QSlider::sub-page:horizontal {{background:{accent};}}
    QSlider::handle:horizontal {{background:{bg};border:2px solid {accent};width:12px;margin:-5px 0;border-radius:7px;}}
    """)
    from .icon_library import themed_button_icons, ui_icon
    themed_button_icons(window, sub, on_accent)
    from PySide6.QtWidgets import QComboBox
    for combo in window.findChildren(QComboBox):
        popup_style = f"""
            QAbstractItemView {{background:{bg};color:{text};border:1px solid {border};
                selection-background-color:{selected};selection-color:{text};}}
            QAbstractItemView::item {{min-height:28px;}}
        """
        if combo.objectName() == "modelChoice":
            popup_style += f"""
                QAbstractItemView {{padding:4px;}}
                QAbstractItemView::item {{padding:2px 12px;border-radius:4px;}}
                QAbstractItemView::item:disabled {{padding-left:5px;background:{rail};color:{sub};}}
            """
            for row in range(combo.count()):
                item = combo.model().item(row)
                if not item.isEnabled():
                    item.setBackground(QColor(rail))
                    item.setForeground(QColor(sub))
                    if icon := item.data(Qt.UserRole + 1):
                        item.setIcon(ui_icon(icon, sub, disabled=sub))
        combo.view().setStyleSheet(popup_style)
        popup = combo.view().window()
        if popup is not window:
            popup.setPalette(pal)
    window.setProperty("nightMode",dark)
    if hasattr(window,"_flat"):
        for item in window._flat:
            item._style_src()
            item._style_dst()


class AppearanceControls(QWidget):
    edited = Signal()

    def __init__(self, ui):
        super().__init__()
        form = QFormLayout(self)
        self.mode = Choices([("白天","day"),("夜晚","night"),("跟随系统","system")],ui.appearance_mode)
        form.addRow("界面模式",self.mode)
        self.schedule = QCheckBox("按时间自动切换")
        self.schedule.setChecked(ui.appearance_mode == "time")
        form.addRow("",self.schedule)
        self.day = QTimeEdit(QTime.fromString(ui.day_start,"HH:mm"))
        self.night = QTimeEdit(QTime.fromString(ui.night_start,"HH:mm"))
        for widget, title in ((self.day,"白天开始"),(self.night,"夜晚开始")):
            widget.setDisplayFormat("HH:mm")
            form.addRow(title,widget)
        self.source = Choices([("系统强调色","system"),("自选颜色","custom")],ui.accent_source)
        form.addRow("强调色",self.source)
        self.color = ui.accent_color
        swatches = QWidget()
        row = QHBoxLayout(swatches)
        row.setContentsMargins(0,0,0,0)
        self.chosen = QLabel()
        for name,col in [("石墨","#424642"),("雾蓝","#406db0"),("松绿","#36765d"),("鸢紫","#8061ae"),("陶土","#a95d46")]:
            b = QPushButton()
            b.setFixedSize(25,25)
            b.setToolTip(name)
            b.setAccessibleName(name)
            b.setStyleSheet(f"background:{col};border-radius:12px;")
            b.clicked.connect(lambda _, c=col:self.set_color(c))
            row.addWidget(b)
        pick = QPushButton("自定义…")
        pick.clicked.connect(self.pick)
        row.addWidget(pick)
        row.addWidget(self.chosen)
        row.addStretch()
        form.addRow("",swatches)
        def sync():
            manual = self.mode.currentData() != "system"
            self.schedule.setVisible(manual)
            for field in (self.day,self.night):
                form.setRowVisible(field,manual and self.schedule.isChecked())
            swatches.setVisible(self.source.currentData()=="custom")
        self.source.changed.connect(sync)
        self.mode.changed.connect(sync)
        self.schedule.toggled.connect(sync)
        self.set_color(self.color)
        for signal in (self.mode.changed, self.source.changed, self.schedule.toggled,
                       self.day.timeChanged, self.night.timeChanged):
            signal.connect(lambda *_: self.edited.emit())
        sync()

    def set_color(self, value):
        self.color=value
        self.chosen.setText(value)
        self.edited.emit()

    def pick(self):
        c=QColorDialog.getColor(QColor(self.color),self,"选择强调色")
        if c.isValid():
            self.set_color(c.name())

    def collect(self, ui):
        mode=self.mode.currentData()
        ui.appearance_mode="time" if mode!="system" and self.schedule.isChecked() else mode
        ui.day_start=self.day.time().toString("HH:mm")
        ui.night_start=self.night.time().toString("HH:mm")
        ui.accent_source=self.source.currentData()
        ui.accent_color=self.color
