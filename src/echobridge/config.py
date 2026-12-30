"""配置模型：全部落在 config.json。

密钥类字段一律留在本地配置文件里，不上传、不写日志、界面按需遮蔽。
允许在运行时通过设置面板修改，保存后引擎自动重启——不需要重启程序。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any


def home() -> Path:
    """项目根目录。允许用 ECHOBRIDGE_HOME 覆盖（打包/迁移时用）。"""
    env = os.environ.get("ECHOBRIDGE_HOME")
    if env:
        return Path(env).expanduser().resolve()
    return Path(__file__).resolve().parents[2]


HOME = home()
CONFIG_PATH = HOME / "config.json"
LOG_DIR = HOME / "logs"


@dataclass
class AudioConfig:
    source: str = "loopback"  # loopback | mic
    device: str | None = None
    samplerate: int = 16000
    block_ms: int = 20

    @property
    def block_frames(self) -> int:
        return max(1, int(self.samplerate * self.block_ms / 1000))


@dataclass
class VadConfig:
    margin_db: float = 9.0        # 高于本底噪声多少 dB 判为语音
    floor_db: float = -55.0       # 绝对下限，低于此值一律视为静音
    min_speech_ms: int = 180      # 连续多久才算真的开口
    min_silence_ms: int = 650     # 连续多久静音判定句尾（决定断句延迟）
    #: 短停顿：比句尾短，但够用来对齐硬切点（切在停顿处不劈词）。
    #: 中文硬切时等它再切——"嫉妒" 被 6 秒刀切成 "极。/妒？" 就是没有它。
    soft_break_ms: int = 200
    # 英文的词间停顿比中文长得多。用 650ms 去切英文，会把
    # "Good morning, | everyone" 切成两句，云端还没 final 就被我们截断了。
    min_silence_ms_en: int = 1050
    preroll_ms: int = 300         # 起始回溯，避免吃掉首字
    max_segment_s: float = 12.0   # 超长强制提交，防止一直不说话就永不落句
    # 云端分段阈值（Azure 的 Speech_SegmentationSilenceTimeoutMs），与本地 VAD 无关。
    # 实测 tools/bench_cloud_seg.py，同一段音频扫阈值：
    #   400ms  → 英文 2 个 final、末个比音频结束早 0.03s；中文 1 个 final、早 0.10s
    #   1050ms → 两边都变成"整句说完才吐一个 final"，首个 final 从 2.4s 拖到 11.8s
    # 云端比本地激进是**对的**：碎掉的句子能靠结果自带的 offset 拼回来，
    # 而晚到的 final 补不回来——本地落句时手里空着，只能先发占位再改写。
    cloud_silence_ms: int = 400


@dataclass
class AsrConfig:
    provider: str = "rumble2_flash"
    local_model_root: str = field(default_factory=lambda: os.environ.get("OLLAMA_MODELS") or r"F:\ollama model")
    language: str = "auto"
    dev_pid: int = 15372  # 百度实时识别模型：15372 中文加强标点 / 17372 英文加强标点 / 15376 多方言
    lm_id: int = 0        # 百度语音自训练平台的模型 id；0 表示用通用模型（热词只能这么实现）
    # 多引擎并行：provider = "ensemble" 时生效。role: draft（出草稿）/ final（出定稿）/ both
    members: list[dict] = field(default_factory=list)


@dataclass
class BaiduConfig:
    """百度智能云账号。识别与翻译各自独立申请，这里只放智能云语音那套。"""

    app_id: str = ""
    api_key: str = ""
    secret_key: str = ""

    def ready(self) -> bool:
        return bool(self.app_id and self.api_key)


@dataclass
class AzureConfig:
    """Azure / Microsoft Foundry 的 MAI-Transcribe-2-Streaming（预览）。"""

    endpoint: str = ""    # https://<resource>.services.ai.azure.com
    api_key: str = ""
    # Speech SDK 走 region（不是 endpoint）：swedencentral / eastasia / ...
    # REST（Fast Transcription / MAI）只需要 endpoint，不需要 region。
    region: str = ""
    deployment: str = ""  # Foundry 里部署出来的模型名（仅 Streaming 版需要）
    language: str = ""    # 空 = 自动检测
    # 热词（keyword biasing）。只有非流式 MAI-Transcribe-2 支持内联热词，
    # 百度 / Streaming 版都不支持。公司名、型号、人名放这里最有效。
    phrases: list[str] = field(default_factory=list)

    def ready(self) -> bool:
        """Streaming 版要求三项齐全（含部署名）。"""
        return bool(self.endpoint and self.api_key and self.deployment)


MAI_SDK_REGIONS = ("eastus2", "centralus", "swedencentral", "southeastasia")


@dataclass
class AzureMaiConfig:
    sdk_region: str = ""
    api_key: str = ""

    def ready(self) -> bool:
        return bool(self.api_key and self.sdk_region in MAI_SDK_REGIONS)


@dataclass
class AliyunConfig:
    """阿里云智能语音交互（NLS）。

    凭证三件套与官方一致：AccessKey 换 Token（24h），AppKey 是项目级。
    `token` 可以直接手填（控制台可生成），但 24 小时过期后要重填，
    所以留空让程序用 AK/SK 自动换更省事。
    """

    access_key_id: str = ""
    access_key_secret: str = ""
    app_key: str = ""       # 中文普通话项目
    app_key_en: str = ""    # 英文项目（阿里的语种由项目决定，请求参数改不了）
    app_key_yue: str = ""   # 粤语项目
    language: str = "zh"    # 用哪个项目：zh / en / yue
    area: str = "cn-shanghai"
    token: str = ""          # 可选手填；填了就不用 AK/SK
    vocabulary_id: str = ""  # 热词表 ID（阿里只能引用，不能内联传词）
    customization_id: str = ""  # 自学习模型 ID
    phrases: list[str] = field(default_factory=list)  # 仅用于展示与别的引擎
    # 服务端断句阈值。0 = 跟随本地 VAD 自动取值（中文 1000 / 英文 1100）。
    # 原来写死 2000ms，比我们的 VAD（中文 650 / 英文 1050）晚得多，
    # 结果 result() 被调用时服务端还没定稿，只能拿到 partial，句尾缺字。
    # 但调太小（600ms）又会在正常停顿处切碎句子，字幕变成一截一截。
    max_sentence_silence: int = 0

    def sentence_silence_ms(self) -> int:
        """与本地 VAD 对齐的服务端断句阈值。"""
        if self.max_sentence_silence:
            return max(200, int(self.max_sentence_silence))
        return 1100 if self.language.strip().lower().startswith("en") else 1000

    def resolved_app_key(self) -> str:
        """按 language 选项目：阿里的识别语种绑在项目上，不能靠请求参数切。

        英文必须用英文项目那个 AppKey。以前这里是「英文没填就退回中文 key」，
        结果是拿中文项目去识别英文，返回一片空白，界面上看不出任何错误——
        宁可明确启动失败，也不要静默跑错项目。
        """
        lang = self.language.strip().lower().replace("_", "-")
        if lang.startswith("en"):
            return self.app_key_en
        if lang.startswith("yue"):
            return self.app_key_yue
        return self.app_key

    def project_label(self) -> str:
        lang = self.language.strip().lower()
        return "粤语" if lang.startswith("yue") else "英文" if lang.startswith("en") else "中文"

    def ready(self) -> bool:
        if not self.resolved_app_key():
            return False
        return bool(self.token or (self.access_key_id and self.access_key_secret))


@dataclass
class VolcConfig:
    """火山引擎（豆包）流式语音识别。

    两套鉴权并存：新版控制台只给一个 API Key；旧版是 AppID + Access Token。
    填哪套走哪套，不用改代码。
    """

    api_key: str = ""        # 新版控制台
    app_id: str = ""         # 旧版控制台
    access_token: str = ""   # 旧版控制台
    # 2.0 小时版。1.0（volc.bigasr.sauc.duration）新账号基本都没开通
    resource_id: str = "volc.seedasr.sauc.duration"
    model: str = "bigmodel"
    language: str = "zh-CN"
    url: str = ""            # 留空用官方 v3 端点
    boosting_table_name: str = ""  # 热词表名（自学习平台）
    correct_table_name: str = ""   # 替换词表名

    def ready(self) -> bool:
        if self.api_key:
            return True
        return bool(self.app_id and self.access_token)


@dataclass
class GoogleConfig:
    """Google Cloud Speech-to-Text。

    凭证二选一：服务账号 JSON 文件路径（推荐，自动续期），
    或直接填 access token（1 小时过期）。
    `area` 对应原版的同名字段：需要走区域端点时填，例如 us-central1。
    """

    service_account_file: str = ""
    access_token: str = ""
    language: str = "zh"
    # v2 的模型。chirp_3 中文最准（实测能把"隐患"和"引患"分开），
    # 但中间结果少、首条约 4s；long 更快（首条 0.8s）但专名易错。
    model: str = "chirp_3"
    # v2 是区域化服务：作业区域即 location。chirp_3 只在 us / eu 可用，
    # global 只认 long。填 global 时会自动去掉区域前缀。
    area: str = "us"
    project: str = ""  # 留空则从服务账号 JSON 的 project_id 读
    url: str = ""  # 留空按 location 自动拼端点
    # 术语提示（v2 叫 adaptation / phrase sets 的轻量版）。对英文专名有效；
    # 实测中文同音字靠它纠正不了，chirp_3 本身能处理"隐患"。
    phrases: list[str] = field(default_factory=list)

    def ready(self) -> bool:
        """v2 流式可用：要服务账号 JSON 或 access token。"""
        return bool(self.service_account_file or self.access_token)


@dataclass
class DashScopeConfig:
    """阿里云百炼（DashScope）· Qwen3.8-LiveTranslate 实时翻译。

    和 `aliyun` 分节是两套账号体系：这里是百炼的 API Key（sk- 开头）+
    业务空间 ID，跟智能语音交互（NLS）的 AccessKey/AppKey 完全不通。

    这个模型没有开放权重，只能在百炼上按量调用——所谓"部署"就是配好
    Key 和地域，没有本地自建这条路。
    """

    api_key: str = ""
    # 业务空间 ID。百炼控制台 → 业务空间详情能看到。
    # 留空时退回通用域名（dashscope.aliyuncs.com），功能一致、少一跳专属调度。
    workspace_id: str = ""
    region: str = "beijing"          # beijing | singapore
    model: str = "qwen3.8-livetranslate-flash-realtime"
    # 无已锁前缀时的极速专用翻译模型（实测 140ms 首字 / 210ms 整句）。
    mt_model: str = "qwen-mt-flash"
    # 已有亮字前缀时的顺句续写模型（partial=True，实测 200–270ms）。
    mt_prefix_model: str = "qwen-flash"
    # 自定义端点（走代理/私有网关时填完整 URL，含 ?model=）。
    # 留空按 region + workspace_id 自动拼，正常情况不用管。
    url: str = ""
    # server = 服务端断句（3.8 唯一可用）；manual = 客户端提交（只有 3.5 支持）
    turn_mode: str = "server"
    # 音色。**文本模式也必须传**：服务端 session.created 给的默认值是 Chelsie，
    # 而这个模型不认 Chelsie，每次生成响应都回 400「Voice is not supported」。
    # 实测 Tina / Serena / Ethan / Cindy 可用。不开音频输出时它不影响任何输出。
    voice: str = "Tina"
    # 断句方式。**默认 server_vad，不要用 speaker_detection**：
    # 实测同一段 12 秒讲话，speaker_detection 只在整段结束时（13.3s）才 speech_stopped，
    # 首条原文要 2.17 秒；server_vad 能切出 6–9 个 utterance，首条 1.04 秒。
    # 说话人分离对纯字幕没有用处（我们没有展示 speaker_id 的地方）。
    turn_detection: str = "server_vad"
    # 服务端静音阈值（仅 server_vad）。500ms 切得接近本地 VAD，
    # 本地段（900ms）通常能包住 1–2 个服务端句，正好走 take_final 拼接。
    silence_ms: int = 500
    # 热词：{源词: 译法}，上限 1000 条。人名、型号、公司名放这里最有效
    phrases: dict[str, str] = field(default_factory=dict)
    # —— 以下两个只给「千问 3.1 流式识别」（qwen_cloud_asr）用 ——
    # 服务端 VAD 模型：`near_meeting_16k`（近场）/ `far_field_meeting_16k`（远场）。
    # **留空 = 不传，走服务端默认**。实测两种语种方向相反（英文 near 略优、
    # 中文 near 反而更碎），差异在噪声内，所以默认不传，要调再填。
    asr_vad_model: str = ""
    # 服务端断句静音阈值（ms，200–6000）。0 = 不传，走服务端默认 800。
    # **必须小于本地 `vad.min_silence_ms*`**，否则本地先收口、落句交的只能是
    # 还没定稿的 partial，随后真定稿再到就是一次原地改写（屏幕上跳一下）。
    asr_sentence_silence_ms: int = 0

    def ready(self) -> bool:
        return bool(self.api_key.strip())

    def endpoint(self) -> str:
        """给设置页显示用的端点，不参与建连（真实拼装在适配器里）。"""
        region = (self.region or "beijing").strip().lower()
        ws = self.workspace_id.strip()
        if ws:
            host = (
                f"{ws}.cn-beijing.maas.aliyuncs.com"
                if region == "beijing"
                else f"{ws}.ap-southeast-1.maas.aliyuncs.com"
            )
        else:
            host = "dashscope.aliyuncs.com" if region == "beijing" else "dashscope-intl.aliyuncs.com"
        return f"wss://{host}/api-ws/v1/realtime"


@dataclass
class GeminiTranscribeConfig:
    """Gemini Transcribe Live 1（Gemini Live API 实时转写）。"""

    api_key: str = field(default="", repr=False)
    model: str = "gemini-transcribe-live-1"
    mode: str = "VERBATIM"           # VERBATIM | SMART
    auto_language: bool = False      # True 时留空 languageCodes，自动识别多语种与混说
    phrases: list[str] = field(default_factory=list)
    url: str = ""                    # 可选：自定义 WebSocket 端点或代理网关

    def resolved_key(self) -> str:
        return (
            self.api_key
            or os.environ.get("GEMINI_API_KEY", "")
            or os.environ.get("GOOGLE_API_KEY", "")
        ).strip()

    def ready(self) -> bool:
        return bool(self.resolved_key())


@dataclass
class TencentMtConfig:
    """腾讯云 TokenHub 专用翻译模型的独立配置。"""

    api_key: str = ""
    base_url: str = "https://tokenhub.tencentmaas.com/v1"
    model: str = "hy-mt3-pro"
    streaming: bool = False

    def ready(self) -> bool:
        return bool(self.api_key.strip())


@dataclass
class FanyiConfig:
    """百度翻译开放平台（fanyi-api.baidu.com）的独立账号。

    注意：它和智能云语音账号是两套体系，AppID 与密钥都不通用。
    """

    app_id: str = ""
    secret_key: str = ""   # 旧版叫「密钥」（32 位十六进制），新版叫「API Key」
    mode: str = "auto"     # auto | sign | bearer
    model: str = "nmt"     # nmt 更快更省；llm 措辞更自然，长句略慢

    def ready(self) -> bool:
        return bool(self.app_id and self.secret_key)

    def effective_mode(self) -> str:
        """auto 时按密钥形状判断：32 位十六进制走旧版签名，其余走新版 Bearer。"""
        if self.mode in ("sign", "bearer"):
            return self.mode
        k = self.secret_key.strip().lower()
        looks_hex32 = len(k) == 32 and all(ch in "0123456789abcdef" for ch in k)
        return "sign" if looks_hex32 else "bearer"

    def shape_ok(self) -> bool:
        """百度翻译密钥是 32 位十六进制；常见错误是把 APPID 复制到了密钥栏。"""
        k = self.secret_key.strip().lower()
        return len(k) == 32 and all(ch in "0123456789abcdef" for ch in k) and k != self.app_id.strip()


@dataclass
class InterimConfig:
    """增量（边说边译）参数——同传体验基本由这几个数决定。

    为什么单独成一组：它和"翻译用哪家"无关，只和"什么时候开始翻、多密地翻"有关。
    原版把这件事做成了独立通道（textPartialTranslate + needPartialTextTranslate），
    我们这里对应成配置组 + 引擎里的一次节流判断。
    """

    enabled: bool = True
    # 开口后多久开始送草稿。原来 2.0s 太保守：中文约 4 字/秒，2 秒已经说完半句了。
    after_s: float = 0.6
    # 两次草稿之间最小间隔。太小会打爆翻译接口且译文跳变，0.4–0.5 是实测甜点。
    interval_s: float = 0.45
    # 稳定前缀至少这么长才值得翻（中文 4 个字才有语义）
    min_chars: int = 4
    # 比上一次至少多这么多字才再翻一次，避免同一个前缀重复送
    grow_chars: int = 3
    # 草稿译文最长保留多少秒没更新就丢弃（防止接口慢时旧草稿盖住新原文）
    stale_s: float = 6.0

    def sane(self) -> "InterimConfig":
        self.after_s = max(0.2, min(6.0, self.after_s))
        self.interval_s = max(0.15, min(3.0, self.interval_s))
        self.min_chars = max(2, min(30, self.min_chars))
        self.grow_chars = max(1, min(20, self.grow_chars))
        return self


@dataclass
class MtConfig:
    #: 出厂默认就是「本地识别 + 本地翻译」这套纯离线组合：不填任何账号、
    #: 不联网也能出字幕。要换成云端，在设置页选一家即可（这里只是初值，
    #: 用户选过之后以 config.json 为准）。
    provider: str = "llamacpp"  # passthrough | llm | baidu | llamacpp | ...
    base_url: str = "https://api.deepseek.com/v1"
    api_key: str = ""
    model: str = "deepseek-chat"
    source_lang: str = "auto"
    target_lang: str = "zh"
    context_turns: int = 2
    timeout_s: float = 12.0
    # ---- P4-04 上下文快照（默认关闭）----
    # "legacy" = 旧的全局 deque（出队时读，行为不变）；"snapshot" = 入队快照 +
    # 会话/语言隔离。关闭时请求体与旧版逐字节一致。
    context_mode: str = "legacy"
    # 上下文预算：只算"上文原文+译文"的字符合计（不含系统提示、术语块、待译正文），
    # 不是请求总长度或费用上限。0 = 不限。超限先丢最旧的一条，绝不截断待译正文。
    # 400 的来由：2 句英文约 120–200 字符 + 译文约 40–80，留一倍余量；
    # 超长句（>400）会自动减到 1 条或 0 条，上下文部分不会随句子长度失控。
    # 这是 V2 的待验证起点，不是调优结论。
    context_budget_chars: int = 400
    # ---- P4-06 请求布局（默认旧版）----
    # "legacy" = 单条 user 消息 + 【上文】【术语】【待译原文】标记，与旧版一致；
    # "separate" = 单条 user 消息但内容是 JSON：history/terms/text 分别是数据字段，
    # 正文里的换行与标记不会"越出"成新段落。旧档同会话保持 legacy。
    prompt_layout: str = "legacy"
    # ---- P4-04 术语注入（默认关闭）----
    # 关闭时翻译请求与旧版逐字节一致；打开后才把命中术语加进 prompt。
    glossary_enabled: bool = False
    glossary_path: str = ""       # 本地 .json / .csv；不联网
    glossary_domain: str = ""     # 空 = general；"all"/"*" 仅诊断
    glossary_limit: int = 8       # 单次最多注入几条；截断数会记录


@dataclass
class UiConfig:
    # 旧配置与历史回放兼容字段。字幕条现按实际窗格尺寸自动计算字号。
    overlay_font_px: int = 30
    overlay_src_px: int = 0
    overlay_opacity: float = 0.86
    overlay_font_scale: int = 100
    overlay_source_font_scale: int = 100
    overlay_width: int = 1080
    # 0 = 高度随宽度等比调整；手动拖动上下边缘保存固定高度。
    overlay_height: int = 0
    overlay_bottom_margin: int = 120
    show_source: bool = True
    history_lines: int = 2  # 兼容旧配置；段数改由 overlay_rows 决定。
    #: 悬浮条显示几段（一段 = 一句原文 + 它的译文）。**0 = 随高度自动**：
    #: 拉高就多显示几段，压到最矮只剩一段。写死正数时不再随高度变。
    #:
    #: 自动值按「可用高度 ÷ 一段的预估高度」算（`overlay.auto_rows`），
    #: 它是可见段数上限，实际显示最近能按设定字号完整排下的段落。
    overlay_rows: int = 0
    #: 段与段之间的距离（像素）。0 = 跟随字号（`overlay.sentence_gap`）。
    #: 只作用在「一段原文译文」与「下一段」之间，段内的原文/译文间距不动。
    overlay_row_gap: int = 0
    #: 记住上一次同传的方向（"中 → 英"）。识别模式没有目标语言，
    #: 切回同传时用它恢复方向，而不是每次退回列表里的第一个。
    last_target_lang: str = ""
    # ---- 主界面右侧的「字幕流」，和上面的悬浮字幕条是两套独立设置 ----
    # 字幕流是坐着回看的：字号小、条目多；字幕条是投出去看的：字号大、条目少。
    retain_meetings: bool = False
    appearance_mode: str = "day"
    accent_source: str = "custom"
    accent_color: str = "#424642"
    day_start: str = "07:00"
    night_start: str = "19:00"
    stream_row_gap: int = 10
    stream_font_px: int = 17  # 译文，沿用旧配置键
    stream_source_font_px: int = 14
    # 每个字幕块最多显示几行（1–6）。超出的部分自动接到下一个块。
    # 只在界面层切，识别和翻译仍然按整段走——切完回看不会一屏全是字。
    stream_block_lines: int = 2
    #: 字幕切换动效：`off` = 直接切换；`soft` = 向上滚动。
    #: **只影响绘制**：事件、翻译、封口一律不等动画。
    motion: str = "soft"
    #: 滚动时长（毫秒）。期间合并新的显示更新。
    motion_ms: int = 450
    #: 左侧字幕内容列占整条字幕带的宽度比例。字号随窗口尺寸缩放。
    content_ratio: float = 0.95
    #: 悬浮字幕常规译文是否加粗。默认 False（Normal 400），
    #: 使专业术语开启加粗高亮时与普通译文产生明确层次对比。
    overlay_dst_bold: bool = False


_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_TERMS_DISPLAY_MODES = ("off", "inline", "panel", "both")
_TERMS_SOURCE_MODES = ("glossary", "ai", "hybrid")
_TERMS_AI_PROVIDERS = ("auto", "deepseek", "llm", "custom")
_TERMS_COLOR_MODES = ("single", "paired")
_TERMS_INLINE_SCOPES = ("both", "dst_only", "src_only")
_TERMS_SCROLL_POLICIES = ("row_synced", "compact_stream")
_TERMS_VISIBILITY = ("auto", "always")


@dataclass
class TermsConfig:
    """专业术语高亮 / 右侧伴随术语框 / 专业术语模式。"""

    #: "off" | "inline" | "panel" | "both"
    display_mode: str = "off"
    #: "glossary" | "ai" | "hybrid"
    source_mode: str = "hybrid"
    enable_in_asr_mode: bool = True

    # ---- L1 本地术语表 ----
    glossary_path: str = ""
    glossary_domain: str = ""
    # 仅 Azure 实时语音翻译同传。只使用这里明确选择的文件，不沿用其它引擎的词表。
    azure_translate_hotwords: bool = False

    # ---- L2 AI 实时抽取（无领域先验，覆盖专有名词 + 专业术语） ----
    ai_provider: str = "auto"
    ai_base_url: str = ""
    ai_api_key: str = field(default="", repr=False)
    ai_model: str = ""
    ai_timeout_s: float = 6.0
    ai_extract_proper_nouns: bool = True
    ai_extract_domain_terms: bool = True
    ai_max_terms_per_sentence: int = 8
    #: 术语提示词/默认上限的迁移标记（旧档没有此字段时把旧默认 4 条升到 8 条）。
    ai_prompt_version: int = 2
    ai_min_chars_cjk: int = 6
    ai_min_words_latin: int = 3

    # ---- 行内高亮样式 ----
    highlight_color: str = "#FF6B6B"
    highlight_bold: bool = True
    inline_font_scale: int = 100
    inline_bg_tint: bool = False
    color_mode: str = "single"
    paired_palette: list[str] = field(
        default_factory=lambda: ["#FF6B6B", "#FFB84D", "#4DD0E1", "#B388FF"]
    )
    inline_scope: str = "both"

    # ---- 右侧伴随术语框 & 专业术语模式样式 ----
    panel_scroll_policy: str = "row_synced"
    panel_visibility: str = "auto"
    panel_auto_hide_s: int = 45
    panel_width: int = 320
    panel_side: str = "right"
    panel_font_px: int = 17
    panel_bold: bool = True
    panel_color: str = ""
    panel_show_explain: bool = False
    panel_max_rows: int = 200
    #: compact_stream 模式下右侧术语框体同词跨行去重冷却窗（秒）；0 = 关闭
    panel_dedup_window_s: int = 45

    def resolved_glossary_path(self, cfg: "AppConfig") -> str:
        for value in (
            self.glossary_path,
            cfg.deepseek.glossary_path,
            cfg.mt.glossary_path,
        ):
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""


def _color_or(value: Any, default: str, *, allow_empty: bool = False) -> str:
    if allow_empty and (value in ("", None)):
        return ""
    if isinstance(value, str) and _HEX_COLOR_RE.match(value.strip()):
        return value.strip().upper()
    return default


def _int_or(value: Any, default: int, low: int, high: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return max(low, min(high, n))


def _clean_terms(terms: "TermsConfig", defaults: "TermsConfig") -> "TermsConfig":
    """读档时的枚举与数值范围清洗；非法值一律回退默认。"""
    terms.azure_translate_hotwords = terms.azure_translate_hotwords is True
    if terms.display_mode not in _TERMS_DISPLAY_MODES:
        terms.display_mode = defaults.display_mode
    if terms.source_mode not in _TERMS_SOURCE_MODES:
        terms.source_mode = defaults.source_mode
    if terms.ai_provider not in _TERMS_AI_PROVIDERS:
        terms.ai_provider = defaults.ai_provider
    if terms.color_mode not in _TERMS_COLOR_MODES:
        terms.color_mode = defaults.color_mode
    if terms.inline_scope not in _TERMS_INLINE_SCOPES:
        terms.inline_scope = defaults.inline_scope
    if terms.panel_scroll_policy not in _TERMS_SCROLL_POLICIES:
        terms.panel_scroll_policy = defaults.panel_scroll_policy
    if terms.panel_visibility not in _TERMS_VISIBILITY:
        terms.panel_visibility = defaults.panel_visibility
    if terms.panel_side not in ("right", "left"):
        terms.panel_side = defaults.panel_side
    terms.highlight_color = _color_or(terms.highlight_color, defaults.highlight_color)
    terms.panel_color = _color_or(terms.panel_color, "", allow_empty=True)
    palette = []
    for color in terms.paired_palette or []:
        if isinstance(color, str) and _HEX_COLOR_RE.match(color.strip()):
            palette.append(color.strip().upper())
    terms.paired_palette = palette or list(defaults.paired_palette)
    terms.inline_font_scale = _int_or(terms.inline_font_scale, defaults.inline_font_scale, 90, 140)
    terms.panel_width = _int_or(terms.panel_width, defaults.panel_width, 220, 560)
    terms.panel_font_px = _int_or(terms.panel_font_px, defaults.panel_font_px, 12, 40)
    terms.panel_auto_hide_s = _int_or(terms.panel_auto_hide_s, defaults.panel_auto_hide_s, 0, 180)
    if terms.panel_auto_hide_s and terms.panel_auto_hide_s < 10:
        terms.panel_auto_hide_s = defaults.panel_auto_hide_s
    terms.panel_max_rows = _int_or(terms.panel_max_rows, defaults.panel_max_rows, 10, 1000)
    terms.panel_dedup_window_s = _int_or(
        terms.panel_dedup_window_s, defaults.panel_dedup_window_s, 0, 600
    )
    terms.ai_max_terms_per_sentence = _int_or(
        terms.ai_max_terms_per_sentence, defaults.ai_max_terms_per_sentence, 1, 12
    )
    terms.ai_min_chars_cjk = _int_or(terms.ai_min_chars_cjk, defaults.ai_min_chars_cjk, 1, 40)
    terms.ai_min_words_latin = _int_or(terms.ai_min_words_latin, defaults.ai_min_words_latin, 1, 40)
    try:
        terms.ai_timeout_s = max(1.0, min(30.0, float(terms.ai_timeout_s)))
    except (TypeError, ValueError, OverflowError):
        terms.ai_timeout_s = defaults.ai_timeout_s
    for name in ("enable_in_asr_mode", "highlight_bold", "inline_bg_tint",
                 "panel_bold", "panel_show_explain", "ai_extract_proper_nouns",
                 "ai_extract_domain_terms"):
        setattr(terms, name, bool(getattr(terms, name)))
    return terms


def resolved_glossary_path(cfg: "AppConfig") -> str:
    """术语表路径三层兜底：terms → deepseek → mt。"""
    return cfg.terms.resolved_glossary_path(cfg)


@dataclass
class DeepSeekConfig:
    api_key: str = field(default="", repr=False)
    interpreter: bool = True
    #: 极速异步并发顺句管线总开关（False 一键回退旧 interpreting.py 路径）。
    fast_pipeline: bool = True
    #: 首译/定稿尾延迟对冲开关（实测 54 次云端对冲 0 次获胜且关闭后 P95 未退化，默认关闭；显式开启仍生效）。
    hedge_enabled: bool = False
    #: 预留 WP-7：可选本地 L0 极速增压（默认关闭）。
    turbo_local_draft: bool = False
    asr_terms: bool = False
    glossary_path: str = ""
    glossary_domain: str = ""

    def resolved_key(self) -> str:
        return (self.api_key or os.environ.get("DEEPSEEK_API_KEY", "")).strip()


LOCAL_MT_MODELS = ("hy-mt3:1.8b-q4", "hy-mt3:1.8b", "hy-mt3:7b")
#: 标签 → GGUF 文件（相对路径按 `asr.local_model_root` 解析）。换模型只改这里或
#: 设置页的「模型文件」，识别、字幕、翻译三层不用动。
#:
#: `hy-mt3:1.8b-q4` 是同一份权重的 Q4_K_M（1076 MiB，Q8_0 是 1820 MiB）。
#: llama.cpp 在 CPU 上是**访存瓶颈**，权重减半，预填充与解码的每 token 成本
#: 一起下降；实测数据见 `docs/DEVLOG.md` 的「出厂默认改成 Rumble + Hy-MT3」一节。
#: Q8_0 保留一档供对照——量化档位是质量/速度的权衡，不该把旧的抹掉。
LOCAL_MT_FILES = {
    "hy-mt3:1.8b-q4": "Hy-MT3-1.8B-GGUF/Hy-MT3-1.8B-Q4_K_M.gguf",
    "hy-mt3:1.8b": "Hy-MT3-1.8B-GGUF/Hy-MT3-1.8B-Q8_0.gguf",
    "hy-mt3:7b": "Hy-MT3-7B-GGUF/Hy-MT3-7B-Q4_K_M.gguf",
}


@dataclass
class LocalMtParameters:
    """一台本地翻译模型的运行参数，默认值就是 HY-MT3 模型卡推荐的那套。"""

    threads: int = 0          # 0 = llama.cpp 自己按物理核数决定
    ctx: int = 8192
    temperature: float = 0.7
    num_predict: int = 4096
    top_k: int = 20
    top_p: float = 0.6
    repeat_penalty: float = 1.05


@dataclass
class LocalMtConfig(LocalMtParameters):
    #: 默认用 Q4_K_M 那一档：同一份权重、一半体积，CPU 上访存是瓶颈，
    #: 整句译文从 1.15 秒降到 0.70 秒（英文 13 段实测），输出逐字无差异。
    model: str = "hy-mt3:1.8b-q4"
    #: 标签 → GGUF。默认两条；自定义标签在这里加一行即可，不用改代码。
    files: dict[str, str] = field(default_factory=lambda: dict(LOCAL_MT_FILES))
    port: int = 0             # 0 = 每次挑空闲端口
    timeout_s: float = 60.0
    profiles: dict[str, dict] = field(default_factory=dict)
    #: 本地翻译带几轮上文（0 = 不带）。
    #:
    #: **和云端的 `mt.context_turns` 分开**：本地这条链路的预填充在 CPU 上是
    #: 实打实的 7–14 ms/token，两轮上文就是 60–100 个 token、0.5–0.9 秒；
    #: 云端那几家多送 100 token 几乎不花钱，本地不是。
    #:
    #: 实测（英文 75 秒，Q4 档，同一批 13 段）：带上文时「落句 → 终译」
    #: 1341 ms，去掉上文 952 ms，差 0.4 秒——比换量化档省的还多。
    #: 而且上文块放在提示词最前，等于每次都把固定指令的前缀缓存冲掉。
    context_turns: int = 0

    def parameters(self, model: str | None = None) -> LocalMtParameters:
        # Existing flat settings are the migration baseline. Edits go only to the tag.
        overrides = self.profiles.get((model or self.model).strip(), {})
        values = {}
        for f in fields(LocalMtParameters):
            value = overrides.get(f.name, getattr(self, f.name))
            # 旧 Ollama 档用 -1 表示「模型默认」，还可能带着 think/num_ctx 这类
            # 现在没有的键。负值一律退回当前默认，别把 -1 当成真温度发给 llama.cpp。
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value < 0:
                value = getattr(self, f.name)
            values[f.name] = value
        return LocalMtParameters(**values)


@dataclass
class LocalInferenceConfig:
    #: 识别与翻译是否允许**同时**跑。
    #:
    #: 两者本来就是两个 `llama-server` 进程，关掉这个开关只会让它们在 Python 侧
    #: 排队：识别每 6 秒解码一次、一次 0.8 秒，那 0.8 秒里翻译线程只能干等，
    #: 观众看到的就是"译文卡一下"。默认开着——要限制 CPU 才关。
    parallel: bool = True
    asr_threads: int = 0
    qwen_threads: int | None = None
    rumble_threads: int | None = None
    rumble_english_silence_ms: int = 0  # 0 = 跟随全局英文断句设置
    #: GGUF 路线要的三件套（本地识别只走 llama.cpp，没有 fp32 回退）。
    #: 留空 = `<local_model_root>/llamacpp-ab/` 下的默认位置。
    llama_bin: str = ""       # llama-server.exe
    llama_model: str = ""     # Rumble-2-Flash-AD-Q5_K_M.gguf
    llama_mmproj: str = ""    # mmproj-Rumble-2-Flash-Q8_0.gguf
    llama_ctx: int = 4096
    llama_port: int = 0       # 0 = 每次启动挑空闲端口，避免和别的实例撞车
    #: Qwen3-ASR 的 GGUF。和 Rumble 同目录，只是文件名不同（都是 Qwen3-ASR 架构）。
    llama_qwen_model: str = ""   # Qwen3-ASR-1.7B-Q8_0.gguf
    llama_qwen_mmproj: str = ""  # mmproj-Qwen3-ASR-1.7B-Q8_0.gguf



#: 账号类字段。写盘时用来识别「整份凭证被空配置覆盖」这种事故
#: （一个出厂默认的 `AppConfig()` 调一次 `save()` 就能把账号全抹掉，且不报错）。
CREDENTIAL_FIELDS: tuple[tuple[str, str], ...] = (
    ("baidu", "app_id"), ("baidu", "api_key"), ("baidu", "secret_key"),
    ("fanyi", "app_id"), ("fanyi", "secret_key"),
    ("azure", "api_key"), ("azure_mai", "api_key"), ("aliyun", "access_key_id"), ("aliyun", "access_key_secret"),
    ("aliyun", "app_key"), ("aliyun", "app_key_en"), ("aliyun", "app_key_yue"), ("aliyun", "token"),
    ("volc", "api_key"), ("volc", "app_id"), ("volc", "access_token"),
    ("google", "service_account_file"), ("google", "access_token"),
    ("gemini_transcribe", "api_key"),
    ("dashscope", "api_key"), ("tencent", "api_key"),
    ("mt", "api_key"), ("deepseek", "api_key"),
    ("terms", "ai_api_key"),
)


def clear_credentials(raw: dict[str, Any]) -> list[str]:
    """清空配置里的全部凭证，返回被清掉的字段名（**只返回名字，不带值**）。

    给打包用：安装包会被公开分发，带上开发机的账号就等于公开密钥。
    字段清单只认 `CREDENTIAL_FIELDS` 一份，避免"新加了服务商，打包却忘了脱敏"。
    """
    cleared: list[str] = []
    for section, key in CREDENTIAL_FIELDS:
        block = raw.get(section)
        if not isinstance(block, dict):
            continue
        value = block.get(key)
        if isinstance(value, str) and value.strip():
            block[key] = ""
            cleared.append(f"{section}.{key}")
    return cleared


def _credential_values(raw: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for section, key in CREDENTIAL_FIELDS:
        value = (raw.get(section) or {}).get(key)
        if isinstance(value, str) and value.strip():
            out[f"{section}.{key}"] = value.strip()
    return out


def _credentials_wiped(old_text: str, new_text: str) -> list[str]:
    """旧档有一份凭证、新档一个都不剩时，返回被抹掉的字段名。

    只拦「全部一起没了」：换账号、清掉某一项都是正常操作。
    """
    try:
        before = _credential_values(json.loads(old_text))
        after = _credential_values(json.loads(new_text))
    except Exception:
        return []
    if len(before) < 2 or after:
        return []
    return sorted(before)


@dataclass
class UpdateConfig:
    """客户端自更新。默认走 GitHub 公开仓库的最新正式版。"""

    #: 启动后是否自动检查更新；关掉只保留手动入口（侧栏「检查更新」）。
    check_on_start: bool = True
    #: 自建更新源时填这里（GitHub Release JSON），空 = 用 `update.FEED_URL`。
    feed_url: str = ""


@dataclass
class ModelVisibilityConfig:
    """主页面的模型列表显示哪些模型、各显示什么名字、按什么顺序排列。

    设置页每个模型名前有圆形显示开关，模型页里可改「主页显示名称」，
    左侧模型列表可拖动调整顺序。
    `hidden` 只存「被取消勾选」的键（`asr:<provider>` / `mt:<choice>`），
    `names` 只存自定义名称（空/无记录使用官方短名），
    `order` 按分组保存拖动后的模型键顺序（`asr_cloud` / `asr_local` /
    `mt_local` / `mt_cloud`）。旧配置默认空 = 全部显示、官方名称、默认顺序。
    """

    hidden: list[str] = field(default_factory=list)
    names: dict[str, str] = field(default_factory=dict)
    order: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class AppConfig:
    # 工作模式：asr = 只要原文（识别），interp = 原文 + 译文（同传）
    # 放在顶层而不是 asr 分节里，因为它是「这个程序要干什么」，
    # 不是「识别器怎么配」——切换模式不该动识别器的任何参数。
    mode: str = "interp"
    audio: AudioConfig = field(default_factory=AudioConfig)
    vad: VadConfig = field(default_factory=VadConfig)
    asr: AsrConfig = field(default_factory=AsrConfig)
    baidu: BaiduConfig = field(default_factory=BaiduConfig)
    azure: AzureConfig = field(default_factory=AzureConfig)
    azure_mai: AzureMaiConfig = field(default_factory=AzureMaiConfig)
    aliyun: AliyunConfig = field(default_factory=AliyunConfig)
    volc: VolcConfig = field(default_factory=VolcConfig)
    google: GoogleConfig = field(default_factory=GoogleConfig)
    gemini_transcribe: GeminiTranscribeConfig = field(default_factory=GeminiTranscribeConfig)
    dashscope: DashScopeConfig = field(default_factory=DashScopeConfig)
    tencent: TencentMtConfig = field(default_factory=TencentMtConfig)
    deepseek: DeepSeekConfig = field(default_factory=DeepSeekConfig)
    local_inference: LocalInferenceConfig = field(default_factory=LocalInferenceConfig)
    local_mt: LocalMtConfig = field(default_factory=LocalMtConfig)
    fanyi: FanyiConfig = field(default_factory=FanyiConfig)
    mt: MtConfig = field(default_factory=MtConfig)
    terms: TermsConfig = field(default_factory=TermsConfig)
    interim: InterimConfig = field(default_factory=InterimConfig)
    ui: UiConfig = field(default_factory=UiConfig)
    update: UpdateConfig = field(default_factory=UpdateConfig)
    model_visibility: ModelVisibilityConfig = field(default_factory=ModelVisibilityConfig)

    # ---------- 读 ----------
    @classmethod
    def load(cls, path: Path | None = None) -> "AppConfig":
        p = path or CONFIG_PATH
        cfg = cls()
        if p.exists():
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                return cfg
            cfg = cls.from_dict(raw)
            # 只迁移退役的标签：hy-mt2 那两档在本地已经没有对应 GGUF。
            presets = {"hy-mt2:1.8b": "hy-mt3:1.8b", "hy-mt2:1.8b-fast": "hy-mt3:1.8b",
                       "hy-mt2:7b": "hy-mt3:7b"}
            cfg.local_mt.model = presets.get(cfg.local_mt.model, cfg.local_mt.model)
        return cfg

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AppConfig":
        cfg = cls()
        # 2026-11-27：本地翻译从 Ollama 换成 llama.cpp，分节随之改名。
        # 旧档（`ollama` 分节 + `mt.provider="ollama"`）在这里一次性搬过来，
        # 用户不用手改 config.json。
        if "local_mt" not in raw and isinstance(raw.get("ollama"), dict):
            raw = {**raw, "local_mt": raw["ollama"]}
        for sec in fields(cls):
            default = getattr(cfg, sec.name)
            if not is_dataclass(default):
                # 顶层标量开关（mode 等）：原来这里只认 dict 分节，
                # 结果 mode 存得进去读不回来，每次都退回默认值。
                if sec.name in raw:
                    setattr(cfg, sec.name, raw[sec.name])
                continue
            sub = raw.get(sec.name)
            if not isinstance(sub, dict):
                continue
            if sec.name == "ui":
                # Older profiles stored a single size and rendered the source at 88%.
                def font_px(value, default):
                    try:
                        return max(11, min(40, int(value)))
                    except (ValueError, TypeError, OverflowError):
                        return default

                translated = font_px(sub.get("stream_font_px"), cfg.ui.stream_font_px)
                source_default = (max(11, round(translated * 0.88)) if "stream_font_px" in sub
                                  else cfg.ui.stream_source_font_px)
                try:
                    gap = max(0, min(32, int(sub.get("stream_row_gap", cfg.ui.stream_row_gap))))
                except (ValueError, TypeError, OverflowError):
                    gap = cfg.ui.stream_row_gap
                # Only an explicit boolean opt-in may start audio retention.
                sub = {**sub, "retain_meetings": sub.get("retain_meetings") is True,
                       "stream_row_gap": gap}
                for name in ("appearance_mode", "accent_source", "accent_color", "day_start", "night_start"):
                    if not isinstance(sub.get(name), str):
                        sub[name] = getattr(cfg.ui, name)
                sub = {**sub, "overlay_source_font_scale": sub.get(
                    "overlay_source_font_scale", sub.get("overlay_font_scale", 100)),
                       "stream_font_px": translated,
                       "stream_source_font_px": font_px(sub.get("stream_source_font_px"), source_default)}
            target = getattr(cfg, sec.name)
            valid = {f.name for f in fields(type(target))}
            for k, v in sub.items():
                if k in valid:
                    # 密钥类字段统一去空白：复制粘贴经常带尾随空格/换行，
                    # 签名一旦算进去就是 54001，极难自查
                    if isinstance(v, str) and ("key" in k or "secret" in k or "app_id" in k):
                        v = v.strip()
                    # 旧 Ollama 档用 -1 表示「模型默认」。现在默认值就是模型卡推荐值，
                    # 负值再灌进来会让采样参数全部落空，直接丢掉。
                    if sec.name == "local_mt" and isinstance(v, (int, float)) and v < 0:
                        continue
                    # 旧档里 0 也表示「模型默认」（Ollama 的语义）；新档 top_k=0
                    # 是"关掉过滤"、ctx=0 会被兜底成 8192，别把那层含义带过来。
                    if sec.name == "local_mt" and k in ("top_k", "ctx") and v == 0:
                        continue
                    setattr(target, k, v)
        if (cfg.tencent.model or "").strip() == "hy-mt2-pro":
            cfg.tencent.model = TencentMtConfig.model
        if (cfg.gemini_transcribe.model or "").strip() in (
            "",
            "gemini-3.5-transcribe-live",
            "models/gemini-3.5-transcribe-live",
        ):
            cfg.gemini_transcribe.model = GeminiTranscribeConfig.model
        if cfg.asr.provider == "sherpa_online":
            cfg.asr.provider = AsrConfig.provider
        if cfg.asr.provider == "azure_mai":
            cfg.asr.provider = "azure_mai_sdk" if cfg.azure_mai.ready() else AsrConfig.provider
        members = cfg.asr.members or []
        cfg.asr.members = [m for m in members if isinstance(m, dict) and m.get("provider") != "sherpa_online"]
        # Old default ensembles paired a Sherpa draft with a Baidu final.
        if (len(cfg.asr.members) < len(members)
                and cfg.asr.members == [{"provider": "baidu", "role": "final"}]):
            cfg.asr.members = [{"provider": "baidu", "role": "both"}]
        cfg.asr.members = [m for m in cfg.asr.members if m.get("provider") != "azure_mai"]
        if cfg.asr.provider == "ensemble" and members and not cfg.asr.members:
            cfg.asr.provider = AsrConfig.provider
        if cfg.mt.provider == "gemini":
            cfg.mt.provider = "passthrough"
        if cfg.mt.provider == "ollama":
            cfg.mt.provider = "llamacpp"
        # 旧 Ollama 档案带着 think / num_thread / num_ctx 和 -1 哨兵。
        # 只留下现在真的会用的键，免得 config.json 里一直躺着一堆废字段。
        valid_params = {f.name for f in fields(LocalMtParameters)}
        cfg.local_mt.profiles = {
            str(tag): {k: v for k, v in profile.items()
                       if k in valid_params
                       and not (isinstance(v, (int, float)) and not isinstance(v, bool) and v < 0)
                       and not (k in ("top_k", "ctx") and v == 0)}
            for tag, profile in (cfg.local_mt.profiles or {}).items()
            if isinstance(profile, dict)
        }
        # 新增的本地翻译档位要自动出现在旧配置里：`files` 是「标签 → 路径」的
        # 用户可编辑映射，旧档只存了当时那几行，新加的量化档会因此报
        # "没有对应的 GGUF 文件"、整条翻译降级。**只补缺、不覆盖**用户改过的路径。
        for tag, path in LOCAL_MT_FILES.items():
            cfg.local_mt.files.setdefault(tag, path)
        if cfg.mode not in ("asr", "interp", "terms"):
            cfg.mode = "interp"
        # 旧档没有提示词版本标记：当时的默认「每句最多 4 条」升级为新默认 8 条，
        # 让更完整的术语抽取立即生效；之后再手动改成任意值都会正常保留。
        raw_terms = raw.get("terms")
        if (isinstance(raw_terms, dict) and "ai_prompt_version" not in raw_terms
                and cfg.terms.ai_max_terms_per_sentence == 4):
            cfg.terms.ai_max_terms_per_sentence = 8
        cfg.terms = _clean_terms(cfg.terms, TermsConfig())
        if cfg.ui.content_ratio == 0.70:
            cfg.ui.content_ratio = UiConfig.content_ratio
        hidden = cfg.model_visibility.hidden
        if not isinstance(hidden, list):
            hidden = []
        cfg.model_visibility.hidden = list(dict.fromkeys(
            key.strip() for key in hidden if isinstance(key, str) and key.strip()
        ))
        names = cfg.model_visibility.names
        if not isinstance(names, dict):
            names = {}
        cfg.model_visibility.names = {
            key.strip(): value.strip()
            for key, value in names.items()
            if isinstance(key, str) and key.strip().startswith(("asr:", "mt:"))
            and isinstance(value, str) and value.strip()
        }
        orders = cfg.model_visibility.order
        if not isinstance(orders, dict):
            orders = {}
        cfg.model_visibility.order = {
            group: list(dict.fromkeys(
                key.strip() for key in keys
                if isinstance(key, str) and key.strip().startswith(("asr:", "mt:"))
            ))
            for group, keys in orders.items()
            if isinstance(group, str) and group.strip() and isinstance(keys, list)
        }
        return cfg

    # ---------- 写 ----------
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def save(self, path: Path | None = None) -> Path:
        """写配置。**两条护栏**，都来自真事故：

        1. 覆盖前把旧文件留一份 `config.json.bak`——改错了能一步退回去；
        2. 旧文件里有凭证、新配置把凭证全清空时**拒绝写入**。
           事故现场：一个临时脚本用 `AppConfig()`（出厂默认）构造配置、
           调了一次 `save()`，把整份含密钥的 config.json 覆盖成空账号，
           而且没有任何报错。单个字段被清空是正常操作（换账号），只有
           「全部一起没了」才是事故特征，所以判据按后者。
        """
        p = path or CONFIG_PATH
        p.parent.mkdir(parents=True, exist_ok=True)
        old_text = ""
        if p.exists():
            try:
                old_text = p.read_text(encoding="utf-8")
            except Exception:
                old_text = ""
        data = self.to_dict()
        # 旧配置缺省即关闭。不要只为补一个默认值而覆盖原文件、轮换用户的备份。
        if (old_text and self.terms.azure_translate_hotwords is False
                and '"azure_translate_hotwords"' not in old_text):
            data["terms"].pop("azure_translate_hotwords", None)
        text = json.dumps(data, ensure_ascii=False, indent=2)
        if text == old_text:
            return p
        if old_text:
            dropped = _credentials_wiped(old_text, text)
            if dropped:
                raise RuntimeError(
                    "拒绝用空凭证覆盖配置："
                    f"{len(dropped)} 项凭证会被清空（{', '.join(dropped[:4])}…）。"
                    f"确认要清空请手动编辑 {p}"
                )
            try:
                p.with_name(p.name + ".bak").write_text(old_text, encoding="utf-8")
            except Exception:
                pass
        p.write_text(text, encoding="utf-8")
        return p

    def redacted(self) -> dict[str, Any]:
        d = self.to_dict()
        if d["deepseek"]["api_key"]:
            d["deepseek"]["api_key"] = "***"
        for sec, key in (
            ("mt", "api_key"),
            ("baidu", "api_key"),
            ("baidu", "secret_key"),
            ("fanyi", "secret_key"),
            ("azure", "api_key"),
            ("azure_mai", "api_key"),
            ("aliyun", "access_key_secret"),
            ("aliyun", "access_key_id"),
            ("aliyun", "token"),
            ("aliyun", "app_key"),
            ("aliyun", "app_key_en"),
            ("aliyun", "app_key_yue"),
            ("volc", "api_key"),
            ("volc", "access_token"),
            ("volc", "app_id"),
            ("google", "access_token"),
            ("gemini_transcribe", "api_key"),
            ("dashscope", "api_key"),
            ("tencent", "api_key"),
            ("terms", "ai_api_key"),
        ):
            v = d[sec].get(key) or ""
            if v:
                d[sec][key] = (v[:4] + "***" + v[-4:]) if len(v) > 8 and not (sec == "azure_mai" or (sec == "aliyun" and key.startswith("app_key"))) else "***"
        return d
