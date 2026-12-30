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

from dataclasses import dataclass, field, replace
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
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return core.cap_label(str(code))
    return LANG_NAME.get(code, code)


def short_summary(langs: tuple[str, ...]) -> str:
    """「中/英」「9 语种」——下拉项后缀，必须能塞进 330px 的下拉里。

    超过 5 种就不再逐个列了：把「中/英/日/韩/粤/法/德/西/俄」全塞进去，
    Qt 会直接截断成半句话；完整清单在下面那行「本引擎可听：…」里。
    """
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return core.cap_short_summary(list(langs))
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
    #: **中文/日韩**的段上限，覆盖 `max_segment_s`。0 = 沿用 `max_segment_s`。
    #:
    #: 中英的"切碎"代价不一样：英文硬切只断在词间（有空格、译出来还能读），
    #: 中文硬切会把词劈开，模型还会给半句补一个句号——实测 7.5 秒切出
    #: "...组织对各子公司开展了全。/ 覆盖的检查评价。"，看着像错字。
    #: 所以整段解码的引擎可以给英文收上限、让中文按自然停顿走到全局兜底。
    max_segment_s_cjk: float = 0.0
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
    #: 等一个短停顿切点就落在词/短语边界。英文默认不走这里——整段解码的本地引擎
    #: 另用 `cut_at_pause_latin` 单独打开（云端引擎有 `cut_grace_ms` 兜着，
    #: 而且它们本来就不靠本地这一刀断句）。
    cut_at_pause: bool = True
    #: 英文/拉丁语系也「硬切等软停顿」。默认关。
    #:
    #: 整段解码的本地引擎把段长压到 6 秒后，英文也会被劈在词中间：实测医学素材
    #: 的下一段从 "onary artery disease" 起头，模型把它接成 "Cardio-artery
    #: disease" / "Cardiary artery disease"——每个错都是段首丢了半个词。
    #: 打开后到点先等一个 200ms 词间停顿再切（最多多等 1.5 秒）。
    cut_at_pause_latin: bool = False
    pause_window_s: float = 0.0  # 硬切前可等自然停顿的时长，适用于中英文。
    #: **中文/日韩**的停顿等待窗口，覆盖 `pause_window_s`。0 = 沿用 `pause_window_s`。
    #: 中文连续讲话语速快（5–6 字/秒），沿用英文的 14 秒窗口会在快语速辩论里把
    #: 24 秒、130–200 字、5–8 句全部攒进同一段；收窄中文窗口可按自然气口及时分段，
    #: 同时保留英文 14 秒窗口不变（只给 Google 用，其余引擎为 0）。
    pause_window_s_cjk: float = 0.0
    #: **接受"前缀版本"的译文**（累积型识别器专用，默认关）。
    #:
    #: 火山 / 阿里 / Qwen 一个字幕行会一路长到底，而一次翻译往返要 0.5–2 秒：
    #: 译文回来时原文通常又长了一两版。旧译文翻的是当前正文的**前缀**，仍然
    #: 成立（随后被新版覆盖），应该受理。
    #:
    #: 反过来，要求"译文对应的原文 == 当前正文"就等于要求翻译比说话快：实测
    #: 火山英文 32 秒、38 条定稿只剩 1 条译文（11-04 基线是 31 条），整条译文流
    #: 被饿死。这条只对**行会持续变长**的引擎打开；百度 / Azure / Google 的行
    #: 到硬切就封口，仍走严格核对，行为不变。
    mt_accept_prefix: bool = False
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
VOLC_SENTENCE = SubtitlePolicy(tail_grace_ms=900, mt_accept_prefix=True)

#: 阿里云 NLS：同样是云端标点，但它的 `SentenceEnd` 给的是**本段累积全文**，
#: 行装配靠 `extends` 一路续写——一行会一直长到底（这是"一行到底"的根因）。
#: 以后要让"一行几句"落到这里（`max_row_sentences` 那套），**只改这个对象**，
#: 不要动 `VOLC_SENTENCE`：火山是按 utterance 增量给的，行本来就会自然断开。
ALIYUN_SENTENCE = SubtitlePolicy(tail_grace_ms=900, mt_accept_prefix=True)

#: 千问 3.1 流式识别（`asr/qwen_cloud_asr.py`）：服务端自己断句 + 云端标点。
#:
#: **单独一份，不复用 `ALIYUN_SENTENCE`。** 两家的句子粒度差一个量级：千问按服务端
#: `max_sentence_silence`（默认 800ms）断，实测一句 8–27 秒、里面包着 1–4 个真句子；
#: 阿里按 `SentenceEnd` 给的是本段累积全文。共用一个对象等于"改一处、两家一起变"。
#:
#: 适配器走 `uses_server_turns`（一段一行、落句即封口），所以：
#: - `punct_end=False`：断句权完全交给适配器的 `take_sentence_flag()`（服务端
#:   `sentence_end`）。让引擎再按标点切一刀，会在服务端句中间切开，而按句切出去的
#:   那片字有 15.9% 会被服务端随后改写（实测），切了就是永久错字。
#: - `min_silence_ms_cjk=900`：中文必须**晚于**服务端的 800ms 收口。跟着全局 650ms
#:   走的话本地先判停，只能靠 `server_turn_grace_s` 干等；抬到 900ms 顺序才对。
#:   英文本来就是 1050ms，不用动。
#: - `mt_accept_prefix`：一行在封口前会一路变长，草稿翻的是它的稳定前缀，
#:   译文回来时原文通常又长了一版，旧译文必须受理，否则"边说边译"会被饿死。
QWEN_CLOUD_SENTENCE = SubtitlePolicy(
    punct_end=False,
    min_silence_ms_cjk=900,
    max_segment_s=20.0,
    tail_grace_ms=900,
    mt_accept_prefix=True,
)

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
    mt_accept_prefix=True,
)

#: Google Speech-to-Text V2（chirp_3）流式。
#: 它的 `is_final` 是**音频片段级**的，不是句子级：32.5 秒实测 63 条 final，
#: 内容是同一句的逐版改写（`But let me just set.` → `set the record.` →
#: `set the record straight.`），每条还都被 `enable_automatic_punctuation`
#: 补了一个句号。照着标点落句 = 63 次落句、11 行碎字幕。
#: 所以关掉 `punct_end`，让本地 VAD / 时长决定句界；`_final` 在适配层累积。
#:
#: 6 秒后优先在停顿收口。没有停顿时保留有界的连续语音窗口。
GOOGLE_CHUNK = SubtitlePolicy(
    punct_end=False,
    min_silence_ms=800,
    min_silence_ms_cjk=620,
    pause_window_s=14.0,
    pause_window_s_cjk=4.0,
    max_segment_s=6.0,
    max_chars=600,
    cut_is_boundary=True,
    cut_grace_ms=250,
    tail_grace_ms=1200,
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

# 一体式的原文和译文来自同一个 SDK 句段，不能再用中文标点或本地 VAD 拆开。
AZURE_TRANSLATE_SENTENCE = SubtitlePolicy(
    cased=False,
    punct_end=False,
    phrase_mode=False,
    tail_grace_ms=1200,
)

# MAI SDK 的中间结果可以改标点和措辞，句界以 recognized 为准。
AZURE_MAI_SDK_SENTENCE = SubtitlePolicy(
    punct_end=False,
    tail_grace_ms=2200,
)

#: Gemini Transcribe Live 1（`asr/gemini_transcribe.py`）：Live API 实时转写，
#: 回合制（`uses_server_turns=True`），本地 VAD 句尾触发 `audioStreamEnd`。
GEMINI_TRANSCRIBE_SENTENCE = SubtitlePolicy(
    punct_end=False,
    min_silence_ms_cjk=650,
    max_segment_s=20.0,
    tail_grace_ms=1200,
    mt_accept_prefix=True,
)

#: 本地 Rumble-2-Flash（`asr/local.py`，0.5B，CPU **整段**解码）。
#:
#: 段内累计音频送流式识别供预览，段末仍以整段重新解码。预览标点不触发切段。
#: 段长每多一秒，预填充就多 14 个音频 token（`107 tokens / 7.5 s`），
#: 落句延迟跟着涨约 0.13 秒。
#:
#: 2026-11-28 重新标定（i3-12100 / 4 线程，与本地 HY-MT3 Q4 同时跑，
#: 素材 `test video/eng 医学.mp4` 与 `ch-金融.mp4`）：
#:
#: | 素材 | 段上限 | 段数 | 落句 mean | 段首文字 |
#: | 英文 75s | 7.5s 硬切 | 11 | 948 ms | 缺主语的半句 |
#: | 英文 75s | 6.0s 硬切 | 13 | **787 ms** | "onary artery" → "Cardio-artery" |
#: | 英文 75s | **6.0s 等软停顿** | 11 | 816 ms | 词完整 |
#: | 中文 75s | 12.0s（旧 `inf`→全局） | 6 | 1650 ms | — |
#: | 中文 75s | 8.0s | 8 | 1263 ms | — |
#: | 中文 75s | **6.0s 等软停顿** | 10 | **1043 ms** | 断在短语边界 |
#:
#: 「落句」是句尾音频 → 字幕出现的墙钟差，只受段长与解码速度影响。
#: 全长复测（英文 304s / 51 段、中文 576s / 72 段）落句 mean 694 / 918 ms、
#: p90 773 / 1015 ms，无一条报错、停机各 2.2 秒排空。
#:
#: 中英都要**等软停顿**，只是理由不同：
#: - 中文 7.5 秒硬切会把"全覆盖"劈成"全。/ 覆盖的"，模型还给半句补句号。
#: - 英文 6 秒硬切劈在词中，下一段从 "onary artery disease" 起头，模型接成
#:   "Cardio-artery disease" / "Cardiary artery disease"——医学素材里全是术语，
#:   这种错比慢 0.15 秒刺眼。（`cut_at_pause_latin`）
#:
#: 其余字段保持云端默认：模型自带标点与句首大写；硬切**不**算句界——
#: 这一刀后面还有话，封行会把一句劈成两块。
RUMBLE_SENTENCE = SubtitlePolicy(max_segment_s=6.0, max_segment_s_cjk=6.0,
                                 cut_at_pause_latin=True)

#: 本地 Qwen3-ASR-1.7B（同一条 llama.cpp 路线，模型更大）。
#:
#: Qwen 仍在段末整段解码，段长直接影响出字延迟，
#: 所以英文同样收到 7.5 秒；中文不跟着收（7.5 秒会把词劈开，模型还会补句号）。
#: 单独一个对象而不是复用 `RUMBLE_SENTENCE`：两个模型大小差 3 倍，
#: 以后按模型调段长时不该互相牵连。
QWEN_ASR_SENTENCE = SubtitlePolicy(max_segment_s=7.5, max_segment_s_cjk=float("inf"))


# ---------------------------------------------------------------- 能力记录
class _PricedChoice:
    short: str
    badge: str
    pricing: str

    def choice_label(self) -> str:
        return f"（{self.badge}）{self.short}" if self.badge else self.short

    def pricing_tooltip(self) -> str:
        lines = self.pricing.replace("。", "。\n").rstrip()
        return f"{self.short}\n{lines}"


@dataclass(frozen=True)
class AsrCap(_PricedChoice):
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
    badge: str = ""
    pricing: str = ""

    @property
    def builtin_translation(self) -> bool:
        return self.translation == "builtin"

    def supports(self, lang: str) -> bool:
        return lang in self.langs

    def default_lang(self) -> str:
        return "zh" if "zh" in self.langs else self.langs[0]

# 顺序 = 界面里的排列顺序。config.asr.provider 的取值就是这里的 key。
LOCAL_ASR = ("rumble2_flash", "qwen3_asr")

ASR_CAPS: dict[str, AsrCap] = {
    "gemini_transcribe": AsrCap(
        key="gemini_transcribe",
        short="Gemini Transcribe Live 1",
        badge="推荐",
        pricing="免费层可在账户配额内使用。付费层按输入和输出 Token 结算，按官方典型用量估算约 0.38 美元/小时。",
        langs=("zh", "en", "ja", "ko", "yue", "fr", "de", "es", "ru"),
        needs=("gemini_transcribe.api_key",),
        subtitle=GEMINI_TRANSCRIBE_SENTENCE,
    ),
    "azure_mai_sdk": AsrCap(
        key="azure_mai_sdk",
        short="MAI-Transcribe-2-Streaming",
        badge="推荐",
        pricing="按输入音频时长计费。微软公布的推广价为 0.54 美元/小时，至 2026 年底。实际费率请查看 Azure 资源账单。",
        langs=("zh", "en", "ja", "ko", "yue", "fr", "de", "es", "ru"),
        needs=("azure_mai.api_key", "azure_mai.sdk_region"),
        subtitle=AZURE_MAI_SDK_SENTENCE,
    ),
    "qwen_cloud_asr": AsrCap(
        key="qwen_cloud_asr",
        short="Qwen-Audio-3.1-ASR-Flash-Streaming",
        badge="推荐",
        pricing="北京地域有 100 万 Token 试用额度，有效期 90 天。北京标准价为每百万 Token 音频输入 6 元、文本输出 4.5 元。",
        langs=("zh", "en", "yue", "ja", "ko", "fr", "de", "es", "ru"),
        needs=("dashscope.api_key",),
        # 服务端自己断句（一句 8–27 秒），策略单独一份，别和阿里绑在一起
        subtitle=QWEN_CLOUD_SENTENCE,
    ),
    "google": AsrCap(
        key="google",
        short="Google Cloud Speech-to-Text V2",
        badge="推荐",
        pricing="V2 标准识别首档为每声道 0.96 美元/小时。按各声道处理的音频时长累计，月用量较大时享阶梯价。",
        langs=("zh", "en", "ja", "ko", "yue", "fr", "de", "es", "ru"),
        needs=("google.service_account_file",),
        subtitle=GOOGLE_CHUNK,
    ),
    "azure_translate": AsrCap(
        key="azure_translate",
        short="Azure Speech Translation",
        badge="免费",
        pricing="F0 免费层每月可翻译 5 小时音频。S0 标准实时语音翻译在美国东部为 2.50 美元/小时，其他区域以资源定价为准。",
        langs=("zh", "en", "ja", "ko", "yue", "fr", "de", "es", "ru"),
        translation="builtin",
        needs=("azure.api_key", "azure.region"),
        subtitle=AZURE_TRANSLATE_SENTENCE,
    ),
    "azure_speech": AsrCap(
        key="azure_speech",
        short="Azure Speech to Text（实时转录）",
        badge="免费",
        pricing="F0 免费层每月可实时转录 5 小时音频，标准和自定义转录共享额度。S0 标准实时转录在美国东部为 1.00 美元/小时，其他区域以资源定价为准。",
        langs=("zh", "en", "ja", "ko", "yue", "fr", "de", "es", "ru"),
        needs=("azure.api_key", "azure.region"),
        subtitle=AZURE_SENTENCE,
    ),
    "qwen_translate": AsrCap(
        key="qwen_translate",
        short="Qwen3.8-LiveTranslate-Flash-Realtime",
        badge="测试免费",
        pricing="仅北京地域有 100 万 Token 试用额度，有效期 90 天。北京标准价为每百万 Token 音频输入 40 元、译文输出 100 元。",
        # 模型能吃 60 种、能说 29 种；这里只放开常用的 9 种（粤语尚未实测）。
        # 断句权在服务端（3.8 不收客户端 commit），适配器按音频偏移归属回本地段。
        langs=("zh", "en", "ja", "ko", "fr", "de", "es", "ru"),
        translation="builtin",
        needs=("dashscope.api_key",),
        auto_source=True,
        # 服务端自己断句（server_vad），本地别跟着切
        subtitle=SERVER_SENTENCE,
    ),
    "volc": AsrCap(
        key="volc",
        short="豆包流式语音识别模型",
        badge="测试免费",
        pricing="默认 2.0 小时版可领取 20 小时试用额度，有效期半年。按量后付费为 1.00 元/小时，也可用预付时长包抵扣。",
        langs=("zh", "en"),
        needs=("volc.api_key",),
        # 云端自带标点（enable_punc=true），句界跟着它的标点走
        subtitle=VOLC_SENTENCE,
    ),
    "aliyun": AsrCap(
        key="aliyun",
        short="阿里云智能语音交互 · 实时语音识别",
        badge="测试免费",
        pricing="新用户开通后可免费试用 3 个月，有并发限制。商用后付费首档为 3.50 元/小时，日用量达到 300 小时起享阶梯价。",
        langs=("zh", "en", "yue"),
        # 语种绑在项目上：普通话、英语、粤语分别使用各自的 AppKey。
        needs=("aliyun.app_key", "aliyun.app_key_en", "aliyun.app_key_yue"),
        # 同样有云端标点，但 final 是累积全文 → 行会一直长，策略单独一份
        subtitle=ALIYUN_SENTENCE,
    ),
    "baidu": AsrCap(
        key="baidu",
        short="百度智能云 · 实时语音识别",
        badge="测试免费",
        pricing="开通后可使用控制台发放的免费时长。标准版优先抵扣预付小时包，后付费为 3.00 元/小时。",
        langs=("zh", "en", "yue"),
        needs=("baidu.app_id", "baidu.api_key"),
        # 百度流式接口只回全小写裸文本，标点和句首大写都得本地补
        subtitle=LOCAL_SENTENCE,
    ),
    "rumble2_flash": AsrCap(
        key="rumble2_flash",
        short="Rumble-2-Flash",
        badge="测试免费",
        pricing="在本机运行，语音识别无 API 调用费。",
        langs=LANG_ORDER,
        streaming=True,
        subtitle=RUMBLE_SENTENCE,
    ),
    "qwen3_asr": AsrCap(
        key="qwen3_asr",
        short="Qwen3-ASR-1.7B",
        badge="测试免费",
        pricing="在本机运行，语音识别无 API 调用费。",
        langs=LANG_ORDER,
        streaming=False,
        subtitle=QWEN_ASR_SENTENCE,
    ),
    # ---- 以下不进界面下拉，但注册表里保留，工厂/降级还要用 ----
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
class MtCap(_PricedChoice):
    key: str
    short: str
    targets: tuple[str, ...]       # 能译成哪些语言
    ui: bool = True

    badge: str = ""
    pricing: str = ""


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
        short="Hy-MT3-Pro",
        badge="推荐",
        pricing="腾讯云 TokenHub 广州地域按 Token 计费。每百万 Token 输入 0.50 元、输出 2.00 元。",
        # 模型本身支持 33 种，这里只放开项目里有的短码（粤语未实测）
        targets=("zh", "en", "ja", "ko", "fr", "de", "es", "ru"),
    ),
    "deepseek": MtCap(key="deepseek", short="DeepSeek-V4.1-Flash-1017", badge="推荐",
                      pricing="按每百万 Token 计费。闲时输入缓存命中 0.02 元、未命中 1 元，输出 4 元。高峰期三项单价均翻倍。",
                      targets=("zh", "en", "ja", "ko", "fr", "de", "es", "ru")),
    "dashscope_mt": MtCap(
        key="dashscope_mt",
        short="Qwen-MT-Flash / Qwen-Flash",
        badge="极速",
        pricing="阿里云百炼北京直连按 Token 计费，复用百炼 API Key。首译走 qwen-mt-flash、续译走 qwen-flash。",
        targets=("zh", "en", "ja", "ko", "fr", "de", "es", "ru"),
    ),
    "llamacpp": MtCap(key="llamacpp", short="本地翻译（llama.cpp）", badge="免费",
                      pricing="模型在本机运行，翻译无 API 调用费。",
                      targets=("zh", "en", "ja", "ko", "fr", "de", "es", "ru")),
    "baidu": MtCap(
        key="baidu",
        short="百度通用文本翻译 API",
        badge="免费",
        pricing="标准版、个人认证和企业认证每月免费额度分别为 5 万、100 万、200 万个原文字符。超额按 49 元/百万原文字符计费。",
        targets=("zh", "en", "ja", "ko", "fr", "de", "es", "ru"),
    ),
}


# ---------------------------------------------------------------- 查询
LOCAL_MT_NAMES = {
    "hy-mt3:1.8b-q4": "Hy-MT3-1.8B · Q4_K_M",
    "hy-mt3:1.8b": "Hy-MT3-1.8B · Q8_0",
    "hy-mt3:7b": "Hy-MT3-7B · Q4_K_M",
}


_POLICY_SINGLETONS: dict[str, SubtitlePolicy] = {
    "gemini_transcribe": GEMINI_TRANSCRIBE_SENTENCE,
    "azure_mai_sdk": AZURE_MAI_SDK_SENTENCE,
    "qwen_cloud_asr": QWEN_CLOUD_SENTENCE,
    "google": GOOGLE_CHUNK,
    "azure_translate": AZURE_TRANSLATE_SENTENCE,
    "azure_speech": AZURE_SENTENCE,
    "qwen_translate": SERVER_SENTENCE,
    "volc": VOLC_SENTENCE,
    "aliyun": ALIYUN_SENTENCE,
    "baidu": LOCAL_SENTENCE,
    "rumble2_flash": RUMBLE_SENTENCE,
    "qwen3_asr": QWEN_ASR_SENTENCE,
}


def _policy_from_dict(provider: str, pol_dict: dict[str, Any]) -> SubtitlePolicy:
    candidate = _POLICY_SINGLETONS.get(provider, CLOUD_SENTENCE)
    if all(getattr(candidate, k) == v for k, v in pol_dict.items()):
        return candidate
    return SubtitlePolicy(**pol_dict)


def _asr_cap_from_dict(d: dict[str, Any]) -> AsrCap:
    return AsrCap(
        key=d["key"],
        short=d["short"],
        langs=tuple(d["langs"]),
        translation=d["translation"],
        streaming=bool(d["streaming"]),
        ui=bool(d["ui"]),
        auto_source=bool(d["auto_source"]),
        needs=tuple(d["needs"]),
        subtitle=_policy_from_dict(d["key"], d["subtitle"]),
        badge=d["badge"],
        pricing=d["pricing"],
    )


def _mt_cap_from_dict(d: dict[str, Any]) -> MtCap:
    return MtCap(
        key=d["key"],
        short=d["short"],
        targets=tuple(d["targets"]),
        ui=bool(d["ui"]),
        badge=d["badge"],
        pricing=d["pricing"],
    )


def mt_choice(key: str, cfg) -> MtCap:
    """按所选本地档案、请求端点和百度鉴权方式显示实际模型的价格。"""
    from ._rust_core import extract_route_config, get_core

    core = get_core()
    if core is not None:
        got = core.cap_mt_choice(key, extract_route_config(cfg, core))
        if got is None:
            raise KeyError(key)
        return _mt_cap_from_dict(got)
    if key.startswith("local/"):
        tag = key.removeprefix("local/")
        return replace(MT_CAPS["llamacpp"], short=LOCAL_MT_NAMES.get(tag, tag),
                       badge="推荐" if tag == "hy-mt3:1.8b-q4" else "免费")
    cap = MT_CAPS[key]
    if key == "baidu" and cfg.fanyi.effective_mode() == "bearer":
        if cfg.fanyi.model == "llm":
            return replace(cap, short="百度大模型文本翻译 API", badge="测试免费",
                           pricing="个人或企业认证后可获一次性 100 万原文字符测试额度。用完后按 49 元/百万原文字符计费。")
        return replace(cap, short="百度大模型文本翻译 API（机器翻译）",
                       pricing="个人认证每月免费 100 万原文字符，企业认证每月免费 200 万。超额按 49 元/百万原文字符计费。")
    if key == "tencent_mt":
        model = (cfg.tencent.model or "").strip() or "hy-mt3-pro"
        endpoint = (cfg.tencent.base_url or "https://tokenhub.tencentmaas.com/v1").strip().rstrip("/")
        if model not in ("hy-mt3-pro", "hy-mt2-pro") or endpoint != "https://tokenhub.tencentmaas.com/v1":
            return replace(cap, short=model, badge="自定义",
                           pricing="使用自定义模型或端点，实际单价和免费额度请查看该服务的计费说明。")
    return cap


def cap_of(provider: str) -> AsrCap | None:
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        got = core.cap_of(provider)
        return None if got is None else _asr_cap_from_dict(got)
    return ASR_CAPS.get(provider)


def label_of(provider: str) -> str:
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return core.cap_label_of(provider)
    cap = ASR_CAPS.get(provider)
    return cap.short if cap else provider


def langs_of(provider: str) -> tuple[str, ...]:
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return tuple(core.cap_langs_of(provider))
    cap = ASR_CAPS.get(provider)
    return cap.langs if cap else ("zh", "en")


def supports(provider: str, lang: str) -> bool:
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return bool(core.cap_supports(provider, lang))
    cap = ASR_CAPS.get(provider)
    return (not cap) or lang in cap.langs


def default_lang(provider: str) -> str:
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return core.cap_default_lang(provider)
    cap = ASR_CAPS.get(provider)
    return cap.default_lang() if cap else "zh"


def has_builtin_translation(provider: str) -> bool:
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return bool(core.cap_has_builtin_translation(provider))
    cap = ASR_CAPS.get(provider)
    return bool(cap and cap.builtin_translation)


def targets_of(provider: str, mt_provider: str) -> tuple[str, ...]:
    """同传的目标语言：自带译文的由识别引擎定，否则由翻译层定。

    这两种情况的语种表不是一回事（Azure 70+，大模型/百度 8 种），
    合成一个全局列表正是原来最混乱的地方。
    """
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return tuple(core.cap_targets_of(provider, mt_provider))
    cap = ASR_CAPS.get(provider)
    if cap and cap.builtin_translation:
        return tuple(c for c in LANG_ORDER if c in cap.langs)
    mt = MT_CAPS.get(mt_provider)
    return mt.targets if mt else ()


def can_reverse_direction(provider: str, mt_provider: str, src: str, dst: str) -> bool:
    """反向后，识别引擎必须能听原目标语言，翻译引擎必须能输出原源语言。"""
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return bool(core.cap_can_reverse_direction(provider, mt_provider, src, dst))
    return src != dst and dst in langs_of(provider) and src in targets_of(provider, mt_provider)


def can_interp(provider: str, mt_provider: str) -> bool:
    """同传能不能真的产出译文。"""
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return bool(core.cap_can_interp(provider, mt_provider))
    if has_builtin_translation(provider):
        return True
    return bool(targets_of(provider, mt_provider))


def subtitle_policy(provider: str) -> SubtitlePolicy:
    """这个引擎的字幕策略。未知引擎按云端断句那套（最保守）。"""
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return _policy_from_dict(provider, core.cap_subtitle_policy(provider))
    cap = ASR_CAPS.get(provider)
    return cap.subtitle if cap else CLOUD_SENTENCE


def uses_direct_turn_interp(cfg: Any) -> bool:
    """Gemini 同传直通路径：1 个 ASR 回合 = 1 块（原文 + 译文），零二次切分。

    只在同传模式、Gemini 识别器且存在有效翻译器（非 passthrough）时成立。
    UI 仍维持 1 个 ASR 回合 = 1 块（不做旧式阅读分组/句块送译/双行审计配对）；
    DeepSeek 顺句解释器（保留已读译文、只译新增尾巴）在该路径上继续启用。
    """
    if cfg is None:
        return False
    from ._rust_core import extract_route_config, get_core

    core = get_core()
    if core is not None:
        return bool(core.uses_direct_turn_interp(extract_route_config(cfg, core)))
    if getattr(cfg, "mode", "") != "interp":
        return False
    asr = getattr(cfg, "asr", None)
    if getattr(asr, "provider", "") != "gemini_transcribe":
        return False
    mt = getattr(cfg, "mt", None)
    provider = (getattr(mt, "provider", "") or "").strip().lower()
    if not provider or provider == "passthrough":
        return False
    # 必须存在有效翻译器与目标语种（未知/无目标语的 provider 不算直通）。
    cap = MT_CAPS.get(provider)
    return bool(cap and cap.targets)


def uses_live_caption_units(cfg: Any) -> bool:
    """字幕条按可见句块送译，并按句块归属接收流式译文。"""
    from ._rust_core import extract_route_config, get_core

    core = get_core()
    if core is not None:
        return bool(core.uses_live_caption_units(extract_route_config(cfg, core)))
    if uses_direct_turn_interp(cfg):
        return False
    if cfg.mode != "interp" or cfg.mt.provider not in ("tencent_mt", "deepseek"):
        return False
    if cfg.asr.provider == "gemini_transcribe":
        return True
    pair = (cfg.mt.source_lang, cfg.mt.target_lang)
    if cfg.asr.provider == "google":
        return pair in (("en", "zh"), ("zh", "en"))
    if cfg.asr.provider == "qwen_cloud_asr":
        src = (cfg.mt.source_lang or cfg.azure.language or "zh").strip().lower()
        dst = (cfg.mt.target_lang or "").strip().lower()
        return (src == "zh" and dst not in ("", "zh")) or (src == "en" and dst not in ("", "en"))
    if cfg.asr.provider == "azure_mai_sdk":
        src = (cfg.mt.source_lang or cfg.azure.language or "en").strip().lower()
        dst = (cfg.mt.target_lang or "").strip().lower()
        return src == "en" and dst not in ("", "en")
    return cfg.asr.provider == "volc" and pair == ("en", "zh")


def uses_reading_first_mai_zh(cfg: Any) -> bool:
    """Azure MAI 中文同传路径：上游遵循原生话轮（仅极保守短碎片合并），下游保留草稿节流、终译优先与双窗整块防闪回。"""
    from ._rust_core import extract_route_config, get_core

    core = get_core()
    if core is not None:
        return bool(core.uses_reading_first_mai_zh(extract_route_config(cfg, core)))
    if getattr(cfg, "mode", "") != "interp" or cfg.asr.provider != "azure_mai_sdk":
        return False
    source = (cfg.azure.language or cfg.mt.source_lang or "zh").strip()
    return source == "zh" and (cfg.mt.target_lang or "").strip() not in ("", "zh")


def uses_gemini_zh_audit(cfg: Any) -> bool:
    """Gemini Transcribe Live 1 中译英路径：开启逐版本对账、块级版本保护与悬浮绘制优化。"""
    from ._rust_core import extract_route_config, get_core

    core = get_core()
    if core is not None:
        return bool(core.uses_gemini_zh_audit(extract_route_config(cfg, core)))
    if getattr(cfg, "mode", "") != "interp" or cfg.asr.provider != "gemini_transcribe":
        return False
    source = (cfg.mt.source_lang or cfg.azure.language or "zh").strip().lower()
    return source == "zh" and (cfg.mt.target_lang or "").strip().lower() not in ("", "zh")


def uses_google_zh_audit(cfg: Any) -> bool:
    """Google Cloud Speech 中译英（句块云端同传）路径：开启逐版本对账、块级版本保护与悬浮绘制优化。"""
    from ._rust_core import extract_route_config, get_core

    core = get_core()
    if core is not None:
        return bool(core.uses_google_zh_audit(extract_route_config(cfg, core)))
    if not uses_live_caption_units(cfg) or cfg.asr.provider != "google":
        return False
    source = (cfg.mt.source_lang or cfg.google.language or "zh").strip().lower()
    return source == "zh" and (cfg.mt.target_lang or "").strip().lower() not in ("", "zh")


def uses_qwen_zh_audit(cfg: Any) -> bool:
    """千问 3.1 流式识别中译英（句块云端同传）路径：开启逐版本对账、块级版本保护与悬浮绘制优化。"""
    from ._rust_core import extract_route_config, get_core

    core = get_core()
    if core is not None:
        return bool(core.uses_qwen_zh_audit(extract_route_config(cfg, core)))
    if not uses_live_caption_units(cfg) or cfg.asr.provider != "qwen_cloud_asr":
        return False
    source = (cfg.mt.source_lang or cfg.azure.language or "zh").strip().lower()
    return source == "zh" and (cfg.mt.target_lang or "").strip().lower() not in ("", "zh")


def uses_caption_zh_audit(cfg: Any) -> bool:
    """句块送译中文中译英审计与绘制优化路径（Gemini / Google / Qwen 3.1）。"""
    from ._rust_core import extract_route_config, get_core

    core = get_core()
    if core is not None:
        return bool(core.uses_caption_zh_audit(extract_route_config(cfg, core)))
    return uses_gemini_zh_audit(cfg) or uses_google_zh_audit(cfg) or uses_qwen_zh_audit(cfg)


def uses_caption_en_audit(cfg: Any) -> bool:
    """句块送译英文英译中审计与绘制优化路径（Gemini / Azure MAI / Qwen 3.1 / Google）。"""
    from ._rust_core import extract_route_config, get_core

    core = get_core()
    if core is not None:
        return bool(core.uses_caption_en_audit(extract_route_config(cfg, core)))
    if uses_direct_turn_interp(cfg):
        return False
    if not uses_live_caption_units(cfg):
        return False
    if cfg.asr.provider not in ("gemini_transcribe", "azure_mai_sdk", "qwen_cloud_asr", "google"):
        return False
    if cfg.asr.provider == "google":
        source = (cfg.mt.source_lang or cfg.google.language or "en").strip().lower()
    else:
        source = (cfg.mt.source_lang or cfg.azure.language or "en").strip().lower()
    return source == "en" and (cfg.mt.target_lang or "").strip().lower() not in ("", "en")


def uses_spoken_reading_groups(cfg: Any) -> bool:
    """Gemini Transcribe + DeepSeek 口译模式启用双窗共享阅读分组（直通路径的 UI 分块已停用）。

    注意：直通路径仍启用 DeepSeek 顺句解释器做增量翻译；这里只控制界面是否按
    SpokenCaptions 阅读分组拆块，返回 False 不代表关闭顺句口译。
    """
    if cfg is None:
        return False
    import os
    env_enabled = os.environ.get("ECHOBRIDGE_SPOKEN_READING_GROUPS", "1").strip().lower() not in ("0", "false", "off")
    from ._rust_core import extract_route_config, get_core

    core = get_core()
    if core is not None:
        return bool(core.uses_spoken_reading_groups(extract_route_config(cfg, core), env_enabled))
    if uses_direct_turn_interp(cfg):
        return False
    if not env_enabled:
        return False
    asr = getattr(cfg, "asr", None)
    mt = getattr(cfg, "mt", None)
    ds = getattr(cfg, "deepseek", None)
    return (
        getattr(cfg, "mode", "") == "interp"
        and getattr(asr, "provider", "") == "gemini_transcribe"
        and getattr(mt, "provider", "") == "deepseek"
        and bool(getattr(ds, "interpreter", True))
    )


def engine_choices() -> list[tuple[str, str]]:
    """界面下拉：(显示文案, provider)。只列 ui=True 的。"""
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return list(core.cap_engine_choices())
    return [(c.choice_label(), c.key) for c in ASR_CAPS.values() if c.ui]


def mt_choices() -> list[tuple[str, str]]:
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return list(core.cap_mt_choices())
    return [(c.choice_label(), c.key) for c in MT_CAPS.values() if c.ui]


def streaming_providers() -> set[str]:
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return set(core.cap_streaming_providers())
    return {c.key for c in ASR_CAPS.values() if c.streaming}


# ---------------------------------------------------------------- 写回配置
def resolve(provider: str, src: str, dst: str | None = None) -> dict[str, Any]:
    """把「引擎 + 语言」翻译成各条链路真正读的配置项。

    返回的是「分节.字段 → 值」，由 apply_to() 一次性写回。这样加一家引擎只要在
    这里加一行，不会再出现「改了 panel 忘了 cli」那种漏一处的情况。
    """
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return dict(core.cap_resolve(provider, src, dst))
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
        # 阿里按项目选语种；不支持的语种保持原有的中文兜底。
        "aliyun.language": src if src in ASR_CAPS["aliyun"].langs else "zh",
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
