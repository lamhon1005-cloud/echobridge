"""配置模型：全部落在 config.json。

密钥类字段一律留在本地配置文件里，不上传、不写日志、界面按需遮蔽。
允许在运行时通过设置面板修改，保存后引擎自动重启——不需要重启程序。
"""

from __future__ import annotations

import json
import os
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
    provider: str = "sherpa_online"  # sherpa_online | baidu | null
    model_dir: str = "models/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20"
    num_threads: int = 2
    decoding_method: str = "greedy_search"
    language: str = "auto"
    dev_pid: int = 15372  # 百度实时识别模型：15372 中文加强标点 / 17372 英文加强标点 / 15376 多方言
    lm_id: int = 0        # 百度语音自训练平台的模型 id；0 表示用通用模型（热词只能这么实现）
    # 多引擎并行：provider = "ensemble" 时生效。role: draft（出草稿）/ final（出定稿）/ both
    members: list[dict] = field(default_factory=list)

    def resolved_model_dir(self) -> Path:
        p = Path(self.model_dir)
        return p if p.is_absolute() else (HOME / p)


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
    language: str = "zh"    # 用哪个项目：zh / en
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
        if self.language.strip().lower().startswith("en"):
            return self.app_key_en
        return self.app_key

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
class TencentMtConfig:
    """腾讯云 TokenHub · Hy-MT2 专用翻译模型。

    和 `mt` 那条分开：`mt` 是通用大模型（DeepSeek / 通义 / 本地 vLLM 都能接，
    靠 base_url + model 换供应商），这里是**专做翻译的模型**，模型名和端点都由
    TokenHub 定死，填错就 404。用户的 DeepSeek key 也能留着不被覆盖。

    请求实现复用 `mt/llm.py`——实测现有 prompt 对这台模型完全适用
    （半句不补全、双向都准、带两轮上下文后术语一致）。
    """

    api_key: str = ""
    base_url: str = "https://tokenhub.tencentmaas.com/v1"
    # 2026-10-31 实测：只有 hy-mt2-pro 能用；
    # hy-mt2 / hy-mt2-1.8b 报 400004（模型不存在），hy-mt2-plus 报 429（繁忙）
    model: str = "hy-mt2-pro"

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
    provider: str = "passthrough"  # passthrough | llm | baidu
    base_url: str = "https://api.deepseek.com/v1"
    api_key: str = ""
    model: str = "deepseek-chat"
    source_lang: str = "auto"
    target_lang: str = "zh"
    context_turns: int = 2
    timeout_s: float = 12.0


@dataclass
class UiConfig:
    overlay_font_px: int = 30
    # 原文字号。0 = 跟随译文字号（同传时取 52%，识别时直接用译文大小）
    overlay_src_px: int = 0
    overlay_opacity: float = 0.86
    overlay_width: int = 1080
    # 字幕条高度。0 = 按内容自动伸缩；手动拉过之后就是固定值
    overlay_height: int = 0
    overlay_bottom_margin: int = 120
    show_source: bool = True
    history_lines: int = 3
    # ---- 主界面右侧的「字幕流」，和上面的悬浮字幕条是两套独立设置 ----
    # 字幕流是坐着回看的：字号小、条目多；字幕条是投出去看的：字号大、条目少。
    stream_font_px: int = 15
    # 每个字幕块最多显示几行（1–6）。超出的部分自动接到下一个块。
    # 只在界面层切，识别和翻译仍然按整段走——切完回看不会一屏全是字。
    stream_block_lines: int = 2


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
    aliyun: AliyunConfig = field(default_factory=AliyunConfig)
    volc: VolcConfig = field(default_factory=VolcConfig)
    google: GoogleConfig = field(default_factory=GoogleConfig)
    dashscope: DashScopeConfig = field(default_factory=DashScopeConfig)
    tencent: TencentMtConfig = field(default_factory=TencentMtConfig)
    fanyi: FanyiConfig = field(default_factory=FanyiConfig)
    mt: MtConfig = field(default_factory=MtConfig)
    interim: InterimConfig = field(default_factory=InterimConfig)
    ui: UiConfig = field(default_factory=UiConfig)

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
        return cfg

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "AppConfig":
        cfg = cls()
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
            target = getattr(cfg, sec.name)
            valid = {f.name for f in fields(type(target))}
            for k, v in sub.items():
                if k in valid:
                    # 密钥类字段统一去空白：复制粘贴经常带尾随空格/换行，
                    # 签名一旦算进去就是 54001，极难自查
                    if isinstance(v, str) and ("key" in k or "secret" in k or "app_id" in k):
                        v = v.strip()
                    setattr(target, k, v)
        if cfg.mode not in ("asr", "interp"):
            cfg.mode = "interp"
        return cfg

    # ---------- 写 ----------
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def save(self, path: Path | None = None) -> Path:
        p = path or CONFIG_PATH
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        return p

    def redacted(self) -> dict[str, Any]:
        d = self.to_dict()
        for sec, key in (
            ("mt", "api_key"),
            ("baidu", "api_key"),
            ("baidu", "secret_key"),
            ("fanyi", "secret_key"),
            ("azure", "api_key"),
            ("aliyun", "access_key_secret"),
            ("aliyun", "access_key_id"),
            ("aliyun", "token"),
            ("aliyun", "app_key"),
            ("volc", "api_key"),
            ("volc", "access_token"),
            ("volc", "app_id"),
            ("google", "access_token"),
            ("dashscope", "api_key"),
            ("tencent", "api_key"),
        ):
            v = d[sec].get(key) or ""
            if v:
                d[sec][key] = (v[:4] + "***" + v[-4:]) if len(v) > 8 else "***"
        return d
