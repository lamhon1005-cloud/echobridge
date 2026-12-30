"""设置面板：通过左侧目录编辑模型参数、服务凭证与字幕条。

设计约束：
  - 密钥默认遮蔽，点「显示」才明文；保存后写入本地 config.json，不上传任何地方。
  - 换完保存即生效：主面板会重启引擎（约 1–2 秒），不需要退出程序。
  - 「测试」按钮真的去打一次目标接口，避免"填错了还以为能用"。
"""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, replace

from PySide6.QtCore import QEvent, QMimeData, QPoint, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QDrag, QPainter, QPalette, QPen
try:
    from shiboken6 import isValid as _qt_is_valid
except Exception:
    def _qt_is_valid(_obj) -> bool:
        return True
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QColorDialog,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSlider,
    QStackedWidget,
    QStyle,
    QStyleOptionViewItem,
    QTreeWidget,
    QTreeWidgetItem,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .. import capabilities as caps
from ..config import TencentMtConfig, AppConfig, LOCAL_MT_FILES, LOCAL_MT_MODELS, LocalMtConfig
from ..model_visibility import asr_key, default_label, display_label, mt_key
from .appearance import AppearanceControls, Choices, apply, colors
from .icon_library import ui_icon
from .background import run_background
from .engines import ENGINE_CHOICES
from .pricing import PricingDelegate, set_model_item
from .google_options import (
    DEFAULT_LOCATION,
    DEFAULT_MODEL,
    LOCATIONS as GOOGLE_LOCATIONS,
    MODELS as GOOGLE_MODELS,
    check as google_check,
    compatible_location as google_compatible_location,
    suggest as google_suggest,
)
from .preview import SubtitlePreview, TermPreview
from .theme import ACCENT, BG, LOGO_BLUE, PANEL_QSS, style_all_combos

# 引擎/语种都由 capabilities 派生，这里不再手写第二份清单
MT_CHOICES = caps.mt_choices()
MODEL_KEY_ROLE = Qt.ItemDataRole.UserRole + 5


class ModelNameEdit(QLineEdit):
    """主页显示名称输入框：空白时按 Tab 填入模型官方默认名，方便直接微调。

    不覆写高频全事件虚函数 `QWidget.event()`：避免在切页/关闭/DeferredDelete 期间
    每条 Qt 生命周期事件都穿越 PySide6/Shiboken C++→Python 跳板。改用 Qt 标准
    焦点切换钩子 `focusNextPrevChild(next_child)`，仅在无修饰键 Tab 触发时介入。
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.default_name = ""

    def focusNextPrevChild(self, next_child: bool) -> bool:  # noqa: N802 (Qt 命名)
        if not _qt_is_valid(self):
            return False
        if (
            next_child
            and self.isVisible()
            and self.isEnabled()
            and not self.text().strip()
            and self.default_name
            and not (
                QApplication.keyboardModifiers()
                & (
                    Qt.KeyboardModifier.ShiftModifier
                    | Qt.KeyboardModifier.ControlModifier
                    | Qt.KeyboardModifier.AltModifier
                    | Qt.KeyboardModifier.MetaModifier
                )
            )
        ):
            # 只填空框：已填自定义名称或按 Shift+Tab 时保持正常的焦点切换，不覆盖用户输入。
            self.setText(self.default_name)
            self.setCursorPosition(len(self.default_name))
            return True
        return super().focusNextPrevChild(next_child)


class ModelCheckDelegate(PricingDelegate):
    """设置导航的模型显示开关：选中实心圆、未选中空心圆。

    原生 QTreeWidget 勾选框是方形带勾，改成 14px 圆形；点击命中区仍用
    Qt 自带的 check indicator 矩形（与圆位置重合），所以勾选逻辑不用改。
    """

    #: 圆形直径、距条目左缘的偏移，以及给圆留出的左侧空间。
    CIRCLE = 14
    CIRCLE_LEFT = 8
    GUTTER = 28
    UNCHECKED_BORDER = "#8c99aa"

    def _draw_circle(self, painter: QPainter, rect: QRect, checked: bool) -> None:
        size = self.CIRCLE
        top = rect.top() + (rect.height() - size) / 2
        circle = QRectF(rect.left() + self.CIRCLE_LEFT, top, size, size)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if checked:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(LOGO_BLUE))
        else:
            painter.setPen(QPen(QColor(self.UNCHECKED_BORDER), 1.5))
            painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(circle)
        painter.restore()

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        check = index.data(Qt.ItemDataRole.CheckStateRole)
        if check is None or not (index.flags() & Qt.ItemFlag.ItemIsUserCheckable):
            super().paint(painter, option, index)
            return
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.features &= ~QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
        widget = opt.widget
        style = widget.style() if widget is not None else QApplication.style()
        gutter = QRect(opt.rect.left(), opt.rect.top(), self.GUTTER, opt.rect.height())
        painter.save()
        painter.setClipRect(gutter)
        style.drawPrimitive(
            QStyle.PrimitiveElement.PE_PanelItemViewItem, opt, painter, widget,
        )
        painter.restore()
        content = QStyleOptionViewItem(opt)
        content.rect = opt.rect.adjusted(self.GUTTER, 0, 0, 0)
        style.drawControl(
            QStyle.ControlElement.CE_ItemViewItem, content, painter, widget,
        )
        checked = getattr(check, "value", check) == Qt.CheckState.Checked.value
        self._draw_circle(painter, opt.rect, checked)


class NavigationTree(QTreeWidget):
    """设置页左侧目录：模型条目可在同组内拖动调整顺序并持久化。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._drag_item: QTreeWidgetItem | None = None
        self._drop_line: QRect | None = None
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        # 自己画插入位置线：只允许同组模型之间上下移动，禁止拖成子节点。
        self.setDropIndicatorShown(False)

    @staticmethod
    def _is_model_item(item: QTreeWidgetItem | None) -> bool:
        return item is not None and bool(item.data(0, MODEL_KEY_ROLE))

    def _drag_target(self, pos):
        source = self._drag_item
        if not self._is_model_item(source):
            return None, None
        group = source.parent()
        if group is None:
            return None, None
        target = self.itemAt(pos)
        if target is group:
            return source, target
        if (target is None or target is source or target.parent() is not group
                or not self._is_model_item(target)):
            return None, None
        return source, target

    def _clear_drop(self) -> None:
        if self._drop_line is not None:
            self._drop_line = None
            self.viewport().update()

    def reorder_model_item(self, source: QTreeWidgetItem, target: QTreeWidgetItem,
                           above: bool) -> bool:
        """同组内移动模型条目：插到 target 前/后，或拖到组标题上时排到组尾。"""
        group = source.parent() if source is not None else None
        if group is None or not self._is_model_item(source):
            return False
        if target is not group:
            if (target is None or target is source or target.parent() is not group
                    or not self._is_model_item(target)):
                return False
        old = group.indexOfChild(source)
        if old < 0:
            return False
        expanded = group.isExpanded()
        group.takeChild(old)
        if target is group:
            insert_at = group.childCount()
        else:
            child_index = group.indexOfChild(target)
            insert_at = child_index if above else child_index + 1
        insert_at = max(0, min(insert_at, group.childCount()))
        group.insertChild(insert_at, source)
        group.setExpanded(expanded)
        self.setCurrentItem(source)
        return True

    def startDrag(self, supported_actions) -> None:  # noqa: N802 (Qt 命名)
        item = self.currentItem()
        if not self._is_model_item(item):
            return
        self._drag_item = item
        try:
            # 不走 QAbstractItemView.startDrag：那套在 InternalMove 下还会按模型
            # 自己删除源行，和这里的同组手排冲突（会把拖过的条目删没）。
            rect = self.visualItemRect(item)
            mime = QMimeData()
            mime.setData(
                "application/x-echobridge-model",
                str(item.data(0, MODEL_KEY_ROLE)).encode("utf-8"),
            )
            drag = QDrag(self)
            drag.setMimeData(mime)
            if rect.isValid():
                drag.setPixmap(self.viewport().grab(rect))
                drag.setHotSpot(QPoint(min(24, rect.width() // 2), rect.height() // 2))
            drag.exec(Qt.DropAction.MoveAction, Qt.DropAction.MoveAction)
        finally:
            self._drag_item = None
            self._clear_drop()

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if self._drag_item is not None:
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        pos = event.position().toPoint()
        source, target = self._drag_target(pos)
        if source is None:
            self._clear_drop()
            event.ignore()
            return
        if target is source.parent():
            group = target
            rect = self.visualItemRect(group)
            count = group.childCount()
            if count and group.isExpanded():
                last = self.visualItemRect(group.child(count - 1))
                x, y, width = last.left(), last.bottom() + 1, last.width()
            else:
                x, y, width = rect.left(), rect.bottom() + 1, rect.width()
            self._drop_line = QRect(x, y, width, 2)
        else:
            rect = self.visualItemRect(target)
            above = pos.y() < rect.center().y()
            self._drop_line = QRect(
                rect.left(), rect.top() if above else rect.bottom() + 1,
                rect.width(), 2,
            )
        event.setDropAction(Qt.DropAction.MoveAction)
        event.accept()
        self.viewport().update()

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self._clear_drop()
        super().dragLeaveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        pos = event.position().toPoint()
        source, target = self._drag_target(pos)
        if source is None:
            self._clear_drop()
            event.ignore()
            return
        above = False
        if target is not source.parent():
            rect = self.visualItemRect(target)
            above = pos.y() < rect.center().y()
        moved = self.reorder_model_item(source, target, above)
        self._clear_drop()
        if moved:
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
        else:
            event.ignore()

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        if self._drop_line is not None:
            painter = QPainter(self.viewport())
            painter.fillRect(self._drop_line, QColor(ACCENT))
            painter.end()


class SettingsDialog(QDialog):
    saved = Signal()

    def __init__(
        self,
        cfg: AppConfig,
        parent=None,
        on_update: Callable | None = None,
        initial_page: str | None = None,
    ) -> None:
        super().__init__(parent)
        self.cfg = cfg
        #: 由 Application 注入：设置页里点「立即更新」时交回主程序去下载安装。
        #: 设置页自己不做下载——它连进度框都不该管。
        self.on_update = on_update
        self._release = None
        self._checking: set[QPushButton] = set()
        self.setObjectName("root")
        self.setWindowTitle("设置 · EchoBridge")
        self.setStyleSheet(PANEL_QSS)
        # 顶层窗口的 QSS 背景在部分平台不生效，直接上调色板更稳
        pal = self.palette()
        pal.setColor(QPalette.ColorRole.Window, QColor(BG))
        self.setPalette(pal)
        self.setAutoFillBackground(True)
        # 有平台会把无边框/工具窗口的默认透明度带进来，设置页必须是不透明的
        self.setWindowOpacity(1.0)
        self.setMinimumWidth(680)
        self.resize(860, 640)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(10)

        title = QLabel("设置")
        title.setObjectName("title")
        root.addWidget(title)
        columns = QHBoxLayout()
        columns.setSpacing(12)
        root.addLayout(columns, 1)
        self.navigation = NavigationTree()
        self.navigation.setAccessibleName("设置栏目")
        self.navigation.setHeaderHidden(True)
        self.navigation.setItemDelegate(ModelCheckDelegate(self.navigation))
        self.navigation.setExpandsOnDoubleClick(False)
        self.navigation.itemClicked.connect(self._toggle_group)
        self.navigation.setIndentation(14)
        self.navigation.setMinimumWidth(196)
        self.navigation.setMaximumWidth(370)
        self.navigation.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        columns.addWidget(self.navigation, 2)
        self.pages = QStackedWidget()
        columns.addWidget(self.pages, 3)
        self._page_widgets = {}
        self._nav_items = {}
        self._model_items: dict[str, QTreeWidgetItem] = {}
        self._model_groups: dict[str, QTreeWidgetItem] = {}
        self._name_drafts: dict[str, str] = {}
        self._name_field_keys: dict[int, str] = {}
        self._asr_editor = ""
        self._mt_editor = ""
        self._add_page("asr", self._card_asr())
        self._add_page("mt", self._card_mt())
        self._add_page("shared", self._card_local_shared())
        self._add_page("qwen3_asr", self._card_local_qwen())
        self._add_page("rumble2_flash", self._card_local_rumble())
        self._add_page("local_mt", self._card_local_mt())
        self._add_page("overlay", self._card_overlay())
        self._add_page("terms", self._card_terms())
        card, layout = self._card("外观")
        self.appearance = AppearanceControls(cfg.ui)
        layout.addWidget(self.appearance)
        self._add_page("appearance", card)
        card, layout = self._card("更新")
        self._build_update_card(layout)
        self._add_page("update", card)
        card, layout = self._card("凭证包")
        self._build_credentials_card(layout)
        self._add_page("credentials", card)
        self._build_navigation()

        footer = QHBoxLayout()
        self.status = QLabel("")
        self.status.setObjectName("sub")
        footer.addWidget(self.status, 1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btn_save = QPushButton("保存并应用")
        btn_save.setObjectName("primary")
        btn_save.clicked.connect(self._save)
        footer.addWidget(btn_cancel)
        footer.addWidget(btn_save)
        root.addLayout(footer)

        self._load()
        self.navigation.currentItemChanged.connect(self._open_page)
        asr = self.cfg.asr.provider
        initial = ("asr", asr) if asr not in caps.LOCAL_ASR else (asr, "")
        if self.cfg.mt.provider == "llamacpp":
            initial = ("local_mt", self.cfg.local_mt.model)
        item = self._nav_items.get(initial, self._nav_items[("shared", "")])
        if isinstance(initial_page, str) and initial_page:
            target = self._nav_items.get((initial_page, "")) or self._nav_items.get(initial_page)
            if target is not None:
                item = target
        if item.parent():
            item.parent().setExpanded(True)
        self.navigation.setCurrentItem(item)
        # 下拉弹层是独立窗口，全局 QSS 里的 QComboBox QAbstractItemView 匹配不到，
        # 必须逐个把样式挂到 view 上，否则还是系统的半透明浮层
        style_all_combos(self)
        apply(self,colors(cfg.ui))
        self.appearance.edited.connect(self.preview_appearance)
        self._baseline = deepcopy(cfg)
        self._collect(self._baseline)

    # ------------------------------------------------------------------ 卡片
    # ------------------------------------------------------------------ 更新
    def _build_update_card(self, layout) -> None:
        from .. import __version__

        head = QLabel(f"当前版本 v{__version__}")
        head.setObjectName("sub")
        layout.addWidget(head)
        self.chk_auto_update = QCheckBox("启动时自动检查更新")
        self.chk_auto_update.setChecked(self.cfg.update.check_on_start)
        layout.addWidget(self.chk_auto_update)
        row = QHBoxLayout()
        self.btn_check_update = QPushButton(ui_icon("download-package"), "检查更新")
        self.btn_check_update.setIconSize(QSize(16, 16))
        self.btn_check_update.clicked.connect(self._check_update)
        row.addWidget(self.btn_check_update)
        self.btn_update_now = QPushButton("立即更新")
        self.btn_update_now.setObjectName("primary")
        self.btn_update_now.clicked.connect(self._start_update)
        self.btn_update_now.hide()
        row.addWidget(self.btn_update_now)
        row.addStretch(1)
        layout.addLayout(row)
        self.lab_update = QLabel("更新会覆盖程序文件，配置与凭证保留。")
        self.lab_update.setObjectName("sub")
        self.lab_update.setWordWrap(True)
        layout.addWidget(self.lab_update)

    def _check_update(self) -> None:
        from .. import __version__
        from .. import update as U

        if not self.btn_check_update.isEnabled():
            return
        self.btn_check_update.setEnabled(False)
        self.btn_check_update.setText("检查中…")
        self.btn_update_now.hide()
        self.lab_update.setText("正在查询更新源…")
        feed = self.cfg.update.feed_url.strip()

        def work() -> tuple:
            try:
                return (U.check(__version__, feed=feed) if feed else U.check(__version__)), ""
            except Exception as exc:
                return None, str(exc)

        run_background(self, work, self._on_update_checked)

    def _on_update_checked(self, result: tuple) -> None:
        from .. import __version__

        release, error = result
        self.btn_check_update.setEnabled(True)
        self.btn_check_update.setText("检查更新")
        self.btn_check_update.setIcon(ui_icon("download-package"))
        if error:
            self._release = None
            self.lab_update.setText(f"检查失败：{error}")
            return
        if release is None:
            self._release = None
            self.lab_update.setText(f"当前 v{__version__} 已是最新。")
            return
        self._release = release
        self.lab_update.setText(f"发现 v{release.version}。更新会重启程序，正在同传时先结束会议。")
        if self.on_update is not None:
            self.btn_update_now.show()

    def _start_update(self) -> None:
        if self._release is not None and self.on_update is not None:
            self.on_update(self._release)

    # ------------------------------------------------------------------ 凭证包
    #: 预览里的分节中文名。字段名保持英文原样，方便对照「凭证清单」。
    _PACK_SECTIONS = {
        "baidu": "百度语音", "fanyi": "百度翻译", "azure": "Azure 语音",
        "azure_mai": "Azure MAI", "aliyun": "阿里云 NLS", "volc": "火山引擎",
        "google": "Google", "gemini_transcribe": "Gemini Transcribe",
        "dashscope": "百炼 Qwen", "tencent": "腾讯混元",
        "mt": "通用大模型翻译", "deepseek": "DeepSeek",
    }

    def _build_credentials_card(self, layout) -> None:
        desc = QLabel(
            "把本机全部云服务凭证导出成一个加密文件，发给同事；对方在「设置 → 凭证包」里"
            "导入即可，不用再逐项填写。\n"
            "包里只有凭证与服务账号文件，不含设备、字幕、模型路径等任何其他设置。"
        )
        desc.setObjectName("sub")
        desc.setWordWrap(True)
        layout.addWidget(desc)

        row = QHBoxLayout()
        self.ed_pack_pw = QLineEdit()
        self.ed_pack_pw.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_pack_pw.setPlaceholderText("口令（留空 = 明文包，不建议）")
        row.addWidget(self.ed_pack_pw, 1)
        self.btn_pack_export = QPushButton(ui_icon("download-package"), "导出凭证包…")
        self.btn_pack_export.setIconSize(QSize(16, 16))
        self.btn_pack_export.clicked.connect(self._export_pack)
        row.addWidget(self.btn_pack_export)
        self.btn_pack_import = QPushButton(ui_icon("folder-add"), "导入凭证包…")
        self.btn_pack_import.setIconSize(QSize(16, 16))
        self.btn_pack_import.clicked.connect(self._import_pack)
        row.addWidget(self.btn_pack_import)
        layout.addLayout(row)

        self.lab_pack = QLabel("导出读取的是设置页里当前填写的凭证（没保存的也算）。")
        self.lab_pack.setObjectName("sub")
        self.lab_pack.setWordWrap(True)
        layout.addWidget(self.lab_pack)

    def _export_pack(self) -> None:
        from pathlib import Path

        from .. import __version__
        from .. import credential_pack as cp

        path, _ = QFileDialog.getSaveFileName(
            self, "导出凭证包", str(Path.home() / cp.default_name()), f"凭证包 (*{cp.SUFFIX})"
        )
        if not path:
            return
        passphrase = self.ed_pack_pw.text()
        if not passphrase:
            answer = QMessageBox.question(
                self,
                "不设口令？",
                "不填口令会导出明文凭证包：任何拿到这个文件的人都能直接看到全部密钥。\n\n仍然导出吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        # 读设置页里的当前值而不是磁盘：刚填完还没保存的凭证也要能带走
        cfg = deepcopy(self.cfg)
        self._collect(cfg)
        try:
            summary = cp.export_pack(cfg.to_dict(), path, passphrase, app_version=__version__)
        except Exception as exc:
            QMessageBox.warning(self, "导出失败", str(exc))
            return
        self.lab_pack.setText(
            f"已导出 {len(summary.fields)} 项凭证"
            + (f" + {len(summary.secret_files)} 个服务账号文件" if summary.secret_files else "")
            + ("（已口令加密）" if summary.encrypted else "（明文，未加密）")
            + f"：{path}"
        )

    def _import_pack(self) -> None:
        from .. import credential_pack as cp

        path, _ = QFileDialog.getOpenFileName(
            self, "导入凭证包", "", f"凭证包 (*{cp.SUFFIX} *.zip);;所有文件 (*)"
        )
        if not path:
            return
        passphrase = self.ed_pack_pw.text()
        try:
            if cp.peek(path).get("encrypted") and not passphrase:
                typed, ok = QInputDialog.getText(
                    self, "凭证包口令", "这个凭证包有口令保护，请输入口令：",
                    QLineEdit.EchoMode.Password,
                )
                if not ok:
                    return
                passphrase = typed
            pack = cp.read_pack(path, passphrase)
        except cp.PackError as exc:
            QMessageBox.warning(self, "导入失败", str(exc))
            return
        except Exception as exc:
            QMessageBox.warning(self, "导入失败", f"读不了这个文件：{exc}")
            return
        if not pack.credentials and not pack.secrets:
            QMessageBox.information(self, "导入凭证包", "这个包里没有任何凭证。")
            return
        answer = QMessageBox.question(
            self,
            "导入凭证包",
            self._pack_preview(pack),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            applied = cp.apply_pack(pack, self.cfg)
            self.cfg.save()
        except Exception as exc:
            QMessageBox.warning(self, "导入失败", str(exc))
            return
        # 不回填控件的话，接着点「保存并应用」会把空输入框再写回去，凭证白导
        self._sync_credential_widgets()
        self.saved.emit()
        QMessageBox.information(
            self,
            "导入完成",
            f"已写入 {len(applied)} 项凭证。正在进行的同传会按新凭证重启。",
        )

    def _pack_preview(self, pack) -> str:
        from .. import credential_pack as cp

        head = " · ".join(
            part for part in (
                f"导出自 v{pack.summary.app_version}" if pack.summary.app_version else "",
                pack.summary.exported_at.replace("T", " ") if pack.summary.exported_at else "",
            ) if part
        )
        lines = [head] if head else []
        lines.append(f"将写入 {len(pack.summary.fields)} 项凭证（已有的同名凭证会被覆盖）：")
        for section in sorted(pack.credentials):
            items = "、".join(
                f"{key}={cp.mask(value)}" for key, value in sorted(pack.credentials[section].items())
            )
            lines.append(f"  {self._PACK_SECTIONS.get(section, section)}：{items}")
        if pack.summary.secret_files:
            lines.append("服务账号文件（写入 secrets\\）：" + "、".join(pack.summary.secret_files))
        if pack.unknown:
            lines.append("包里有本程序不认识的字段，已跳过：" + "、".join(pack.unknown[:6]))
        lines.append("")
        lines.append("确认导入吗？")
        return "\n".join(lines)

    def _sync_credential_widgets(self) -> None:
        """把导入的凭证回填到输入框，避免下一次「保存并应用」把空值写回去。"""
        c = self.cfg
        for value, widget in (
            (c.baidu.app_id, self.ed_appid),
            (c.baidu.api_key, self.ed_apikey),
            (c.baidu.secret_key, self.ed_secret),
            (c.fanyi.app_id, self.ed_fy_appid),
            (c.fanyi.secret_key, self.ed_fy_secret),
            (c.azure.api_key, self.ed_az_key),
            (c.azure_mai.api_key, self.ed_mai_key),
            (c.aliyun.access_key_id, self.ed_ali_ak),
            (c.aliyun.access_key_secret, self.ed_ali_sk),
            (c.aliyun.app_key, self.ed_ali_app),
            (c.aliyun.app_key_en, self.ed_ali_app_en),
            (c.aliyun.app_key_yue, self.ed_ali_app_yue),
            (c.volc.api_key, self.ed_volc_key),
            (c.volc.app_id, self.ed_volc_id),
            (c.volc.access_token, self.ed_volc_tok),
            (c.google.service_account_file, self.ed_g_sa),
            (c.google.access_token, self.ed_g_tok),
            (c.gemini_transcribe.api_key, self.ed_gem_key),
            (c.dashscope.api_key, self.ed_qw_key),
            (c.tencent.api_key, self.ed_tc_key),
            (c.deepseek.api_key, self.ed_deepseek_key),
        ):
            widget.setText(value or "")
        self._sync_google_hint()

    def preview_appearance(self):
        draft = replace(self.cfg.ui)
        self.appearance.collect(draft)
        apply(self,colors(draft))

    def _add_page(self, key, card):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        inner.setObjectName("scrollBody")
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(0, 0, 4, 0)
        layout.addWidget(card)
        layout.addStretch()
        scroll.setWidget(inner)
        self.pages.addWidget(scroll)
        self._page_widgets[key] = scroll

    def _nav_item(self, parent, label, page, model="", *, cap=None, model_key=""):
        item = QTreeWidgetItem(parent, [label])
        item.setData(0, Qt.ItemDataRole.UserRole, (page, model))
        item.setToolTip(0, cap.pricing_tooltip() if cap else label)
        if cap:
            item.setData(0, Qt.ItemDataRole.AccessibleDescriptionRole, cap.pricing)
        if model_key:
            item.setData(0, MODEL_KEY_ROLE, model_key)
            hidden = set(getattr(self.cfg.model_visibility, "hidden", ()) or ())
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(
                0,
                Qt.CheckState.Unchecked if model_key in hidden else Qt.CheckState.Checked,
            )
            self._model_items[model_key] = item
        self._nav_items[page, model] = item
        return item

    def _toggle_group(self, item, column):
        if item.childCount():
            item.setExpanded(not item.isExpanded())

    def _build_navigation(self):
        def group(label, expanded=False):
            head = QTreeWidgetItem(self.navigation, [label])
            head.setFlags(head.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            head.setExpanded(expanded)
            return head

        cloud_asr = group("云端识别")
        recognition = group("本地识别", True)
        for _, key in ENGINE_CHOICES:
            cap = caps.ASR_CAPS[key]
            label = cap.short
            if key in caps.LOCAL_ASR:
                self._nav_item(recognition, label, key, cap=cap, model_key=asr_key(key))
            else:
                self._nav_item(cloud_asr, label, "asr", key, cap=cap, model_key=asr_key(key))
        self._translation_group = group("本地翻译", True)
        for tag in dict.fromkeys((*LOCAL_MT_MODELS, *self.cfg.local_mt.profiles, self.cfg.local_mt.model)):
            if tag:
                self._add_translation_tag(tag)
        cloud_mt = group("云端翻译")
        for _, key in MT_CHOICES:
            if key not in ("llamacpp", "passthrough"):
                cap = caps.mt_choice(key, self.cfg)
                self._nav_item(
                    cloud_mt, cap.short, "mt", key, cap=cap,
                    model_key=mt_key(key),
                )
        self._nav_item(self.navigation, "本地运行设置", "shared")
        self._nav_item(self.navigation, "字幕条", "overlay")
        self._nav_item(self.navigation, "专业术语", "terms")
        self._nav_item(self.navigation, "外观", "appearance")
        self._nav_item(self.navigation, "更新", "update")
        self._nav_item(self.navigation, "凭证包", "credentials")
        for item, name in ((recognition,"local-recognition"), (self._translation_group,"local-translation"),
                           (cloud_asr,"cloud-recognition"), (cloud_mt,"cloud-translation")):
            item.setIcon(0,ui_icon(name, "#78827c"))
        self._model_groups = {
            "asr_cloud": cloud_asr,
            "asr_local": recognition,
            "mt_local": self._translation_group,
            "mt_cloud": cloud_mt,
        }
        self._apply_saved_model_order()

    def _apply_saved_model_order(self) -> None:
        """按配置里保存的拖动顺序重排各组模型条目。"""
        orders = getattr(self.cfg.model_visibility, "order", {}) or {}
        if not isinstance(orders, dict):
            return
        for group_name, group in self._model_groups.items():
            saved = orders.get(group_name)
            if not isinstance(saved, list) or not saved:
                continue
            rank: dict[str, int] = {}
            for index, key in enumerate(saved):
                if isinstance(key, str) and key not in rank:
                    rank[key] = index
            if not rank:
                continue
            expanded = group.isExpanded()
            children = [group.takeChild(0) for _ in range(group.childCount())]
            children = [
                child for _, child in sorted(
                    enumerate(children),
                    key=lambda pair: (
                        rank.get(pair[1].data(0, MODEL_KEY_ROLE) or "",
                                 len(rank) + pair[0]),
                    ),
                )
            ]
            for child in children:
                group.addChild(child)
            group.setExpanded(expanded)

    def _collect_model_order(self, cfg: AppConfig) -> None:
        """把左侧目录里拖动后的模型顺序写进配置。"""
        order: dict[str, list[str]] = {}
        for group_name, group in self._model_groups.items():
            keys = []
            for index in range(group.childCount()):
                key = group.child(index).data(0, MODEL_KEY_ROLE)
                if key:
                    keys.append(str(key))
            if keys:
                order[group_name] = keys
        cfg.model_visibility.order = order

    def _add_translation_tag(self, tag):
        cap = caps.mt_choice("local/" + tag, self.cfg)
        self._nav_item(
            self._translation_group, cap.short, "local_mt", tag,
            cap=cap, model_key=mt_key("local/" + tag),
        )
        combo = self.cmb_local_mt_model
        combo.addItem(cap.short, tag)
        set_model_item(combo, combo.count() - 1, cap)
        combo.view().setMinimumWidth(combo.view().sizeHintForColumn(0) + 48)

    def _open_page(self, item, previous=None):
        route = item.data(0, Qt.ItemDataRole.UserRole) if item else None
        if not route:
            return
        page, model = route
        view = self._page_widgets[page]
        if page == "asr":
            self._asr_editor = model
            self._bind_name_field(self.ed_asr_name, asr_key(model) if model else "")
            self._refresh_visibility()
        elif page == "mt":
            self._mt_editor = model
            self.lab_mt.clear()
            self._bind_name_field(self.ed_mt_name, mt_key(model) if model else "")
            self._refresh_visibility()
        elif page == "local_mt":
            self._edit_profile(model)
            self._bind_name_field(
                self.ed_local_mt_name,
                mt_key("local/" + model) if model else "",
            )
        if model:
            title = item.toolTip(0).split("\n", 1)[0]
            view.findChild(QLabel, "cardTitle").setText(title)
        self.pages.setCurrentWidget(view)
        view.verticalScrollBar().setValue(0)

    def _card(self, title: str, desc: str = "") -> tuple[QFrame, QVBoxLayout]:
        f = QFrame()
        f.setObjectName("card")
        # 卡片样式直接挂在自身上：放进 QScrollArea 后，祖先级 QSS 的
        # QFrame#card 规则在部分平台不生效，实测会出现"卡片透明"
        lay = QVBoxLayout(f)
        lay.setContentsMargins(14, 12, 14, 14)
        lay.setSpacing(8)
        lab = QLabel(title)
        lab.setObjectName("cardTitle")
        lay.addWidget(lab)
        if desc:
            d = QLabel(desc)
            d.setObjectName("sub")
            d.setWordWrap(True)
            lay.addWidget(d)
        return f, lay

    def _add_baidu_fields(self, form: QFormLayout) -> None:
        self.ed_appid = QLineEdit()
        self.ed_apikey = QLineEdit()
        self.ed_secret = QLineEdit()
        for e in (self.ed_apikey, self.ed_secret):
            e.setEchoMode(QLineEdit.EchoMode.Password)
        self.chk_show_baidu = QCheckBox("显示密钥")
        self.chk_show_baidu.toggled.connect(self._toggle_baidu_secret)
        form.addRow("AppID", self.ed_appid)
        form.addRow("API Key", self.ed_apikey)
        form.addRow("Secret Key", self.ed_secret)

        actions = QWidget()
        row = QHBoxLayout(actions)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.chk_show_baidu)
        self.lab_baidu = QLabel("未测试")
        self.lab_baidu.setObjectName("sub")
        self.lab_baidu.setWordWrap(True)
        self.btn_baidu_test = QPushButton("测试账号")
        self.btn_baidu_test.clicked.connect(self._test_baidu)
        row.addWidget(self.btn_baidu_test)
        row.addWidget(self.lab_baidu, 1)
        form.addRow("", actions)

        hint = QLabel("在百度智能云控制台的「语音技术」中创建应用。Secret Key 用于测试账号。")
        hint.setObjectName("sub")
        hint.setWordWrap(True)
        form.addRow("", hint)
        self.baidu_rows = [self.ed_appid, self.ed_apikey, self.ed_secret, actions, hint]

    def _make_name_edit(self, key: str = "") -> ModelNameEdit:
        edit = ModelNameEdit(self)
        edit.default_name = default_label(self.cfg, key) if key else ""
        edit.setClearButtonEnabled(True)
        edit.setPlaceholderText(edit.default_name or "留空使用默认名称")
        edit.setToolTip(
            "只改变主页面模型列表中显示的名称（可自行加（推荐）等前缀）。\n"
            "留空则恢复官方原名；在空白框内按 Tab 可填入官方原名再微调。\n"
            "左侧列表的模型可直接拖动调整主页显示顺序。"
        )
        return edit

    def _bind_name_field(self, edit: ModelNameEdit, key: str) -> None:
        """共享名称输入框换模型：先把上一个模型的编辑存进草稿，再载入新模型。"""
        old = self._name_field_keys.get(id(edit), "")
        if old:
            self._set_name_draft(old, edit.text())
        self._name_field_keys[id(edit)] = key
        edit.default_name = default_label(self.cfg, key) if key else ""
        edit.setText(self._name_drafts.get(key, "") if key else "")
        edit.setPlaceholderText(edit.default_name or "留空使用默认名称")

    def _set_name_draft(self, key: str, value: str) -> None:
        if not key:
            return
        text = str(value).strip()
        if text:
            self._name_drafts[key] = text
        else:
            self._name_drafts.pop(key, None)

    def _card_asr(self) -> QFrame:
        card, lay = self._card("云端识别")
        form = QFormLayout()
        form.setSpacing(8)
        self.ed_asr_name = self._make_name_edit()
        form.addRow("主页显示名称", self.ed_asr_name)
        self._add_baidu_fields(form)

        self.ed_az_ep = QLineEdit()
        self.ed_az_ep.setPlaceholderText("https://<resource>.services.ai.azure.com")
        self.ed_az_key = QLineEdit()
        self.ed_az_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_az_dep = QLineEdit()
        self.ed_az_dep.setPlaceholderText("Foundry 里的部署名")
        self.ed_az_lang = QLineEdit()
        # 只读回显：语言/方向是主面板「工作模式」独占的数据。
        # 原来这里能编辑，两处写同一份配置，谁后保存谁说了算——
        # 结果就是"主面板选了英译中，进设置改个引擎，出来又变回中译英"。
        self.ed_az_lang.setReadOnly(True)
        self.ed_az_lang.setPlaceholderText("由主面板「工作模式」决定")
        self.ed_az_region = QLineEdit()
        self.ed_az_region.setPlaceholderText("swedencentral / eastasia（SDK 流式必填）")
        self.ed_az_phr = QLineEdit()
        self.ed_az_phr.setPlaceholderText("公司名、型号、人名，逗号分隔（提升专有名词准确率）")
        form.addRow("Azure 端点", self.ed_az_ep)
        form.addRow("Azure API Key", self.ed_az_key)
        form.addRow("区域", self.ed_az_region)
        form.addRow("部署名", self.ed_az_dep)
        form.addRow("语言（只读，方向在主面板选）", self.ed_az_lang)
        form.addRow("热词", self.ed_az_phr)
        self.ed_mai_key = QLineEdit()
        self.ed_mai_key.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("MAI API Key", self.ed_mai_key)
        self.ed_mai_region = QLineEdit()
        self.ed_mai_region.setPlaceholderText("eastus2 / centralus / swedencentral / southeastasia")
        form.addRow("MAI Speech 区域", self.ed_mai_region)
        self.mai_rows = [self.ed_mai_key, self.ed_mai_region]
        self.az_rows = [self.ed_az_ep, self.ed_az_key, self.ed_az_lang, self.ed_az_phr,
                        self.ed_az_region, self.ed_az_dep]

        # ---- 阿里云 NLS ----
        self.ed_ali_ak = QLineEdit()
        self.ed_ali_ak.setPlaceholderText("LTAI…（RAM 控制台创建）")
        self.ed_ali_sk = QLineEdit()
        self.ed_ali_sk.setEchoMode(QLineEdit.EchoMode.Password)
        # 阿里语种绑在项目上，普通话、英文和粤语各用独立 AppKey。
        self.ed_ali_app = QLineEdit()
        self.ed_ali_app.setPlaceholderText("中文项目的 Appkey")
        self.ed_ali_app_en = QLineEdit()
        self.ed_ali_app_en.setPlaceholderText("英文项目的 Appkey（与中文不是同一个）")
        self.ed_ali_app_yue = QLineEdit()
        self.ed_ali_app_yue.setPlaceholderText("粤语项目的 AppKey")
        self.ed_ali_app_yue.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_ali_area = QLineEdit()
        self.ed_ali_area.setPlaceholderText("cn-shanghai（默认）")
        self.ed_ali_vocab = QLineEdit()
        self.ed_ali_vocab.setPlaceholderText("热词表 ID（阿里只能引用，不能内联传词）")
        self.lab_ali_hint = QLabel(
            "普通话、英文和粤语各用自己的 AppKey，都在「智能语音交互 → 项目管理」里。"
            "主面板按所选源语言自动使用对应项目。"
        )
        self.lab_ali_hint.setObjectName("sub")
        self.lab_ali_hint.setWordWrap(True)
        form.addRow("阿里 AccessKeyId", self.ed_ali_ak)
        form.addRow("阿里 AccessKeySecret", self.ed_ali_sk)
        form.addRow("阿里 AppKey（中文）", self.ed_ali_app)
        form.addRow("阿里 AppKey（英文）", self.ed_ali_app_en)
        form.addRow("阿里 AppKey（粤语）", self.ed_ali_app_yue)
        form.addRow("阿里区域", self.ed_ali_area)
        form.addRow("阿里热词表", self.ed_ali_vocab)
        form.addRow("", self.lab_ali_hint)
        self.ali_rows = [
            self.ed_ali_ak, self.ed_ali_sk, self.ed_ali_app, self.ed_ali_app_en, self.ed_ali_app_yue,
            self.ed_ali_area, self.ed_ali_vocab, self.lab_ali_hint,
        ]

        # ---- 火山引擎（豆包）----
        self.ed_volc_key = QLineEdit()
        self.ed_volc_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_volc_key.setPlaceholderText("新版控制台的 API Key（填这个就不用下面两项）")
        self.ed_volc_id = QLineEdit()
        self.ed_volc_id.setPlaceholderText("旧版控制台的 APP ID")
        self.ed_volc_tok = QLineEdit()
        self.ed_volc_tok.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_volc_tok.setPlaceholderText("旧版控制台的 Access Token")
        self.cmb_volc_res = QComboBox()
        self.cmb_volc_res.addItem("豆包流式识别 2.0（小时版，推荐）", "volc.seedasr.sauc.duration")
        self.cmb_volc_res.addItem("豆包流式识别 2.0（并发版）", "volc.seedasr.sauc.concurrent")
        self.cmb_volc_res.addItem("豆包流式识别 1.0（小时版，老账号才可用）", "volc.bigasr.sauc.duration")
        form.addRow("火山 API Key", self.ed_volc_key)
        form.addRow("火山 AppID", self.ed_volc_id)
        form.addRow("火山 Access Token", self.ed_volc_tok)
        form.addRow("火山模型版本", self.cmb_volc_res)
        self.volc_rows = [self.ed_volc_key, self.ed_volc_id, self.ed_volc_tok, self.cmb_volc_res]

        # ---- 阿里云百炼 · Qwen3.8-LiveTranslate ----
        # 注意和上面的「阿里云 NLS」是两套账号：这里要百炼的 sk- Key，
        # 不是 RAM 的 AccessKeyId，两栏别互相串。
        self.ed_qw_key = QLineEdit()
        self.ed_qw_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_qw_key.setPlaceholderText("sk-…（百炼控制台 → API-KEY 管理）")
        self.ed_qw_ws = QLineEdit()
        self.ed_qw_ws.setPlaceholderText("业务空间 ID，可留空（留空走通用域名）")
        self.ed_qw_url = QLineEdit()
        self.ed_qw_url.setPlaceholderText(
            "可选：完整端点 URL（第三方兼容平台用；留空按上面两项自动拼）"
        )
        self.cmb_qw_region = QComboBox()
        self.cmb_qw_region.addItem("华北2（北京）", "beijing")
        self.cmb_qw_region.addItem("新加坡（国际站）", "singapore")
        self.cmb_qw_td = QComboBox()
        self.cmb_qw_td.addItem("服务端 VAD（推荐，断句快、首条约 1 秒）", "server_vad")
        self.cmb_qw_td.addItem("说话人分离（只在换人时断句，独白会攒成一大段）", "speaker_detection")
        self.ed_qw_phr = QLineEdit()
        self.ed_qw_phr.setPlaceholderText("源词=译法，逗号分隔，如：隐患=hazard risk")
        self.btn_qw_test = QPushButton("测试")
        self.btn_qw_test.clicked.connect(self._test_qwen)
        self.lab_qw = QLabel("未测试")
        self.lab_qw.setObjectName("sub")
        self.lab_qw.setWordWrap(True)
        qw_test = QWidget()
        qw_lay = QHBoxLayout(qw_test)
        qw_lay.setContentsMargins(0, 0, 0, 0)
        qw_lay.setSpacing(6)
        qw_lay.addWidget(self.btn_qw_test)
        qw_lay.addWidget(self.lab_qw, 1)
        form.addRow("Qwen API Key", self.ed_qw_key)
        form.addRow("业务空间 ID", self.ed_qw_ws)
        form.addRow("自定义端点", self.ed_qw_url)
        form.addRow("Qwen 地域", self.cmb_qw_region)
        form.addRow("Qwen 断句", self.cmb_qw_td)
        form.addRow("Qwen 热词", self.ed_qw_phr)
        form.addRow("", qw_test)
        self.qw_asr_rows = [self.ed_qw_key, self.ed_qw_ws, self.cmb_qw_region]
        self.qw_rows = [
            self.ed_qw_key, self.ed_qw_ws, self.ed_qw_url, self.cmb_qw_region,
            self.cmb_qw_td, self.ed_qw_phr, qw_test,
        ]

        # ---- Google ----
        self.ed_g_sa = QLineEdit()
        self.ed_g_sa.setPlaceholderText("服务账号 JSON 的完整路径（自动续期）")
        self.ed_g_tok = QLineEdit()
        self.ed_g_tok.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_g_tok.setPlaceholderText("或直接填 access token（1 小时过期）")
        google_file = self._path_field(self.ed_g_sa, directory=False)
        form.addRow("Google 服务账号", google_file)
        form.addRow("Google Token", self.ed_g_tok)

        # 模型与区域：v2 是区域化服务，哪个模型在哪个区域有中文，差别很大。
        # 官方没有静态矩阵，选项旁直接标实测结论，选错了也不拦，只提示。
        self.cmb_g_model = QComboBox()
        for v, text in GOOGLE_MODELS:
            self.cmb_g_model.addItem(text, v)
        self.cmb_g_area = QComboBox()
        for v, text in GOOGLE_LOCATIONS:
            self.cmb_g_area.addItem(text, v)
        self.btn_g_ping = QPushButton("测速")
        self.btn_g_ping.setToolTip("测各节点网络延迟，结果附加到下一行。换代理后重测一次。")
        self.btn_g_ping.clicked.connect(self._ping_google)
        area_box = QWidget()
        area_lay = QHBoxLayout(area_box)
        area_lay.setContentsMargins(0, 0, 0, 0)
        area_lay.setSpacing(6)
        area_lay.addWidget(self.cmb_g_area, 1)
        area_lay.addWidget(self.btn_g_ping)
        self.lab_google = QLabel("")
        self.lab_google.setObjectName("sub")
        self.lab_google.setWordWrap(True)
        form.addRow("Google 模型", self.cmb_g_model)
        form.addRow("Google 区域", area_box)
        form.addRow("可用性", self.lab_google)
        self.cmb_g_model.currentIndexChanged.connect(self._on_google_model_changed)
        self.cmb_g_area.currentIndexChanged.connect(self._sync_google_hint)
        self._ping_rows: list = []
        self.g_rows = [
            google_file, self.ed_g_tok,
            self.cmb_g_model, area_box, self.lab_google,
        ]

        # ---- Gemini Transcribe Live 1 ----
        self.ed_gem_key = QLineEdit()
        self.ed_gem_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_gem_key.setPlaceholderText("AIza…（aistudio.google.com/apikey，留空则读 GEMINI_API_KEY）")
        self.cmb_gem_mode = QComboBox()
        self.cmb_gem_mode.addItem("逐字模式 VERBATIM（实时同传推荐）", "VERBATIM")
        self.cmb_gem_mode.addItem("智能整理 SMART（去口水词、自动整理）", "SMART")
        self.chk_gem_auto_lang = QCheckBox("自动识别多语种与混说（忽略主面板源语言提示）")
        self.ed_gem_phr = QLineEdit()
        self.ed_gem_phr.setPlaceholderText("热词/专有名词，逗号分隔（最多 1000 条）")
        self.ed_gem_url = QLineEdit()
        self.ed_gem_url.setPlaceholderText("可选：自定义 WebSocket 端点（留空走官方 Live API）")
        self.btn_gem_test = QPushButton("测试连接")
        self.btn_gem_test.clicked.connect(self._test_gemini_transcribe)
        self.lab_gem = QLabel("未测试")
        self.lab_gem.setObjectName("sub")
        self.lab_gem.setWordWrap(True)
        gem_test = QWidget()
        gem_lay = QHBoxLayout(gem_test)
        gem_lay.setContentsMargins(0, 0, 0, 0)
        gem_lay.setSpacing(6)
        gem_lay.addWidget(self.btn_gem_test)
        gem_lay.addWidget(self.lab_gem, 1)
        self.lab_gem_hint = QLabel(
            "使用 gemini-transcribe-live-1 实时转写（支持自动检测与热词偏置；"
            "单次连接约 10 分钟限制将自动续接，国内网络通常需代理）。"
        )
        self.lab_gem_hint.setObjectName("sub")
        self.lab_gem_hint.setWordWrap(True)
        form.addRow("Gemini API Key", self.ed_gem_key)
        form.addRow("转写模式", self.cmb_gem_mode)
        form.addRow("语言检测", self.chk_gem_auto_lang)
        form.addRow("Gemini 热词", self.ed_gem_phr)
        form.addRow("自定义端点", self.ed_gem_url)
        form.addRow("", gem_test)
        form.addRow("", self.lab_gem_hint)
        self.gem_rows = [
            self.ed_gem_key, self.cmb_gem_mode, self.chk_gem_auto_lang,
            self.ed_gem_phr, self.ed_gem_url, gem_test, self.lab_gem_hint,
        ]

        self.lab_ensemble = QLabel("")
        self.lab_ensemble.setObjectName("sub")
        self.lab_ensemble.setWordWrap(True)
        form.addRow("并行成员", self.lab_ensemble)

        self.form_asr = form
        lay.addLayout(form)
        return card

    def _path_field(self, edit: QLineEdit, *, directory: bool,
                    filters: str = "JSON (*.json)") -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(edit, 1)
        browse = QPushButton("浏览…")
        layout.addWidget(browse)

        def select_path() -> None:
            if directory:
                path = QFileDialog.getExistingDirectory(self, "选择离线模型文件夹", edit.text())
            else:
                path, _ = QFileDialog.getOpenFileName(self, "选择模型文件", edit.text(), filters)
            if path:
                edit.setText(path)

        browse.clicked.connect(select_path)
        return row

    def _card_mt(self) -> QFrame:
        card, lay = self._card("云端翻译")
        form = QFormLayout()
        form.setSpacing(8)
        self.ed_mt_name = self._make_name_edit()
        form.addRow("主页显示名称", self.ed_mt_name)
        self.ed_fy_appid = QLineEdit()
        self.ed_fy_secret = QLineEdit()
        self.ed_fy_secret.setEchoMode(QLineEdit.EchoMode.Password)
        self.lab_fy = QLabel(
            "请在 fanyi-api.baidu.com 获取百度翻译专用的 AppID 和密钥。"
        )
        self.lab_fy.setObjectName("sub")
        self.lab_fy.setWordWrap(True)
        form.addRow("翻译 AppID", self.ed_fy_appid)
        form.addRow("翻译密钥", self.ed_fy_secret)
        form.addRow("", self.lab_fy)
        self.fy_rows = [self.ed_fy_appid, self.ed_fy_secret, self.lab_fy]

        lay.addLayout(form)
        self.form_mt = form

        # ---- 腾讯云 TokenHub · HY-MT3 专用翻译模型 ----
        self.ed_tc_key = QLineEdit()
        self.ed_tc_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_tc_key.setPlaceholderText("sk-…（TokenHub 控制台 → API Key 管理）")
        self.ed_tc_model = QLineEdit()
        self.ed_tc_model.setPlaceholderText(TencentMtConfig.model)
        self.ed_tc_base = QLineEdit()
        self.ed_tc_base.setPlaceholderText("https://tokenhub.tencentmaas.com/v1")
        self.chk_tc_stream = QCheckBox("逐步显示腾讯译文（流式）")
        self.chk_tc_stream.setToolTip("中途返回的译文在能确认对应句子时先上屏。实际速度取决于接口响应。")
        self.lab_tc = QLabel("混元专用翻译模型，按 Token 计费。")
        self.lab_tc.setObjectName("sub")
        self.lab_tc.setWordWrap(True)
        form.addRow("腾讯 API Key", self.ed_tc_key)
        form.addRow("腾讯模型", self.ed_tc_model)
        form.addRow("腾讯端点", self.ed_tc_base)
        form.addRow("", self.chk_tc_stream)
        form.addRow("", self.lab_tc)
        self.tc_rows = [self.ed_tc_key, self.ed_tc_model, self.ed_tc_base, self.chk_tc_stream, self.lab_tc]

        self.ed_deepseek_key = QLineEdit()
        self.ed_deepseek_key.setEchoMode(QLineEdit.EchoMode.Password)
        form.addRow("DeepSeek API Key", self.ed_deepseek_key)
        self.chk_interpreter = QCheckBox("顺句口译，保留已读译文并校正数字")
        self.chk_interpreter.setToolTip("按意群续译。识别明确修正数字时原位更新，保留其他已读文字，不插入更正提示。")
        form.addRow("", self.chk_interpreter)
        self.meeting_terms = QWidget()
        fields = QHBoxLayout(self.meeting_terms)
        fields.setContentsMargins(0, 0, 0, 0)
        self.ed_terms = QLineEdit()
        self.ed_terms.setClearButtonEnabled(True)
        self.ed_terms.setPlaceholderText("可选，CSV 或 JSON")
        self.ed_domain = QLineEdit()
        self.ed_domain.setPlaceholderText("领域")
        self.ed_domain.setMaximumWidth(105)
        self.ed_domain.setToolTip("留空仅匹配 general。填写领域名可同时使用该领域与通用术语。")
        choose = QPushButton("选择文件")
        choose.clicked.connect(self._choose_terms)
        fields.addWidget(self.ed_terms, 1)
        fields.addWidget(choose)
        fields.addWidget(self.ed_domain)
        form.addRow("会议术语表", self.meeting_terms)
        self.chk_asr_terms = QCheckBox("同时用会议术语辅助识别（Gemini / Azure Speech）")
        self.chk_asr_terms.setToolTip("开启后会向 Gemini Transcribe 或 Azure Speech 发送当前方向和领域的术语原文及别名。"
                                      "不发送译法或备注。其他识别模型仅在本机进行术语匹配。")
        form.addRow("", self.chk_asr_terms)
        self.chk_interpreter.toggled.connect(lambda _on: self._sync_mt_terms_state())

        # ---- 阿里云百炼极速顺句翻译（dashscope_mt）：复用百炼 Key 与地域 ----
        self.ed_dsmt_key = QLineEdit()
        self.ed_dsmt_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_dsmt_key.setPlaceholderText("sk-…（与「阿里云百炼 Qwen」分节共用，可在此直填）")
        self.ed_dsmt_key.textChanged.connect(
            lambda text: self.ed_qw_key.setText(text) if self.ed_qw_key.text() != text else None
        )
        self.ed_qw_key.textChanged.connect(
            lambda text: self.ed_dsmt_key.setText(text) if self.ed_dsmt_key.text() != text else None
        )
        self.cmb_dsmt_region = QComboBox()
        self.cmb_dsmt_region.addItem("华北2（北京）", "beijing")
        self.cmb_dsmt_region.addItem("新加坡（国际站）", "singapore")
        self._syncing_dashscope_region = False
        self.cmb_dsmt_region.currentIndexChanged.connect(
            lambda _i: self._sync_dashscope_region(self.cmb_dsmt_region, self.cmb_qw_region)
        )
        self.cmb_qw_region.currentIndexChanged.connect(
            lambda _i: self._sync_dashscope_region(self.cmb_qw_region, self.cmb_dsmt_region)
        )
        self.lab_dsmt = QLabel(
            "阿里云百炼极速翻译复用「语音识别 → 阿里云百炼 Qwen」分节的 API Key 与地域，无需重复填密钥。"
            "无已读前缀时走 qwen-mt-flash（~140ms 首字），有前缀时走 qwen-flash 续写（partial）；"
            "模型名可在配置 dashscope.mt_model / mt_prefix_model 调整。"
        )
        self.lab_dsmt.setObjectName("sub")
        self.lab_dsmt.setWordWrap(True)
        form.addRow("百炼 API Key", self.ed_dsmt_key)
        form.addRow("百炼地域", self.cmb_dsmt_region)
        form.addRow("", self.lab_dsmt)
        self.dsmt_rows = [self.ed_dsmt_key, self.cmb_dsmt_region, self.lab_dsmt]

        self.chk_turbo_local = QCheckBox(
            "启用本地 Hy-MT3 极速首译增压（~80ms 先出灰字，云端无缝接管）"
        )
        self.chk_turbo_local.setToolTip(
            "利用本机 Hy-MT3-1.8B-Q4 在首字到达时抢先铺灰字草稿，云端译文到达后无缝接管；"
            "本机模型缺失或不可用时自动静默降级。"
        )
        form.addRow("", self.chk_turbo_local)
        self.turbo_local_rows = [self.chk_turbo_local]

        row = QHBoxLayout()
        self.lab_mt = QLabel("")
        self.lab_mt.setObjectName("sub")
        self.lab_mt.setWordWrap(True)
        btn = QPushButton("测试翻译")
        btn.clicked.connect(self._test_mt)
        self.btn_mt_test = btn
        row.addWidget(btn)
        row.addWidget(self.lab_mt, 1)
        lay.addLayout(row)
        return card

    def _choose_terms(self):
        from ..mt.glossary import Glossary
        path, _ = QFileDialog.getOpenFileName(self, "选择会议术语表", self.ed_terms.text(),
                                              "术语表 (*.csv *.json)")
        if path:
            try:
                glossary = Glossary.load(path)
                errors = glossary.validate()
                if errors or not len(glossary):
                    raise ValueError("；".join(errors[:3]) or "术语表为空")
            except (ValueError, OSError) as exc:
                QMessageBox.warning(self, "无法加载术语表", str(exc))
                return
            self.ed_terms.setText(path)

    @staticmethod
    def _add_numeric_parameter(form, label, box):
        box.setButtonSymbols(box.ButtonSymbols.NoButtons)
        box.setAccessibleName(label)
        row = QHBoxLayout()
        row.setSpacing(4)
        row.addWidget(box, 1)

        decrease = QPushButton("−")
        increase = QPushButton("+")
        for button, action, step in ((decrease, "减小", box.stepDown), (increase, "增大", box.stepUp)):
            button.setAccessibleName(f"{action}{label}")
            button.setToolTip(button.accessibleName())
            button.setAutoDefault(False)
            button.setAutoRepeat(True)
            button.setFixedWidth(34)
            button.setStyleSheet("font-size: 17px; min-height: 28px; padding: 0;")
            button.clicked.connect(step)
            row.addWidget(button)

        def update_buttons():
            decrease.setEnabled(box.value() > box.minimum())
            increase.setEnabled(box.value() < box.maximum())

        box.valueChanged.connect(update_buttons)
        update_buttons()
        form.addRow(label, row)

    @classmethod
    def _integer(cls, form, label, maximum, default_text=None, minimum=0, step=1):
        box = QSpinBox()
        box.setRange(minimum, maximum)
        box.setSingleStep(step)
        if default_text:
            box.setSpecialValueText(default_text)
        cls._add_numeric_parameter(form, label, box)
        return box

    @classmethod
    def _decimal(cls, form, label, maximum, step):
        box = QDoubleSpinBox()
        box.setRange(0.0, maximum)
        box.setSingleStep(step)
        cls._add_numeric_parameter(form, label, box)
        return box

    def _local_form(self, title):
        card, layout = self._card(title)
        form = QFormLayout()
        form.setSpacing(10)
        layout.addLayout(form)
        return card, form

    @staticmethod
    def _model_docs(form, url):
        link = QLabel(f'<a href="{url}">模型文档</a>')
        link.setOpenExternalLinks(True)
        form.addRow(link)

    def _card_local_qwen(self):
        card, form = self._local_form("Qwen3-ASR 1.7B")
        self.ed_qwen_name = self._make_name_edit(asr_key("qwen3_asr"))
        form.addRow("主页显示名称", self.ed_qwen_name)
        hint = QLabel("Qwen3-ASR 走 llama.cpp（GGUF + mmproj），文件放在「识别部署目录 / llamacpp-ab」。")
        hint.setWordWrap(True)
        form.addRow(hint)
        self.ed_qwen_model = QLineEdit()
        self.ed_qwen_model.setPlaceholderText("Qwen3-ASR-1.7B-Q8_0.gguf")
        form.addRow("模型文件", self._path_field(self.ed_qwen_model, directory=False,
                                            filters="GGUF (*.gguf);;所有文件 (*)"))
        self.ed_qwen_mmproj = QLineEdit()
        self.ed_qwen_mmproj.setPlaceholderText("mmproj-Qwen3-ASR-1.7B-Q8_0.gguf")
        form.addRow("音频投影 mmproj", self._path_field(self.ed_qwen_mmproj, directory=False,
                                                     filters="GGUF (*.gguf);;所有文件 (*)"))
        self.qwen_threads = self._integer(form, "CPU 线程", 256, "llama.cpp 默认")
        self._model_docs(form, "https://huggingface.co/ggml-org/Qwen3-ASR-1.7B-GGUF")
        return card

    def _card_local_rumble(self):
        card, form = self._local_form("Rumble-2-Flash")
        self.ed_rumble_name = self._make_name_edit(asr_key("rumble2_flash"))
        form.addRow("主页显示名称", self.ed_rumble_name)
        hint = QLabel("Rumble 走 llama.cpp（GGUF + mmproj），文件放在「识别部署目录 / llamacpp-ab」。")
        hint.setWordWrap(True)
        form.addRow(hint)
        self.ed_rumble_model = QLineEdit()
        self.ed_rumble_model.setPlaceholderText("Rumble-2-Flash-AD-Q5_K_M.gguf")
        form.addRow("模型文件", self._path_field(self.ed_rumble_model, directory=False,
                                            filters="GGUF (*.gguf);;所有文件 (*)"))
        self.ed_rumble_mmproj = QLineEdit()
        self.ed_rumble_mmproj.setPlaceholderText("mmproj-Rumble-2-Flash-Q8_0.gguf")
        form.addRow("音频投影 mmproj", self._path_field(self.ed_rumble_mmproj, directory=False,
                                                     filters="GGUF (*.gguf);;所有文件 (*)"))
        self.rumble_threads = self._integer(form, "CPU 线程", 256, "llama.cpp 默认")
        self.rumble_english_silence = self._integer(form, "英文句末静音", 5000, "跟随全局设置", step=50)
        self.rumble_english_silence.setSuffix(" ms")
        self.rumble_english_silence.setToolTip("英文停顿达到此时长后开始识别。调低会更快出字幕，也更容易在句中断开。")
        self._model_docs(form, "https://huggingface.co/Reson8/Rumble-2-Flash")
        return card

    def _card_local_shared(self):
        card, form = self._local_form("本地运行设置")
        self.ed_local_root = QLineEdit()
        form.addRow("识别部署目录", self._path_field(self.ed_local_root, directory=True))
        self.local_parallel = Choices([("依次运行",False),("同时运行",True)],False)
        form.addRow("本地推理并发", self.local_parallel)
        self.ed_llama_bin = QLineEdit()
        self.ed_llama_bin.setPlaceholderText("<识别部署目录>/llamacpp-ab/llama-bin/llama-server.exe")
        form.addRow("llama-server 路径",
                    self._path_field(self.ed_llama_bin, directory=False,
                                     filters="llama-server (llama-server.exe);;所有文件 (*)"))
        self.cmb_local_mt_model = QComboBox()
        self.cmb_local_mt_model.setEditable(True)
        self.cmb_local_mt_model.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.cmb_local_mt_model.setItemDelegate(PricingDelegate(self.cmb_local_mt_model))
        form.addRow("首页本地翻译模型", self.cmb_local_mt_model)
        return card

    def _card_local_mt(self):
        card, form = self._local_form("本地翻译")
        self.ed_local_mt_name = self._make_name_edit()
        form.addRow("主页显示名称", self.ed_local_mt_name)
        hint = QLabel("HY-MT3 走 llama.cpp（GGUF）。标签只是参数档案，模型文件在下面一行指定。")
        hint.setWordWrap(True)
        form.addRow(hint)
        self.ed_mt_gguf = QLineEdit()
        self.ed_mt_gguf.setToolTip("相对路径按「识别部署目录」解析；也可以填绝对路径。")
        form.addRow("模型文件", self._path_field(self.ed_mt_gguf, directory=False,
                                            filters="GGUF (*.gguf);;所有文件 (*)"))
        self.profile_note = QLabel()
        self.profile_note.setWordWrap(True)
        self.profile_note.setOpenExternalLinks(True)
        self.mt_threads = self._integer(form, "翻译 CPU 线程", 256, "llama.cpp 默认")
        self.mt_ctx = self._integer(form, "上下文长度", 262144, "llama.cpp 默认")
        self.mt_predict = self._integer(form, "最大输出 token 数", 65536, minimum=1)
        self.mt_temperature = self._decimal(form, "采样温度", 2.0, 0.1)
        self.mt_k = self._integer(form, "候选词数 top_k", 65536, "关闭")
        self.mt_p = self._decimal(form, "累计概率 top_p", 1.0, 0.05)
        self.mt_penalty = self._decimal(form, "重复惩罚", 10.0, 0.05)
        self.mt_temperature.setToolTip("较低值倾向于稳定措辞。模型卡推荐 0.7；调成 0 为贪心解码。")
        self.mt_ctx.setToolTip("上下文容纳提示、术语、前文及译文。较大的窗口需要更多内存。")
        self.mt_predict.setToolTip("每次译文的生成上限。过低会截断长句。")
        self.mt_p.setToolTip("累计概率阈值。调低会收窄候选词范围；0 表示不过滤。")
        self.mt_k.setToolTip("每一步保留的候选词数。0 表示不限制。")
        self.mt_penalty.setToolTip("增大可抑制重复；请留意原文中有意义的重复。")
        form.addRow(self.profile_note)
        self.btn_local_mt_test = QPushButton("测试翻译")
        self.btn_local_mt_test.clicked.connect(lambda: self._test_mt(local=True))
        self.lab_local_mt = QLabel()
        self.lab_local_mt.setWordWrap(True)
        form.addRow(self.btn_local_mt_test, self.lab_local_mt)
        return card

    def _store_profile(self):
        if not self._editing_tag:
            return
        params = self._draft_local_mt.parameters(self._editing_tag)
        for name, box in self._profile_boxes.items():
            setattr(params, name, box.value())
        self._draft_local_mt.profiles[self._editing_tag] = asdict(params)
        path = self.ed_mt_gguf.text().strip()
        if path:
            self._draft_local_mt.files[self._editing_tag] = path
        else:
            self._draft_local_mt.files.pop(self._editing_tag, None)

    def _edit_profile(self, tag):
        if not tag or tag == self._editing_tag:
            return
        self._store_profile()
        self._editing_tag = tag
        self.lab_local_mt.clear()
        params = self._draft_local_mt.parameters(tag)
        for name, box in self._profile_boxes.items():
            box.setValue(getattr(params, name))
        self.ed_mt_gguf.setText(str(self._draft_local_mt.files.get(tag, "")))
        self.ed_mt_gguf.setPlaceholderText(LOCAL_MT_FILES.get(tag, "模型文件（GGUF）"))
        if tag in LOCAL_MT_MODELS:
            # “实时”看的是参数量，不是档位顺序：1.8B 的两个量化档都能跟上
            # 说话速度，7B 只能拿来回看/对照。
            use = "本机实时字幕" if tag.startswith("hy-mt3:1.8b") else "离线复译和质量对照"
            self.profile_note.setText(
                f"建议用途：{use}。腾讯部署示例：上下文 8192、输出上限 4096、温度 0.7、"
                "top_p 0.6、top_k 20、重复惩罚 1.05。"
                '<a href="https://github.com/Tencent-Hunyuan/Hy-MT3#inference-and-deployment">官方说明</a>')
        else:
            self.profile_note.setText("自定义标签。模型文件与参数由本页决定。")

    def _active_profile_tag(self):
        combo = self.cmb_local_mt_model
        text = combo.currentText().strip()
        row = combo.findText(text)
        return combo.itemData(row) if row >= 0 else text

    def _select_active_profile(self):
        tag = self._active_profile_tag()
        if tag and ("local_mt", tag) not in self._nav_items:
            self._add_translation_tag(tag)
        if tag:
            self.cmb_local_mt_model.setCurrentIndex(self.cmb_local_mt_model.findData(tag))

    def _make_slider(
        self,
        lo: int,
        hi: int,
        value: int,
        suffix: str,
        zero_text: str = "",
        step: int = 1,
    ):
        """滑块 + 右侧数值。

        原来这里是 QDoubleSpinBox / QSpinBox，上下两个小箭头实测很难点中，
        而且一滚鼠标就改值（虽然已经全局禁掉，但拖动本身也更直观）。
        """
        sld = QSlider(Qt.Orientation.Horizontal)
        sld.setRange(lo, hi)
        sld.setSingleStep(step)
        sld.setPageStep(max(step, (hi - lo) // 10))
        sld.setValue(value)
        lab = QLabel("")
        lab.setObjectName("sub")
        lab.setMinimumWidth(62)
        lab.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        def _upd(v: int) -> None:
            lab.setText(zero_text if (zero_text and v == 0) else f"{v}{suffix}")

        sld.valueChanged.connect(_upd)
        _upd(value)

        box = QWidget()
        h = QHBoxLayout(box)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(8)
        h.addWidget(sld, 1)
        h.addWidget(lab)
        return box, sld

    def _card_overlay(self) -> QFrame:
        card, lay = self._card(
            "字幕条",
            "字幕条靠左显示上一两句原文与译文。拖动边缘或四角：拉高就多显示几段，"
            "压到最矮只剩一段；字号随窗格缩放。",
        )
        form = QFormLayout()
        form.setSpacing(10)

        box, self.sld_ov_width = self._make_slider(320, 3840, 1080, " px", step=20)
        box.setToolTip("整条字幕的宽度。也可直接拖动字幕条边缘。")
        form.addRow("宽度", box)

        box, self.sld_ov_height = self._make_slider(0, 2160, 0, " px", zero_text="随宽度", step=20)
        box.setToolTip("最左边 = 高度随宽度缩放。拖动字幕条上下边缘可固定高度。")
        form.addRow("高度", box)

        box, self.sld_ov_src_font = self._make_slider(50, 200, 100, " %", step=5)
        self.sld_ov_src_font.setAccessibleName("原文字号")
        form.addRow("原文字号", box)

        box, self.sld_ov_font = self._make_slider(50, 200, 100, " %", step=5)
        box.setToolTip("100% 为默认字号。字幕变长时保留字号，优先显示最近的段落。")
        self.sld_ov_font.setAccessibleName("译文字号")
        form.addRow("译文字号", box)

        box, self.sld_ov_opacity = self._make_slider(72, 100, 92, " %")
        box.setToolTip("底色不透明度。低于 72% 字会糊在画面里，所以下限卡住。")
        form.addRow("底色不透明度", box)

        # 段数 / 段距：直接决定"一屏能看到几句"。最左 = 自动，
        # 自动档下拖动字幕条高度就会增减段数。
        box, self.sld_ov_rows = self._make_slider(0, 6, 0, " 段", zero_text="随高度")
        box.setToolTip(
            "字幕条显示几段（一段 = 一句原文 + 它的译文）。\n"
            "最左边 = 随窗口高度自动：拉高就多显示几段，压到最矮只剩一段。"
        )
        form.addRow("显示段数", box)

        box, self.sld_ov_gap = self._make_slider(0, 60, 0, " px", zero_text="随字号", step=2)
        box.setToolTip("一段原文译文与下一段之间的距离。最左边 = 跟随字号自动。")
        form.addRow("段间距", box)

        self.chk_ov_src = QCheckBox("同时显示原文（小字在译文上方）")
        self.chk_ov_src.setToolTip("只看译文时关掉，字幕会更紧凑。")
        form.addRow("", self.chk_ov_src)
        self.chk_ov_dst_bold = QCheckBox("常规译文加粗")
        self.chk_ov_dst_bold.setToolTip(
            "默认不加粗（Normal 400），这样专业术语加粗高亮时层次更分明。"
        )
        form.addRow("", self.chk_ov_dst_bold)
        btn_terms = QPushButton("前往专业术语高亮设置 →")
        btn_terms.clicked.connect(self._goto_terms_page)
        form.addRow("", btn_terms)
        lay.addLayout(form)

        # 实时样品：改上面任一滑块立刻反映出来，不用跑去屏幕上试
        self.preview = SubtitlePreview()
        lay.insertWidget(1,self.preview)
        for w in (
            self.sld_ov_width, self.sld_ov_height, self.sld_ov_src_font, self.sld_ov_font,
            self.sld_ov_opacity, self.sld_ov_rows, self.sld_ov_gap,
        ):
            w.valueChanged.connect(self._refresh_preview)
        self.chk_ov_src.toggled.connect(self._refresh_preview)
        self.chk_ov_dst_bold.toggled.connect(self._refresh_preview)
        self.chk_ov_dst_bold.toggled.connect(self._refresh_terms_preview)

        row = QHBoxLayout()
        btn = QPushButton("按屏幕宽度铺满")
        btn.clicked.connect(self._overlay_full_width)
        self.lab_ov = QLabel("")
        self.lab_ov.setObjectName("sub")
        row.addWidget(btn)
        row.addWidget(self.lab_ov, 1)
        lay.addLayout(row)
        return card

    # ------------------------------------------------------------------ 专业术语
    def _card_terms(self) -> QFrame:
        from ..config import TermsConfig

        card, lay = self._card(
            "专业术语",
            "术语来自本地术语表（L1）与 AI 抽取（L2）。可只做行内高亮，也可同时显示右侧术语框；"
            "「专业术语」工作模式会以术语对为主体显示在字幕位置。",
        )
        self.term_preview = TermPreview()
        lay.insertWidget(1, self.term_preview)
        form = QFormLayout()
        form.setSpacing(8)
        form.addRow(QLabel("① 启用与来源"))
        self.cmb_tr_display = QComboBox()
        for label, value in (
            ("关闭", "off"),
            ("行内高亮", "inline"),
            ("仅右侧术语框", "panel"),
            ("行内高亮 + 右侧术语框", "both"),
        ):
            self.cmb_tr_display.addItem(label, value)
        form.addRow("显示方式", self.cmb_tr_display)
        self.cmb_tr_source = QComboBox()
        for label, value in (
            ("术语表 + AI", "hybrid"),
            ("仅本地术语表", "glossary"),
            ("仅 AI 抽取", "ai"),
        ):
            self.cmb_tr_source.addItem(label, value)
        form.addRow("术语来源", self.cmb_tr_source)
        self.chk_tr_asr = QCheckBox("识别模式下也启用专业术语识别与显示")
        form.addRow("", self.chk_tr_asr)

        form.addRow(QLabel("② 术语表与 AI 抽取"))
        self.ed_tr_glossary = QLineEdit()
        self.ed_tr_glossary.setPlaceholderText("本地 .json / .csv 术语表路径，留空则沿用翻译术语表")
        row = QHBoxLayout()
        row.addWidget(self.ed_tr_glossary, 1)
        btn = QPushButton("浏览…")
        btn.clicked.connect(self._terms_pick_glossary)
        row.addWidget(btn)
        btn_check = QPushButton("校验")
        btn_check.clicked.connect(self._terms_validate_glossary)
        row.addWidget(btn_check)
        btn_tpl = QPushButton("导出模板")
        btn_tpl.clicked.connect(self._terms_export_template)
        row.addWidget(btn_tpl)
        form.addRow("术语表文件", row)
        self.lab_tr_glossary = QLabel("尚未配置术语表")
        self.lab_tr_glossary.setObjectName("sub")
        form.addRow("", self.lab_tr_glossary)
        self.ed_tr_domain = QLineEdit()
        self.ed_tr_domain.setPlaceholderText("领域（可空；如 legal / medical / it）")
        form.addRow("领域", self.ed_tr_domain)
        self.chk_tr_azure_hotwords = QCheckBox("Azure 同传时发送本表原词和别名辅助识别")
        self.chk_tr_azure_hotwords.setToolTip(
            "请先选择本页的术语表文件。下次启动 Azure 实时语音翻译时，按当前语言方向和领域发送热词。"
            "保留手工热词，不发送译名和备注，也不沿用其他翻译词表。"
        )
        self.ed_tr_glossary.textChanged.connect(self._sync_azure_hotwords)
        form.addRow("Azure 热词", self.chk_tr_azure_hotwords)

        self.cmb_tr_ai_provider = QComboBox()
        for label, value in (
            ("自动（独立 DeepSeek 密钥）", "auto"),
            ("DeepSeek（独立密钥，并行抽取）", "deepseek"),
            ("跟随当前 LLM 翻译", "llm"),
            ("自定义 OpenAI 兼容接口", "custom"),
        ):
            self.cmb_tr_ai_provider.addItem(label, value)
        form.addRow("AI 服务商", self.cmb_tr_ai_provider)
        self.cmb_tr_ai_provider.currentIndexChanged.connect(self._terms_update_ai_rows)
        self._tr_ai_custom_box = QWidget()
        _cf = QFormLayout(self._tr_ai_custom_box)
        _cf.setContentsMargins(0, 0, 0, 0)
        _cf.setSpacing(8)
        self.ed_tr_ai_base = QLineEdit()
        self.ed_tr_ai_base.setPlaceholderText("https://api.example.com/v1")
        _cf.addRow("AI 地址", self.ed_tr_ai_base)
        self.ed_tr_ai_key = QLineEdit()
        self.ed_tr_ai_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_tr_ai_key.setPlaceholderText("独立的 AI 密钥（不复用翻译密钥）")
        _cf.addRow("AI 密钥", self.ed_tr_ai_key)
        self.ed_tr_ai_model = QLineEdit()
        self.ed_tr_ai_model.setPlaceholderText("模型名称")
        _cf.addRow("AI 模型", self.ed_tr_ai_model)
        form.addRow(self._tr_ai_custom_box)
        row = QHBoxLayout()
        btn_ai_test = QPushButton("测试术语抽取")
        btn_ai_test.clicked.connect(self._terms_test_ai)
        row.addWidget(btn_ai_test)
        self.lab_tr_ai = QLabel("")
        self.lab_tr_ai.setObjectName("sub")
        row.addWidget(self.lab_tr_ai, 1)
        form.addRow("", row)
        self.spn_tr_ai_timeout = QDoubleSpinBox()
        self.spn_tr_ai_timeout.setRange(1.0, 30.0)
        self.spn_tr_ai_timeout.setDecimals(1)
        self.spn_tr_ai_timeout.setSuffix(" s")
        form.addRow("AI 超时", self.spn_tr_ai_timeout)
        self.spn_tr_ai_max = QSpinBox()
        self.spn_tr_ai_max.setRange(1, 12)
        self.spn_tr_ai_max.setSuffix(" 条/句")
        form.addRow("每句最多术语", self.spn_tr_ai_max)
        self.chk_tr_proper = QCheckBox("抽取专有名词")
        form.addRow("", self.chk_tr_proper)
        self.chk_tr_domain_terms = QCheckBox("抽取专业术语")
        form.addRow("", self.chk_tr_domain_terms)

        form.addRow(QLabel("③ 术语高亮样式"))
        presets = QHBoxLayout()
        self._tr_color_presets = ("#FF6B6B", "#FFB84D", "#4DD0E1", "#5CE6A0", "#C084FC", "#FFFFFF")
        for color in self._tr_color_presets:
            sw = QPushButton("")
            sw.setFixedSize(24, 24)
            sw.setToolTip(color)
            sw.setStyleSheet(
                f"QPushButton {{ background: {color}; border: 1px solid rgba(0,0,0,0.35); border-radius: 6px; }}"
            )
            sw.clicked.connect(lambda _=False, c=color: self._terms_set_color(c))
            presets.addWidget(sw)
        presets.addStretch(1)
        form.addRow("预设颜色", presets)
        self.ed_tr_color = QLineEdit()
        self.ed_tr_color.setMaxLength(7)
        row = QHBoxLayout()
        row.addWidget(self.ed_tr_color, 1)
        btn_color = QPushButton("选颜色…")
        btn_color.clicked.connect(lambda: self._terms_pick_color(self.ed_tr_color))
        row.addWidget(btn_color)
        form.addRow("高亮颜色", row)
        self.cmb_tr_color_mode = QComboBox()
        for label, value in (("统一颜色", "single"), ("同词同色配对", "paired")):
            self.cmb_tr_color_mode.addItem(label, value)
        form.addRow("高亮配色", self.cmb_tr_color_mode)
        self.ed_tr_palette = QLineEdit()
        self.ed_tr_palette.setPlaceholderText("#FF6B6B, #FFB84D, #4DD0E1, #B388FF")
        form.addRow("调色板", self.ed_tr_palette)
        self.chk_tr_bold = QCheckBox("高亮术语加粗")
        form.addRow("", self.chk_tr_bold)
        box, self.spn_tr_scale = self._make_slider(90, 140, 100, " %", step=5)
        self.sld_tr_scale = self.spn_tr_scale
        form.addRow("高亮字号", box)
        self.chk_tr_tint = QCheckBox("高亮术语加底色")
        form.addRow("", self.chk_tr_tint)
        self.cmb_tr_scope = QComboBox()
        for label, value in (
            ("原文与译文同步", "both"), ("仅译文", "dst_only"), ("仅原文", "src_only")
        ):
            self.cmb_tr_scope.addItem(label, value)
        form.addRow("高亮范围", self.cmb_tr_scope)

        form.addRow(QLabel("④ 右侧伴随术语框与纯术语流"))
        self.cmb_tr_panel_vis = QComboBox()
        for label, value in (
            ("出现术语时自动弹出", "auto"), ("始终停靠显示", "always")
        ):
            self.cmb_tr_panel_vis.addItem(label, value)
        form.addRow("术语框可见性", self.cmb_tr_panel_vis)
        self.cmb_tr_panel_side = QComboBox()
        for label, value in (("右侧", "right"), ("左侧", "left")):
            self.cmb_tr_panel_side.addItem(label, value)
        form.addRow("术语框位置", self.cmb_tr_panel_side)
        self.cmb_tr_scroll = QComboBox()
        for label, value in (
            ("行位对齐 + 自底向上", "row_synced"), ("紧凑连续向上", "compact_stream")
        ):
            self.cmb_tr_scroll.addItem(label, value)
        form.addRow("术语框滚动", self.cmb_tr_scroll)
        self.spn_tr_hide = QSpinBox()
        self.spn_tr_hide.setRange(0, 180)
        self.spn_tr_hide.setSingleStep(10)
        self.spn_tr_hide.setSuffix(" s")
        self.spn_tr_hide.setSpecialValueText("不自动隐藏")
        self.spn_tr_hide.valueChanged.connect(self._tr_clamp_hide)
        form.addRow("自动隐藏", self.spn_tr_hide)
        self.spn_tr_width = QSpinBox()
        self.spn_tr_width.setRange(220, 560)
        self.spn_tr_width.setSuffix(" px")
        form.addRow("术语框宽度", self.spn_tr_width)
        self.spn_tr_font = QSpinBox()
        self.spn_tr_font.setRange(12, 40)
        self.spn_tr_font.setSuffix(" px")
        form.addRow("术语框字号", self.spn_tr_font)
        self.chk_tr_panel_bold = QCheckBox("术语框加粗")
        form.addRow("", self.chk_tr_panel_bold)
        self.ed_tr_panel_color = QLineEdit()
        self.ed_tr_panel_color.setPlaceholderText("留空跟随高亮主色")
        row = QHBoxLayout()
        row.addWidget(self.ed_tr_panel_color, 1)
        btn_pcolor = QPushButton("选颜色…")
        btn_pcolor.clicked.connect(lambda: self._terms_pick_color(self.ed_tr_panel_color))
        row.addWidget(btn_pcolor)
        form.addRow("术语框文字颜色", row)
        self.chk_tr_panel_color_follow = QCheckBox("跟随高亮主色")
        form.addRow("", self.chk_tr_panel_color_follow)
        self.chk_tr_explain = QCheckBox("术语框显示释义")
        form.addRow("", self.chk_tr_explain)
        self.spn_tr_max_rows = QSpinBox()
        self.spn_tr_max_rows.setRange(10, 1000)
        self.spn_tr_max_rows.setSuffix(" 条")
        form.addRow("术语框最多保留", self.spn_tr_max_rows)
        lay.addLayout(form)

        self._tr_preview_src = self.term_preview.src_label
        self._tr_preview_dst = self.term_preview.dst_label
        self._tr_widgets = (
            self.cmb_tr_display, self.cmb_tr_source, self.chk_tr_asr,
            self.ed_tr_glossary, self.ed_tr_domain, self.cmb_tr_ai_provider,
            self.ed_tr_ai_base, self.ed_tr_ai_key, self.ed_tr_ai_model,
            self.spn_tr_ai_timeout, self.spn_tr_ai_max, self.chk_tr_proper,
            self.chk_tr_domain_terms, self.ed_tr_color, self.cmb_tr_color_mode,
            self.ed_tr_palette, self.chk_tr_bold, self.spn_tr_scale, self.chk_tr_tint,
            self.cmb_tr_scope, self.cmb_tr_panel_vis, self.cmb_tr_panel_side,
            self.cmb_tr_scroll, self.spn_tr_hide, self.spn_tr_width, self.spn_tr_font,
            self.chk_tr_panel_bold, self.ed_tr_panel_color, self.chk_tr_panel_color_follow,
            self.chk_tr_explain, self.spn_tr_max_rows,
        )
        self.cmb_tr_color_mode.currentIndexChanged.connect(self._refresh_terms_preview)
        self.ed_tr_color.textChanged.connect(self._refresh_terms_preview)
        self.ed_tr_palette.textChanged.connect(self._refresh_terms_preview)
        self.chk_tr_bold.toggled.connect(self._refresh_terms_preview)
        self.spn_tr_scale.valueChanged.connect(self._refresh_terms_preview)
        self.chk_tr_tint.toggled.connect(self._refresh_terms_preview)
        self.cmb_tr_scope.currentIndexChanged.connect(self._refresh_terms_preview)
        for w in (
            self.cmb_tr_display, self.cmb_tr_panel_vis, self.cmb_tr_panel_side,
            self.cmb_tr_scroll, self.chk_tr_panel_bold, self.chk_tr_explain,
        ):
            if isinstance(w, QComboBox):
                w.currentIndexChanged.connect(self._refresh_terms_preview)
            else:
                w.toggled.connect(self._refresh_terms_preview)
        self.ed_tr_panel_color.textChanged.connect(self._refresh_terms_preview)
        self.chk_tr_panel_color_follow.toggled.connect(self._tr_toggle_panel_color)
        self.spn_tr_hide.valueChanged.connect(self._refresh_terms_preview)
        self.spn_tr_width.valueChanged.connect(self._refresh_terms_preview)
        self.spn_tr_font.valueChanged.connect(self._refresh_terms_preview)
        return card

    def _terms_pick_glossary(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择术语表", self.ed_tr_glossary.text().strip(),
            "术语表 (*.json *.csv);;所有文件 (*)",
        )
        if path:
            self.ed_tr_glossary.setText(path)

    def _terms_pick_color(self, edit: QLineEdit) -> None:
        current = QColor(edit.text().strip() or "#FF6B6B")
        chosen = QColorDialog.getColor(current, self, "选择术语颜色")
        if chosen.isValid():
            edit.setText(chosen.name().upper())

    def _terms_set_color(self, color: str) -> None:
        self.ed_tr_color.setText(color)
        self._refresh_terms_preview()

    def _tr_clamp_hide(self, value: int) -> None:
        if 0 < int(value) < 10:
            self.spn_tr_hide.blockSignals(True)
            self.spn_tr_hide.setValue(10)
            self.spn_tr_hide.blockSignals(False)
            self._refresh_terms_preview()

    def _tr_toggle_panel_color(self, checked: bool) -> None:
        if checked:
            self.ed_tr_panel_color.setText("")
        self.ed_tr_panel_color.setEnabled(not checked)
        self._refresh_terms_preview()

    def _terms_update_ai_rows(self, *_args) -> None:
        provider = self.cmb_tr_ai_provider.currentData() or "auto"
        # DeepSeek / 自动 / 自定义都需要独立端点与密钥；仅「跟随当前 LLM 翻译」沿用 mt.llm。
        self._tr_ai_custom_box.setVisible(provider in ("auto", "deepseek", "custom"))
        if provider in ("auto", "deepseek"):
            self.ed_tr_ai_base.setPlaceholderText("https://api.deepseek.com/v1（留空使用默认）")
            self.ed_tr_ai_key.setPlaceholderText("独立的 DeepSeek API Key（不共用翻译密钥）")
            self.ed_tr_ai_model.setPlaceholderText("deepseek-flash（留空使用默认）")
        elif provider == "custom":
            self.ed_tr_ai_base.setPlaceholderText("https://api.example.com/v1")
            self.ed_tr_ai_key.setPlaceholderText("独立的 AI 密钥")
            self.ed_tr_ai_model.setPlaceholderText("模型名称")
        elif provider == "llm":
            self.ed_tr_ai_base.setPlaceholderText("跟随设置 → 翻译 → LLM 接口")
            self.ed_tr_ai_key.setPlaceholderText("跟随设置 → 翻译 → LLM 密钥")
            self.ed_tr_ai_model.setPlaceholderText("跟随设置 → 翻译 → LLM 模型")

    def _terms_validate_glossary(self, *_args) -> None:
        from ..config import resolved_glossary_path
        draft = deepcopy(self.cfg)
        self._collect_terms(draft.terms)
        path = resolved_glossary_path(draft)
        if not path:
            self.lab_tr_glossary.setText("尚未配置术语表（AI 抽取仍可使用）")
            return
        try:
            from ..mt.glossary import Glossary
            glossary = Glossary.load(path)
            self.lab_tr_glossary.setText(f"已加载 {len(glossary.terms)} 条 · {path}")
        except Exception as exc:
            self.lab_tr_glossary.setText(f"术语表无法加载：{exc}")

    def _terms_export_template(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "导出术语表模板", "glossary-template.csv", "CSV 术语表 (*.csv)"
        )
        if not path:
            return
        try:
            from ..mt.glossary import CSV_FIELDS
            import csv
            with open(path, "w", encoding="utf-8-sig", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS, lineterminator="\n")
                writer.writeheader()
                writer.writerow({
                    "source": "Transformer", "target": "Transformer",
                    "src_lang": "auto", "dst_lang": "auto", "domain": "general",
                    "mandatory": "false", "aliases": "Transformers", "note": "",
                })
            self.lab_tr_glossary.setText(f"已导出模板：{path}")
        except OSError as exc:
            self.lab_tr_glossary.setText(f"导出失败：{exc}")

    def _terms_test_ai(self) -> None:
        draft = deepcopy(self.cfg)
        try:
            self._collect_terms(draft.terms)
        except Exception as exc:
            self.lab_tr_ai.setText(f"参数无效：{exc}")
            return
        self.lab_tr_ai.setText("测试中…")

        def work() -> tuple[bool, object]:
            try:
                from ..term_watch import probe_ai
                return True, probe_ai(draft)
            except Exception as exc:
                return False, str(exc)

        def done(result: tuple[bool, object]) -> None:
            ok, payload = result
            if not ok:
                self.lab_tr_ai.setText(f"测试失败：{payload}")
                return
            try:
                items = payload
                if not items:
                    self.lab_tr_ai.setText("未抽取到术语（请检查提示词/模型）")
                    return
                parts = []
                for x in items[:4]:
                    if not isinstance(x, dict):
                        continue
                    src = str(x.get("src") or x.get("source") or "").strip()
                    dst = str(x.get("dst") or x.get("target") or "").strip()
                    if src or dst:
                        parts.append(f"{src}→{dst}" if dst else src)
                preview = "、".join(parts)
                self.lab_tr_ai.setText(f"抽取到 {len(items)} 条：{preview}")
            except Exception as exc:
                self.lab_tr_ai.setText(f"测试失败：{exc}")

        run_background(self, work, done)

    def _refresh_terms_preview(self, *_args) -> None:
        if not hasattr(self, "_tr_preview_src"):
            return
        draft = deepcopy(self.cfg.terms)
        try:
            self._collect_terms(draft)
        except Exception:
            draft = self.cfg.terms
        dst_bold = (
            bool(self.chk_ov_dst_bold.isChecked())
            if hasattr(self, "chk_ov_dst_bold")
            else bool(self.cfg.ui.overlay_dst_bold)
        )
        if hasattr(self, "term_preview"):
            self.term_preview.refresh(draft, dst_bold=dst_bold)

    def _sync_azure_hotwords(self, path: str) -> None:
        self.chk_tr_azure_hotwords.setEnabled(bool(path.strip()))
        if not path.strip():
            self.chk_tr_azure_hotwords.setChecked(False)

    def _load_terms(self, terms) -> None:
        def select(cmb: QComboBox, value: str) -> None:
            idx = cmb.findData(value)
            if idx >= 0:
                cmb.setCurrentIndex(idx)

        select(self.cmb_tr_display, terms.display_mode)
        select(self.cmb_tr_source, terms.source_mode)
        self.chk_tr_asr.setChecked(bool(terms.enable_in_asr_mode))
        self.ed_tr_glossary.setText(terms.glossary_path)
        self.ed_tr_domain.setText(terms.glossary_domain)
        self.chk_tr_azure_hotwords.setChecked(terms.azure_translate_hotwords)
        self._sync_azure_hotwords(self.ed_tr_glossary.text())
        select(self.cmb_tr_ai_provider, terms.ai_provider)
        self._terms_update_ai_rows()
        self.ed_tr_ai_base.setText(terms.ai_base_url)
        self.ed_tr_ai_key.setText(terms.ai_api_key)
        self.ed_tr_ai_model.setText(terms.ai_model)
        self.spn_tr_ai_timeout.setValue(float(terms.ai_timeout_s))
        self.spn_tr_ai_max.setValue(int(terms.ai_max_terms_per_sentence))
        self.chk_tr_proper.setChecked(bool(terms.ai_extract_proper_nouns))
        self.chk_tr_domain_terms.setChecked(bool(terms.ai_extract_domain_terms))
        self.ed_tr_color.setText(str(terms.highlight_color or "#FF6B6B"))
        select(self.cmb_tr_color_mode, terms.color_mode)
        self.ed_tr_palette.setText(", ".join(terms.paired_palette or []))
        self.chk_tr_bold.setChecked(bool(terms.highlight_bold))
        self.spn_tr_scale.setValue(int(terms.inline_font_scale))
        self.chk_tr_tint.setChecked(bool(terms.inline_bg_tint))
        select(self.cmb_tr_scope, terms.inline_scope)
        select(self.cmb_tr_panel_vis, terms.panel_visibility)
        select(self.cmb_tr_panel_side, terms.panel_side)
        select(self.cmb_tr_scroll, terms.panel_scroll_policy)
        self.spn_tr_hide.setValue(int(terms.panel_auto_hide_s))
        self.spn_tr_width.setValue(int(terms.panel_width))
        self.spn_tr_font.setValue(int(terms.panel_font_px))
        self.chk_tr_panel_bold.setChecked(bool(terms.panel_bold))
        follow_panel = not str(terms.panel_color or "").strip()
        self.chk_tr_panel_color_follow.setChecked(follow_panel)
        self.ed_tr_panel_color.setEnabled(not follow_panel)
        self.ed_tr_panel_color.setText(str(terms.panel_color or ""))
        self.chk_tr_explain.setChecked(bool(terms.panel_show_explain))
        self.spn_tr_max_rows.setValue(int(terms.panel_max_rows))
        self._terms_validate_glossary()
        self._refresh_terms_preview()

    def _collect_terms(self, terms) -> None:
        from ..config import TermsConfig, _color_or

        defaults = TermsConfig()
        terms.display_mode = self.cmb_tr_display.currentData() or "off"
        terms.source_mode = self.cmb_tr_source.currentData() or "hybrid"
        terms.enable_in_asr_mode = self.chk_tr_asr.isChecked()
        terms.glossary_path = self.ed_tr_glossary.text().strip()
        terms.glossary_domain = self.ed_tr_domain.text().strip()
        terms.azure_translate_hotwords = self.chk_tr_azure_hotwords.isChecked()
        terms.ai_provider = self.cmb_tr_ai_provider.currentData() or "auto"
        terms.ai_base_url = self.ed_tr_ai_base.text().strip()
        terms.ai_api_key = self.ed_tr_ai_key.text().strip()
        terms.ai_model = self.ed_tr_ai_model.text().strip()
        terms.ai_timeout_s = float(self.spn_tr_ai_timeout.value())
        terms.ai_max_terms_per_sentence = int(self.spn_tr_ai_max.value())
        terms.ai_extract_proper_nouns = self.chk_tr_proper.isChecked()
        terms.ai_extract_domain_terms = self.chk_tr_domain_terms.isChecked()
        terms.highlight_color = _color_or(self.ed_tr_color.text().strip(), defaults.highlight_color)
        terms.color_mode = self.cmb_tr_color_mode.currentData() or "single"
        raw_palette = [
            p.strip() for p in self.ed_tr_palette.text().replace("，", ",").split(",")
            if p.strip()
        ]
        cleaned_palette = [c for c in (_color_or(p, "") for p in raw_palette) if c]
        terms.paired_palette = cleaned_palette or list(defaults.paired_palette)
        terms.highlight_bold = self.chk_tr_bold.isChecked()
        terms.inline_font_scale = int(self.spn_tr_scale.value())
        terms.inline_bg_tint = self.chk_tr_tint.isChecked()
        terms.inline_scope = self.cmb_tr_scope.currentData() or "both"
        terms.panel_visibility = self.cmb_tr_panel_vis.currentData() or "auto"
        terms.panel_side = self.cmb_tr_panel_side.currentData() or "right"
        terms.panel_scroll_policy = self.cmb_tr_scroll.currentData() or "row_synced"
        terms.panel_auto_hide_s = int(self.spn_tr_hide.value())
        terms.panel_width = int(self.spn_tr_width.value())
        terms.panel_font_px = int(self.spn_tr_font.value())
        terms.panel_bold = self.chk_tr_panel_bold.isChecked()
        terms.panel_color = (
            "" if self.chk_tr_panel_color_follow.isChecked()
            else _color_or(self.ed_tr_panel_color.text().strip(), "", allow_empty=True)
        )
        terms.panel_show_explain = self.chk_tr_explain.isChecked()
        terms.panel_max_rows = int(self.spn_tr_max_rows.value())

    def _refresh_preview(self) -> None:
        self.preview.refresh(
            int(self.sld_ov_width.value()),
            int(self.sld_ov_height.value()),
            self.sld_ov_opacity.value() / 100.0,
            self.chk_ov_src.isChecked(),
            asr_only=self.cfg.mode == "asr", font_scale=self.sld_ov_font.value(),
            source_scale=self.sld_ov_src_font.value(),
            rows=int(self.sld_ov_rows.value()),
            row_gap_px=int(self.sld_ov_gap.value()),
            dst_bold=bool(self.chk_ov_dst_bold.isChecked()),
        )

    def _goto_terms_page(self) -> None:
        item = self._nav_items.get(("terms", ""))
        if item is not None:
            self.navigation.setCurrentItem(item)

    def _overlay_full_width(self) -> None:
        """一个动作把宽度设成屏宽的 80%——大部分人想要的就是这个。"""
        from PySide6.QtGui import QGuiApplication

        scr = QGuiApplication.primaryScreen()
        if scr is None:
            return
        w = int(scr.availableGeometry().width() * 0.8)
        self.sld_ov_width.setValue(max(480, min(3840, w)))
        self.lab_ov.setText(f"已设为 {self.sld_ov_width.value()} px（屏宽的 80%）")

    # ------------------------------------------------------------------ 行为
    def _toggle_baidu_secret(self, on: bool) -> None:
        mode = QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password
        self.ed_apikey.setEchoMode(mode)
        self.ed_secret.setEchoMode(mode)

    def _load(self) -> None:
        b = self.cfg.baidu
        self.ed_appid.setText(b.app_id)
        self.ed_apikey.setText(b.api_key)
        self.ed_secret.setText(b.secret_key)

        self._fill_fields()

        self.chk_auto_update.setChecked(self.cfg.update.check_on_start)

        self.ed_fy_appid.setText(self.cfg.fanyi.app_id)
        self.ed_fy_secret.setText(self.cfg.fanyi.secret_key)

        names = getattr(self.cfg.model_visibility, "names", {}) or {}
        self._name_drafts = {
            str(key): str(value).strip()
            for key, value in names.items()
            if isinstance(key, str) and isinstance(value, str) and value.strip()
        }
        self._name_field_keys = {}
        self.ed_qwen_name.setText(self._name_drafts.get(asr_key("qwen3_asr"), ""))
        self.ed_rumble_name.setText(self._name_drafts.get(asr_key("rumble2_flash"), ""))

        self._refresh_visibility()
        self._load_terms(self.cfg.terms)
        self._refresh_preview()

    def _collect_model_visibility(self, cfg: AppConfig) -> None:
        """把设置页每个模型名前的勾选状态收进配置（只记未勾选的键）。"""
        cfg.model_visibility.hidden = [
            key for key, item in self._model_items.items()
            if item.checkState(0) != Qt.CheckState.Checked
        ]

    def _collect_model_names(self, cfg: AppConfig) -> None:
        """把各模型页「主页显示名称」收进配置；留空的模型不写，恢复默认名。"""
        for edit in (self.ed_asr_name, self.ed_mt_name, self.ed_local_mt_name):
            key = self._name_field_keys.get(id(edit), "")
            if key:
                self._set_name_draft(key, edit.text())
        self._set_name_draft(asr_key("qwen3_asr"), self.ed_qwen_name.text())
        self._set_name_draft(asr_key("rumble2_flash"), self.ed_rumble_name.text())
        cfg.model_visibility.names = {
            key: value for key, value in self._name_drafts.items() if value.strip()
        }

    @staticmethod
    def _hidden_active_names(cfg: AppConfig) -> list[str]:
        """主页当前正在使用、却在设置里被取消勾选的模型名。"""
        hidden = set(cfg.model_visibility.hidden)
        names: list[str] = []
        if asr_key(cfg.asr.provider) in hidden:
            names.append(display_label(cfg, asr_key(cfg.asr.provider)))
        if cfg.mt.provider != "passthrough":
            choice = ("local/" + cfg.local_mt.model
                      if cfg.mt.provider == "llamacpp" else cfg.mt.provider)
            if mt_key(choice) in hidden:
                names.append(display_label(cfg, mt_key(choice)))
        return names

    @staticmethod
    def _select(cmb: QComboBox, value: str) -> None:
        idx = cmb.findData(value)
        if idx >= 0:
            cmb.setCurrentIndex(idx)

    def _sync_dashscope_region(self, source: QComboBox, target: QComboBox) -> None:
        """两处百炼地域下拉框双向同步（防递归，不串写其他配置）。"""
        if getattr(self, "_syncing_dashscope_region", False):
            return
        val = source.currentData() or "beijing"
        if target.currentData() == val:
            return
        self._syncing_dashscope_region = True
        prev = target.blockSignals(True)
        try:
            self._select(target, val)
        finally:
            target.blockSignals(prev)
            self._syncing_dashscope_region = False

    def _sync_mt_terms_state(self) -> None:
        """统一刷新翻译页术语/ASR 辅助控件的可见性与启用状态（加载/切页/切换开关共用）。"""
        mt = self._mt_editor
        supports_terms = mt in ("deepseek", "dashscope_mt")
        self.chk_interpreter.setVisible(mt == "deepseek")
        self.chk_asr_terms.setVisible(supports_terms)
        self.meeting_terms.setVisible(supports_terms)
        lab_terms = self.form_mt.labelForField(self.meeting_terms)
        if lab_terms is not None:
            lab_terms.setVisible(supports_terms)
        # 百炼极速翻译始终可用；DeepSeek 严格按当前 chk_interpreter 勾选状态决定启用/禁用。
        terms_enabled = True if mt == "dashscope_mt" else bool(self.chk_interpreter.isChecked())
        self.meeting_terms.setEnabled(supports_terms and terms_enabled)
        self.chk_asr_terms.setEnabled(supports_terms and terms_enabled)

    def _on_google_model_changed(self, _index: int | None = None) -> None:
        model = self.cmb_g_model.currentData()
        area = self.cmb_g_area.currentData()
        auto_switched: tuple[str, str] | None = None
        if model and area:
            target = google_compatible_location(model, area, self.cfg.mt.source_lang)
            if target != area:
                prev = self.cmb_g_area.blockSignals(True)
                try:
                    self._select(self.cmb_g_area, target)
                finally:
                    self.cmb_g_area.blockSignals(prev)
                if self.cmb_g_area.currentData() == target:
                    auto_switched = (area, target)
        self._sync_google_hint(auto_switched=auto_switched)

    def _sync_google_hint(
        self,
        _index: int | None = None,
        *,
        auto_switched: tuple[str, str] | None = None,
    ) -> None:
        model = self.cmb_g_model.currentData()
        area = self.cmb_g_area.currentData()
        if not model or not area:
            return
        ok, note = google_check(model, area, self.cfg.mt.source_lang)
        if ok is True:
            text = f"✓ {note}"
        elif ok is False:
            text = f"✗ {note}——{google_suggest(model, area)}"
        else:
            text = f"· {note}"
        if auto_switched is not None:
            old_area, new_area = auto_switched
            text += f"（已自动将区域从 {old_area} 切到 {new_area}）"
        if self._ping_rows:
            from ..netprobe import ranked

            order = ranked(self._ping_rows)
            # 只报「当前模型能用的」节点里最快的——报全网最快没意义，
            # chirp_3 用不了亚太节点，那样的第一名只会误导。
            usable = [(l, m) for l, m in order if google_check(model, l, self.cfg.mt.source_lang)[0] is not False]
            if usable:
                # 报前三名而不是只报第一：单次握手噪声大，第一名未必稳定
                top = "  ".join(f"{l} {m:.0f}" for l, m in usable[:3])
                text += (
                    f"\n实测网络（{model} 可用）：{top}"
                    f"  ｜{len(order)} 个可达，{len(usable)} 个能跑 {model}"
                )
        self.lab_google.setText(text)

    def _ping_google(self) -> None:
        if not self.btn_g_ping.isEnabled():
            return
        self.btn_g_ping.setEnabled(False)
        self.btn_g_ping.setText("测速中…")
        self.lab_google.setText("正在测各节点的握手延迟，通常 5–10 秒…")
        def measure() -> list:
            try:
                from ..netprobe import probe_all

                return probe_all(times=3)
            except Exception:
                return []

        run_background(self, measure, self._on_ping_done)

    def _on_ping_done(self, rows) -> None:
        self.btn_g_ping.setEnabled(True)
        self.btn_g_ping.setText("测速")
        self._ping_rows = rows or []
        from ..netprobe import ranked

        order = ranked(self._ping_rows)
        if not order:
            self.lab_google.setText("✗ 所有节点都连不上，先检查代理是否开着")
            return
        self._sync_google_hint()
        model = self.cmb_g_model.currentData()
        usable = [(l, m) for l, m in order if google_check(model, l, self.cfg.mt.source_lang)[0] is not False]
        if not usable:
            self.lab_google.setText(
                self.lab_google.text() + f"\n注意：没有一个可达节点能跑 {model}，得换模型"
            )

    def _fill_fields(self) -> None:
        """把 config 里的值灌进控件。**只在打开设置页时调一次。**

        原来这段和 `_refresh_visibility` 混在一起，结果是：改完密钥还没保存，
        随手切一下引擎下拉，所有输入框就被 config 里的旧值覆盖回去。
        """

        az = self.cfg.azure
        self.ed_az_ep.setText(az.endpoint)
        self.ed_az_key.setText(az.api_key)
        self.ed_az_dep.setText(az.deployment)
        self.ed_mai_key.setText(self.cfg.azure_mai.api_key)
        self.ed_mai_region.setText(self.cfg.azure_mai.sdk_region)
        self.ed_az_region.setText(az.region)
        self.ed_az_lang.setText(az.language)
        self.ed_az_phr.setText("、".join(az.phrases) if az.phrases else "")

        self.ed_ali_ak.setText(self.cfg.aliyun.access_key_id)
        self.ed_ali_sk.setText(self.cfg.aliyun.access_key_secret)
        self.ed_ali_app.setText(self.cfg.aliyun.app_key)
        self.ed_ali_app_en.setText(self.cfg.aliyun.app_key_en)
        self.ed_ali_app_yue.setText(self.cfg.aliyun.app_key_yue)
        self.ed_ali_area.setText(self.cfg.aliyun.area)
        self.ed_ali_vocab.setText(self.cfg.aliyun.vocabulary_id)

        self.ed_volc_key.setText(self.cfg.volc.api_key)
        self.ed_volc_id.setText(self.cfg.volc.app_id)
        self.ed_volc_tok.setText(self.cfg.volc.access_token)
        i = self.cmb_volc_res.findData(self.cfg.volc.resource_id)
        if i >= 0:
            self.cmb_volc_res.setCurrentIndex(i)

        self.ed_g_sa.setText(self.cfg.google.service_account_file)
        self.ed_g_tok.setText(self.cfg.google.access_token)
        prev_model = self.cmb_g_model.blockSignals(True)
        prev_area = self.cmb_g_area.blockSignals(True)
        try:
            self._select(self.cmb_g_model, self.cfg.google.model or DEFAULT_MODEL)
            self._select(self.cmb_g_area, self.cfg.google.area or DEFAULT_LOCATION)
        finally:
            self.cmb_g_model.blockSignals(prev_model)
            self.cmb_g_area.blockSignals(prev_area)
        self._sync_google_hint()

        gem = self.cfg.gemini_transcribe
        self.ed_gem_key.setText(gem.api_key)
        self._select(self.cmb_gem_mode, (gem.mode or "VERBATIM").strip().upper())
        self.chk_gem_auto_lang.setChecked(bool(gem.auto_language))
        self.ed_gem_phr.setText("、".join(gem.phrases) if gem.phrases else "")
        self.ed_gem_url.setText(gem.url)

        self.ed_qw_key.setText(self.cfg.dashscope.api_key)
        self.ed_dsmt_key.setText(self.cfg.dashscope.api_key)
        self.ed_qw_ws.setText(self.cfg.dashscope.workspace_id)
        self.ed_qw_url.setText(self.cfg.dashscope.url)
        self._select(self.cmb_qw_region, self.cfg.dashscope.region or "beijing")
        self._select(self.cmb_dsmt_region, self.cfg.dashscope.region or "beijing")
        self._select(self.cmb_qw_td, self.cfg.dashscope.turn_detection or "server_vad")
        self.ed_qw_phr.setText(
            "，".join(f"{k}={v}" for k, v in (self.cfg.dashscope.phrases or {}).items())
        )

        self.ed_tc_key.setText(self.cfg.tencent.api_key)
        self.ed_tc_model.setText(self.cfg.tencent.model)
        self.ed_tc_base.setText(self.cfg.tencent.base_url)
        self.chk_tc_stream.setChecked(self.cfg.tencent.streaming)
        self.ed_deepseek_key.setText(self.cfg.deepseek.api_key)
        self.chk_interpreter.setChecked(self.cfg.deepseek.interpreter)
        self.chk_turbo_local.setChecked(bool(getattr(self.cfg.deepseek, "turbo_local_draft", False)))
        self.chk_asr_terms.setChecked(self.cfg.deepseek.asr_terms)
        self.ed_terms.setText(self.cfg.deepseek.glossary_path)
        self.ed_domain.setText(self.cfg.deepseek.glossary_domain)
        self._sync_mt_terms_state()
        local = self.cfg.local_inference
        self.ed_local_root.setText(self.cfg.asr.local_model_root)
        self.local_parallel.setCurrentIndex(int(local.parallel))
        self.qwen_threads.setValue(local.asr_threads if local.qwen_threads is None else local.qwen_threads)
        self.rumble_threads.setValue(local.asr_threads if local.rumble_threads is None else local.rumble_threads)
        self.rumble_english_silence.setValue(local.rumble_english_silence_ms)
        self.ed_rumble_model.setText(local.llama_model)
        self.ed_rumble_mmproj.setText(local.llama_mmproj)
        self.ed_qwen_model.setText(local.llama_qwen_model)
        self.ed_qwen_mmproj.setText(local.llama_qwen_mmproj)
        self.ed_llama_bin.setText(local.llama_bin)
        self._draft_local_mt = deepcopy(self.cfg.local_mt)
        self._editing_tag = ""
        self._profile_boxes = dict(threads=self.mt_threads, ctx=self.mt_ctx,
                                   temperature=self.mt_temperature, num_predict=self.mt_predict,
                                   top_k=self.mt_k, top_p=self.mt_p, repeat_penalty=self.mt_penalty)
        self.cmb_local_mt_model.setCurrentIndex(self.cmb_local_mt_model.findData(self.cfg.local_mt.model))
        self.cmb_local_mt_model.activated.connect(self._select_active_profile)
        self.cmb_local_mt_model.lineEdit().editingFinished.connect(self._select_active_profile)

        ui = self.cfg.ui
        self.sld_ov_src_font.setValue(ui.overlay_source_font_scale)
        self.sld_ov_font.setValue(ui.overlay_font_scale)
        self.sld_ov_width.setValue(int(ui.overlay_width))
        self.sld_ov_height.setValue(int(getattr(ui, "overlay_height", 0) or 0))
        self.sld_ov_opacity.setValue(int(round(float(ui.overlay_opacity) * 100)))
        self.sld_ov_rows.setValue(int(getattr(ui, "overlay_rows", 0) or 0))
        self.sld_ov_gap.setValue(int(getattr(ui, "overlay_row_gap", 0) or 0))
        self.chk_ov_src.setChecked(bool(ui.show_source))
        self.chk_ov_dst_bold.setChecked(bool(getattr(ui, "overlay_dst_bold", False)))

    def _refresh_visibility(self) -> None:
        """只决定「哪些行该显示」，绝不回写控件值。"""
        asr = self._asr_editor
        # 注意：这里不能用 w.isVisible() 回读——窗口还没 show 时它恒为 False，
        # 会把标签永久隐藏（踩过一次）。必须用"期望值"显式设置。
        members = self.cfg.asr.members or [
            {"provider": "baidu", "role": "both"},
        ]
        self.lab_ensemble.setText(
            "、".join(f"{m.get('provider')}({m.get('role')})" for m in members)
        )
        for w, want in (
            (self.lab_ensemble, asr == "ensemble"),
        ):
            w.setVisible(want)
            lab = self.form_asr.labelForField(w)
            if lab is not None:
                lab.setVisible(want)
        for rows, targets in (
            (self.baidu_rows, ("baidu",)),
            (self.ali_rows, ("aliyun",)),
            (self.volc_rows, ("volc",)),
            (self.g_rows, ("google",)),
            (self.gem_rows, ("gemini_transcribe",)),
            (self.qw_rows, ("qwen_translate",)),
        ):
            for w in rows:
                want = asr in targets or (rows is self.qw_rows and asr == "qwen_cloud_asr" and w in self.qw_asr_rows)
                w.setVisible(want)
                lab = self.form_asr.labelForField(w)
                if lab is not None:
                    lab.setVisible(want)
        if asr == "google":
            self._sync_google_hint()

        for w in self.az_rows + self.mai_rows:
            if w in self.mai_rows:
                want = asr == "azure_mai_sdk"
            else:
                want = w is not self.ed_az_dep and asr in ("azure_speech", "azure_translate")
            w.setVisible(want)
            lab = self.form_asr.labelForField(w)
            if lab is not None:
                lab.setVisible(want)

        mt = self._mt_editor
        for w in self.tc_rows:
            w.setVisible(mt == "tencent_mt")
            lab = self.form_mt.labelForField(w)
            if lab is not None:
                lab.setVisible(mt == "tencent_mt")
        for w in self.fy_rows:
            w.setVisible(mt == "baidu")
            lab = self.form_mt.labelForField(w)
            if lab is not None:
                lab.setVisible(mt == "baidu")
        self._sync_mt_terms_state()
        self.ed_deepseek_key.setVisible(mt == "deepseek")
        self.form_mt.labelForField(self.ed_deepseek_key).setVisible(mt == "deepseek")
        for w in self.dsmt_rows:
            w.setVisible(mt == "dashscope_mt")
            lab = self.form_mt.labelForField(w)
            if lab is not None:
                lab.setVisible(mt == "dashscope_mt")
        for w in self.turbo_local_rows:
            want = mt in ("deepseek", "dashscope_mt")
            w.setVisible(want)
            lab = self.form_mt.labelForField(w)
            if lab is not None:
                lab.setVisible(want)

    def _run_service_check(
        self, button: QPushButton, label: QLabel, check: Callable[[], str],
    ) -> None:
        if button in self._checking or not button.isEnabled():
            return
        self._checking.add(button)
        button.setEnabled(False)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setText("正在测试连接…")

        def worker() -> str:
            try:
                return check()
            except Exception as exc:
                # 本地模型报的是"缺哪个 GGUF / 端口被谁占了"，云端报的是凭证与网络，
                # 把原始信息带出来，别让用户对着一句笼统的"连接失败"猜。
                detail = str(exc)[:200] or "请检查凭证、服务地址和网络。"
                return f"连接失败（{type(exc).__name__}）：{detail}"

        run_background(self, worker, lambda result: self._show_service_result(button, label, result))

    def _show_service_result(self, button: QPushButton, label: QLabel, result: str) -> None:
        self._checking.discard(button)
        button.setEnabled(True)
        if button is self.btn_mt_test:
            if self._mt_editor != self._tested_mt:
                label.clear()
                return
        if button is self.btn_local_mt_test and self._editing_tag != self._tested_tag:
            label.clear()
            return
        label.setText(result)

    def _test_baidu(self) -> None:
        appid = self.ed_appid.text().strip()
        key = self.ed_apikey.text().strip()
        secret = self.ed_secret.text().strip()
        if not (appid and key and secret):
            self.lab_baidu.setText("填写 AppID、API Key 和 Secret Key 后再测试。")
            return

        def check() -> str:
            import httpx

            response = httpx.post(
                "https://openapi.baidu.com/oauth/2.0/token",
                params={"grant_type": "client_credentials", "client_id": key, "client_secret": secret},
                timeout=10,
            )
            data = response.json()
            if "access_token" in data:
                days = int(data.get("expires_in", 0)) / 86400
                return f"凭证有效，令牌有效期 {days:.0f} 天。"
            return "凭证验证失败，请核对 API Key 和 Secret Key。"

        self._run_service_check(self.btn_baidu_test, self.lab_baidu, check)

    def _test_qwen(self) -> None:
        key = self.ed_qw_key.text().strip()
        if not key:
            self.lab_qw.setText("先填写 API Key。")
            return
        cfg = replace(
            self.cfg.dashscope,
            api_key=key,
            region=self.cmb_qw_region.currentData() or "beijing",
            workspace_id=self.ed_qw_ws.text().strip(),
            url=self.ed_qw_url.text().strip(),
        )

        def check() -> str:
            import json
            import time

            import websocket

            ws = websocket.create_connection(
                cfg.url.strip() or f"{cfg.endpoint()}?model={cfg.model}",
                header=[f"Authorization: Bearer {key}"], timeout=8,
            )
            try:
                ws.send(json.dumps({
                    "type": "session.update",
                    "session": {"output_modalities": ["text"], "translation": {"language": "en"}},
                }))
                deadline = time.monotonic() + 6
                while (remaining := deadline - time.monotonic()) > 0:
                    ws.settimeout(remaining)
                    raw = ws.recv()
                    if not raw:
                        break
                    kind = json.loads(raw).get("type")
                    if kind == "session.updated":
                        return "连接成功，模型可用。"
                    if kind == "error":
                        return "服务拒绝建立会话，请检查 API Key、地域和工作空间。"
                return "已连接，尚未收到会话确认。请检查模型是否已开通。"
            finally:
                ws.close()

        self._run_service_check(self.btn_qw_test, self.lab_qw, check)

    def _test_gemini_transcribe(self) -> None:
        draft = deepcopy(self.cfg)
        self._collect(draft)
        gem = draft.gemini_transcribe
        if not gem.ready():
            self.lab_gem.setText("请先填写 Gemini API Key（或设置 GEMINI_API_KEY）。")
            return

        def check() -> str:
            import json
            import time

            import websocket

            from ..asr.gemini_transcribe import (
                GeminiTranscribeAsr,
                _parse_close_payload,
                _sanitize_error,
            )
            from ..netprobe import ws_proxy_options

            adapter = GeminiTranscribeAsr(draft.asr, gem, source_lang=draft.mt.source_lang)
            url = adapter.url()
            secret = gem.resolved_key()
            ws = websocket.create_connection(
                url,
                header=adapter.headers(),
                timeout=8,
                **ws_proxy_options(url),
            )
            try:
                ws.send(json.dumps(adapter.setup_frame(), ensure_ascii=False))
                deadline = time.monotonic() + 8.0
                while (remaining := deadline - time.monotonic()) > 0:
                    if hasattr(ws, "settimeout"):
                        ws.settimeout(remaining)
                    if hasattr(ws, "recv_data"):
                        opcode, raw = ws.recv_data(control_frame=True)
                        if opcode == 8:
                            code, reason = _parse_close_payload(raw)
                            detail = f"：{reason}" if reason else ""
                            return _sanitize_error(f"连接被关闭（{code}{detail}）", secret)
                        if opcode in (9, 10):
                            continue
                    else:
                        raw = ws.recv()
                        if not raw:
                            break
                    if isinstance(raw, (bytes, bytearray)):
                        raw = raw.decode("utf-8", "replace")
                    obj = json.loads(raw)
                    if isinstance(obj, dict) and "setupComplete" in obj:
                        return "连接成功，gemini-transcribe-live-1 会话已就绪。"
                    if isinstance(obj, dict) and "error" in obj:
                        err = obj.get("error") or {}
                        msg = err.get("message") if isinstance(err, dict) else str(err)
                        return _sanitize_error(f"服务端错误：{msg}", secret)
                return "已连接，但未收到 setupComplete 确认。"
            finally:
                try:
                    ws.close()
                except Exception:
                    pass

        self._run_service_check(self.btn_gem_test, self.lab_gem, check)

    def _test_mt(self, *, local=False) -> None:
        button = self.btn_local_mt_test if local else self.btn_mt_test
        label = self.lab_local_mt if local else self.lab_mt
        if button in self._checking:
            return
        provider = "llamacpp" if local else self._mt_editor
        if local:
            self._tested_tag = self._editing_tag
        else:
            self._tested_mt = provider
        if provider == "baidu":
            label.setText("百度翻译使用独立的翻译 AppID 和密钥。")
            return
        if provider == "dashscope_mt" and not self.ed_dsmt_key.text().strip():
            label.setText("先填写阿里云百炼 API Key（sk- 开头）。")
            return

        cfg = deepcopy(self.cfg)
        self._collect(cfg)
        cfg.mt.provider = provider
        if local:
            cfg.local_mt.model = self._editing_tag
        cfg.mt.source_lang, cfg.mt.target_lang = "zh", "en"

        def check() -> str:
            from ..providers import get_mt

            translator = get_mt(provider)(cfg)
            try:
                sample = "会议上午九点开始。"
                if provider in ("deepseek", "dashscope_mt") or (provider == "tencent_mt" and cfg.tencent.streaming):
                    result = translator.translate_stream(sample)
                else:
                    result = translator.translate(sample)
            finally:
                if close := getattr(translator, "close", None):
                    close()
            return f"连接成功 · {result[:90]}" if result else "服务已响应，翻译结果为空。"

        self._run_service_check(button, label, check)

    # ------------------------------------------------------------------ 保存
    def _collect(self, cfg: AppConfig) -> None:
        self.appearance.collect(cfg.ui)
        self._collect_terms(cfg.terms)
        self._collect_model_visibility(cfg)
        self._collect_model_names(cfg)
        self._collect_model_order(cfg)
        cfg.update.check_on_start = self.chk_auto_update.isChecked()
        cfg.baidu.app_id = self.ed_appid.text().strip()
        cfg.baidu.api_key = self.ed_apikey.text().strip()
        cfg.baidu.secret_key = self.ed_secret.text().strip()

        # 百度的模型号（dev_pid）由语言决定，没有独立控件；
        # 中/英/粤三档的映射在 capabilities.BAIDU_PID 里。
        if cfg.asr.provider == "baidu":
            cfg.asr.dev_pid = caps.BAIDU_PID.get(
                cfg.mt.source_lang, caps.BAIDU_PID["zh"]
            )
        cfg.azure.endpoint = self.ed_az_ep.text().strip()
        cfg.azure.api_key = self.ed_az_key.text().strip()
        cfg.azure.deployment = self.ed_az_dep.text().strip()
        cfg.azure_mai.api_key = self.ed_mai_key.text().strip()
        cfg.azure_mai.sdk_region = self.ed_mai_region.text().strip().lower()
        cfg.ui.overlay_source_font_scale = self.sld_ov_src_font.value()
        cfg.ui.overlay_font_scale = self.sld_ov_font.value()
        cfg.ui.overlay_width = int(self.sld_ov_width.value())
        cfg.ui.overlay_height = int(self.sld_ov_height.value())
        cfg.ui.overlay_opacity = max(0.72, min(1.0, self.sld_ov_opacity.value() / 100.0))
        cfg.ui.overlay_rows = max(0, min(6, int(self.sld_ov_rows.value())))
        cfg.ui.overlay_row_gap = max(0, min(160, int(self.sld_ov_gap.value())))
        cfg.ui.show_source = self.chk_ov_src.isChecked()
        cfg.ui.overlay_dst_bold = bool(self.chk_ov_dst_bold.isChecked())

        cfg.aliyun.access_key_id = self.ed_ali_ak.text().strip()
        cfg.aliyun.access_key_secret = self.ed_ali_sk.text().strip()
        cfg.aliyun.app_key = self.ed_ali_app.text().strip()
        cfg.aliyun.app_key_en = self.ed_ali_app_en.text().strip()
        cfg.aliyun.app_key_yue = self.ed_ali_app_yue.text().strip()
        cfg.aliyun.area = self.ed_ali_area.text().strip() or "cn-shanghai"
        cfg.aliyun.vocabulary_id = self.ed_ali_vocab.text().strip()
        cfg.volc.api_key = self.ed_volc_key.text().strip()
        cfg.volc.app_id = self.ed_volc_id.text().strip()
        cfg.volc.access_token = self.ed_volc_tok.text().strip()
        cfg.volc.resource_id = self.cmb_volc_res.currentData() or "volc.bigasr.sauc.duration"
        cfg.google.service_account_file = self.ed_g_sa.text().strip()
        cfg.google.access_token = self.ed_g_tok.text().strip()
        cfg.google.model = self.cmb_g_model.currentData() or DEFAULT_MODEL
        cfg.google.area = self.cmb_g_area.currentData() or DEFAULT_LOCATION
        cfg.gemini_transcribe.api_key = self.ed_gem_key.text().strip()
        cfg.gemini_transcribe.mode = self.cmb_gem_mode.currentData() or "VERBATIM"
        cfg.gemini_transcribe.auto_language = self.chk_gem_auto_lang.isChecked()
        cfg.gemini_transcribe.phrases = [
            x.strip()
            for x in self.ed_gem_phr.text().replace("，", ",").replace("、", ",").split(",")
            if x.strip()
        ]
        cfg.gemini_transcribe.url = self.ed_gem_url.text().strip()
        cfg.dashscope.api_key = self.ed_qw_key.text().strip()
        cfg.dashscope.workspace_id = self.ed_qw_ws.text().strip()
        cfg.dashscope.url = self.ed_qw_url.text().strip()
        cfg.dashscope.region = self.cmb_qw_region.currentData() or "beijing"
        cfg.dashscope.turn_detection = self.cmb_qw_td.currentData() or "server_vad"
        cfg.dashscope.phrases = _parse_glossary(self.ed_qw_phr.text())
        cfg.azure.region = self.ed_az_region.text().strip()
        # 语言不在这里写：由主面板「工作模式」独占，设置页只回显。
        # 两个入口写同一份配置，谁后保存谁生效，是"方向莫名其妙变了"的根源。
        cfg.azure.phrases = [
            x.strip() for x in self.ed_az_phr.text().replace("，", ",").replace("、", ",").split(",")
            if x.strip()
        ]

        cfg.deepseek.api_key = self.ed_deepseek_key.text().strip()
        cfg.deepseek.interpreter = self.chk_interpreter.isChecked()
        cfg.deepseek.turbo_local_draft = self.chk_turbo_local.isChecked()
        cfg.deepseek.asr_terms = self.chk_asr_terms.isChecked()
        cfg.deepseek.glossary_path = self.ed_terms.text().strip()
        cfg.deepseek.glossary_domain = self.ed_domain.text().strip()
        cfg.asr.local_model_root = self.ed_local_root.text().strip() or cfg.asr.local_model_root
        local = cfg.local_inference
        local.parallel = self.local_parallel.currentData()
        local.qwen_threads = self.qwen_threads.value()
        local.rumble_threads = self.rumble_threads.value()
        local.rumble_english_silence_ms = self.rumble_english_silence.value()
        local.llama_bin = self.ed_llama_bin.text().strip()
        local.llama_model = self.ed_rumble_model.text().strip()
        local.llama_mmproj = self.ed_rumble_mmproj.text().strip()
        local.llama_qwen_model = self.ed_qwen_model.text().strip()
        local.llama_qwen_mmproj = self.ed_qwen_mmproj.text().strip()
        self._store_profile()
        cfg.local_mt.profiles = deepcopy(self._draft_local_mt.profiles)
        cfg.local_mt.files = deepcopy(self._draft_local_mt.files)
        cfg.local_mt.model = self._active_profile_tag() or LocalMtConfig.model
        cfg.tencent.api_key = self.ed_tc_key.text().strip()
        cfg.tencent.model = self.ed_tc_model.text().strip() or TencentMtConfig.model
        cfg.tencent.streaming = self.chk_tc_stream.isChecked()
        cfg.tencent.base_url = (
            self.ed_tc_base.text().strip() or "https://tokenhub.tencentmaas.com/v1"
        )
        cfg.fanyi.app_id = self.ed_fy_appid.text().strip()
        cfg.fanyi.secret_key = self.ed_fy_secret.text().strip()

    def _save(self) -> None:
        cfg = deepcopy(self.cfg)
        self._collect(cfg)
        if cfg.ui.appearance_mode == "time" and cfg.ui.day_start == cfg.ui.night_start:
            QMessageBox.warning(self,"无法保存","白天和夜晚的开始时间需要不同。")
            return
        hidden_active = self._hidden_active_names(cfg)
        if hidden_active:
            QMessageBox.warning(
                self,
                "当前使用的模型未勾选",
                "以下模型是主页面当前正在使用的，取消勾选后主页面将无法选择它：\n\n"
                + "、".join(hidden_active)
                + "\n\n请重新勾选它，或先在主页面切换到其它模型再保存。",
            )
            return
        if replace(cfg,ui=self._baseline.ui) == self._baseline and cfg.ui != self._baseline.ui:
            updated = replace(self.cfg,ui=cfg.ui)
            try:
                updated.save()
            except OSError as exc:
                QMessageBox.warning(self,"保存失败",str(exc))
                return
            self.cfg.ui = cfg.ui
            self.saved.emit()
            self.accept()
            return
        external_mt = cfg.mode != "asr" and not caps.has_builtin_translation(cfg.asr.provider)
        # 简单自检：选了需要账号的路径却没填账号，直接拦下
        if cfg.asr.provider == "aliyun" and not cfg.aliyun.ready():
            ali = cfg.aliyun
            if not ali.resolved_app_key():
                language = ali.project_label()
                QMessageBox.warning(
                    self,
                    f"缺{language}项目的 AppKey",
                    f"当前源语言需要{language}项目的 AppKey。"
                    "请从「智能语音交互 → 项目管理」复制对应项目的 AppKey。",
                )
            else:
                QMessageBox.warning(
                    self,
                    "阿里云配置不完整",
                    "还差 AccessKeyId + AccessKeySecret（RAM 控制台创建），\n"
                    "或者直接填一个控制台生成的 Token。",
                )
            return
        if cfg.asr.provider == "volc" and not cfg.volc.ready():
            QMessageBox.warning(
                self,
                "火山引擎配置不完整",
                "两种填法任选一种：\\n"
                "• 新版控制台：只填 API Key\\n"
                "• 旧版控制台：填 APP ID + Access Token\\n\\n"
                "控制台：console.volcengine.com → 智能语音技术 → 流式语音识别。",
            )
            return
        if cfg.asr.provider == "google" and not cfg.google.ready():
            QMessageBox.warning(
                self,
                "Google 配置不完整",
                "需要服务账号 JSON 路径，或一个 access token。\\n\\n"
                "服务账号：GCP 控制台 → IAM 与管理 → 服务账号 → 密钥 → 添加密钥（JSON）。",
            )
            return
        if cfg.asr.provider == "gemini_transcribe" and not cfg.gemini_transcribe.ready():
            QMessageBox.warning(
                self,
                "Gemini Transcribe 配置不完整",
                "需要 Gemini API Key（AIza…）。\n\n"
                "请到 aistudio.google.com/apikey 创建，或设置环境变量 GEMINI_API_KEY。",
            )
            return
        if external_mt and cfg.mt.provider == "deepseek" and not cfg.deepseek.resolved_key():
            QMessageBox.warning(self, "DeepSeek 配置不完整", "请填写 DeepSeek API Key。")
            return
        if external_mt and cfg.mt.provider == "dashscope_mt" and not cfg.dashscope.ready():
            QMessageBox.warning(
                self,
                "阿里云百炼配置不完整",
                "阿里云极速翻译复用阿里云百炼 API Key（sk- 开头）。\n\n"
                "请在「阿里云百炼 Qwen」分节或当前页填入百炼 API Key。",
            )
            return
        if external_mt and cfg.mt.provider == "tencent_mt" and not cfg.tencent.ready():
            QMessageBox.warning(
                self,
                "腾讯混元翻译配置不完整",
                "需要 TokenHub 的 API Key（sk- 开头）。\n\n"
                "console.cloud.tencent.com → TokenHub → API Key 管理 → 新建。\n"
                f"默认模型为 {TencentMtConfig.model}。",
            )
            return
        if cfg.asr.provider in ("qwen_translate", "qwen_cloud_asr") and not cfg.dashscope.ready():
            QMessageBox.warning(
                self,
                "Qwen 配置不完整",
                "需要百炼的 API Key（sk- 开头）。\n\n"
                "百炼控制台 → 右上角「API-KEY」→ 创建。\n"
                "业务空间 ID 可以留空（留空走通用域名）；填错了反而连不上。",
            )
            return
        if cfg.asr.provider == "azure_translate":
            if not (cfg.azure.api_key.strip() and cfg.azure.region.strip()):
                QMessageBox.warning(
                    self,
                    "Azure 配置不完整",
                    "识别+翻译一体需要：API Key + 区域。\\n\\n"
                    "区域是门户「Keys and endpoint」页里的「位置」，例如 swedencentral。",
                )
                return
            src = (cfg.azure.language or "zh").strip().lower()
            dst = (cfg.mt.target_lang or "en").strip().lower()
            if src == dst:
                QMessageBox.warning(
                    self,
                    "语言方向不对",
                    f"源语言和目标语言都是 {src}，Azure 翻译接口不会执行翻译。\\n\\n"
                    "「语言」填源语言（如 zh），面板的目标语言选另一种（如 英文）。\\n"
                    "如果只想要中文字幕，改用「Azure 语音（只识别，流式）」。",
                )
                return
        if cfg.asr.provider == "azure_speech" and not (
            cfg.azure.api_key.strip() and cfg.azure.region.strip()
        ):
            QMessageBox.warning(
                self,
                "Azure 配置不完整",
                "Speech SDK 走区域而不是端点，需要：API Key + 区域。\\n\\n"
                "区域就是门户「Keys and endpoint」页里的「位置」，例如 swedencentral。",
            )
            return
        if cfg.asr.provider == "azure_mai_sdk":
            from ..config import MAI_SDK_REGIONS
            if not cfg.azure_mai.ready():
                QMessageBox.warning(
                    self, "Azure MAI SDK 配置不完整",
                    "请填该资源的 API Key，并选受支持地区：" + " / ".join(MAI_SDK_REGIONS),
                )
                return
        uses_baidu_mt = external_mt and cfg.mt.provider == "baidu"
        fy_secret = cfg.fanyi.secret_key
        if uses_baidu_mt and fy_secret and fy_secret == cfg.fanyi.app_id:
            QMessageBox.warning(
                self,
                "翻译密钥填错了",
                "「翻译密钥」和「翻译 AppID」填成了同一个值。\n\n"
                "百度翻译的密钥是 32 位十六进制字符串，在 fanyi-api.baidu.com → 管理控制台 → 我的应用 里。",
            )
            return
        if uses_baidu_mt and not cfg.fanyi.ready():
            QMessageBox.warning(
                self,
                "缺少翻译账号",
                "百度翻译需要 fanyi-api.baidu.com 的独立账号（APPID + 密钥），\n"
                "请填写百度翻译开放平台的凭证。",
            )
            return
        if cfg.asr.provider == "baidu" and not cfg.baidu.ready():
            QMessageBox.warning(self, "缺少百度语音账号", "请在「语音识别」中填写百度的 AppID 与 API Key。")
            return
        try:
            cfg.save()
        except Exception as e:
            QMessageBox.warning(self, "保存失败", str(e))
            return
        vars(self.cfg).update(vars(cfg))
        self.saved.emit()
        self.accept()


def _parse_glossary(text: str) -> dict[str, str]:
    """把「源词=译法，源词=译法」解析成服务端要的 phrases 映射。

    百炼的热词是 map 而不是 list（key 是源语言词、value 是固定译法），
    所以这里不能像 Azure 那样按逗号拆成一堆裸词——没有译法的条目直接丢掉，
    传上去服务端也会报参数错。
    """
    out: dict[str, str] = {}
    for part in text.replace("，", ",").replace("、", ",").split(","):
        if "=" not in part and "＝" not in part:
            continue
        k, _, v = part.replace("＝", "=").partition("=")
        k, v = k.strip(), v.strip()
        if k and v:
            out[k] = v
    return out
