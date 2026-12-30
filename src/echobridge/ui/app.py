"""应用装配：把引擎（三条线程）与两个窗口（面板 + 悬浮字幕）接起来。

线程模型上只做一件事：引擎的任何回调都不直接碰 Qt 控件，而是发一个信号，
交给 Qt 的事件循环在主线程里处理。否则随机崩溃，且极难复现。
"""

from __future__ import annotations

import sys
import threading
import time
from copy import deepcopy
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from .. import __version__
from ..config import AppConfig, HOME
from ..meeting import MeetingRecording
from . import appearance
from ..drain import stop_and_wait, timeout_note
from ..events import Event
from ..usage import UsageTracker
from .background import run_background
from .event_order import SessionEventFilter
from .fonts import apply_ui_font
from .mt_paint_audit import MtPaintAudit
from .overlay import Overlay
from .panel import PANEL_TITLE, ControlPanel
from .term_overlay import TermOverlay
from .theme import install_wheel_guard


class Bridge(QObject):
    event = Signal(object)
    meetingFinished = Signal(str)
    startOk = Signal()
    startFail = Signal(str)
    stopped = Signal()
    #: 关窗时排空完成 / 超时（参数：待译定稿条数），都从后台线程发回主线程
    quitReady = Signal()
    drainTimeout = Signal(int)

    def emit_event(self, ev: Event) -> None:  # 在引擎线程被调用
        self.event.emit(ev)


class Application:
    def __init__(self, cfg: AppConfig) -> None:
        self._mt_paint_audit = None
        self._event_filter = SessionEventFilter()
        self.cfg = cfg
        # 仅用于判断「这次保存是否需要重建引擎」：ui/terms 都是运行中热更新项。
        self._engine_cfg_snapshot = self._engine_cfg_view()
        self.app = QApplication.instance() or QApplication(sys.argv)
        # 全局装上：滚轮别把下拉/数字框的值滚歪了
        install_wheel_guard(self.app)
        self.app.setApplicationName("EchoBridge")
        self.app.setApplicationVersion(__version__)
        from .. import providers

        providers.discover()
        apply_ui_font(self.app)

        self.panel = ControlPanel(cfg)
        self.overlay = Overlay(cfg)
        self._caption_mode = cfg.mode
        self.term_overlay = TermOverlay(cfg)
        self.term_overlay.attach_overlay(self.overlay)
        self.bridge = Bridge()
        self.meeting = None
        self.paused = False
        self.history = None
        self.history_root = HOME / "meetings"
        self._theme = None
        self.panel.historyRequested.connect(self.open_history)
        self.panel.retentionChanged.connect(self.set_retention)
        self.bridge.meetingFinished.connect(self._meeting_finished, Qt.QueuedConnection)
        self._engine = None
        self._idle_usage = UsageTracker()
        self._capture_failed = False
        # 防连点：字幕条和主界面各有一个"开始"，两次点击可能挤在同一帧里
        self._starting = False
        self._stopping = False
        # 排空中点开始/改配置：等 stopped 后再执行，别在旧翻译线程还活着时重开
        self._start_pending = False
        self._restart_pending = False
        # 关窗状态：idle（正常）/ draining（已拦截，后台等收尾）/ authorized（已授权退出）
        self._close_state = "idle"
        #: 关窗收尾分类："" / "draining" / "stopped_incomplete" / "completed"
        self._close_outcome = ""
        #: 防止 _flush_bridge_events 重入导致递归派发
        self._flushing_events = False
        #: 本次关窗的排空结果；aboutToQuit 复用它，不重新发起停止
        self._quit_result: dict | None = None
        # 宿主总预算：从发起停止起算，覆盖 close/排空/收尾（见 P4-07-C）
        self._quit_budget_s = 15.0

        self.bridge.event.connect(self._on_event, Qt.ConnectionType.QueuedConnection)
        self.bridge.startOk.connect(self._on_started, Qt.ConnectionType.QueuedConnection)
        self.bridge.startFail.connect(self._on_failed, Qt.ConnectionType.QueuedConnection)
        self.bridge.stopped.connect(self._on_stopped)
        self.bridge.quitReady.connect(self._on_quit_ready)
        self.bridge.drainTimeout.connect(self._on_drain_timeout)

        self.panel.close_hook = self._on_close
        self.panel.startRequested.connect(self.start)
        self.panel.stopRequested.connect(self.end_session)
        self.panel.pauseRequested.connect(self.pause)
        self.panel.modeChanged.connect(self._on_mode)
        self.panel.settingsRequested.connect(self.open_settings)
        self.panel.logRequested.connect(self._open_log)
        self.panel.engineChanged.connect(self._on_engine_changed)
        self.panel.termsEngineChanged.connect(self._on_terms_engine_changed)
        self.panel.theaterRequested.connect(self._to_theater)
        self.panel.quotaRequested.connect(self._open_quota)
        self.overlay.backRequested.connect(self._to_panel)
        self.overlay.runToggled.connect(self._toggle_run)
        # 字幕条自带的三个按钮：不起主界面就能换模式 / 换语向 / 改设置
        self.overlay.modeToggled.connect(self._toggle_mode)
        self.overlay.modeSelected.connect(self._set_mode)
        self.overlay.langSwapRequested.connect(self._swap_language)
        self.overlay.settingsRequested.connect(self.open_settings)
        self.overlay.termDisplayRequested.connect(self._open_terms_settings)
        self.overlay.termsDisplayModeChanged.connect(self._on_terms_display_mode_changed)
        self.term_overlay.settingsRequested.connect(self._open_terms_settings)
        self.panel.sourceChanged.connect(self._on_mode)
        self.panel.deviceChanged.connect(self._on_mode)
        self.panel.updateRequested.connect(self._update_clicked)
        #: 自动检查找到的发布；`None` = 已是最新或还没查过
        self._release = None
        self._update_busy = False

        # 用量每秒刷一次：识别时肉眼能看到数字在走，心里有底
        self._usage_timer = QTimer(self.app)
        self._usage_timer.setInterval(1000)
        self._usage_timer.timeout.connect(self._refresh_usage)

        self._local_mt_target: tuple[str, str, int, int, int, bool] | None = None
        self._local_mt_generation = 0
        self._local_mt_needs_preload = False
        self._local_mt_warm = False
        self._local_mt_timer = QTimer(self.panel)
        self._local_mt_timer.setSingleShot(True)
        self._local_mt_timer.timeout.connect(self._check_local_mt)

        self._update_theme()
        self.app.styleHints().colorSchemeChanged.connect(self._update_theme)
        self._usage_timer.timeout.connect(self._update_theme)
        self.app.aboutToQuit.connect(self._on_quit)

    # ------------------------------------------------------------------ 生命周期
    @property
    def engine(self):
        if self._engine is None:
            from ..engine import Engine

            self._engine = Engine(self.cfg, self.bridge.emit_event)
        return self._engine

    @property
    def _usage(self) -> UsageTracker:
        return self._engine.usage if self._engine is not None else self._idle_usage

    def _refresh_usage(self) -> None:
        try:
            provider = self._engine.provider_name() if self._engine is not None else self.cfg.asr.provider
            self.panel.update_usage(self._usage.summary(provider))
        except Exception:
            pass

    def _update_theme(self):
        mode = appearance.colors(self.cfg.ui)
        if mode != self._theme:
            dark, _ = mode
            if self._theme is None or dark != self._theme[0]:
                filename = "echobridge-mono.png" if dark else "echobridge.png"
                icon = QIcon(str(Path(__file__).with_name(filename)))
                self.app.setWindowIcon(icon)
                logo = self.panel.brand_logo
                logo.setPixmap(icon.pixmap(QSize(30, 30), logo.devicePixelRatioF()))
            self._theme = mode
            appearance.apply(self.panel,mode)
            for dialog in (self.history, getattr(self,"settings_dialog",None), getattr(self,"quota_dialog",None)):
                if dialog is not None:
                    appearance.apply(dialog,mode)

    def open_history(self):
        from .history import MeetingHistory
        if self.history is None:
            self.history = MeetingHistory(self.history_root,self.panel)
        else:
            self.history.refresh()
        appearance.apply(self.history,self._theme)
        self.history.show()
        self.history.raise_()
        self.history.activateWindow()

    def set_retention(self, enabled):
        self.cfg.ui.retain_meetings = enabled
        if not enabled:
            self._end_meeting(discard=True)
        try:
            self.cfg.save()
        except OSError as exc:
            QMessageBox.warning(self.panel,"保存开关失败",str(exc))

    def _flush_bridge_events(self) -> None:
        if self._flushing_events:
            return
        if threading.current_thread() is not threading.main_thread():
            return
        self._flushing_events = True
        try:
            QCoreApplication.sendPostedEvents(self.bridge, QEvent.Type.MetaCall)
        finally:
            self._flushing_events = False

    def _end_meeting(self, discard=False):
        if self.meeting is None:
            return
        if not discard:
            self._flush_bridge_events()
        meeting = self.meeting
        if meeting is None:
            return
        self.meeting = None
        if self._engine is not None:
            self._engine.audio_observer = None
        meeting.finish(discard)

    def _meeting_finished(self, error):
        if error:
            QMessageBox.warning(self.panel,"会议记录未保存",error)
        if self.history is not None:
            self.history.refresh()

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
        self.quota_dialog = QuotaDialog(self.cfg, self._usage, self.panel)
        appearance.apply(self.quota_dialog,self._theme)
        self.quota_dialog.exec()
        self.quota_dialog.deleteLater()
        self.quota_dialog = None
        self._refresh_usage()

    def run(self) -> int:
        # 字幕条一开始是藏着的：主界面右侧那块已经够看，浮窗只是"切出去"时用
        self.panel.show()
        self._sync_local_mt_light()
        QTimer.singleShot(0, self.panel, self.panel.refresh_devices)
        self._usage_timer.start()
        self._refresh_usage()
        # 更新检查放在界面起来之后：启动阶段本地模型预热已经够忙了
        if self.cfg.update.check_on_start:
            QTimer.singleShot(3000, self._check_updates_startup)
        return self.app.exec()

    def _sync_local_mt_light(self) -> None:
        from ..capabilities import has_builtin_translation

        target = None
        local_light = (
            self.cfg.mt.provider == "llamacpp"
            or (
                bool(getattr(self.cfg.deepseek, "turbo_local_draft", False))
                and self.cfg.mt.provider in ("deepseek", "dashscope_mt")
            )
        )
        if (local_light and self.cfg.mode == "interp"
                and not has_builtin_translation(self.cfg.asr.provider)):
            local = self.cfg.local_mt
            if self.cfg.mt.provider in ("deepseek", "dashscope_mt"):
                # 与运行时 AsyncLocalTurboClient 共用同一个解析入口：优先 q4，
                # 找不到 GGUF 直接不亮灯/不预热，绝不用错模型双开 llama-server。
                from ..mt.local_turbo_async import resolve_turbo_spec

                spec, tag = resolve_turbo_spec(self.cfg)
                if spec is not None and not spec.missing():
                    params = local.parameters(tag)
                    target = (str(spec.model), tag, params.threads, params.ctx,
                              params.num_predict, self.cfg.local_inference.parallel)
            else:
                params = local.parameters()
                gguf = str(local.files.get(local.model, ""))
                target = (gguf, local.model.strip(), params.threads, params.ctx,
                          params.num_predict, self.cfg.local_inference.parallel)
        if target == self._local_mt_target:
            return
        self._local_mt_target = target
        self._local_mt_generation += 1
        self._local_mt_warm = False
        self._local_mt_timer.stop()
        if target is None:
            self.panel.set_local_mt_light("", "")
            return
        self.panel.set_local_mt_light("预热中", target[1])
        self._local_mt_needs_preload = True
        self._check_local_mt()

    def _invalidate_local_mt(self) -> None:
        """切换模型或关窗时递增代号并停表，确保飞行中的旧预热结果被拒接。"""
        self._local_mt_generation += 1
        self._local_mt_target = None
        self._local_mt_warm = False
        timer = getattr(self, "_local_mt_timer", None)
        if timer is not None:
            timer.stop()

    def _check_local_mt(self) -> None:
        from ..mt.llama import build

        if (
            self._local_mt_target is None
            or getattr(self, "_close_state", "idle") != "idle"
            or getattr(self.panel, "_closing", False)
        ):
            return
        cfg = deepcopy(self.cfg)
        # 预热必须用与 L0 客户端逐字段相同的模型标签（deepseek/dashscope 走 q4 档），
        # 否则 LlamaTranslator 的 ServerSpec.key() 不同会再拉起第二个 llama-server。
        cfg.local_mt.model = self._local_mt_target[1]
        generation = self._local_mt_generation
        preload = self._local_mt_needs_preload

        def check() -> bool:
            if (
                generation != self._local_mt_generation
                or getattr(self, "_close_state", "idle") != "idle"
                or getattr(self.panel, "_closing", False)
            ):
                return False
            try:
                translator = build(cfg)
                try:
                    if preload:
                        if generation != self._local_mt_generation:
                            return False
                        return translator.warmup()
                    # 进程被闲置回收 ≠ 不可用：下一次请求会自动拉起（约 1.5 s）。
                    # 只要这轮已经成功预热过，就不再把它翻成"未就绪"吓人。
                    return translator.is_loaded() or self._local_mt_warm
                finally:
                    translator.close()
            except Exception:
                return False

        def done(ready: bool) -> None:
            # The user can change model/mode or close the window while a cold load is running.
            if (
                generation != self._local_mt_generation
                or self._local_mt_target is None
                or getattr(self, "_close_state", "idle") != "idle"
                or getattr(self.panel, "_closing", False)
            ):
                return
            self._local_mt_warm = self._local_mt_warm or ready
            self.panel.set_local_mt_light("已就绪" if ready else "未就绪", cfg.local_mt.model)
            self._local_mt_needs_preload = preload and not ready
            self._local_mt_timer.start(15000 if self._local_mt_needs_preload else 5000)

        run_background(self.panel, check, done)

    def start(self) -> None:
        if self._close_state != "idle":
            # 关窗流程已认领：**绝不能**再开新场。否则旧场 stopped 触发重开，
            # 应用却凭旧场的排空结果退出，退出时第 2 场还在跑。
            self._start_pending = self._restart_pending = False
            return
        if self._starting:
            return
        if self._stopping or (self._engine is not None and self._engine.draining):
            self._start_pending = True
            self.panel.set_busy("排空中…")
            self.overlay.set_busy(True, "排空中…")
            return
        if self._engine is not None and self._engine.running:
            return
        if self.cfg.mode == "terms":
            from ..term_watch import terms_ready

            if not terms_ready(self.cfg):
                self.panel._refresh_hint()
                hint = (
                    self.panel.lab_engine.text().strip()
                    or "请先在设置 → 专业术语中配置术语表或 AI 密钥。"
                )
                self.panel.empty.setStyleSheet("color:#a22c38;")
                self.panel.empty.setText("⚠ " + hint)
                self.panel.empty.show()
                return
        continuing = self.paused
        self.paused = False
        self._quit_result = None
        self._close_outcome = ""
        if continuing and self.meeting is not None:
            self.meeting.resume()
        if self.cfg.ui.retain_meetings and not continuing:
            from ..capabilities import label
            direction = label(self.cfg.mt.source_lang)
            if self.cfg.mode != "asr":
                direction += " → " + label(self.cfg.mt.target_lang)
            self.meeting = MeetingRecording(self.history_root,self.cfg.audio.samplerate,direction,
                                            self.bridge.meetingFinished.emit)
        recording = self.meeting
        self.panel.clear_stream()
        self.overlay.clear()
        self.term_overlay.clear()
        self.panel.started_at = time.perf_counter()
        self._starting = True
        self.panel.set_busy("正在启动…")
        self.overlay.set_busy(True, "正在启动…")

        def worker() -> None:
            try:
                engine = self.engine
                if not engine.prepared:
                    engine.prepare()
                engine.audio_observer = recording.feed if recording and not recording.finished.is_set() else None
                engine.start(capture=True)
                self.bridge.startOk.emit()
            except Exception as e:
                self.bridge.startFail.emit(f"{type(e).__name__}: {e}")

        threading.Thread(target=worker, name="boot", daemon=True).start()

    def _toggle_run(self) -> None:
        """字幕条上的「开始 / 暂停」：和主界面按钮走同一条路径。"""
        if self._engine is not None and self._engine.running:
            self.pause()
        else:
            self.start()

    def _toggle_mode(self) -> None:
        """字幕条上的「同传 / 识别」：改模式后立即重画（识别模式没有译文）。"""
        self.panel.toggle_mode()

    def _set_mode(self, mode: str) -> None:
        """字幕条右键菜单里直接指定工作模式（识别 / 同传 / 术语）。"""
        if mode not in ("asr", "interp", "terms") or mode == self.cfg.mode:
            self.overlay.refresh_mode()
            self.overlay.sync_controls()
            return
        self.panel._on_mode(mode)

    def _sync_caption_mode(self) -> None:
        mode = self.cfg.mode
        if mode != self._caption_mode:
            if "terms" in (self._caption_mode, mode):
                # 主面板切换术语流时会清屏，悬浮字幕和伴随窗同步换页。
                self.overlay.clear()
                self.term_overlay.clear()
            self._caption_mode = mode
            self.overlay.refresh_mode()
        self.overlay.sync_controls()
        self._sync_term_overlay()

    def _sync_term_overlay(self) -> None:
        if self.cfg.mode == "terms":
            self.term_overlay.hide()
            return
        self.term_overlay.apply_settings()
        self.term_overlay.sync_visibility()

    def _on_terms_display_mode_changed(self, _mode: str = "") -> None:
        self._sync_term_overlay()
        if self._engine is not None:
            self._engine.reload_terms_config()

    def _swap_language(self) -> None:
        """字幕条上的「中 → 英」：互换语向，面板下拉跟着变。"""
        if self.panel.swap_languages():
            self.overlay.sync_controls()

    def pause(self):
        if not self._stopping and self._engine is not None and self._engine.running:
            self.paused = True
            self.stop()

    def end_session(self):
        self.paused = False
        if self._engine is not None and self._engine.running:
            self.stop()
        elif not self._stopping:
            self._end_meeting()
            self.panel.set_running(False)
            self.overlay.set_running(False)

    def stop(self) -> None:
        if self._stopping or self._engine is None or not self._engine.running:
            return
        self._stopping = True
        self.panel.set_busy("停止中…")
        self.overlay.set_busy(True, "停止中…")
        # stopped 由引擎在排空真正完成后发；这里只负责发起，不提前宣布停止。
        threading.Thread(target=self.engine.stop, daemon=True).start()

    def _on_started(self) -> None:
        self._starting = False
        if self._close_state == "draining":
            self._begin_quit_drain()
            return
        self._capture_failed = False
        self.panel.btn_start.setEnabled(True)
        self.panel.set_running(True)
        self.overlay.set_running(True)
        self.overlay.set_busy(False)
        if self._restart_pending:
            self.stop()

    def _on_failed(self, msg: str) -> None:
        # A failed resume must still publish the audio from before the pause.
        self._end_meeting(discard=self.meeting is None or self.meeting.part == 0)
        self._starting = False
        self._restart_pending = False
        if self._close_state == "draining":
            self._finish_quit()
            return
        if self._engine is not None:
            self._engine.invalidate()
        self.panel.btn_start.setEnabled(True)
        self.panel.set_running(False, note="error")
        self.overlay.set_running(False)
        self.overlay.set_busy(False)
        self.panel.empty.setStyleSheet("color:#a22c38;")
        self.panel.empty.setText(f"启动失败。检查设置后可重试。\n{msg}")
        self.panel.empty.show()
        if self.overlay.isVisible():
            self._to_panel()

    def _on_stopped(self) -> None:
        if self._restart_pending or self._close_state != "idle":
            self.paused = False
        if not self.paused:
            self._end_meeting()
        self._stopping = False
        self.panel.btn_start.setEnabled(True)
        self.panel.set_running(False)
        self.overlay.set_running(False)
        self.overlay.set_busy(False)
        if self._close_state != "idle":
            # 正在关窗：旧场的 stopped 只用来恢复界面，不能再启动第 2 场
            self._start_pending = self._restart_pending = False
            return
        if self.paused:
            self.panel.btn_start.setText("继续" + self.panel._verb())
            self.panel.btn_end.show()
            self.panel._set_pill("已暂停", "#eef2ed", "#536053", "session-pause")
        # 排空期间用户点过开始 / 改过配置：现在才允许重开。
        restart, start = self._restart_pending, self._start_pending
        self._restart_pending = self._start_pending = False
        if restart:
            self.engine.invalidate()
            self.start()
        elif start:
            self.start()

    def _restart_if_running(self) -> None:
        """配置变了：运行中就地重启，没运行也必须把已构建的实例丢掉。

        原来这里开头一句 `if not running: return`，于是「停止 → 切模型 → 再开始」
        会继续用上一次那个识别器。而 `stop()` 已经把它 `close()` 了（WebSocket 断开、
        `_closed=True` 不再重连），表现就是：刚打开能用，用过一次再切模型就不出字。
        """
        self._engine_cfg_snapshot = self._engine_cfg_view()
        if self._close_state != "idle":
            return
        if self.paused:
            self.end_session()
        self._sync_local_mt_light()
        if self._starting:
            self._restart_pending = True
            return
        if self._engine is None:
            return
        if self._engine.running:
            self._restart_pending = True
            self.stop()
        elif not self._engine.draining:
            self._engine.invalidate()

    # ------------------------------------------------------------------ 设置
    # ------------------------------------------------------------------ 更新
    def _check_updates_startup(self) -> None:
        self.check_updates(manual=False)

    def check_updates(self, manual: bool) -> None:
        """查最新正式版。`manual=False` 时静默失败——启动旁路任务不该弹错误框。"""
        if self._update_busy:
            return
        from .. import update as U

        self._update_busy = True
        feed = (self.cfg.update.feed_url or "").strip()

        def work() -> tuple:
            try:
                return (U.check(__version__, feed=feed) if feed else U.check(__version__)), ""
            except Exception as exc:
                return None, str(exc)

        run_background(self.panel, work, lambda result: self._checked_updates(result, manual))

    def _dialog_parent(self):
        """弹框挂到当前真正可见的窗口：字幕条模式下主面板是藏着的。"""
        return self.panel if self.panel.isVisible() else self.overlay

    def _checked_updates(self, result: tuple, manual: bool) -> None:
        self._update_busy = False
        release, error = result
        if error:
            if manual:
                QMessageBox.warning(self._dialog_parent(), "检查更新失败", f"没能连上更新源：{error}")
            return
        if release is None:
            self._release = None
            self.panel.clear_update()
            if manual:
                QMessageBox.information(
                    self._dialog_parent(), "已是最新", f"当前 v{__version__} 已是最新版本。"
                )
            return
        self._release = release
        self.panel.offer_update(release.version)
        # 会中不弹窗：同传正说着话，弹一个模态框等于打断整场记录
        if not self.panel.running:
            self._offer_update(release)

    def _update_clicked(self) -> None:
        if self._release is not None:
            self._offer_update(self._release)
        else:
            self.check_updates(manual=True)

    def _offer_update(self, release) -> None:
        from .update_ui import DownloadDialog, prompt_release

        if self.panel.running or self._stopping:
            QMessageBox.information(
                self._dialog_parent(), "稍后再更新", "当前正在同传，结束这场会议后再更新。"
            )
            return
        parent = self._dialog_parent()
        if not prompt_release(parent, release):
            return
        dialog = DownloadDialog(release, parent)
        self._download_dialog = dialog
        dialog.downloaded.connect(self._install_update)
        dialog.failed.connect(lambda text: QMessageBox.critical(parent, "更新失败", text))
        dialog.exec()
        self._download_dialog = None
        dialog.deleteLater()

    def _install_update(self, path) -> None:
        from .. import update as U

        try:
            U.launch_installer(path)
        except Exception as exc:
            QMessageBox.critical(self._dialog_parent(), "更新失败", str(exc))
            return
        # 安装器要整目录覆盖程序文件：本进程必须立刻退出，装完由安装脚本拉起
        self.panel.hide()
        self.app.quit()

    def _settings_update(self, release) -> None:
        """设置页点了「立即更新」：把发布交回主程序，复用同一套下载安装流程。"""
        self._release = release
        self.panel.offer_update(release.version)
        self._offer_update(release)

    def _open_terms_settings(self) -> None:
        self.open_settings("terms")

    def open_settings(self, page: str | None = None) -> None:
        from .settings import SettingsDialog

        # 字幕条模式下主窗口是藏起来的：挂在隐藏窗口上的对话框会被
        # 窗口管理器压到别的程序后面，用户以为"设置按钮没反应"。
        parent = self.panel if self.panel.isVisible() else self.overlay
        dlg = SettingsDialog(
            self.cfg, parent, on_update=self._settings_update, initial_page=page
        )
        self.settings_dialog = dlg
        before = deepcopy(self.cfg)
        def saved():
            self._update_theme()
            before.ui = self.cfg.ui
            if before == self.cfg:
                self.overlay.apply_ui_settings()
            else:
                self._on_settings_saved()
        dlg.saved.connect(saved)
        dlg.exec()
        self.settings_dialog = None
        dlg.deleteLater()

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
        self._sync_caption_mode()
        self.panel.apply_terms_style()
        # `apply_ui_settings()` 内部会把按钮文案（同传/识别、中→英）一起对齐
        self.overlay.apply_ui_settings()
        self.overlay.apply_terms_settings()
        if self._engine is not None:
            self._engine.reload_terms_config()
        # 术语 / 界面设置只热更新：不重启引擎，音频流与 ASR 连接不中断。
        current = self._engine_cfg_view()
        if current != getattr(self, "_engine_cfg_snapshot", None):
            self._restart_if_running()

    def _engine_cfg_view(self) -> AppConfig:
        view = deepcopy(self.cfg)
        view.ui = type(view.ui)()
        view.terms = type(view.terms)()
        view.model_visibility = type(view.model_visibility)()
        return view

    # ------------------------------------------------------------------ 事件
    def _on_event(self, ev: Event) -> None:
        meta = ev.meta or {}
        active_run = self._engine.run_no if self._engine is not None else 0
        # 桌面分发前统一做场次隔离、已撤回行拦截和完全重复事件去重，双窗与会议记录消费同一份事件流。
        if not self._event_filter.allow(ev, active_run=active_run):
            return
        if ev.kind == "status" and ev.text == "started":
            if self._mt_paint_audit is not None:
                self._mt_paint_audit.close()
                self._mt_paint_audit = None
            ledger = getattr(self.engine, "mt_audit", None)
            if ledger is not None:
                ledger.note("meeting_state", run=active_run, recording_enabled=bool(self.meeting is not None))
                self._mt_paint_audit = MtPaintAudit(self.app, ledger, self.panel, self.overlay)
        if self._mt_paint_audit is not None:
            self._mt_paint_audit.observe(ev)
        self.panel.apply_event(ev)
        self.term_overlay.apply_event(ev)
        if self.meeting and (
            ev.kind in ("partial", "final", "translation", "draft_translation", "sealed", "retract")
            or (ev.kind == "error" and meta.get("scope") == "mt")
        ):
            rec_ok = self.meeting.consume_event(ev, run_no=active_run, asr_only=(self.cfg.mode == "asr"))
            if self._mt_paint_audit is not None and ev.kind in ("final", "translation", "retract", "error"):
                rec_rev = meta.get("cover_rev", meta.get("src_rev", meta.get("rev")))
                self._mt_paint_audit.ledger.note(
                    "meeting_write",
                    run=active_run,
                    row=ev.seg_id,
                    rev=rec_rev,
                    event_kind=ev.kind,
                    final=(ev.kind == "translation"),
                    ok=bool(rec_ok),
                    recording_enabled=True,
                )
        # 隐藏时也照常更新：切到字幕条的那一刻要能看到刚才说的内容，不能是空的
        self.overlay.apply_event(ev)
        if ev.kind == "error" and meta.get("scope") == "capture":
            self._fatal_capture(ev.text)
        if ev.kind == "status" and ev.text == "started":
            dev = meta.get("device") or ""
            if dev:
                self.panel.setWindowTitle(f"{PANEL_TITLE} — {dev}")
        if ev.kind == "status" and ev.text == "draining":
            q = int(meta.get("queued") or 0)
            fin = int(meta.get("queued_finals") or 0)
            self.panel.set_busy(f"排空中… 剩余 {q}" if q else "排空中…")
            self.overlay.set_busy(True, f"排空中… 剩余 {q}" if q else "排空中…")
            if fin:
                self.panel.empty.setText(f"仍在排空：{fin} 条定稿待译，请稍候…")
                self.panel.empty.show()
        if ev.kind == "status" and ev.text == "stopped":
            s = meta.get("summary") or {}
            incomplete = meta.get("delivery_complete_ok") is False
            if s:
                prefix = "已停止，部分字幕未收到终译。" if incomplete else "已停止。"
                self.panel.empty.setText(
                    f"{prefix}译文可见 p50 {s.get('可见_ms_p50', '—')} ms"
                    f"（首字 {s.get('首字_ms_p50', '—')} / 落句 {s.get('落句_ms_p50', '—')} / 翻译 {s.get('翻译_ms_p50', '—')}）"
                )
                self.panel.empty.show()
            elif incomplete:
                self.panel.empty.setText("已停止，部分字幕未收到终译。")
                self.panel.empty.show()
            self._on_stopped()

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
        self._sync_term_overlay()

    def _to_panel(self) -> None:
        """从字幕条切回主界面。"""
        self.overlay.hide()
        self.term_overlay.hide()
        self.panel.show()
        self.panel.raise_()
        self.panel.activateWindow()

    def _on_engine_changed(self) -> None:
        self.overlay.sync_controls()
        try:
            self.cfg.save()
        except Exception:
            pass
        # 识别器在构造时就把 provider 定死了，换引擎必须重建
        self._restart_if_running()

    def _on_terms_engine_changed(self) -> None:
        try:
            self.cfg.save()
        except Exception:
            pass
        # 术语引擎只影响术语抽取链路，热更新即可，不重启识别/翻译。
        if self._engine is not None:
            self._engine.reload_terms_config()

    def _on_mode(self) -> None:
        try:
            self.cfg.save()
        except Exception:
            pass
        # 字幕条上的模式/语向按钮要跟着面板走（两边都能改）
        self._sync_caption_mode()
        # 语言/方向是识别器建连时定死的，不重启等于界面变了、实际还在听旧语言
        self._restart_if_running()

    # ------------------------------------------------------------------ 关窗
    def _on_close(self, event) -> None:
        """点 X：运行中/排空中先不关，等本场收尾；空闲时直接放行。

        三种状态必须分开，否则会互相打架：
        - `draining`：**重复点关闭也只能 ignore**。放过一次就会立刻关窗，
          后台排空线程还在跑，等于没等。
        - `authorized`：用户已确认强退（或排空完成），这次必须 accept，
          否则 `panel.close()` 会再次触发排空，形成死循环。
        """
        if self._close_state == "authorized":
            event.accept()
            return
        if self._close_state == "draining":
            event.ignore()
            return
        active = self._engine is not None and (self._engine.running or self._engine.draining)
        if not self._starting and not active:
            self._invalidate_local_mt()
            event.accept()
            return
        event.ignore()
        self._close_state = "draining"
        self._invalidate_local_mt()
        if not self._starting:
            self._begin_quit_drain()

    def _begin_quit_drain(self) -> None:
        self.panel.set_busy("排空中…")
        self.overlay.set_busy(True, "排空中…")
        threading.Thread(
            target=self._drain_then_quit, name="quit-drain", daemon=True
        ).start()

    def _drain_then_quit(self) -> None:
        res = stop_and_wait(self.engine, self._quit_budget_s)
        if not res["drain_ok"]:
            res["close_outcome"] = "draining"
            self._close_outcome = "draining"
            self._quit_result = res
            print(f"[quit] {timeout_note(res)}", flush=True)
            self.bridge.drainTimeout.emit(int(res.get("queued_finals") or 0))
            return
        if res.get("delivery_complete_ok", True):
            res["close_outcome"] = "completed"
            self._close_outcome = "completed"
        else:
            res["close_outcome"] = "stopped_incomplete"
            self._close_outcome = "stopped_incomplete"
            unconfirmed = res.get("unconfirmed_rows") or {}
            unfinished = res.get("unfinished_tasks") or []
            print(
                f"[quit] stopped_incomplete: unfinished={len(unfinished)} unconfirmed={len(unconfirmed)}",
                flush=True,
            )
        self._quit_result = res
        self.bridge.quitReady.emit()

    def _finish_quit(self) -> None:
        """授权退出：先放行关窗，再退事件循环。"""
        self._invalidate_local_mt()
        self._end_meeting()
        self._close_state = "authorized"
        self.panel.close()      # closeEvent 看到 authorized 会 accept
        self.app.quit()

    def _on_quit_ready(self) -> None:
        self._finish_quit()

    def _on_drain_timeout(self, finals: int) -> None:
        head = f"仍在排空：{finals} 条定稿待译。" if finals else "仍在排空：收尾尚未完成。"
        ans = QMessageBox.question(
            self.panel,
            "仍在排空",
            head + "\n现在退出会丢掉最后一段译文，仍要退出吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            print(f"[quit] force quit: queued_finals={finals}", flush=True)
            self._finish_quit()
        else:
            # 继续等：回到 idle，并清掉这次（已超时的）结案结果。
            # 留着它，等用户重开第 2 场后再退出，aboutToQuit 会拿第 1 场的
            # 结果当第 2 场的结案，第 2 场带着未排空的队列直接退出。
            self._close_state = "idle"
            self._quit_result = None

    def _on_quit(self) -> None:
        # 兜底：不是通过窗口 closeEvent 退出的（脚本/信号）。
        # 已经等过就复用结果，不重复发起停止；没等过才补一次有界等待。
        self._invalidate_local_mt()
        try:
            engine = self._engine
            current = engine.run_no if engine is not None else None
            res = self._quit_result
            # 只复用「**同一场** + 已授权退出」的结案结果。关窗超时后用户选
            # “继续等待”、又开了第 2 场时，缓存里是第 1 场的结果——复用会让
            # 第 2 场带着未排空的翻译队列退出，ASR 也不会被关。
            reusable = (
                res is not None
                and self._close_state == "authorized"
                and res.get("run") == current
            )
            if not reusable and engine is not None and (engine.running or engine.draining):
                res = stop_and_wait(engine, self._quit_budget_s)
                self._quit_result = res
            if res is not None and res.get("run") == current and not res["drain_ok"]:
                print(f"[quit] {timeout_note(res)}", flush=True)
        except Exception:
            pass
        if self.meeting is not None:
            # During an externally triggered quit the GUI may have been waiting
            # synchronously for the engine. Consume its queued final captions first.
            self._close_state = "authorized"
            self._end_meeting()
        try:
            self.cfg.save()
        except Exception:
            pass


def run_app(cfg: AppConfig) -> int:
    return Application(cfg).run()
