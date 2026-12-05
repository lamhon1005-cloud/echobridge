"""更新窗口：一条版本提示 + 一个下载进度框。

只做「问一句、画进度」，判断与安装都在 `echobridge.update` 里。
下载在后台线程跑，界面用 QTimer 每 120ms 取一次进度——线程里不碰任何控件。
"""

from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from .. import __version__
from .. import update as U
from .theme import PANEL_QSS


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def prompt_release(parent, release: U.Release) -> bool:
    """问「现在就更新吗」。返回 True 表示用户点了立即更新。"""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Information)
    box.setWindowTitle("发现新版本")
    box.setText(f"EchoBridge v{release.version} 已发布")
    notes = _clip(release.notes, 700)
    detail = f"当前版本 v{__version__}。更新会保留配置与凭证，更新完成后自动打开。"
    if notes:
        detail += "\n\n" + notes
    box.setInformativeText(detail)
    now = box.addButton("立即更新", QMessageBox.ButtonRole.AcceptRole)
    box.addButton("稍后", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(now)
    box.exec()
    return box.clickedButton() is now


class DownloadDialog(QDialog):
    """下载安装包。成功发 `downloaded(Path)`，失败发 `failed(str)`。"""

    downloaded = Signal(object)
    failed = Signal(str)

    def __init__(self, release: U.Release, parent=None) -> None:
        super().__init__(parent)
        self.release = release
        self.setWindowTitle("正在更新")
        self.setModal(True)
        self.setStyleSheet(PANEL_QSS)
        self.setMinimumWidth(460)
        #: 后台线程只写这份状态，界面只读；不加锁——单写单读的整数/字符串足够
        self._state = {"got": 0, "total": release.asset_size, "path": None,
                       "error": "", "cancelled": False, "done": False}
        self._cancel = threading.Event()

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(10)
        title = QLabel(f"正在下载 EchoBridge v{release.version}")
        title.setObjectName("title")
        root.addWidget(title)
        self.note = QLabel("安装包较大（约 90 MB），请保持网络连接。")
        self.note.setObjectName("sub")
        self.note.setWordWrap(True)
        root.addWidget(self.note)
        self.bar = QProgressBar()
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        root.addWidget(self.bar)
        row = QHBoxLayout()
        self.detail = QLabel("0%")
        self.detail.setObjectName("sub")
        row.addWidget(self.detail, 1)
        self.btn_cancel = QPushButton("取消")
        self.btn_cancel.clicked.connect(self._abort)
        row.addWidget(self.btn_cancel)
        root.addLayout(row)

        self._timer = QTimer(self)
        self._timer.setInterval(120)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        threading.Thread(target=self._work, daemon=True).start()

    # ------------------------------------------------------------------ 后台
    def _progress(self, got: int, total: int) -> None:
        self._state["got"] = got
        if total:
            self._state["total"] = total

    def _work(self) -> None:
        try:
            path = U.download(self.release, progress=self._progress, cancel=self._cancel)
            self._state["path"] = path
        except U.UpdateCancelled:
            self._state["cancelled"] = True
        except Exception as exc:
            self._state["error"] = str(exc)
        finally:
            self._state["done"] = True

    # ------------------------------------------------------------------ 界面
    def _tick(self) -> None:
        state = self._state
        got, total = int(state["got"]), int(state["total"])
        if total > 0:
            percent = min(100, int(got * 100 / total))
            self.bar.setValue(percent)
            self.detail.setText(f"{percent}%  ·  {got / 1048576:.1f} / {total / 1048576:.1f} MB")
        else:
            self.bar.setRange(0, 0)
            self.detail.setText(f"{got / 1048576:.1f} MB")
        if not state["done"]:
            return
        self._timer.stop()
        if state["cancelled"]:
            self.reject()
            return
        if state["error"]:
            self.reject()
            self.failed.emit(str(state["error"]))
            return
        path = state["path"]
        self.accept()
        if isinstance(path, Path):
            self.downloaded.emit(path)

    def _abort(self) -> None:
        self._cancel.set()
        self._timer.stop()
        self.reject()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 命名
        self._cancel.set()
        self._timer.stop()
        event.accept()
