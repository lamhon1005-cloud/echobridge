"""应用装配：把引擎（三条线程）与两个窗口（面板 + 悬浮字幕）接起来。

线程模型上只做一件事：引擎的任何回调都不直接碰 Qt 控件，而是发一个信号，
交给 Qt 的事件循环在主线程里处理。否则随机崩溃，且极难复现。
"""

from __future__ import annotations

import sys
import threading

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import QApplication, QMessageBox

from ..config import AppConfig
from ..engine import Engine
from ..events import Event
from .fonts import apply_ui_font
from .overlay import Overlay
from .panel import ControlPanel
from .settings import SettingsDialog
from .theme import install_wheel_guard


class Bridge(QObject):
    event = Signal(object)
    startOk = Signal()
    startFail = Signal(str)
    stopped = Signal()

    def emit_event(self, ev: Event) -> None:  # 在引擎线程被调用
        self.event.emit(ev)


class Application:
    def __init__(self, cfg: AppConfig) -> None:
        self.cfg = cfg
        self.app = QApplication(sys.argv)
        # 全局装上：滚轮别把下拉/数字框的值滚歪了
        install_wheel_guard(self.app)
        self.app.setApplicationName("EchoBridge")
        from .. import providers

        providers.discover()
        apply_ui_font(self.app)

        self.panel = ControlPanel(cfg)
        self.overlay = Overlay(cfg)
        self.bridge = Bridge()
        self.engine = Engine(cfg, self.bridge.emit_event)
        self._capture_failed = False
        # 防连点：字幕条和主界面各有一个"开始"，两次点击可能挤在同一帧里
        self._starting = False

        self.bridge.event.connect(self._on_event, Qt.ConnectionType.QueuedConnection)
        self.bridge.startOk.connect(self._on_started)
        self.bridge.startFail.connect(self._on_failed)
        self.bridge.stopped.connect(self._on_stopped)

        self.panel.startRequested.connect(self.start)
        self.panel.stopRequested.connect(self.stop)
        self.panel.font_hook = self.overlay.set_font_abs
        self.overlay.fontChanged.connect(self.panel.sync_font_px)
        self.panel.modeChanged.connect(self._on_mode)
        self.panel.settingsRequested.connect(self.open_settings)
        self.panel.logRequested.connect(self._open_log)
        self.panel.engineChanged.connect(self._on_engine_changed)
        self.panel.theaterRequested.connect(self._to_theater)
        self.panel.quotaRequested.connect(self._open_quota)
        self.overlay.backRequested.connect(self._to_panel)
        self.overlay.runToggled.connect(self._toggle_run)
        self.panel.sourceChanged.connect(lambda _s: self._restart_if_running())
        self.panel.deviceChanged.connect(lambda _d: self._restart_if_running())

        # 用量每秒刷一次：识别时肉眼能看到数字在走，心里有底
        self._usage_timer = QTimer(self.app)
        self._usage_timer.setInterval(1000)
        self._usage_timer.timeout.connect(self._refresh_usage)

        self.app.aboutToQuit.connect(self._on_quit)

    # ------------------------------------------------------------------ 生命周期
    def _refresh_usage(self) -> None:
        try:
            self.panel.update_usage(self.engine.usage.summary(self.engine.provider_name()))
        except Exception:
            pass

    def _open_quota(self) -> None:
        from .engines import console_hint, console_url
        from .quota import QuotaDialog

        provider = self.cfg.asr.provider
        if not console_url(provider) and not console_hint(provider):
            QMessageBox.information(
                self.panel,
                "本机离线识别",
                "本机模型跑在自己电脑上，没有额度概念，也不产生费用。",
            )
            return
        QuotaDialog(self.cfg, self.engine.usage, self.panel).exec()
        self._refresh_usage()

    def run(self) -> int:
        # 字幕条一开始是藏着的：主界面右侧那块已经够看，浮窗只是"切出去"时用
        self.panel.show()
        self._usage_timer.start()
        self._refresh_usage()
        return self.app.exec()

    def start(self) -> None:
        if self.engine.running or self._starting:
            return
        self._starting = True
        self.panel.btn_start.setEnabled(False)
        self.panel.btn_start.setText("加载模型…")
        self.overlay.set_busy(True)

        def worker() -> None:
            try:
                if not self.engine.prepared:
                    self.engine.prepare()
                self.engine.start(capture=True)
                self.bridge.startOk.emit()
            except Exception as e:
                self.bridge.startFail.emit(f"{type(e).__name__}: {e}")
            finally:
                self._starting = False

        threading.Thread(target=worker, name="boot", daemon=True).start()

    def _toggle_run(self) -> None:
        """字幕条上的「开始 / 暂停」：和主界面按钮走同一条路径。"""
        if self.engine.running:
            self.stop()
        else:
            self.start()

    def stop(self) -> None:
        if not self.engine.running:
            return
        self.panel.btn_start.setEnabled(False)
        self.panel.btn_start.setText("停止中…")
        self.overlay.set_busy(True, "停止中…")
        threading.Thread(target=lambda: (self.engine.stop(), self.bridge.stopped.emit()), daemon=True).start()

    def _on_started(self) -> None:
        self._capture_failed = False
        self.panel.btn_start.setEnabled(True)
        self.panel.set_running(True)
        self.overlay.set_running(True)
        self.overlay.set_busy(False)
        self.panel.clear_stream()
        self.overlay.clear()

    def _on_failed(self, msg: str) -> None:
        self.panel.btn_start.setEnabled(True)
        self.panel.set_running(False, note="error")
        self.overlay.set_running(False)
        self.overlay.set_busy(False)
        QMessageBox.warning(self.panel, "启动失败", msg)

    def _on_stopped(self) -> None:
        self.panel.btn_start.setEnabled(True)
        self.panel.set_running(False)
        self.overlay.set_running(False)
        self.overlay.set_busy(False)

    def _restart_if_running(self) -> None:
        """配置变了：运行中就地重启，没运行也必须把已构建的实例丢掉。

        原来这里开头一句 `if not running: return`，于是「停止 → 切模型 → 再开始」
        会继续用上一次那个识别器。而 `stop()` 已经把它 `close()` 了（WebSocket 断开、
        `_closed=True` 不再重连），表现就是：刚打开能用，用过一次再切模型就不出字。
        """
        running = self.engine.running
        if running:
            self.panel.set_running(False)
            self.overlay.set_running(False)
            try:
                self.engine.stop()
            except Exception:
                pass
        # 识别器和翻译器在构造时就把语言、AppKey、密钥全读进去了，
        # 配置一改就必须重建，不管当前是不是在跑。
        self.engine.invalidate()
        if running:
            self.start()

    # ------------------------------------------------------------------ 设置
    def open_settings(self) -> None:
        dlg = SettingsDialog(self.cfg, self.panel)
        dlg.saved.connect(self._on_settings_saved)
        dlg.exec()

    def _open_log(self) -> None:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        from ..config import HOME

        path = HOME / "logs" / "app.log"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("（还没有日志）\n", encoding="utf-8")
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _on_settings_saved(self) -> None:
        self.panel.refresh_engine_hint()
        # 字幕条的字号/宽度/句数改了要当场生效，否则得等下一句才慢慢看出来
        self.overlay.apply_ui_settings()
        self._restart_if_running()

    # ------------------------------------------------------------------ 事件
    def _on_event(self, ev: Event) -> None:
        self.panel.apply_event(ev)
        # 隐藏时也照常更新：切到字幕条的那一刻要能看到刚才说的内容，不能是空的
        self.overlay.apply_event(ev)
        if ev.kind == "error" and ev.meta.get("scope") == "capture":
            self._fatal_capture(ev.text)
        if ev.kind == "status" and ev.text == "started":
            dev = ev.meta.get("device") or ""
            if dev:
                self.panel.setWindowTitle(f"EchoBridge 同传台 — {dev}")
        if ev.kind == "status" and ev.text == "stopped":
            s = ev.meta.get("summary") or {}
            if s:
                self.panel.empty.setText(
                    f"已停止。译文可见 p50 {s.get('可见_ms_p50', '—')} ms"
                    f"（首字 {s.get('首字_ms_p50', '—')} / 落句 {s.get('落句_ms_p50', '—')} / 翻译 {s.get('翻译_ms_p50', '—')}）"
                )
                self.panel.empty.show()

    def _fatal_capture(self, msg: str) -> None:
        """采集挂了就别假装还在跑——直接停掉并说明原因。"""
        if self._capture_failed:
            return
        self._capture_failed = True
        self.panel.set_running(False, note="error")
        self.overlay.set_running(False)
        threading.Thread(target=self.engine.stop, daemon=True).start()
        QMessageBox.warning(
            self.panel,
            "无法采集音频",
            f"{msg}\n\n排查顺序：\n"
            "1. 确认系统有正在使用的扬声器/耳机（HDMI 显示器音频会在息屏后消失）\n"
            "2. 点「刷新」重新枚举设备\n"
            "3. 或切到「麦克风」来源试试",
        )

    def _to_theater(self) -> None:
        """隐藏主界面，只留字幕条。"""
        self.panel.hide()
        self.overlay.show()
        self.overlay.raise_()

    def _to_panel(self) -> None:
        """从字幕条切回主界面。"""
        self.overlay.hide()
        self.panel.show()
        self.panel.raise_()
        self.panel.activateWindow()

    def _on_engine_changed(self) -> None:
        try:
            self.cfg.save()
        except Exception:
            pass
        # 识别器在构造时就把 provider 定死了，换引擎必须重建
        self._restart_if_running()

    def _on_mode(self) -> None:
        try:
            self.cfg.save()
        except Exception:
            pass
        # 语言/方向是识别器建连时定死的，不重启等于界面变了、实际还在听旧语言
        self._restart_if_running()

    def _on_quit(self) -> None:
        try:
            self.engine.stop()
        except Exception:
            pass
        try:
            self.cfg.save()
        except Exception:
            pass


def run_app(cfg: AppConfig) -> int:
    return Application(cfg).run()
