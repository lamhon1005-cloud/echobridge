"""Independent native transcript and WAV replay window (Windows multimedia API)."""
import ctypes
import json
from bisect import bisect_right
from datetime import datetime
from html import escape
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QTextCursor, QPalette
from PySide6.QtWidgets import (QDialog, QListWidget, QListWidgetItem, QLabel, QSlider,
                               QHBoxLayout, QVBoxLayout, QPushButton, QTextBrowser, QTextEdit)


LOCAL_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S"

_STATUS_LABELS = {
    "timeout": "[翻译超时]",
    "unconfirmed": "[译文未确认]",
    "pending": "[译文未确认]",
    "fragment": "[未完片段]",
    "failed": "[译文未确认]",
    "error": "[译文未确认]",
}


def clock(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    return f"{minutes:02}:{seconds:02}"


class MeetingHistory(QDialog):
    def __init__(self, root: Path, parent):
        super().__init__(parent)
        self.root = root
        self.alias = f"meeting{id(self)}"
        self.opened = False
        self.playing = False
        self.timestamps = []
        self.highlighted = -1
        self.setWindowTitle("会议记录 · EchoBridge")
        self.setObjectName("root")
        self.resize(920, 580)
        layout = QHBoxLayout(self)
        self.sessions = QListWidget()
        self.sessions.setFixedWidth(210)
        layout.addWidget(self.sessions)
        detail = QVBoxLayout()
        layout.addLayout(detail, 1)
        self.title = QLabel("会议记录")
        self.title.setObjectName("title")
        detail.addWidget(self.title)
        controls = QHBoxLayout()
        self.play = QPushButton("播放原声")
        self.slider = QSlider(Qt.Horizontal)
        self.time = QLabel()
        controls.addWidget(self.play)
        controls.addWidget(self.slider, 1)
        controls.addWidget(self.time)
        detail.addLayout(controls)
        self.text = QTextBrowser()
        self.text.setOpenLinks(False)
        detail.addWidget(self.text, 1)
        self.sessions.currentItemChanged.connect(self.select)
        self.play.clicked.connect(self.toggle)
        self.slider.sliderMoved.connect(self.show_position)
        self.slider.sliderReleased.connect(lambda: self.seek(self.slider.sliderPosition()))
        self.slider.actionTriggered.connect(self.slider_action)
        self.text.anchorClicked.connect(lambda url: self.seek(int(url.path()), True))
        self.timer = QTimer(self, interval=250)
        self.timer.timeout.connect(self.tick)
        self.refresh()

    def refresh(self):
        selected = self.sessions.currentItem()
        key = selected.data(Qt.UserRole) if selected else None
        self.sessions.blockSignals(True)
        self.sessions.clear()
        index = 0
        for path in sorted(self.root.glob("*/record.json"), reverse=True):
            try:
                date = datetime.strptime(path.parent.name[:15],"%Y%m%d-%H%M%S")
            except ValueError:
                continue
            item = QListWidgetItem(date.strftime(LOCAL_TIMESTAMP_FORMAT))
            item.setData(Qt.UserRole, str(path))
            self.sessions.addItem(item)
            if str(path) == key:
                index = self.sessions.count() - 1
        self.sessions.setCurrentRow(index)
        self.sessions.blockSignals(False)
        if key is None or not self.sessions.currentItem() or self.sessions.currentItem().data(Qt.UserRole) != key:
            self.select(self.sessions.currentItem())

    def command(self, command):
        buf = ctypes.create_unicode_buffer(256)
        err = ctypes.windll.winmm.mciSendStringW(command, buf, len(buf), None)
        if err:
            ctypes.windll.winmm.mciGetErrorStringW(err, buf, len(buf))
            raise OSError(buf.value or f"播放错误 {err}")
        return buf.value

    def close_audio(self):
        self.timer.stop()
        if self.opened:
            try:
                self.command(f"close {self.alias}")
            except OSError:
                pass
        self.opened = self.playing = False
        self.play.setText("播放原声")

    def select(self, item, previous=None):
        self.close_audio()
        self.time.clear()
        self.timestamps = []
        self.highlighted = -1
        self.play.setEnabled(False)
        self.slider.setEnabled(False)
        self.slider.setValue(0)
        if not item:
            self.title.setText("会议记录")
            self.text.setPlainText("暂无会议记录。在主窗口左侧的「会议管理」中勾选「启用」，即可保存下一场会议的记录。")
            return
        path = Path(item.data(Qt.UserRole))
        try:
            data = json.loads(path.read_text("utf-8"))
            date = datetime.fromisoformat(data["date"]).strftime(LOCAL_TIMESTAMP_FORMAT)
            self.title.setText(date + "   " + data["direction"])
            self.slider.setRange(0, int(data["duration"] * 1000))
            blocks = []
            for row in data["rows"]:
                second = row["seconds"]
                seek_ms = int(second * 1000)
                self.timestamps.append(seek_ms)
                timestamp = row.get("timestamp")
                label = (datetime.fromisoformat(timestamp).strftime(LOCAL_TIMESTAMP_FORMAT)
                         if timestamp else clock(second))
                src_html = escape(row["source"])
                raw_status = row.get("status")
                if not raw_status:
                    # 兼容缺少 status 字段的老 record.json：保持原样展示，不补造状态
                    blocks.append(f'<p><a href="seek:{seek_ms}">{label}</a>　'
                                  f'{src_html}<br><b>{escape(row.get("translation", ""))}</b></p>')
                    continue
                status = str(raw_status).strip().lower()
                translation = str(row.get("translation") or "")
                trusted_prefix = str(row.get("trusted_prefix") or "").strip()
                if status == "confirmed":
                    blocks.append(f'<p><a href="seek:{seek_ms}">{label}</a>　'
                                  f'{src_html}<br><b>{escape(translation)}</b></p>')
                elif status == "asr_only":
                    blocks.append(f'<p><a href="seek:{seek_ms}">{label}</a>　{src_html}</p>')
                else:
                    tag = _STATUS_LABELS.get(status, "[译文未确认]")
                    preview_tr = str(row.get("preview_translation") or "").strip()
                    parts = [f"<i>{escape(tag)}</i>"]
                    if trusted_prefix:
                        parts.append(f"<span>已确认前缀（未完成）：{escape(trusted_prefix)}</span>")
                    elif preview_tr:
                        parts.append(f"<span>预览（待确认）：{escape(preview_tr)}</span>")
                    blocks.append(f'<p><a href="seek:{seek_ms}">{label}</a>　'
                                  f'{src_html}<br>{"　".join(parts)}</p>')
            self.text.setHtml("".join(blocks) or "本场没有识别到字幕。")
            self.highlight(0)
            self.audio = path.with_name("audio.wav")
            self.play.setEnabled(self.audio.is_file())
            self.slider.setEnabled(self.audio.is_file())
            self.time.setText("00:00 / " + clock(data["duration"]))
        except (TypeError, ValueError, KeyError, OSError) as exc:
            self.text.setPlainText(f"无法读取会议记录：{exc}")

    def highlight(self, ms):
        if not self.timestamps:
            return
        index = max(0, bisect_right(self.timestamps, ms) - 1)
        if index == self.highlighted:
            return
        self.highlighted = index
        block = self.text.document().findBlockByNumber(index)
        selection = QTextEdit.ExtraSelection()
        selection.cursor = QTextCursor(block)
        selection.cursor.select(QTextCursor.BlockUnderCursor)
        selection.format.setBackground(self.palette().color(QPalette.AlternateBase))
        self.text.setExtraSelections([selection])
        if self.playing:
            self.text.setTextCursor(QTextCursor(block))
            self.text.ensureCursorVisible()

    def slider_action(self, action):
        if not self.slider.isSliderDown():
            self.seek(self.slider.sliderPosition())

    def show_position(self, ms):
        self.highlight(ms)
        self.time.setText(clock(ms / 1000) + " / " + clock(self.slider.maximum() / 1000))

    def seek(self, ms, play=False):
        if not self.play.isEnabled():
            return
        ms = max(0, min(ms, self.slider.maximum()))
        self.slider.setValue(ms)
        self.show_position(ms)
        if not self.opened and not (play or self.playing):
            return
        try:
            if not self.opened:
                if not ctypes.windll.winmm.waveOutGetNumDevs():
                    raise OSError("未找到音频输出设备，请连接耳机或扬声器后重试。")
                self.command(f'open "{self.audio}" type waveaudio alias {self.alias}')
                self.opened = True
                self.command(f"set {self.alias} time format milliseconds")
            if play or self.playing:
                self.command(f"play {self.alias} from {ms}")
                self.playing = True
                self.play.setText("暂停回放")
                self.timer.start()
            else:
                self.command(f"seek {self.alias} to {ms}")
        except OSError as exc:
            self.close_audio()
            self.time.setText(str(exc))

    def toggle(self):
        if not self.playing:
            pos = self.slider.value()
            self.seek(pos if pos < self.slider.maximum() else 0, True)
            return
        try:
            self.command(f"pause {self.alias}")
            self.tick()
            self.playing = False
            self.timer.stop()
            self.play.setText("继续回放")
        except OSError as exc:
            self.close_audio()
            self.time.setText(str(exc))

    def tick(self):
        if self.slider.isSliderDown():
            return
        try:
            pos = int(self.command(f"status {self.alias} position"))
            self.slider.setValue(pos)
            self.show_position(pos)
            if self.command(f"status {self.alias} mode") == "stopped":
                self.close_audio()
                self.slider.setValue(self.slider.maximum())
        except (ValueError, OSError) as exc:
            self.close_audio()
            self.time.setText(str(exc))

    def hideEvent(self, event):
        self.close_audio()
        super().hideEvent(event)
