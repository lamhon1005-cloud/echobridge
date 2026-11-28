"""设置面板：换供应商、换密钥、换输出设备，全在这一页。

设计约束：
  - 密钥默认遮蔽，点「显示」才明文；保存后写入本地 config.json，不上传任何地方。
  - 换完保存即生效：主面板会重启引擎（约 1–2 秒），不需要退出程序。
  - 「测试」按钮真的去打一次目标接口，避免"填错了还以为能用"。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from .. import capabilities as caps
from ..config import TencentMtConfig, AppConfig
from .engines import ENGINE_CHOICES
from .google_options import (
    DEFAULT_LOCATION,
    DEFAULT_MODEL,
    LOCATIONS as GOOGLE_LOCATIONS,
    MODELS as GOOGLE_MODELS,
    check as google_check,
    suggest as google_suggest,
)
from .preview import SubtitlePreview
from .theme import PANEL_QSS, style_all_combos

# 引擎/语种都由 capabilities 派生，这里不再手写第二份清单
MT_CHOICES = caps.mt_choices()


class _PingWorker(QThread):
    """后台测各节点握手延迟。网络慢时一个节点能拖 5 秒，放主线程会冻界面。"""

    rows_ready = Signal(list)

    def run(self) -> None:  # noqa: D102
        from ..netprobe import probe_all

        try:
            rows = probe_all(times=3)
        except Exception:
            rows = []
        self.rows_ready.emit(rows)


class SettingsDialog(QDialog):
    saved = Signal()

    def __init__(self, cfg: AppConfig, parent=None) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self.setObjectName("root")
        self.setWindowTitle("设置 · EchoBridge")
        self.setStyleSheet(PANEL_QSS)
        # 顶层窗口的 QSS 背景在部分平台不生效，直接上调色板更稳
        pal = self.palette()
        pal.setColor(QPalette.ColorRole.Window, QColor("#f6f8fb"))
        self.setPalette(pal)
        self.setAutoFillBackground(True)
        # 有平台会把无边框/工具窗口的默认透明度带进来，设置页必须是不透明的
        self.setWindowOpacity(1.0)
        self.setMinimumWidth(680)
        self.resize(700, 780)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(10)

        title = QLabel("设置")
        title.setObjectName("title")
        root.addWidget(title)
        hint = QLabel("配置保存在本机 config.json，仅本程序读取；保存后立即生效。")
        hint.setObjectName("sub")
        root.addWidget(hint)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.viewport().setAutoFillBackground(False)
        scroll.setStyleSheet("background: transparent; border: none;")
        inner = QWidget()
        inner.setObjectName("scrollBody")
        body = QVBoxLayout(inner)
        body.setContentsMargins(0, 4, 6, 4)
        body.setSpacing(12)
        body.addWidget(self._card_baidu())
        body.addWidget(self._card_asr())
        body.addWidget(self._card_mt())
        body.addWidget(self._card_interim())
        body.addWidget(self._card_overlay())
        body.addStretch(1)
        scroll.setWidget(inner)
        root.addWidget(scroll, 1)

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
        # 下拉弹层是独立窗口，全局 QSS 里的 QComboBox QAbstractItemView 匹配不到，
        # 必须逐个把样式挂到 view 上，否则还是系统的半透明浮层
        style_all_combos(self)

    # ------------------------------------------------------------------ 卡片
    def _card(self, title: str, desc: str = "") -> tuple[QFrame, QVBoxLayout]:
        f = QFrame()
        f.setObjectName("card")
        # 卡片样式直接挂在自身上：放进 QScrollArea 后，祖先级 QSS 的
        # QFrame#card 规则在部分平台不生效，实测会出现"卡片透明"
        f.setStyleSheet(
            "QFrame#card { background: #ffffff; border: 1px solid #e6e9ef; border-radius: 12px; }"
        )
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

    def _card_baidu(self) -> QFrame:
        card, lay = self._card(
            "账号与密钥 · 百度智能云",
            "语音识别用这一套账号。申请地址 console.bce.baidu.com → 语音技术 → 创建应用，"
            "个人实名认证后有免费额度。填完点「测试」验证。",
        )
        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        form.setSpacing(8)
        self.ed_appid = QLineEdit()
        self.ed_apikey = QLineEdit()
        self.ed_secret = QLineEdit()
        for e in (self.ed_apikey, self.ed_secret):
            e.setEchoMode(QLineEdit.EchoMode.Password)
        self.chk_show = QCheckBox("显示密钥")
        self.chk_show.toggled.connect(self._toggle_secret)
        form.addRow("AppID", self.ed_appid)
        form.addRow("API Key", self.ed_apikey)
        form.addRow("Secret Key", self.ed_secret)
        form.addRow("", self.chk_show)
        lay.addLayout(form)

        row = QHBoxLayout()
        self.lab_baidu = QLabel("未测试")
        self.lab_baidu.setObjectName("sub")
        btn = QPushButton("测试账号")
        btn.clicked.connect(self._test_baidu)
        row.addWidget(btn)
        row.addWidget(self.lab_baidu, 1)
        lay.addLayout(row)
        return card

    def _card_asr(self) -> QFrame:
        card, lay = self._card(
            "语音识别",
            "这里只放账号和密钥——引擎在首页就能直接换。\n"
            "全部为流式引擎（边说边出字）；识别语言由引擎能力决定，在首页选。",
        )
        form = QFormLayout()
        form.setSpacing(8)
        self.cmb_asr = QComboBox()
        # 和首页共用一份清单，语种与百度模型号都来自 capabilities
        for label, val in ENGINE_CHOICES:
            self.cmb_asr.addItem(label, val)
        self.cmb_asr.currentIndexChanged.connect(self._refresh_visibility)
        form.addRow("引擎", self.cmb_asr)
        self.form_asr = form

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
        self.az_base_rows = [self.ed_az_ep, self.ed_az_key, self.ed_az_lang, self.ed_az_phr]
        self.az_region_only = [self.ed_az_region]
        self.az_stream_only = [self.ed_az_dep]
        self.az_rows = self.az_base_rows + self.az_region_only + self.az_stream_only

        # ---- 阿里云 NLS ----
        self.ed_ali_ak = QLineEdit()
        self.ed_ali_ak.setPlaceholderText("LTAI…（RAM 控制台创建）")
        self.ed_ali_sk = QLineEdit()
        self.ed_ali_sk.setEchoMode(QLineEdit.EchoMode.Password)
        # 中英是两个独立项目、两个 AppKey：阿里的识别语种绑在项目上，
        # 请求参数改不了，所以必须各填一个，由面板的方向自动挑。
        self.ed_ali_app = QLineEdit()
        self.ed_ali_app.setPlaceholderText("中文项目的 Appkey")
        self.ed_ali_app_en = QLineEdit()
        self.ed_ali_app_en.setPlaceholderText("英文项目的 Appkey（与中文不是同一个）")
        self.ed_ali_area = QLineEdit()
        self.ed_ali_area.setPlaceholderText("cn-shanghai（默认）")
        self.ed_ali_vocab = QLineEdit()
        self.ed_ali_vocab.setPlaceholderText("热词表 ID（阿里只能引用，不能内联传词）")
        self.lab_ali_hint = QLabel(
            "中英是两个项目、两个 Appkey，都在「智能语音交互 → 项目管理」里。"
            "填哪个不用管，主面板选中文还是英文时程序会自己挑。"
        )
        self.lab_ali_hint.setObjectName("sub")
        self.lab_ali_hint.setWordWrap(True)
        form.addRow("阿里 AccessKeyId", self.ed_ali_ak)
        form.addRow("阿里 AccessKeySecret", self.ed_ali_sk)
        form.addRow("阿里 AppKey（中文）", self.ed_ali_app)
        form.addRow("阿里 AppKey（英文）", self.ed_ali_app_en)
        form.addRow("阿里区域", self.ed_ali_area)
        form.addRow("阿里热词表", self.ed_ali_vocab)
        form.addRow("", self.lab_ali_hint)
        self.ali_rows = [
            self.ed_ali_ak, self.ed_ali_sk, self.ed_ali_app, self.ed_ali_app_en,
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
        form.addRow("Google 服务账号", self.ed_g_sa)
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
        self.cmb_g_model.currentIndexChanged.connect(self._sync_google_hint)
        self.cmb_g_area.currentIndexChanged.connect(self._sync_google_hint)
        self._ping_rows: list = []
        self._ping: _PingWorker | None = None
        self.g_rows = [
            self.ed_g_sa, self.ed_g_tok,
            self.cmb_g_model, area_box, self.lab_google,
        ]

        self.lab_ensemble = QLabel("")
        self.lab_ensemble.setObjectName("sub")
        self.lab_ensemble.setWordWrap(True)
        form.addRow("并行成员", self.lab_ensemble)

        self.lab_model = QLabel("")
        self.lab_model.setObjectName("sub")
        self.lab_model.setWordWrap(True)
        form.addRow("离线模型", self.lab_model)
        self.form_asr = form
        lay.addLayout(form)
        return card

    def _card_interim(self) -> QFrame:
        card, lay = self._card(
            "同传模式（边说边译）",
            "打开后，句子还没说完就先把译文草稿推上屏幕，落句时再用定稿替换——"
            "这是同传跟不跟得上的关键。关掉的话译文要等整句落定，字幕会明显滞后半句。",
        )
        self.chk_interim = QCheckBox("启用边说边译")
        self.chk_interim.toggled.connect(self._sync_interim_hint)
        lay.addWidget(self.chk_interim)

        form = QFormLayout()
        form.setSpacing(8)
        self.spn_after = QDoubleSpinBox()
        self.spn_after.setRange(0.2, 3.0)
        self.spn_after.setSingleStep(0.1)
        self.spn_after.setSuffix(" 秒")
        self.spn_after.setToolTip("开口后多久开始送第一次草稿翻译。太短会翻到半截词，0.5–0.8 比较稳。")
        self.spn_interval = QDoubleSpinBox()
        self.spn_interval.setRange(0.2, 2.0)
        self.spn_interval.setSingleStep(0.05)
        self.spn_interval.setSuffix(" 秒")
        self.spn_interval.setToolTip("两次草稿之间最小间隔。太密会打爆翻译接口且译文跳变。")
        form.addRow("开口后开始", self.spn_after)
        form.addRow("草稿间隔", self.spn_interval)
        lay.addLayout(form)

        self.lab_interim = QLabel("")
        self.lab_interim.setObjectName("sub")
        self.lab_interim.setWordWrap(True)
        lay.addWidget(self.lab_interim)
        return card

    def _card_mt(self) -> QFrame:
        card, lay = self._card("翻译", "大模型支持上下文、能把半句直译；百度翻译更快更便宜，但逐句独立。")
        form = QFormLayout()
        form.setSpacing(8)
        self.cmb_mt = QComboBox()
        for label, val in MT_CHOICES:
            self.cmb_mt.addItem(label, val)
        self.cmb_mt.currentIndexChanged.connect(self._refresh_visibility)
        form.addRow("引擎", self.cmb_mt)

        self.ed_base = QLineEdit()
        self.ed_base.setPlaceholderText("https://api.deepseek.com/v1")
        self.ed_model = QLineEdit()
        self.ed_model.setPlaceholderText("deepseek-chat")
        self.ed_llmkey = QLineEdit()
        self.ed_llmkey.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_fy_appid = QLineEdit()
        self.ed_fy_secret = QLineEdit()
        self.ed_fy_secret.setEchoMode(QLineEdit.EchoMode.Password)
        self.lab_fy = QLabel(
            "百度翻译是独立平台：去 fanyi-api.baidu.com 注册，拿它自己的 APPID 与密钥。"
            "与上面的语音账号不通用。"
        )
        self.lab_fy.setObjectName("sub")
        self.lab_fy.setWordWrap(True)
        form.addRow("翻译 AppID", self.ed_fy_appid)
        form.addRow("翻译密钥", self.ed_fy_secret)
        form.addRow("", self.lab_fy)
        self.fy_rows = [self.ed_fy_appid, self.ed_fy_secret, self.lab_fy]

        self.lab_llm = QLabel("任何 OpenAI 兼容接口都行：DeepSeek / 通义 / 月之暗面 / 本地 vLLM")
        self.lab_llm.setObjectName("sub")
        self.lab_llm.setWordWrap(True)
        form.addRow("Base URL", self.ed_base)
        form.addRow("模型", self.ed_model)
        form.addRow("API Key", self.ed_llmkey)
        form.addRow("", self.lab_llm)
        lay.addLayout(form)
        self.form_mt = form
        self.mt_rows = [self.ed_base, self.ed_model, self.ed_llmkey, self.lab_llm]

        # ---- 腾讯云 TokenHub · HY-MT3 专用翻译模型 ----
        # 和上面那条共用 prompt 实现，只是 key / 端点 / 模型名各存一份，
        # 用户原来的 DeepSeek key 不会被覆盖。
        self.ed_tc_key = QLineEdit()
        self.ed_tc_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_tc_key.setPlaceholderText("sk-…（TokenHub 控制台 → API Key 管理）")
        self.ed_tc_model = QLineEdit()
        self.ed_tc_model.setPlaceholderText(TencentMtConfig.model)
        self.ed_tc_base = QLineEdit()
        self.ed_tc_base.setPlaceholderText("https://tokenhub.tencentmaas.com/v1")
        self.lab_tc = QLabel(
            "专用翻译模型（33 语种，8K 上下文），按 token 计费。"
            "实测半句不补全、延迟约 1 秒，比通用大模型更适合逐句同传。"
        )
        self.lab_tc.setObjectName("sub")
        self.lab_tc.setWordWrap(True)
        form.addRow("腾讯 API Key", self.ed_tc_key)
        form.addRow("腾讯模型", self.ed_tc_model)
        form.addRow("腾讯端点", self.ed_tc_base)
        form.addRow("", self.lab_tc)
        self.tc_rows = [self.ed_tc_key, self.ed_tc_model, self.ed_tc_base, self.lab_tc]

        row = QHBoxLayout()
        self.lab_mt = QLabel("")
        self.lab_mt.setObjectName("sub")
        self.lab_mt.setWordWrap(True)
        btn = QPushButton("测试翻译")
        btn.clicked.connect(self._test_mt)
        row.addWidget(btn)
        row.addWidget(self.lab_mt, 1)
        lay.addLayout(row)
        return card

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
            "悬浮字幕窗的外观。保存后立即生效，不用重新开始；"
            "右键字幕条还能临时调字号和透明度。",
        )
        form = QFormLayout()
        form.setSpacing(10)

        box, self.sld_ov_font = self._make_slider(14, 72, 30, " px")
        box.setToolTip("译文那一行的大小。")
        form.addRow("译文字号", box)

        box, self.sld_ov_src = self._make_slider(0, 72, 0, " px", zero_text="自动")
        box.setToolTip(
            "原文（识别结果）的大小。\n"
            "最左边 = 自动：识别模式与译文同大，同传模式取译文的 70%。\n"
            "拖到具体值就固定，不受模式影响；字幕条右键也能单独调。"
        )
        form.addRow("原文字号", box)

        box, self.sld_ov_width = self._make_slider(480, 3840, 1080, " px", step=20)
        box.setToolTip("整条字幕的宽度。字越大，同一行能放的字越少。")
        form.addRow("宽度", box)

        box, self.sld_ov_height = self._make_slider(0, 2160, 0, " px", zero_text="自动", step=20)
        box.setToolTip("最左边 = 高度跟着内容走。拖动字幕条边框也会写进这里。")
        form.addRow("高度", box)

        box, self.sld_ov_lines = self._make_slider(1, 8, 3, " 句")
        box.setToolTip(
            "字幕条上最多留几段原文（一段就是识别出的一句/一段话）。"
            "超出或窗口高度不够时，先淘汰最旧的一段，不切半段。"
        )
        form.addRow("保留句数", box)

        box, self.sld_ov_opacity = self._make_slider(72, 100, 92, " %")
        box.setToolTip("底色不透明度。低于 72% 字会糊在画面里，所以下限卡住。")
        form.addRow("底色不透明度", box)

        self.chk_ov_src = QCheckBox("同时显示原文（小字在译文上方）")
        self.chk_ov_src.setToolTip("只看译文时关掉，字幕会更紧凑。")
        form.addRow("", self.chk_ov_src)
        lay.addLayout(form)

        # 实时样品：改上面任一滑块立刻反映出来，不用跑去屏幕上试
        self.preview = SubtitlePreview()
        lay.addWidget(self.preview)
        for w in (
            self.sld_ov_font, self.sld_ov_src, self.sld_ov_width,
            self.sld_ov_height, self.sld_ov_opacity,
        ):
            w.valueChanged.connect(self._refresh_preview)
        self.chk_ov_src.toggled.connect(self._refresh_preview)

        row = QHBoxLayout()
        btn = QPushButton("按屏幕宽度铺满")
        btn.clicked.connect(self._overlay_full_width)
        self.lab_ov = QLabel("")
        self.lab_ov.setObjectName("sub")
        row.addWidget(btn)
        row.addWidget(self.lab_ov, 1)
        lay.addLayout(row)
        return card

    def _refresh_preview(self) -> None:
        self.preview.refresh(
            int(self.sld_ov_font.value()),
            int(self.sld_ov_width.value()),
            self.sld_ov_opacity.value() / 100.0,
            self.chk_ov_src.isChecked(),
            int(self.sld_ov_src.value()),
        )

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
    def _toggle_secret(self, on: bool) -> None:
        mode = QLineEdit.EchoMode.Normal if on else QLineEdit.EchoMode.Password
        self.ed_apikey.setEchoMode(mode)
        self.ed_secret.setEchoMode(mode)
        self.ed_llmkey.setEchoMode(mode)

    def _load(self) -> None:
        b, m = self.cfg.baidu, self.cfg.mt
        self.ed_appid.setText(b.app_id)
        self.ed_apikey.setText(b.api_key)
        self.ed_secret.setText(b.secret_key)

        self._fill_fields()

        self._select(self.cmb_mt, m.provider)
        self.ed_base.setText(m.base_url)
        self.ed_model.setText(m.model)
        self.ed_llmkey.setText(m.api_key)
        self.ed_fy_appid.setText(self.cfg.fanyi.app_id)
        self.ed_fy_secret.setText(self.cfg.fanyi.secret_key)

        self._refresh_visibility()
        self._refresh_preview()

    @staticmethod
    def _select(cmb: QComboBox, value: str) -> None:
        idx = cmb.findData(value)
        if idx >= 0:
            cmb.setCurrentIndex(idx)

    def _sync_google_hint(self) -> None:
        model = self.cmb_g_model.currentData()
        area = self.cmb_g_area.currentData()
        if not model or not area:
            return
        ok, note = google_check(model, area)
        if ok is True:
            text = f"✓ {note}"
        elif ok is False:
            text = f"✗ {note}——{google_suggest(model, area)}"
        else:
            text = f"· {note}"
        if self._ping_rows:
            from ..netprobe import ranked

            order = ranked(self._ping_rows)
            # 只报「当前模型能用的」节点里最快的——报全网最快没意义，
            # chirp_3 用不了亚太节点，那样的第一名只会误导。
            usable = [(l, m) for l, m in order if google_check(model, l)[0] is not False]
            if usable:
                # 报前三名而不是只报第一：单次握手噪声大，第一名未必稳定
                top = "  ".join(f"{l} {m:.0f}" for l, m in usable[:3])
                text += (
                    f"\n实测网络（{model} 可用）：{top}"
                    f"  ｜{len(order)} 个可达，{len(usable)} 个能跑 {model}"
                )
        self.lab_google.setText(text)

    def closeEvent(self, event) -> None:  # noqa: N802
        # 测速线程还没跑完就销毁对话框，Qt 会因线程未结束而报错
        if self._ping is not None and self._ping.isRunning():
            self._ping.wait(4000)
        super().closeEvent(event)

    def _ping_google(self) -> None:
        if self._ping is not None and self._ping.isRunning():
            return
        self.btn_g_ping.setEnabled(False)
        self.btn_g_ping.setText("测速中…")
        self.lab_google.setText("正在测 8 个节点的握手延迟，通常 5–10 秒…")
        self._ping = _PingWorker(self)
        self._ping.rows_ready.connect(self._on_ping_done)
        self._ping.start()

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
        usable = [(l, m) for l, m in order if google_check(model, l)[0] is not False]
        if not usable:
            self.lab_google.setText(
                self.lab_google.text() + f"\n注意：没有一个可达节点能跑 {model}，得换模型"
            )

    def _sync_interim_hint(self) -> None:
        on = self.chk_interim.isChecked()
        self.spn_after.setEnabled(on)
        self.spn_interval.setEnabled(on)
        if on:
            self.lab_interim.setText(
                "草稿译文会用浅色显示，落句后变深色。翻译接口按调用次数计费，"
                "间隔调小会增加调用量。"
            )
        else:
            self.lab_interim.setText("已关闭：译文要等整句落定才出现，字幕会滞后约半句到一句。")

    def _fill_fields(self) -> None:
        """把 config 里的值灌进控件。**只在打开设置页时调一次。**

        原来这段和 `_refresh_visibility` 混在一起，结果是：改完密钥还没保存，
        随手切一下引擎下拉，所有输入框就被 config 里的旧值覆盖回去。
        """
        a = self.cfg.asr
        self._select(self.cmb_asr, a.provider)
        self.lab_model.setText(str(a.resolved_model_dir()))

        az = self.cfg.azure
        self.ed_az_ep.setText(az.endpoint)
        self.ed_az_key.setText(az.api_key)
        self.ed_az_dep.setText(az.deployment)
        self.ed_az_region.setText(az.region)
        self.ed_az_lang.setText(az.language)
        self.ed_az_phr.setText("、".join(az.phrases) if az.phrases else "")

        self.ed_ali_ak.setText(self.cfg.aliyun.access_key_id)
        self.ed_ali_sk.setText(self.cfg.aliyun.access_key_secret)
        self.ed_ali_app.setText(self.cfg.aliyun.app_key)
        self.ed_ali_app_en.setText(self.cfg.aliyun.app_key_en)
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
        self._select(self.cmb_g_model, self.cfg.google.model or DEFAULT_MODEL)
        self._select(self.cmb_g_area, self.cfg.google.area or DEFAULT_LOCATION)
        self._sync_google_hint()

        self.ed_qw_key.setText(self.cfg.dashscope.api_key)
        self.ed_qw_ws.setText(self.cfg.dashscope.workspace_id)
        self.ed_qw_url.setText(self.cfg.dashscope.url)
        self._select(self.cmb_qw_region, self.cfg.dashscope.region or "beijing")
        self._select(self.cmb_qw_td, self.cfg.dashscope.turn_detection or "server_vad")
        self.ed_qw_phr.setText(
            "，".join(f"{k}={v}" for k, v in (self.cfg.dashscope.phrases or {}).items())
        )

        self.ed_tc_key.setText(self.cfg.tencent.api_key)
        self.ed_tc_model.setText(self.cfg.tencent.model)
        self.ed_tc_base.setText(self.cfg.tencent.base_url)

        ui = self.cfg.ui
        self.sld_ov_font.setValue(int(ui.overlay_font_px))
        self.sld_ov_src.setValue(int(getattr(ui, "overlay_src_px", 0) or 0))
        self.sld_ov_width.setValue(int(ui.overlay_width))
        self.sld_ov_height.setValue(int(getattr(ui, "overlay_height", 0) or 0))
        self.sld_ov_lines.setValue(int(ui.history_lines))
        self.sld_ov_opacity.setValue(int(round(float(ui.overlay_opacity) * 100)))
        self.chk_ov_src.setChecked(bool(ui.show_source))

        self.chk_interim.setChecked(bool(self.cfg.interim.enabled))
        self.spn_after.setValue(float(self.cfg.interim.after_s))
        self.spn_interval.setValue(float(self.cfg.interim.interval_s))

    def _refresh_visibility(self) -> None:
        """只决定「哪些行该显示」，绝不回写控件值。"""
        asr = self.cmb_asr.currentData()
        # 注意：这里不能用 w.isVisible() 回读——窗口还没 show 时它恒为 False，
        # 会把标签永久隐藏（踩过一次）。必须用"期望值"显式设置。
        members = self.cfg.asr.members or [
            {"provider": "sherpa_online", "role": "draft"},
            {"provider": "baidu", "role": "final"},
        ]
        self.lab_ensemble.setText(
            "、".join(f"{m.get('provider')}({m.get('role')})" for m in members)
        )
        self._sync_interim_hint()
        for w, want in (
            (self.lab_model, asr == "sherpa_online"),
            (self.lab_ensemble, asr == "ensemble"),
        ):
            w.setVisible(want)
            lab = self.form_asr.labelForField(w)
            if lab is not None:
                lab.setVisible(want)
        for rows, targets in (
            (self.ali_rows, ("aliyun",)),
            (self.volc_rows, ("volc",)),
            (self.g_rows, ("google",)),
            (self.qw_rows, ("qwen_translate",)),
        ):
            for w in rows:
                want = asr in targets
                w.setVisible(want)
                lab = self.form_asr.labelForField(w)
                if lab is not None:
                    lab.setVisible(want)
        if asr == "google":
            self._sync_google_hint()

        is_azure = asr in ("azure_mai", "azure_speech", "azure_translate")
        for w in self.az_rows:
            want = is_azure
            if w in self.az_region_only:
                want = asr in ("azure_speech", "azure_translate")
            elif w in self.az_stream_only:
                want = asr == "azure_mai"
            w.setVisible(want)
            lab = self.form_asr.labelForField(w)
            if lab is not None:
                lab.setVisible(want)

        mt = self.cmb_mt.currentData()
        for w in self.mt_rows:
            w.setVisible(mt == "llm")
            lab = self.form_mt.labelForField(w)
            if lab is not None:
                lab.setVisible(mt == "llm")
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

        # 识别器自带译文时翻译层是空转的：这一块必须置灰并说明，
        # 否则用户会以为这里的引擎生效，改了半天没反应。
        asr_has_mt = caps.has_builtin_translation(asr)
        for w in (self.cmb_mt, *self.mt_rows, *self.tc_rows, *self.fy_rows):
            w.setEnabled(not asr_has_mt)
        if asr_has_mt:
            self.lab_mt.setText(
                "当前识别引擎自带译文，这里的翻译引擎不生效；"
                "翻译方向请在主面板「工作模式」里直接选"
            )
        elif self.lab_mt.text().startswith("当前识别引擎自带译文"):
            # 换回只识别的引擎时把这句旧提示清掉，否则一直挂着
            self.lab_mt.setText("")


    def _test_baidu(self) -> None:
        import httpx

        appid, key, secret = self.ed_appid.text().strip(), self.ed_apikey.text().strip(), self.ed_secret.text().strip()
        if not (appid and key and secret):
            self.lab_baidu.setText("三项都要填")
            return
        self.lab_baidu.setText("测试中…")
        QApplication_process()
        try:
            r = httpx.post(
                "https://openapi.baidu.com/oauth/2.0/token",
                params={"grant_type": "client_credentials", "client_id": key, "client_secret": secret},
                timeout=10,
            )
            obj = r.json()
            if "access_token" in obj:
                self.lab_baidu.setText(f"✓ 通过，token 有效期 {int(obj.get('expires_in', 0))/86400:.0f} 天")
            else:
                self.lab_baidu.setText(f"✗ {obj.get('error')}: {obj.get('error_description')}")
        except Exception as e:
            self.lab_baidu.setText(f"✗ {type(e).__name__}: {e}")

    def _test_qwen(self) -> None:
        """握手一次，确认 Key / 地域 / 业务空间 ID 是配套的。

        只发 session.update 就关，不推音频、不触发翻译——不消耗额度。
        """
        import json as _json
        import time as _time

        key = self.ed_qw_key.text().strip()
        if not key:
            self.lab_qw.setText("先填 API Key")
            return
        region = self.cmb_qw_region.currentData() or "beijing"
        ws_id = self.ed_qw_ws.text().strip()
        if ws_id:
            host = (
                f"{ws_id}.cn-beijing.maas.aliyuncs.com"
                if region == "beijing"
                else f"{ws_id}.ap-southeast-1.maas.aliyuncs.com"
            )
        else:
            host = (
                "dashscope.aliyuncs.com" if region == "beijing" else "dashscope-intl.aliyuncs.com"
            )
        url = (self.cfg.dashscope.url or "").strip() or (
            f"wss://{host}/api-ws/v1/realtime"
            f"?model={self.cfg.dashscope.model or 'qwen3.8-livetranslate-flash-realtime'}"
        )
        self.lab_qw.setText("握手测试中…")
        QApplication_process()
        try:
            import websocket

            ws = websocket.create_connection(url, header=[f"Authorization: Bearer {key}"], timeout=8)
            try:
                ws.send(
                    _json.dumps(
                        {
                            "type": "session.update",
                            "session": {
                                "output_modalities": ["text"],
                                "translation": {"language": "en"},
                            },
                        }
                    )
                )
                deadline = _time.time() + 6
                while _time.time() < deadline:
                    raw = ws.recv()
                    if not raw:
                        continue
                    text = raw if isinstance(raw, str) else raw.decode("utf-8", "ignore")
                    obj = _json.loads(text)
                    kind = obj.get("type")
                    if kind == "session.updated":
                        self.lab_qw.setText("✓ 握手通过，模型可用")
                        return
                    if kind == "error":
                        err = obj.get("error") or {}
                        self.lab_qw.setText(f"✗ {err.get('code')}: {err.get('message')}")
                        return
                self.lab_qw.setText("△ 连上了但没等到 session.updated：确认该模型已开通")
            finally:
                try:
                    ws.close()
                except Exception:
                    pass
        except Exception as e:
            self.lab_qw.setText(f"✗ {type(e).__name__}: {e}")

    def _test_mt(self) -> None:
        provider = self.cmb_mt.currentData()
        if provider == "llm":
            import httpx

            key = self.ed_llmkey.text().strip()
            base = self.ed_base.text().strip().rstrip("/")
            if not key:
                self.lab_mt.setText("先填 API Key")
                return
            self.lab_mt.setText("测试中…")
            QApplication_process()
            try:
                r = httpx.post(
                    f"{base}/chat/completions",
                    headers={"Authorization": f"Bearer {key}"},
                    json={"model": self.ed_model.text().strip(), "messages": [{"role": "user", "content": "ping"}], "max_tokens": 5},
                    timeout=15,
                )
                self.lab_mt.setText("✓ 通过" if r.status_code == 200 else f"✗ HTTP {r.status_code}: {r.text[:120]}")
            except Exception as e:
                self.lab_mt.setText(f"✗ {type(e).__name__}: {e}")
        elif provider == "tencent_mt":
            import httpx

            key = self.ed_tc_key.text().strip()
            base = (
                self.ed_tc_base.text().strip() or "https://tokenhub.tencentmaas.com/v1"
            ).rstrip("/")
            model = self.ed_tc_model.text().strip() or TencentMtConfig.model
            if not key:
                self.lab_mt.setText("先填腾讯 API Key")
                return
            self.lab_mt.setText("测试中…")
            QApplication_process()
            try:
                # 起一次真翻译而不是 ping：只有真译过才知道 key 和模型是不是配套的
                r = httpx.post(
                    f"{base}/chat/completions",
                    headers={"Authorization": f"Bearer {key}"},
                    json={
                        "model": model,
                        "messages": [
                            {"role": "system", "content": "把文本译成英语，只输出译文。"},
                            {"role": "user", "content": "今天上午我们讨论三件事。"},
                        ],
                        "temperature": 0.1,
                        "max_tokens": 80,
                    },
                    timeout=25,
                )
                if r.status_code == 200:
                    out = (r.json()["choices"][0]["message"]["content"] or "").strip()
                    self.lab_mt.setText(f"✓ 通过：{out[:40]}")
                else:
                    self.lab_mt.setText(f"✗ HTTP {r.status_code}: {r.text[:110]}")
            except Exception as e:
                self.lab_mt.setText(f"✗ {type(e).__name__}: {e}")
        elif provider == "baidu":
            self.lab_mt.setText("百度翻译用「翻译 AppID / 翻译密钥」，与语音账号分开")
        else:
            self.lab_mt.setText("当前不翻译")


    # ------------------------------------------------------------------ 保存
    def _collect(self, cfg: AppConfig) -> None:
        cfg.baidu.app_id = self.ed_appid.text().strip()
        cfg.baidu.api_key = self.ed_apikey.text().strip()
        cfg.baidu.secret_key = self.ed_secret.text().strip()

        cfg.asr.provider = self.cmb_asr.currentData()
        # 百度的模型号（dev_pid）由语言决定，没有独立控件；
        # 中/英/粤三档的映射在 capabilities.BAIDU_PID 里。
        if cfg.asr.provider == "baidu":
            cfg.asr.dev_pid = caps.BAIDU_PID.get(
                cfg.mt.source_lang, caps.BAIDU_PID["zh"]
            )
        cfg.azure.endpoint = self.ed_az_ep.text().strip()
        cfg.azure.api_key = self.ed_az_key.text().strip()
        cfg.azure.deployment = self.ed_az_dep.text().strip()
        cfg.ui.overlay_font_px = int(self.sld_ov_font.value())
        cfg.ui.overlay_src_px = int(self.sld_ov_src.value())
        cfg.ui.overlay_width = int(self.sld_ov_width.value())
        cfg.ui.overlay_height = int(self.sld_ov_height.value())
        cfg.ui.history_lines = int(self.sld_ov_lines.value())
        cfg.ui.overlay_opacity = max(0.72, min(1.0, self.sld_ov_opacity.value() / 100.0))
        cfg.ui.show_source = self.chk_ov_src.isChecked()

        cfg.interim.enabled = self.chk_interim.isChecked()
        cfg.interim.after_s = float(self.spn_after.value())
        cfg.interim.interval_s = float(self.spn_interval.value())
        cfg.interim.sane()
        cfg.aliyun.access_key_id = self.ed_ali_ak.text().strip()
        cfg.aliyun.access_key_secret = self.ed_ali_sk.text().strip()
        cfg.aliyun.app_key = self.ed_ali_app.text().strip()
        cfg.aliyun.app_key_en = self.ed_ali_app_en.text().strip()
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

        cfg.mt.provider = self.cmb_mt.currentData()
        cfg.mt.base_url = self.ed_base.text().strip() or cfg.mt.base_url
        cfg.mt.model = self.ed_model.text().strip() or cfg.mt.model
        cfg.mt.api_key = self.ed_llmkey.text().strip()
        cfg.tencent.api_key = self.ed_tc_key.text().strip()
        cfg.tencent.model = self.ed_tc_model.text().strip() or TencentMtConfig.model
        cfg.tencent.base_url = (
            self.ed_tc_base.text().strip() or "https://tokenhub.tencentmaas.com/v1"
        )
        cfg.fanyi.app_id = self.ed_fy_appid.text().strip()
        cfg.fanyi.secret_key = self.ed_fy_secret.text().strip()

    def _save(self) -> None:
        self._collect(self.cfg)
        # 简单自检：选了需要账号的路径却没填账号，直接拦下
        if self.cfg.asr.provider == "aliyun" and not self.cfg.aliyun.ready():
            ali = self.cfg.aliyun
            en = (ali.language or "").strip().lower().startswith("en")
            if not ali.resolved_app_key():
                QMessageBox.warning(
                    self,
                    f"缺{'英文' if en else '中文'}项目的 AppKey",
                    "阿里云的识别语种绑在「项目」上：中文和英文是两个独立项目、两个 Appkey，\n"
                    "请求参数改不了。当前主面板方向要用"
                    f"{'英文' if en else '中文'}项目，但那一栏是空的。\n\n"
                    "去「智能语音交互 → 项目管理」把两个项目的 Appkey 都填上。",
                )
            else:
                QMessageBox.warning(
                    self,
                    "阿里云配置不完整",
                    "还差 AccessKeyId + AccessKeySecret（RAM 控制台创建），\n"
                    "或者直接填一个控制台生成的 Token。",
                )
            return
        if self.cfg.asr.provider == "volc" and not self.cfg.volc.ready():
            QMessageBox.warning(
                self,
                "火山引擎配置不完整",
                "两种填法任选一种：\\n"
                "• 新版控制台：只填 API Key\\n"
                "• 旧版控制台：填 APP ID + Access Token\\n\\n"
                "控制台：console.volcengine.com → 智能语音技术 → 流式语音识别。",
            )
            return
        if self.cfg.asr.provider == "google" and not self.cfg.google.ready():
            QMessageBox.warning(
                self,
                "Google 配置不完整",
                "需要服务账号 JSON 路径，或一个 access token。\\n\\n"
                "服务账号：GCP 控制台 → IAM 与管理 → 服务账号 → 密钥 → 添加密钥（JSON）。",
            )
            return
        if self.cfg.mt.provider == "tencent_mt" and not self.cfg.tencent.ready():
            QMessageBox.warning(
                self,
                "腾讯混元翻译配置不完整",
                "需要 TokenHub 的 API Key（sk- 开头）。\n\n"
                "console.cloud.tencent.com → TokenHub → API Key 管理 → 新建。\n"
                f"默认模型为 {TencentMtConfig.model}。",
            )
            return
        if self.cfg.asr.provider == "qwen_translate" and not self.cfg.dashscope.ready():
            QMessageBox.warning(
                self,
                "Qwen 配置不完整",
                "需要百炼的 API Key（sk- 开头）。\n\n"
                "百炼控制台 → 右上角「API-KEY」→ 创建。\n"
                "业务空间 ID 可以留空（留空走通用域名）；填错了反而连不上。",
            )
            return
        if self.cfg.asr.provider == "azure_translate":
            if not (self.cfg.azure.api_key.strip() and self.cfg.azure.region.strip()):
                QMessageBox.warning(
                    self,
                    "Azure 配置不完整",
                    "识别+翻译一体需要：API Key + 区域。\\n\\n"
                    "区域是门户「Keys and endpoint」页里的「位置」，例如 swedencentral。",
                )
                return
            src = (self.cfg.azure.language or "zh").strip().lower()
            dst = (self.cfg.mt.target_lang or "en").strip().lower()
            if src == dst:
                QMessageBox.warning(
                    self,
                    "语言方向不对",
                    f"源语言和目标语言都是 {src}，Azure 翻译接口不会执行翻译。\\n\\n"
                    "「语言」填源语言（如 zh），面板的目标语言选另一种（如 英文）。\\n"
                    "如果只想要中文字幕，改用「Azure 语音（只识别，流式）」。",
                )
                return
        if self.cfg.asr.provider == "azure_speech" and not (
            self.cfg.azure.api_key.strip() and self.cfg.azure.region.strip()
        ):
            QMessageBox.warning(
                self,
                "Azure 配置不完整",
                "Speech SDK 走区域而不是端点，需要：API Key + 区域。\\n\\n"
                "区域就是门户「Keys and endpoint」页里的「位置」，例如 swedencentral。",
            )
            return
        if self.cfg.asr.provider == "azure_mai" and not self.cfg.azure.ready():
            QMessageBox.warning(
                self,
                "Azure 配置不完整",
                "选 Azure MAI 需要三项：端点、API Key、部署名。\n\n"
                "端点形如 https://<资源名>.services.ai.azure.com，"
                "部署名是 Foundry 里部署模型时起的名字。",
            )
            return
        needs_baidu = self.cfg.asr.provider == "baidu" or self.cfg.mt.provider == "baidu"
        fy_secret = self.cfg.fanyi.secret_key
        if self.cfg.mt.provider == "baidu" and fy_secret and fy_secret == self.cfg.fanyi.app_id:
            QMessageBox.warning(
                self,
                "翻译密钥填错了",
                "「翻译密钥」和「翻译 AppID」填成了同一个值。\n\n"
                "百度翻译的密钥是 32 位十六进制字符串，在 fanyi-api.baidu.com → 管理控制台 → 我的应用 里。",
            )
            return
        if self.cfg.mt.provider == "baidu" and not self.cfg.fanyi.ready():
            QMessageBox.warning(
                self,
                "缺少翻译账号",
                "百度翻译需要 fanyi-api.baidu.com 的独立账号（APPID + 密钥），\n"
                "不能用语音账号代替。也可以先切到「大模型翻译」或「不翻译」。",
            )
            return
        if needs_baidu and not self.cfg.baidu.ready():
            QMessageBox.warning(self, "缺少百度账号", "当前选择用到了百度接口，请先填写 AppID 与 API Key。")
            return
        try:
            self.cfg.save()
        except Exception as e:
            QMessageBox.warning(self, "保存失败", str(e))
            return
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


def QApplication_process() -> None:
    """测试按钮期间刷新一次界面，让"测试中…"真的显示出来。"""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is not None:
        app.processEvents()
