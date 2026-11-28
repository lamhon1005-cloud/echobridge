"""引擎能力表：谁能听哪些语言、谁自带译文——界面只认这一份。

为什么单独成一个文件：
原来这件事被拆成三处各自维护——`ui/panel.py` 里写死 4 个语言、`ui/engines.py`
里手写一张能力表（只用来弹红字）、`_apply_mode()` 里再把选中的语言分别灌进
各家引擎的私有字段。三份表互相不知道对方，于是出现「下拉里选得到、点开始却跑不出
结果」：百度会把日文当中文送进中文模型、阿里会拿中文项目识别英文。

现在收敛成一条记录：一份 `AsrCap` 同时说明
  - langs       能听哪些语言（决定下拉里到底有几项）
  - translation 是否自带译文（决定同传要不要走翻译层）
  - native      内部短码 → 该引擎要的值（locale / dev_pid）

加引擎、放开语种，只改这一个文件；界面、CLI、校验全部跟着变。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------- 语言
# 顺序即下拉顺序：常用的排前面
LANG_ORDER: tuple[str, ...] = ("zh", "en", "ja", "ko", "yue", "fr", "de", "es", "ru")

LANG_NAME: dict[str, str] = {
    "zh": "中文",
    "en": "英文",
    "ja": "日文",
    "ko": "韩文",
    "yue": "粤语",
    "fr": "法语",
    "de": "德语",
    "es": "西班牙语",
    "ru": "俄语",
}

# 下拉后缀用短名，一个字符一个语言，别把下拉撑成两行
LANG_SHORT: dict[str, str] = {
    "zh": "中", "en": "英", "ja": "日", "ko": "韩", "yue": "粤",
    "fr": "法", "de": "德", "es": "西", "ru": "俄",
}


def label(code: str) -> str:
    return LANG_NAME.get(code, code)


def short_summary(langs: tuple[str, ...]) -> str:
    """「中/英」「9 语种」——下拉项后缀，必须能塞进 330px 的下拉里。

    超过 5 种就不再逐个列了：把「中/英/日/韩/粤/法/德/西/俄」全塞进去，
    Qt 会直接截断成半句话；完整清单在下面那行「本引擎可听：…」里。
    """
    if not langs:
        return "—"
    names = [LANG_SHORT.get(c, c) for c in langs]
    if len(names) <= 5:
        return "/".join(names)
    return f"{len(names)} 语种"


# ---------------------------------------------------------------- 引擎私有值
# 同一个语言，各家要的值不一样：百度要数字 dev_pid，火山要 zh-CN 这种 locale。
VOLC_NATIVE: dict[str, str] = {
    "zh": "zh-CN", "en": "en-US", "ja": "ja-JP", "ko": "ko-KR", "yue": "yue-CN",
    "fr": "fr-FR", "de": "de-DE", "es": "es-MX", "ru": "ru-RU",
}
# 百度实时识别只有这三个模型号；日韩没有对应模型，所以百度听不了日韩。
BAIDU_PID: dict[str, int] = {"zh": 15372, "en": 17372, "yue": 15376}


# ---------------------------------------------------------------- 字幕策略
@dataclass(frozen=True)
class SubtitlePolicy:
    """这个引擎的字幕怎么拼。

    **一个引擎一套，改一个不影响别人。** 三个云端引擎出字幕的方式差别很大：
    火山和阿里在**云端**就断好句、带上标点、句首大写；百度只吐一串全小写裸文本，
    连标点都没有，只能靠本地停顿当句界。把这些差异写进同一个开关里，
    改百度就不会动到火山——以前是靠"全小写才并回一行"这种文本判据硬猜，
    加一个引擎就要重新验证另外两个。

    字段含义：
    - `cloud_punct`：云端是否给可信标点。`False` 时靠 VAD 停顿当句界，本地补句号。
    - `cased`：云端文本是否句首大写。`False`（全小写）时**不能**用
      "小写开头 = 句子被切断"这条判据——它一个字都满足，会把每段都并成一行。
    - `min_silence_ms` / `max_segment_s`：本地断句节奏。无标点引擎必须调小，
      否则一段能拖 20 秒（实测百度 20.02 秒才落一句，317 个字没有句号）。
    - `max_chars` / `max_s`：起一行的内存兜底。

    **下面四个是 2026-11-02 新增的，专门解决"改一个引擎伤到另一个"。**
    它们全都是「某种引擎才会用到」的开关，默认值等于火山/阿里的现状，
    所以加字段本身对已经跑得好的引擎一个字都不改：

    - `cut_is_boundary`：本地到达 `max_segment_s` 硬切下来的这一刀，**算不算句界**。
      云端不给标点的引擎（百度/Azure/Google）必须为 True——它们本来就没有句号可依，
      硬切就是唯一的句界；为 False 时，切完这一行还会被下一段续写，一路并成
      一千字一块（Azure 实测：6 秒切一刀、四刀并成一块，屏幕上"一句话"占满整屏）。
    - `cut_grace_ms`：硬切之前留多少毫秒让识别器把**最后一个词**追上来。
      中间结果永远比音频晚 150–400ms，卡在阈值上立刻切，最后那个词还在云端路上，
      下一段拿到它就只能挂到下一块的开头（百度实测：每一块都少最后一个词）。
      这不是延迟，是把本来已经买到的字等回来。
    - `tail_grace_ms`：**停止/断流**收尾时补一段静音、最多等这么久，让最后一句落定。
      各家都要收到尾部静音才判句末，不等就会丢掉最后几个字（"阿里最后几个词没识别到"）。
    - `reveal_cps`：服务端**整句下发**时的逐字上屏速度（字/秒，0 = 关）。
      Qwen 3.8 的原文是一整句一次到齐（1.99s 只给 "Well"、2.05s 整句全到），
      直接整句刷上去就是"隔一会儿蹦一整句"；按 40 字/秒缓释才像在说话。
      其它引擎本来就是逐字给的，这个值为 0，一点不受影响。
    """

    cloud_punct: bool = True
    cased: bool = True
    min_silence_ms: int = 0          # 0 = 用全局 vad.min_silence_ms
    max_segment_s: float = 0.0       # 0 = 用全局 vad.max_segment_s
    max_chars: int = 800
    max_s: float = 120.0
    #: 识别结果末尾带**真句号**时要不要立刻落句。
    #: 火山/阿里/百度/Azure 的 final 是"一句说完了"，这个开关要开；
    #: Google 的 `is_final` 是"这一小段音频稳定了"，它给每片都补一个句号
    #: （`But let me just set.` / `set the record.`），照着切就是 32 秒 63 段。
    punct_end: bool = True
    #: 本地硬切（`max_segment_s`）下来的这一刀算不算句界。
    cut_is_boundary: bool = False
    #: 硬切前给识别器留多少毫秒，把最后一个词追进本块。
    cut_grace_ms: int = 0
    #: 停止收尾时补多少毫秒静音、等最后一句落定（0 = 不等）。
    tail_grace_ms: int = 0
    #: **中文/日韩**的断句阈值，覆盖 `min_silence_ms`。0 = 不区分语种。
    #:
    #: 中英的停顿分布正好相反：英文词间、从句间常停 700–900ms，所以 `min_silence_ms`
    #: 要压到 280 才不至于把一句话切成七八段；而中文词内不停、句间停顿只有
    #: 300–600ms，用 280 就会在"我们讨论三"这种词中间切段，落句时最后一两个字
    #: 还没从云端回来——实测 16 秒中文音频被切成"各位同事今天上午我们讨论三。"/
    #: "事第一是安全生产责任制的落实。"，每段都断在词中、下一段从残字开头。
    #: 500ms 正好落在句末（实测四段四句，一个字不丢）。
    min_silence_ms_cjk: int = 0
    #: 整句下发时的逐字上屏速度（字/秒，0 = 关）。
    reveal_cps: float = 0.0
    #: **按标点切行**（iTour 的字幕逻辑）：落句时把文本按行末标点
    #: （`。！？…、；：`，**逗号不切**）切成一段一段，一段一行、一段一译，
    #: 段切出来就不再改——观众看到的是"确定的字定下来，接着长下一个字"。
    #:
    #: 和"按句切"的区别：没有标点模型辅助时，服务端整句给标点，
    #: 严格按句号切就是 60 字一块；按标点切能把长句拆成三四个短块。
    #:
    #: **只对中文走**（引擎还要再看 `_rows.cjk`）：英文的标点会被云端改写
    #: （`... getting.` → `... getting to.`），跟着切是满屏碎块。
    #: 英中那条线仍走原来的"行 = 连续句子流"，互不影响。
    #:
    #: 默认开着——真正的隔离在引擎侧的 `cjk` 判断，英文从来进不来；
    #: 哪天要给某家单独关掉，再在这里翻。
    phrase_mode: bool = True
    #: **硬切等软停顿**：到 `max_segment_s` 不立刻切，等到一个短停顿
    #: （`soft_break_ms`，默认 200ms）再切，最多多等 1.5 秒。
    #:
    #: 中文连续讲话时 `max_segment_s` 那一刀常落在词中间（"嫉妒" → "极。/妒？"），
    #: 等一个短停顿切点就落在词/短语边界。**只对中文走**（英文硬切本来就有
    #: `cut_grace_ms`，而且词间有空格，劈开也能读）。
    cut_at_pause: bool = True


#: **未知引擎的兜底**：按"云端断句 + 有标点"这套最保守的默认走。
#: 真正的引擎一律用下面各自的对象——共用同一个实例就等于"改一处、两家一起变"，
#: 之前火山和阿里就是这么绑在一起的，加一个字段得同时验两个引擎。
CLOUD_SENTENCE = SubtitlePolicy(tail_grace_ms=900)

#: 火山（豆包流式，v3）：`enable_punc=true` + `result_type=single` + `show_utterances`。
#:
#: **和它的标点设置有一处要当心**：`enable_punc` 不只给整句补标点，
#: 对**增量结果**也补——同一句说到 "It is a privilege." 后面还有
#: "to cover this White House"，那个句号只是停顿。
#: 所以火山的句界**优先认 `definite=true` 分句**
#: （`asr/volc_asr.take_sentence_flag`，引擎每帧取一次）；标点仍然开着，
#: 因为它是增量文本可读性的来源，也是 `definite` 还没到时的兜底。
#: 真要把标点彻底关掉（`punct_end=False`），实测 32 秒只剩 2 块——
#: 它给的 definite 太稀，切得太粗，不要那么干。
#:
#: 服务端的判停阈值（`end_window_size`）必须**早于**本地 VAD，否则我们先切、
#: 它后判停，这一句的定稿就会落到下一段头上——见 `asr/volc_asr.py`。
VOLC_SENTENCE = SubtitlePolicy(tail_grace_ms=900)

#: 阿里云 NLS：同样是云端标点，但它的 `SentenceEnd` 给的是**本段累积全文**，
#: 行装配靠 `extends` 一路续写——一行会一直长到底（这是"一行到底"的根因）。
#: 以后要让"一行几句"落到这里（`max_row_sentences` 那套），**只改这个对象**，
#: 不要动 `VOLC_SENTENCE`：火山是按 utterance 增量给的，行本来就会自然断开。
ALIYUN_SENTENCE = SubtitlePolicy(tail_grace_ms=900)

#: 百度：流式接口只回全小写裸文本，没有标点、没有句首大写。
#: 停顿阈值压到 280ms（快语速英文句子之间常只停 100–300ms），
#: 再用 6 秒兜底切一次——不然整段 30 秒会攒成 400 多字、屏幕上只有一个块。
#:
#: 它没有云端标点，所以 **6 秒这一刀就是句界**（`cut_is_boundary`）；
#: 而且百度的中间结果比音频晚 200–400ms，硬切前要留 400ms 把最后一个词追进来，
#: 否则每块都少一个词、那个词跑到下一块开头。
LOCAL_SENTENCE = SubtitlePolicy(
    cloud_punct=False,
    cased=False,
    min_silence_ms=280,
    # 中文不能跟着 280 走：中文词内没有可检测的停顿，280ms 落在句子中间是常态，
    # 落句时云端还差最后 1–2 个字（"讨论三。" → 下一段"事第一是…"）。
    # 实测 500ms 正好停在句末，四段四句、一个字不丢。
    min_silence_ms_cjk=500,
    max_segment_s=6.0,
    max_chars=400,
    max_s=30.0,
    cut_is_boundary=True,
    cut_grace_ms=400,
    tail_grace_ms=900,
)

#: 服务端自己断句的引擎（Qwen 3.8 LiveTranslate，`server_vad`）。
#: 它的 item 由服务端 VAD 创建，**本地 VAD 再切一刀就是灾难**：
#: 实测 32 秒音频本地切了 3 段，服务端全程只有 1 个 item（全归在 seg 1），
#: 于是 `_display(seg 2/3)` 永远是空——界面上"出两个字之后就没有字幕了"。
#: 本地几乎不切段（1.2 秒静音才切），把断句权完整交给服务端。
#:
#: `reveal_cps`：服务端把一句话**一次给全**（1.99s 只给 "Well"、2.05s 整句到齐），
#: 直接整句刷上去就是"隔一会儿蹦一整句"。按字缓释才像在说话，
#: 而且缓释只影响显示——落句交的仍是全文。
SERVER_SENTENCE = SubtitlePolicy(
    min_silence_ms=1200,
    max_segment_s=30.0,
    tail_grace_ms=900,
    reveal_cps=40.0,
)

#: Azure Speech / Speech-Translate。
#: SDK 的 `recognizing`（中间结果）一律不带标点、全小写；`recognized`（final）
#: **也不给**——试过 `SpeechServiceResponse_RequestPunctuationBoundary="true"`，
#: 属性名在 Python SDK 里存在、设置不报错，但 `TranslationRecognizer` 的结果
#: 依旧是一串 `well let me just set the record straight it is a privilege…`。
#: 而且服务端断句很慢：实测 32 秒只给 3 条 final，第一条在 20.11 秒。
#:
#: 所以它和百度同一类：**本地补标点 + 靠停顿断句**（`cloud_punct=False`
#: 会让 `factory` 包上 `RulePunctuatedAsr`，段首大写、段末补句号）。
#: Google Speech-to-Text V2（chirp_3）流式。
#: 它的 `is_final` 是**音频片段级**的，不是句子级：32.5 秒实测 63 条 final，
#: 内容是同一句的逐版改写（`But let me just set.` → `set the record.` →
#: `set the record straight.`），每条还都被 `enable_automatic_punctuation`
#: 补了一个句号。照着标点落句 = 63 次落句、11 行碎字幕。
#: 所以关掉 `punct_end`，让本地 VAD / 时长决定句界；`_final` 在适配层累积。
#:
#: 8 秒太长了：一段连续讲话会被并成两三句话一块，译文也跟着整段重翻。
#: 收到 6 秒 + 硬切封行，块就停在一到两句上。
GOOGLE_CHUNK = SubtitlePolicy(
    punct_end=False,
    min_silence_ms=300,
    max_segment_s=6.0,
    max_chars=600,
    cut_is_boundary=True,
    cut_grace_ms=250,
    tail_grace_ms=1200,
)

AZURE_SENTENCE = SubtitlePolicy(
    cloud_punct=False,
    cased=False,
    min_silence_ms=300,
    # 4.5 秒：SDK 的定点结果（recognized）很少，多数 6 秒块里一句标点都没有，
    # 界面只能整块显示——"多句话合到一起、内容非常多"就是这么来的。
    # 收短到 4.5 秒，一块大约一句话；真正的句界还是等 SDK 定稿（`end_piece` 补标点）。
    max_segment_s=4.5,
    max_chars=400,
    max_s=30.0,
    # 服务端不给标点，本地这一刀就是句界；不封行就会一路并到 400 字。
    cut_is_boundary=True,
    cut_grace_ms=300,
    tail_grace_ms=900,
)


# ---------------------------------------------------------------- 能力记录
@dataclass(frozen=True)
class AsrCap:
    key: str
    short: str                     # 状态行里的短名
    langs: tuple[str, ...]         # 能听的语言，顺序即下拉顺序
    translation: str = "none"      # none | builtin
    streaming: bool = True         # 有中间结果，能边讲边出字
    ui: bool = True                # 是否出现在界面下拉里
    # 源语言由服务端自动检测。这类引擎左边那个语言下拉**不决定识别**，
    # 只影响本地 VAD 的断句节奏（中文 650ms / 英文 1050ms），
    # 真正决定输出的是右边的目标语言。界面要照这个说清楚，否则用户会设反。
    auto_source: bool = False
    needs: tuple[str, ...] = ()    # 前置条件说明（只用于提示，不做校验）
    #: 这个引擎的字幕怎么拼。默认 = 云端断句那套（火山/阿里）。
    subtitle: SubtitlePolicy = CLOUD_SENTENCE
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def builtin_translation(self) -> bool:
        return self.translation == "builtin"

    def supports(self, lang: str) -> bool:
        return lang in self.langs

    def default_lang(self) -> str:
        return "zh" if "zh" in self.langs else self.langs[0]

    def choice_label(self) -> str:
        """主面板下拉项：名称 + 括号里的能力摘要。

        「自带译文」比语种列表更值得占位——它决定了同传要不要再接翻译层。
        """
        if self.builtin_translation:
            return f"{self.short}（自带译文）"
        return f"{self.short}（{short_summary(self.langs)}）"


# 顺序 = 界面里的排列顺序。config.asr.provider 的取值就是这里的 key。
ASR_CAPS: dict[str, AsrCap] = {
    "volc": AsrCap(
        key="volc",
        short="火山引擎 · 豆包实时",
        langs=("zh", "en"),
        needs=("volc.api_key",),
        # 云端自带标点（enable_punc=true），句界跟着它的标点走
        subtitle=VOLC_SENTENCE,
    ),
    "aliyun": AsrCap(
        key="aliyun",
        short="阿里云实时 NLS",
        langs=("zh", "en"),
        # 语种绑在「项目」上：中英两个项目、两个 AppKey
        needs=("aliyun.app_key", "aliyun.app_key_en"),
        # 同样有云端标点，但 final 是累积全文 → 行会一直长，策略单独一份
        subtitle=ALIYUN_SENTENCE,
    ),
    "baidu": AsrCap(
        key="baidu",
        short="百度实时",
        langs=("zh", "en", "yue"),
        needs=("baidu.app_id", "baidu.api_key"),
        # 百度流式接口只回全小写裸文本，标点和句首大写都得本地补
        subtitle=LOCAL_SENTENCE,
    ),
    "azure_translate": AsrCap(
        key="azure_translate",
        short="Azure 识别+翻译一体",
        langs=("zh", "en", "ja", "ko", "yue", "fr", "de", "es", "ru"),
        translation="builtin",
        needs=("azure.api_key", "azure.region"),
        subtitle=AZURE_SENTENCE,
    ),
    "qwen_translate": AsrCap(
        key="qwen_translate",
        short="Qwen3.8 实时翻译",
        # 模型能吃 60 种、能说 29 种；这里只放开常用的 9 种（粤语尚未实测）。
        # 断句权在服务端（3.8 不收客户端 commit），适配器按音频偏移归属回本地段。
        langs=("zh", "en", "ja", "ko", "fr", "de", "es", "ru"),
        translation="builtin",
        needs=("dashscope.api_key",),
        auto_source=True,
        # 服务端自己断句（server_vad），本地别跟着切
        subtitle=SERVER_SENTENCE,
    ),
    "azure_speech": AsrCap(
        key="azure_speech",
        short="Azure 语音 · 只识别",
        langs=("zh", "en", "ja", "ko", "yue", "fr", "de", "es", "ru"),
        needs=("azure.api_key", "azure.region"),
        subtitle=AZURE_SENTENCE,
    ),
    "google": AsrCap(
        key="google",
        short="Google 实时",
        langs=("zh", "en", "ja", "ko", "yue", "fr", "de", "es", "ru"),
        needs=("google.service_account_file",),
        subtitle=GOOGLE_CHUNK,
    ),
    "sherpa_online": AsrCap(
        key="sherpa_online",
        short="本机离线 sherpa",
        langs=("zh", "en"),
        needs=("asr.model_dir",),
    ),
    # ---- 以下不进界面下拉，但注册表里保留，工厂/降级还要用 ----
    "azure_mai": AsrCap(
        key="azure_mai",
        short="Azure MAI 流式（预览）",
        langs=("zh", "en", "ja", "ko", "yue", "fr", "de", "es", "ru"),
        ui=False,
    ),
    "ensemble": AsrCap(
        key="ensemble",
        short="多引擎并行（实验）",
        langs=LANG_ORDER,
        ui=False,
    ),
    "null": AsrCap(
        key="null",
        short="哑识别",
        langs=LANG_ORDER,
        ui=False,
    ),
}


@dataclass(frozen=True)
class MtCap:
    key: str
    short: str
    targets: tuple[str, ...]       # 能译成哪些语言
    ui: bool = True

    def choice_label(self) -> str:
        if not self.targets:
            return self.short
        return f"{self.short}（{short_summary(self.targets)}）"


MT_CAPS: dict[str, MtCap] = {
    "passthrough": MtCap(key="passthrough", short="不翻译（只出原文）", targets=()),
    "llm": MtCap(
        key="llm",
        short="大模型翻译",
        ui=False,
        targets=("zh", "en", "ja", "ko", "fr", "de", "es", "ru"),
    ),
    "tencent_mt": MtCap(
        key="tencent_mt",
        short="腾讯混元翻译",
        # 模型本身支持 33 种，这里只放开项目里有的短码（粤语未实测）
        targets=("zh", "en", "ja", "ko", "fr", "de", "es", "ru"),
    ),
    "baidu": MtCap(
        key="baidu",
        short="百度翻译",
        targets=("zh", "en", "ja", "ko", "fr", "de", "es", "ru"),
    ),
}


# ---------------------------------------------------------------- 查询
def cap_of(provider: str) -> AsrCap | None:
    return ASR_CAPS.get(provider)


def label_of(provider: str) -> str:
    cap = ASR_CAPS.get(provider)
    return cap.short if cap else provider


def langs_of(provider: str) -> tuple[str, ...]:
    cap = ASR_CAPS.get(provider)
    return cap.langs if cap else ("zh", "en")


def supports(provider: str, lang: str) -> bool:
    cap = ASR_CAPS.get(provider)
    return (not cap) or lang in cap.langs


def default_lang(provider: str) -> str:
    cap = ASR_CAPS.get(provider)
    return cap.default_lang() if cap else "zh"


def has_builtin_translation(provider: str) -> bool:
    cap = ASR_CAPS.get(provider)
    return bool(cap and cap.builtin_translation)


def targets_of(provider: str, mt_provider: str) -> tuple[str, ...]:
    """同传的目标语言：自带译文的由识别引擎定，否则由翻译层定。

    这两种情况的语种表不是一回事（Azure 70+，大模型/百度 8 种），
    合成一个全局列表正是原来最混乱的地方。
    """
    cap = ASR_CAPS.get(provider)
    if cap and cap.builtin_translation:
        return tuple(c for c in LANG_ORDER if c in cap.langs)
    mt = MT_CAPS.get(mt_provider)
    return mt.targets if mt else ()


def can_interp(provider: str, mt_provider: str) -> bool:
    """同传能不能真的产出译文。"""
    if has_builtin_translation(provider):
        return True
    return bool(targets_of(provider, mt_provider))


def subtitle_policy(provider: str) -> SubtitlePolicy:
    """这个引擎的字幕策略。未知引擎按云端断句那套（最保守）。"""
    cap = ASR_CAPS.get(provider)
    return cap.subtitle if cap else CLOUD_SENTENCE


def engine_choices() -> list[tuple[str, str]]:
    """界面下拉：(显示文案, provider)。只列 ui=True 的。"""
    return [(c.choice_label(), c.key) for c in ASR_CAPS.values() if c.ui]


def mt_choices() -> list[tuple[str, str]]:
    return [(c.choice_label(), c.key) for c in MT_CAPS.values() if c.ui]


def streaming_providers() -> set[str]:
    return {c.key for c in ASR_CAPS.values() if c.streaming}


# ---------------------------------------------------------------- 写回配置
def resolve(provider: str, src: str, dst: str | None = None) -> dict[str, Any]:
    """把「引擎 + 语言」翻译成各条链路真正读的配置项。

    返回的是「分节.字段 → 值」，由 apply_to() 一次性写回。这样加一家引擎只要在
    这里加一行，不会再出现「改了 panel 忘了 cli」那种漏一处的情况。
    """
    cap = ASR_CAPS.get(provider)
    if cap and src not in cap.langs:
        # 兜底：传进来的语言这台引擎听不了，落回它的默认语言。
        # 正常路径下界面已经不可能选到，只有手改 config 才会走到这里。
        src = cap.default_lang()
    tgt = dst or src

    out: dict[str, Any] = {
        "mt.source_lang": src,
        "mt.target_lang": tgt,
        # azure.language 是「当前源语言」的规范存放处，Engine._source_lang() 优先读它，
        # 用来决定 VAD 断句阈值（英文 1050ms / 中文 650ms），所以必须跟着变。
        "azure.language": src,
        # 阿里按项目选语种，只有中英两个项目；别的语言一律落中文项目，
        # 免得切到阿里时拿一个不存在的项目去连。
        "aliyun.language": src if src in ("zh", "en") else "zh",
        "google.language": src,
        "volc.language": VOLC_NATIVE.get(src, "zh-CN") if src in ("zh", "en") else "zh-CN",
    }
    # 百度不认 language，只认 dev_pid；日韩没有模型，所以只在这里给出中英粤三档。
    if provider == "baidu":
        out["asr.dev_pid"] = BAIDU_PID.get(src, BAIDU_PID["zh"])
    return out


def apply_to(cfg: Any, provider: str, src: str, dst: str | None = None) -> dict[str, Any]:
    """按 resolve() 的结果写回 cfg，返回实际写入的键值（便于日志/测试）。"""
    patch = resolve(provider, src, dst)
    for path, value in patch.items():
        section, _, name = path.partition(".")
        target = getattr(cfg, section, None)
        if target is None:
            continue
        setattr(target, name, value)
    return patch
