"""用量与额度对话框。

官方没有任何一家提供"剩余额度"查询接口（百度/阿里/火山的语音用量都只能在控制台看），
所以这里做三件能做的事：
  1. 显示本地累计（识别按时长、翻译按字符，两种口径分开记）
  2. 让用户把买断的额度和"录入时官方已用量"填一次，之后就能看到真实剩余
  3. 提供控制台直达

额度按「目标」区分：`asr:volc` 和 `mt:baidu` 是两码事——百度既是识别引擎也是
翻译引擎，一个按小时一个按字符，混在一起就没法算。
"""

from __future__ import annotations

from PySide6.QtCore import QDate, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox,
    QDateEdit,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from .. import capabilities as caps
from ..config import AppConfig
from ..usage import UsageTracker, _fmt
from .engines import console_hint, console_url, engine_label
from .theme import PANEL_QSS, style_combo

# 翻译和识别是两个控制台，别把语音那个地址给翻译用
MT_CONSOLE = {
    "baidu": "https://fanyi-api.baidu.com/api/trans/product/desktop",
}
MT_CONSOLE_HINT = {
    "baidu": "百度翻译开放平台 → 管理控制台 → 我的服务",
}


class QuotaDialog(QDialog):
    def __init__(self, cfg: AppConfig, usage: UsageTracker, parent=None) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self.usage = usage

        self.setWindowTitle("用量与额度")
        self.setStyleSheet(PANEL_QSS)
        self.setWindowOpacity(1.0)
        self.setMinimumWidth(470)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(10)

        # ---- 目标：识别引擎 / 翻译引擎 ----
        targets: list[tuple[str, str]] = []
        asr_p = cfg.asr.provider
        targets.append((f"asr:{asr_p}", f"识别 · {engine_label(asr_p)}"))
        mt_p = cfg.mt.provider
        if mt_p and mt_p != "passthrough":
            key = f"local/{cfg.local_mt.model}" if mt_p == "llamacpp" else mt_p
            label = caps.mt_choice(key, cfg).short if mt_p in caps.MT_CAPS else mt_p
            targets.append((f"mt:{mt_p}", f"翻译 · {label}"))
        self._targets = targets

        self.cmb_target = QComboBox()
        for key, label in targets:
            self.cmb_target.addItem(label, key)
        self.cmb_target.currentIndexChanged.connect(self._load)
        root.addWidget(self.cmb_target)

        self.lab_used = QLabel("")
        self.lab_used.setWordWrap(True)
        root.addWidget(self.lab_used)

        form = QFormLayout()
        form.setSpacing(8)

        self.spn_total = QDoubleSpinBox()
        self.spn_total.setRange(0, 1e9)
        self.spn_total.setSpecialValueText("未登记")
        self.spn_total.valueChanged.connect(self._refresh)

        self.spn_base = QDoubleSpinBox()
        self.spn_base.setRange(0, 1e9)
        self.spn_base.setToolTip(
            "录入这一刻官方控制台显示的「已用量」。\n"
            "不填的话，刚登记 120 小时会显示「剩 120」，而官方其实已经只剩 119.73。"
        )
        self.spn_base.valueChanged.connect(self._refresh)

        exp_row = QHBoxLayout()
        exp_row.setSpacing(8)
        self.cmb_exp = QComboBox()
        self.cmb_exp.addItem("无限期（一直可用）", "forever")
        self.cmb_exp.addItem("按日期到期", "date")
        self.cmb_exp.currentIndexChanged.connect(self._on_exp_mode)
        self.date_exp = QDateEdit()
        self.date_exp.setCalendarPopup(True)
        self.date_exp.setDisplayFormat("yyyy-MM-dd")
        self.date_exp.setDate(QDate.currentDate().addYears(1))
        self.date_exp.dateChanged.connect(self._refresh)
        exp_row.addWidget(self.cmb_exp, 1)
        exp_row.addWidget(self.date_exp, 1)

        self.ed_note = QLineEdit()
        self.ed_note.setPlaceholderText("例如：试用期 / 免费额度")

        form.addRow("总额度", self.spn_total)
        form.addRow("录入时已用", self.spn_base)
        form.addRow("有效期", exp_row)
        form.addRow("备注", self.ed_note)
        root.addLayout(form)

        self.lab_left = QLabel("")
        self.lab_left.setWordWrap(True)
        root.addWidget(self.lab_left)

        self.lab_hint = QLabel("")
        self.lab_hint.setObjectName("sub")
        self.lab_hint.setWordWrap(True)
        root.addWidget(self.lab_hint)

        row = QHBoxLayout()
        row.addStretch(1)
        self.btn_console = QPushButton("打开控制台")
        self.btn_console.setObjectName("ghost")
        self.btn_console.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_console.clicked.connect(self._open_console)
        btn_ok = QPushButton("保存")
        btn_ok.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_ok.setDefault(True)
        btn_ok.clicked.connect(self._save)
        row.addWidget(self.btn_console)
        row.addWidget(btn_ok)
        root.addLayout(row)

        style_combo(self.cmb_target)
        style_combo(self.cmb_exp)
        self._load()

    # ------------------------------------------------------------------ 单位
    def current_key(self) -> str:
        return self.cmb_target.currentData() or ""

    def current_unit(self) -> str:
        return "char" if self.current_key().startswith("mt:") else "s"

    def _apply_unit(self) -> None:
        """识别按小时、翻译按字符，输入框跟着变。"""
        if self.current_unit() == "char":
            for w in (self.spn_total, self.spn_base):
                w.setDecimals(0)
                w.setSuffix(" 字符")
                w.setRange(0, 2e9)
            self.spn_total.setSingleStep(100000)
            self.spn_base.setSingleStep(10000)
        else:
            for w in (self.spn_total, self.spn_base):
                w.setDecimals(2)
                w.setSuffix(" 小时")
                w.setRange(0, 1000000)
            self.spn_total.setSingleStep(1)
            self.spn_base.setSingleStep(0.5)

    # ------------------------------------------------------------------ 读写
    def _load(self) -> None:
        key = self.current_key()
        if not key:
            return
        self._apply_unit()
        info = self.usage.quota_info(key)
        unit = self.current_unit()
        div = 1.0 if unit == "char" else 3600.0
        self.spn_total.blockSignals(True)
        self.spn_base.blockSignals(True)
        self.spn_total.setValue(round(info["total"] / div, 2 if unit != "char" else 0))
        self.spn_base.setValue(round(info["used_base"] / div, 2 if unit != "char" else 0))
        self.spn_total.blockSignals(False)
        self.spn_base.blockSignals(False)

        if info["expires"]:
            d = QDate.fromString(info["expires"], "yyyy-MM-dd")
            if d.isValid():
                self.date_exp.setDate(d)
            self.cmb_exp.setCurrentIndex(1)
        else:
            self.cmb_exp.setCurrentIndex(0)
        self.ed_note.setText(info["note"])
        self._on_exp_mode()

        kind, provider = key.split(":", 1)
        if kind == "mt":
            url, hint = MT_CONSOLE.get(provider, ""), MT_CONSOLE_HINT.get(provider, "")
            tail = "（字符数余量）"
        else:
            url, hint = console_url(provider), console_hint(provider)
            tail = "（本地记录可能与之有几秒误差）"
        self.btn_console.setVisible(bool(url))
        self.lab_hint.setText(f"官方数据在：{hint}{tail}" if hint else "")

    def _on_exp_mode(self) -> None:
        self.date_exp.setEnabled(self.cmb_exp.currentData() == "date")
        self._refresh()

    def _refresh(self) -> None:
        key = self.current_key()
        if not key:
            return
        kind, provider = key.split(":", 1)
        unit = self.current_unit()
        u = self.usage

        # 本地累计：识别看时长，翻译看字符
        if kind == "mt":
            local = u.chars_total(provider)
            self.lab_used.setText(
                f"本地累计：今日 {u.chars_today(provider):,} 字符 · 累计 {local:,} 字符"
            )
        else:
            local = u.total(provider)
            self.lab_used.setText(
                f"本地累计：本次 {_fmt(u.session(provider))} · "
                f"今日 {_fmt(u.today(provider))} · 累计 {_fmt(local)}"
            )

        total = self.spn_total.value()
        base = self.spn_base.value()
        dated = self.cmb_exp.currentData() == "date"
        exp = self.date_exp.date().toString("yyyy-MM-dd") if dated else ""

        if total <= 0:
            if dated:
                # 只有有效期没有时长额度（阿里试用期那种，按自然日倒计时）
                days = (self.date_exp.date().toPython() - QDate.currentDate().toPython()).days
                self.lab_left.setText(f"没有时长额度，{days} 天后到期（{exp}）")
                self.lab_left.setStyleSheet("color:#1a7f45;font-size:12px;")
            else:
                show = f"{local:,} 字符" if unit == "char" else _fmt(local)
                self.lab_left.setText(f"没登记额度就看不出剩余，只能看到用了多少（{show}）。")
                self.lab_left.setStyleSheet("color:#6b7684;font-size:12px;")
            return
        if dated and exp < QDate.currentDate().toString("yyyy-MM-dd"):
            self.lab_left.setText(f"⚠ 这份额度已于 {exp} 到期，续费后请更新有效期")
            self.lab_left.setStyleSheet("color:#c22f34;font-size:12px;")
            return

        left = total - base - (local / (3600.0 if unit == "s" else 1.0))
        if left <= 0:
            self.lab_left.setText("⚠ 按本地记录已经用完了登记的额度")
            self.lab_left.setStyleSheet("color:#c22f34;font-size:12px;")
            return
        tail = f"，至 {exp}" if dated else "，无限期"
        if unit == "s":
            self.lab_left.setText(
                f"剩余约 {left:.2f} 小时　（额度 {total:.2f} 小时{tail}）"
            )
        else:
            self.lab_left.setText(
                f"剩余约 {int(left):,} 字符　（额度 {int(total):,} 字符{tail}）"
            )
        self.lab_left.setStyleSheet("color:#1a7f45;font-size:12px;")

    def _save(self) -> None:
        key = self.current_key()
        if not key:
            return
        unit = self.current_unit()
        mul = 1.0 if unit == "char" else 3600.0
        exp = (
            self.date_exp.date().toString("yyyy-MM-dd")
            if self.cmb_exp.currentData() == "date"
            else ""
        )
        self.usage.set_quota(
            key,
            self.spn_total.value() * mul,
            unit=unit,
            expires=exp,
            used_base=self.spn_base.value() * mul,
            note=self.ed_note.text().strip(),
        )
        self.accept()

    def _open_console(self) -> None:
        key = self.current_key()
        if not key:
            return
        kind, provider = key.split(":", 1)
        url = MT_CONSOLE.get(provider, "") if kind == "mt" else console_url(provider)
        if url:
            QDesktopServices.openUrl(QUrl(url))
