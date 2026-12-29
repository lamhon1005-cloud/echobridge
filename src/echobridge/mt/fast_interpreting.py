"""WP-3: fast-path interpreting state machine (pure logic, offline-testable).

This module owns the speculative dispatch timing, the streaming tail sanitiser,
the incremental (LocalAgreement-2) prefix commit and the in-place numeric
revision sync.  It performs no network I/O and keeps all state in
``FastRowState`` so every rule can be replayed deterministically in tests.

Existing helpers are reused from :mod:`echobridge.mt.interpreting`,
:mod:`echobridge.mt.numbers` and :mod:`echobridge.mt.glossary`.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import math
import re

from . import facts, numbers
from .glossary import TermHint
from ..asr.zh_boundary import word_boundaries as _zh_word_boundaries
from .interpreting import (
    _BREAK,
    _TOKEN,
    _UNSAFE,
    Boundaries,
    Spoken,
    covered,
    delta,
    english,
    fixed_translation,
    has_negative,
    includes_term,
    join,
    keys,
    missing_terms,
    negative_statement,
    unspoken_tail,
    without_echo,
)

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass
class FastRowState:
    row_id: int = 0
    seg_id: int = 0
    committed_source: str = ""      # 已落锁的源文前缀
    committed_target: str = ""      # 已落锁的译文前缀（下次 /beta prefix=True 的精确输入）
    committed_heard: str = ""       # 展示层保留的首读源文
    breaks: tuple[tuple[int, int], ...] = ()
    withheld_period: str = ""       # 草稿暂扣的句末标点
    live_tail_target: str = ""      # 当前灰字尾区
    live_tail_source: str = ""      # 产出灰字尾区所对应的完整源文
    live_tail_committed: str = ""   # 产出灰字尾区时的 committed_target 快照（一致性校验）
    prev_tail_hypothesis: str = ""  # 上一步完整译文尾巴（LocalAgreement-2）
    prev_raw_source: str = ""       # 上一包 ASR 原始文本（源文稳定前缀）
    latest_raw_source: str = ""     # 最新 ASR 原始文本
    latest_rev: int = 0
    latest_vid: int = 0
    onset_at: float = 0.0
    last_dispatch_at: float = 0.0
    last_dispatched_source: str = ""
    first_painted: bool = False
    final_received: bool = False
    sealed: bool = False
    hedged_once: bool = False
    hedged_final_once: bool = False  # 定稿独立对冲标记（不与草稿 hedged_once 混用！）
    l0_active: bool = False          # 当前屏幕上是否为本地 L0 灰字占位
    cloud_first_painted: bool = False  # 云端首次上屏标记（独立于 L0，防止 L0 废掉云端首包对冲/urgent）
    # Round 6 扩展字段（均带默认值，向后兼容；批次 3 删除 max_cloud_draft_* 否决缓存）
    withheld_cluster: str = ""         # 暂扣的完整句末标点与嵌套闭引号串
    first_partial_mono: float | None = None  # 行首真实 partial 单调时钟（永不重置）
    first_final_mono: float | None = None    # 无 partial 行的首个有效 final 单调时钟
    final_rev_mono: float | None = None      # 当前实质 final 版本的入队单调时钟
    row_first_readable_mono: float | None = None
    row_first_cloud_mono: float | None = None
    source_retracted: bool = False     # 源文撤回与已锁区发生冲突标记
    draft_reset_pending: bool = False  # 本行旧无归属预译前缀已撤，下次草稿/首次终译以普通替换清除草稿锁
    # Batch 2A：记录已确认前缀是否来自真实完整成功的请求及对应输入签名，杜绝假转正
    committed_complete: bool = False
    committed_finish_reason: str = ""
    committed_request_sig: tuple = ()


@dataclass(frozen=True)
class DispatchPlan:
    kind: str                 # "speculative" | "final" | "zero_promote"
    priority: int = 1         # final/zero_promote = 0, speculative = 1
    urgent: bool = False      # 首包 0ms 抢跑 / 首译直绘标记
    source_text: str = ""     # 本次请求要覆盖的当前整行源文
    committed_target: str = ""  # 交给 /beta prefix=True 的已锁译文前缀


@dataclass
class CommitOutcome:
    committed_target: str = ""
    committed_source: str = ""
    live_tail_target: str = ""
    committed_len: int = 0            # len(committed_target)
    should_publish: bool = False      # 已锁区是否推进/变更，需要发布
    reason: str = "none"              # "sealed"|"local_agreement"|"forced"|"none"|"negation_retry"|"terms_retry"|...
    sealed: bool = False
    retry_negative: bool = False      # 定稿否定漏译，调用方重试 1 次
    retry_terms: tuple[str, ...] = ()  # 定稿强制术语漏译，调用方重试 1 次
    withheld_period: str = ""
    reject_reason: str = ""
    retry_complete: bool = False


@dataclass(frozen=True)
class FinalValidationResult:
    """统一终译纯校验结果（不修改 FastRowState，调用方核对代号后再原子提交）。"""

    ok: bool
    action: str = "accept"  # "accept" | "retry_complete" | "retry_neg" | "retry_terms" | "reject"
    reject_reason: str = ""
    new_src: str = ""
    verified_tail: str = ""
    full_target: str = ""
    retry_terms: tuple[str, ...] = ()
    source_retracted: bool = False
    restored_punct: str = ""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

_HAN = re.compile(r"[\u3400-\u9fff]")
_DEFUSE = re.compile(r"[\W_]+", re.UNICODE)
_FILLER_KEYS = frozenset({"the", "a", "an", "um", "uh", "hmm", "er", "ah", "oh"})
_INTERJECTIONS = frozenset({"呃", "嗯", "啊", "uh", "um", "hmm", "ah", "er"})
_CUT_PUNCT = "，。！？,?!;:：；"
_ANY_PUNCT = re.compile(r"[，。！？,?!;:：；.、]")
_SENTENCE_END = "。.！？!?"
_CLOSING_QUOTES = "\"'”’）)】」』》]"
_ALL_SENT_ENDS = "。.？?！!…"
# 悬空虚词：落锁不能停在这些独立单字虚词/介词/连词后（不含“者/用/通/根/按/除/即/尽/连/关/所/则”等常见构词尾）。
_ZH_DANGLING = frozenset(
    "的了把不和在与或是向给被将就才也都"
    "很着过吗呢吧之以于从到为让使由跟及并且而但却又还更"
    "因对如虽既若没未非无只"
)
# 多字未完结连词/介词：按最长匹配优先迭代剥离，避免把“直到因为”剥残成“直”。
_ZH_DANGLING_WORDS = tuple(
    sorted(
        (
            "因为", "所以", "但是", "可是", "如果", "虽然", "而且", "并且",
            "或者", "还是", "不过", "关于", "按照", "根据", "通过", "除了",
            "即使", "即便", "尽管", "无论", "只要", "只是", "以及", "因此",
            "于是", "那么", "比如", "直到", "然而", "既然", "假如", "倘若",
            "除非", "哪怕", "不管", "不论", "以免", "以便", "为了", "由于",
            "随着", "对于",
        ),
        key=len,
        reverse=True,
    )
)
_PUNCT_ONLY_RE = re.compile(
    r"^[，。！？,?!;:：；.、…\"'”’()（）\[\]【】「」『』《》\-—–\s]+$"
)
_EN_ABBREV_END = re.compile(
    r"(?:\b(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|etc|Inc|Ltd|Corp|No|Fig|Vol|Dept|e\.g|i\.e)|(?:[A-Za-z]\.){2,})$",
    re.I,
)
_EN_DANGLING_END = re.compile(
    r"\b(?:the|a|an|and|or|but|because|cuz|until|unless|while|although|though|"
    r"if|when|which|who|whom|whose|that|to|of|for|with|in|on|at|by|from|into|about)\s*$",
    re.I,
)

# Source / target negation detection used by the commit guardrails.  The base
# helpers in interpreting.py cover curated Chinese phrases and English output;
# real streams also contain bare 不 / English "not" / "never" in the source, so
# the guard widens detection while excluding common lexicalised 不-words.
_EN_NEG = re.compile(
    r"\b(?:no|not|never|neither|nor|none|nothing|nobody|nowhere|cannot|without|"
    r"unable|impossible|unlikely|lack\w*|fail\w*|refus\w*|absen\w*|prevent\w*|"
    r"prohibit\w*|avoid\w*|unnecessary|free of|hardly|rarely|yet to)\b|n['’]t\b",
    re.I,
)
_EN_STRICT_NEG = re.compile(
    r"\b(?:no|not|never|neither|nor|none|nothing|nobody|nowhere|cannot|without|unable)\b|n['’]t\b",
    re.I,
)
_EN_TAG_QUESTION = re.compile(
    r"(?:,\s*|\s+)(?:isn['’]t|aren['’]t|wasn['’]t|weren['’]t|don['’]t|doesn['’]t|"
    r"didn['’]t|won['’]t|wouldn['’]t|can['’]t|couldn['’]t|shouldn['’]t|hasn['’]t|"
    r"haven['’]t)\s+(?:it|they|you|we|he|she|there)\s*\?\s*$",
    re.I,
)
_EN_RHETORICAL_WHY_NOT = re.compile(r"\bwhy\s+not\s*\?", re.I)
_EN_RHETORICAL_YN = re.compile(
    r"^\s*(?:isn['’]t|aren['’]t|don['’]t|doesn['’]t|won['’]t|wouldn['’]t|can['’]t|shouldn['’]t)\b.*\?\s*$",
    re.I,
)
_ZH_QUESTION_RE = re.compile(
    r"会不会|能不能|是不是|有没有|可不可以|应不应该|要不要|对不对|好不好|行不行|成不成|是否"
)
_ZH_DOUBLE_NEG_RE = re.compile(r"不得不|不能不|不是不|不是没有办法|无不|莫不")
_ZH_RHETORICAL_RE = re.compile(r"难道[^。！？!?]{0,20}(?:不|没|非)[^。！？!?]{0,16}[吗呢]?[？?]\s*$")
_ZH_BARE_NEG = re.compile(
    r"不(?!(?:同(?!意)|[断少久仅但过管论妨如光错得禁免止只单凡]|斷|僅|過|論|錯|單))|没|沒|未(?!来|來|必)|无(?!论|线|数)|無(?!論|線|數)|非(?!常)|勿|莫"
)
_ZH_BARE_NEG_SRC = re.compile(
    r"不(?!(?:同(?!意)|[断少久仅但过管论妨如光错得禁免止只单凡]|斷|僅|過|論|錯|單))|[没沒](?:有)?|未(?!来|來|必)|並?非(?!常)|并?非(?!常)|無(?:法|論?)|无(?:法)"
)
_CLAUSE_SPLIT_RE = re.compile(r"[，。！？；,.;!?]+|—{1,2}|--")
_EN_COORD_SPLIT_RE = re.compile(
    r"[,.!?;]+|\b(?:and|but|while|whereas|yet|however)\b", re.I
)
_ZH_COORD_SPLIT_RE = re.compile(
    r"[，。！？；,;!?]+|(?:但是|可是|不过|然而|而且|并且|但)"
)

# ---------------------------------------------------------------------------
# D3 Factual integrity: quantities, geo-entities, expansion & polarity helpers
# ---------------------------------------------------------------------------

_ARABIC_QTY_RE = re.compile(
    r"(?<![A-Za-z0-9_+−-])"
    r"(?:(百分之)\s*)?"
    r"([+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"(?![A-Za-z0-9_]|[.,]\d)"
    r"(?:\s*(万亿|千万|百万|十万|亿|万|千|百|%|％|‰|个百分点|百分比|"
    r"percent(?:age\s+points?)?|trillion|billion|million|thousand|hundred|(?<=\d)[kKmMbB]\b))?",
    re.I,
)

_SCALE_MULT = {
    "万亿": 1e12,
    "千万": 1e7,
    "百万": 1e6,
    "十万": 1e5,
    "亿": 1e8,
    "万": 1e4,
    "千": 1e3,
    "百": 1e2,
    "trillion": 1e12,
    "billion": 1e9,
    "million": 1e6,
    "thousand": 1e3,
    "hundred": 1e2,
    "k": 1e3,
    "m": 1e6,
    "b": 1e9,
}

_PCT_SCALES = frozenset({"%", "％", "percent", "percentage point", "percentage points", "个百分点", "百分比"})

_ZH_DIGITS = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_ZH_SMALL_UNIT = {"十": 10, "百": 100, "千": 1000}
_ZH_BIG_UNIT = {"万": 10000, "亿": 100000000}
_ZH_NUM_SPAN_RE = re.compile(
    r"(?<![0-9])(百分之)?([零〇一二两三四五六七八九十百千万亿]+(?:点[零〇一二三四五六七八九]+)?)(成)?"
)
_ZH_INDEF_YI_FOLLOW = frozenset(
    "个条种次些点位项场番切直起样般定旦致步下套份名家群批部"
    "向贯律味边面手口心眼声生世会儿阵瞬半方面段句篇幅套座栋棵"
    "片块张颗粒滴杯碗瓶盒袋箱包本册页卷支根条匹头只群双对副"
)

_EN_WORD_VALS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
    "dozen": 12, "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
    "once": 1, "twice": 2,
}
_EN_SCALE_VALS = {
    "hundred": 100,
    "thousand": 1000,
    "million": 1_000_000,
    "billion": 1_000_000_000,
    "trillion": 1_000_000_000_000,
}
_EN_NUM_WORD_RE = re.compile(
    r"(?<![A-Za-z])(?:"
    r"(?:(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[\s-]+(?:one|two|three|four|five|six|seven|eight|nine))?|"
    r"zero|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
    r"dozen|first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth|once|twice|half|quarter)"
    r"(?:(?:[\s-]+(?:and[\s-]+)?(?:hundred|thousand|million|billion|trillion)"
    r"(?:[\s-]+(?:and[\s-]+)?(?:(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)(?:[\s-]+(?:one|two|three|four|five|six|seven|eight|nine))?|"
    r"one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen))?)*)"
    r"(?:[\s-]+percent(?:age\s+points?)?)?"
    r")(?![A-Za-z])",
    re.I,
)
_VAGUE_QTY_RE = re.compile(
    r"(?:数十|几十|几百|几千|几万|数千|数万|数十万|数百万|成千上万|十多|二十多|三十多|四十多|五十多|六十多|七十多|八十多|九十多|"
    r"\b(?:dozens|hundreds|thousands|millions|billions|tens\s+of|several|a\s+few|a\s+couple)\b)",
    re.I,
)

# 通用双语主要国家/地区/城市规范表：
# 英文短缩写（US/U.S./USA/UK/U.K./EU/E.U./PRC）严格区分大小写，防止小写代词 "us" 误命中；
# 完整国名/地名与中文别名不区分大小写。未知实体不因字典缺词拒收，但已知实体交叉错换必检出。
_GEO_ENTITY_PATTERNS: tuple[tuple[str, re.Pattern[str] | None, re.Pattern[str]], ...] = (
    ("US", re.compile(r"(?<![A-Za-z])(?:U\.S\.A?\.?|USA|US)(?![A-Za-z])"), re.compile(r"\b(?:united\s+states|america|american|americans)\b|美国|美方|美股", re.I)),
    ("CHINA", re.compile(r"(?<![A-Za-z])PRC(?![A-Za-z])"), re.compile(r"\b(?:china|chinese)\b|中国|中方|中华", re.I)),
    ("UK", re.compile(r"(?<![A-Za-z])(?:U\.K\.?|UK)(?![A-Za-z])"), re.compile(r"\b(?:united\s+kingdom|britain|british|england)\b|英国|英方", re.I)),
    ("JAPAN", None, re.compile(r"\b(?:japan|japanese)\b|日本|日方", re.I)),
    ("KOREA", None, re.compile(r"\b(?:korea|korean|south\s+korea|north\s+korea)\b|韩国|朝鲜", re.I)),
    ("GERMANY", None, re.compile(r"\b(?:germany|german)\b|德国", re.I)),
    ("FRANCE", None, re.compile(r"\b(?:france|french)\b|法国", re.I)),
    ("RUSSIA", None, re.compile(r"\b(?:russia|russian)\b|俄罗斯|俄方", re.I)),
    ("INDIA", None, re.compile(r"\b(?:india|indian)\b|印度", re.I)),
    ("CANADA", None, re.compile(r"\b(?:canada|canadian)\b|加拿大", re.I)),
    ("AUSTRALIA", None, re.compile(r"\b(?:australia|australian)\b|澳大利亚|澳洲", re.I)),
    ("EUROPE", re.compile(r"(?<![A-Za-z])(?:E\.U\.?|EU)(?![A-Za-z])"), re.compile(r"\b(?:europe|european)\b|欧洲|欧盟", re.I)),
    ("PORTUGAL", None, re.compile(r"\b(?:portugal|portuguese)\b|葡萄牙", re.I)),
    ("NORWAY", None, re.compile(r"\b(?:norway|norwegian)\b|挪威", re.I)),
    ("SWEDEN", None, re.compile(r"\b(?:sweden|swedish)\b|瑞典", re.I)),
    ("SWITZERLAND", None, re.compile(r"\b(?:switzerland|swiss)\b|瑞士", re.I)),
    ("SPAIN", None, re.compile(r"\b(?:spain|spanish)\b|西班牙", re.I)),
    ("ITALY", None, re.compile(r"\b(?:italy|italian)\b|意大利", re.I)),
    ("NETHERLANDS", None, re.compile(r"\b(?:netherlands|dutch)\b|荷兰", re.I)),
    ("BRAZIL", None, re.compile(r"\b(?:brazil|brazilian)\b|巴西", re.I)),
    ("MEXICO", None, re.compile(r"\b(?:mexico|mexican)\b|墨西哥", re.I)),
    ("LISBON", None, re.compile(r"\blisbon\b|里斯本", re.I)),
    ("OSLO", None, re.compile(r"\boslo\b|奥斯陆", re.I)),
    ("MADRID", None, re.compile(r"\bmadrid\b|马德里", re.I)),
    ("BERLIN", None, re.compile(r"\bberlin\b|柏林", re.I)),
    ("ROME", None, re.compile(r"\brome\b|罗马", re.I)),
    ("VIENNA", None, re.compile(r"\bvienna\b|维也纳", re.I)),
    ("ZURICH", None, re.compile(r"\bzurich\b|苏黎世", re.I)),
    ("GENEVA", None, re.compile(r"\bgeneva\b|日内瓦", re.I)),
    ("DUBLIN", None, re.compile(r"\bdublin\b|都柏林", re.I)),
    ("STOCKHOLM", None, re.compile(r"\bstockholm\b|斯德哥尔摩", re.I)),
    ("COPENHAGEN", None, re.compile(r"\bcopenhagen\b|哥本哈根", re.I)),
    ("AMSTERDAM", None, re.compile(r"\bamsterdam\b|阿姆斯特丹", re.I)),
    ("BRUSSELS", None, re.compile(r"\bbrussels\b|布鲁塞尔", re.I)),
    ("SEOUL", None, re.compile(r"\bseoul\b|首尔", re.I)),
    ("SYDNEY", None, re.compile(r"\bsydney\b|悉尼", re.I)),
    ("TORONTO", None, re.compile(r"\btoronto\b|多伦多", re.I)),
    ("CHICAGO", None, re.compile(r"\bchicago\b|芝加哥", re.I)),
    ("BOSTON", None, re.compile(r"\bboston\b|波士顿", re.I)),
    ("SANFRANCISCO", None, re.compile(r"\bsan\s+francisco\b|旧金山", re.I)),
    ("MOSCOW", None, re.compile(r"\bmoscow\b|莫斯科", re.I)),
    ("DUBAI", None, re.compile(r"\bdubai\b|迪拜", re.I)),
    ("SHENZHEN", None, re.compile(r"\bshenzhen\b|深圳", re.I)),
    ("BEIJING", None, re.compile(r"\b(?:beijing|peking)\b|北京", re.I)),
    ("SHANGHAI", None, re.compile(r"\bshanghai\b|上海", re.I)),
    ("GUANGZHOU", None, re.compile(r"\b(?:guangzhou|canton)\b|广州", re.I)),
    ("HONGKONG", None, re.compile(r"\bhong\s*kong\b|香港", re.I)),
    ("TAIWAN", None, re.compile(r"\btaiwan\b|台湾", re.I)),
    ("NEWYORK", None, re.compile(r"\bnew\s+york\b|纽约", re.I)),
    ("LONDON", None, re.compile(r"\blondon\b|伦敦", re.I)),
    ("TOKYO", None, re.compile(r"\btokyo\b|东京", re.I)),
    ("PARIS", None, re.compile(r"\bparis\b|巴黎", re.I)),
    ("SINGAPORE", None, re.compile(r"\bsingapore\b|新加坡", re.I)),
    ("SILICONVALLEY", None, re.compile(r"\bsilicon\s+valley\b|硅谷", re.I)),
    ("WALLSTREET", None, re.compile(r"\bwall\s+street\b|华尔街", re.I)),
)

_CURRENCY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("USD", re.compile(r"(?:\b(?:u\.?s\.?\s*)?dollars?\b|\busd\b|(?<!\w)US\$|\$|美元|美金)", re.I)),
    ("CNY", re.compile(r"(?:\b(?:rmb|cny|yuan)\b|¥|人民币|元人民币|块人民币|(?<=[\d零〇一二两三四五六七八九十百千万亿])元(?!素|件|旦|年|首|老|气|宵|勋|帅))", re.I)),
    ("EUR", re.compile(r"(?:\b(?:euros?|eur)\b|€|欧元)", re.I)),
    ("GBP", re.compile(r"(?:\b(?:pounds?|gbp)\b|£|英镑)", re.I)),
    ("JPY", re.compile(r"(?:\b(?:yen|jpy)\b|日元)", re.I)),
    ("HKD", re.compile(r"(?:\bhkd\b|港元|港币)", re.I)),
)


def _defuse(text: str) -> str:
    """Drop punctuation and whitespace so only a punctuation change compares equal."""
    return _DEFUSE.sub("", text or "").casefold()


def _lcp_len(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def _han_count(text: str) -> int:
    return len(_HAN.findall(text or ""))


def _en_words(text: str) -> list[str]:
    return [k for k in keys(text or "") if k[:1].isascii() and k[:1].isalpha()]


def _en_word_count(text: str) -> int:
    return len(_en_words(text))


def _digit_literals(text: str) -> list[str]:
    return re.findall(r"\d+(?:[.,]\d+)?", text or "")


def source_negative(text: str) -> bool:
    return facts.text_has_negation(text, is_target=False)


_source_negative = source_negative


def _is_rhetorical_question(text: str) -> bool:
    return facts.is_rhetorical_question(text)


def _clause_neg_count(text: str, *, is_target: bool = False) -> tuple[int, int]:
    """返回 (总分句数, 含否定分句数)。"""
    snap = facts.extract_snapshot(text, for_target=is_target)
    if not snap.clauses:
        return 0, 0
    neg_n = sum(1 for c in snap.clauses if c.is_negative)
    return len(snap.clauses), neg_n


def _has_unmet_negation(
    committed_source: str,
    raw_source: str,
    new_src: str,
    committed_target: str,
    tail_target: str,
    full_target: str,
) -> bool:
    """检查整体极性、分句否定移位与第二分句新否定。"""
    err = facts.check_negation_alignment(
        raw_source,
        full_target,
        committed_source=committed_source,
        new_src=new_src,
        tail_target=tail_target,
        is_final=True,
    )
    return err in ("missing_negation", "negation_scope_mismatch")


def punct_equivalent(a: str, b: str) -> bool:
    """两段源文仅在标点、空白或大小写上有差异，且数字、否定极性与实体一致。"""
    if not a or not b:
        return False
    if _defuse(a) != _defuse(b):
        return False
    if _digit_literals(a) != _digit_literals(b):
        return False
    if source_negative(a) != source_negative(b):
        return False
    return extract_geo_entities(a) == extract_geo_entities(b)


def _has_unsourced_negation(raw_source: str, full_target: str) -> bool:
    """双向否定校验的另一侧：源文肯定时，译文不得凭空新增语法否定。"""
    err = facts.check_negation_alignment(raw_source, full_target, is_final=False)
    return err == "unsourced_negation"


def _target_has_negative(text: str) -> bool:
    return facts.text_has_negation(text, is_target=True)


def _is_zh_target(text: str) -> bool:
    return bool(_HAN.search(text or ""))


def _is_substantive_delta(text: str) -> bool:
    """真实未译源区间是否包含至少一个实义词、汉字、数字或否定（覆盖单词/短答如 doctors）。"""
    ks = keys(text or "")
    return any(k not in _INTERJECTIONS for k in ks)


def _parse_zh_number(raw: str) -> float | None:
    """将常见中文数词（如 三十七万、两千五百、十、五点二）解析为数值。"""
    if not raw:
        return None
    int_part, _, frac_part = raw.partition("点")
    total = 0.0
    section = 0.0
    num = 0
    seen_digit = False
    for ch in int_part:
        if ch in _ZH_DIGITS:
            num = _ZH_DIGITS[ch]
            seen_digit = True
        elif ch in _ZH_SMALL_UNIT:
            unit = _ZH_SMALL_UNIT[ch]
            if not seen_digit and ch == "十":
                num = 1
            section += num * unit
            num = 0
            seen_digit = False
        elif ch in _ZH_BIG_UNIT:
            unit = _ZH_BIG_UNIT[ch]
            section = (section + num) if (section or seen_digit) else 1.0
            total += section * unit
            section = 0.0
            num = 0
            seen_digit = False
        else:
            return None
    val = total + section + num
    if frac_part:
        frac = 0.0
        place = 0.1
        for ch in frac_part:
            if ch not in _ZH_DIGITS:
                return None
            frac += _ZH_DIGITS[ch] * place
            place *= 0.1
        val += frac
    return val


def _parse_en_number_phrase(phrase: str) -> tuple[float, str] | None:
    """解析英文数词短语（含 thousand/million/billion/percent/half）。"""
    tokens = [t for t in re.split(r"[\s-]+", phrase.strip().lower()) if t and t != "and"]
    if not tokens:
        return None
    unit = ""
    if tokens[-1] in ("percent", "percentage") or (
        len(tokens) >= 2 and tokens[-2] == "percentage" and tokens[-1].startswith("point")
    ):
        unit = "%"
        while tokens and tokens[-1] in ("percent", "percentage", "point", "points"):
            tokens.pop()
        if not tokens:
            return None
    if tokens == ["half"]:
        return 0.5, ""
    if tokens == ["quarter"]:
        return 0.25, ""
    total = 0.0
    current = 0.0
    matched_any = False
    for tok in tokens:
        if tok in _EN_WORD_VALS:
            current += _EN_WORD_VALS[tok]
            matched_any = True
        elif tok == "hundred":
            current = (current or 1.0) * 100.0
            matched_any = True
        elif tok in _EN_SCALE_VALS:
            total += (current or 1.0) * _EN_SCALE_VALS[tok]
            current = 0.0
            matched_any = True
        else:
            return None
    if not matched_any:
        return None
    return total + current, unit


_EN_WEAK_NUM_WORDS = frozenset({
    "one", "first", "second", "third", "fourth", "fifth",
    "sixth", "seventh", "eighth", "ninth", "tenth",
    "once", "twice", "half", "quarter",
})


def extract_quantities(text: str, *, for_target: bool = False) -> list[tuple[float, str, bool]]:
    """提取等价值数量列表: ``(value, unit_family, is_explicit_arabic)``（已排除日期/时间/季度消费区间）。"""
    return facts.extract_quantities_compat(text, for_target=for_target)


def _qty_equivalent(a: tuple[float, str], b: tuple[float, str]) -> bool:
    va, ua = a
    vb, ub = b
    if ua == ub:
        return math.isclose(va, vb, rel_tol=1e-4, abs_tol=1e-6)
    # 0.5 <-> 50%, 0.25 <-> 25%
    if ua == "%" and ub == "":
        return math.isclose(va / 100.0, vb, rel_tol=1e-4, abs_tol=1e-6)
    if ub == "%" and ua == "":
        return math.isclose(vb / 100.0, va, rel_tol=1e-4, abs_tol=1e-6)
    return False


def extract_geo_entities(text: str) -> set[str]:
    """提取文本中明确出现的规范地理/国家/城市实体集合（短缩写大小写敏感）。"""
    if not text:
        return set()
    found: set[str] = set()
    for canon, abbr_pat, full_pat in _GEO_ENTITY_PATTERNS:
        if (abbr_pat is not None and abbr_pat.search(text)) or full_pat.search(text):
            found.add(canon)
    return found


def extract_currencies(text: str) -> set[str]:
    """提取文本中明确出现的币种集合（USD/CNY/EUR/GBP/JPY/HKD）。"""
    if not text:
        return set()
    found: set[str] = set()
    for code, pat in _CURRENCY_PATTERNS:
        if pat.search(text):
            found.add(code)
    return found


def _count_clauses(text: str) -> int:
    s = (text or "").strip()
    if not s:
        return 0
    parts = [p.strip() for p in _CLAUSE_SPLIT_RE.split(s) if p and _defuse(p)]
    return max(1, len(parts))


def _is_open_or_unfinished_source(raw_source: str) -> bool:
    """判断源文是否尚未说完（无句末标点、悬空连词、仅有条件从句无主句、把字无谓语）。"""
    s = (raw_source or "").strip()
    if not s:
        return True
    if not _source_ends_sentence(s):
        return True
    body = s.rstrip(_CLOSING_QUOTES).rstrip(_ALL_SENT_ENDS).rstrip()
    if _EN_DANGLING_END.search(body):
        return True
    # 中文开放思考/引导句尾（如 “后来我就想，” / “我相信”）：后文尚未说完
    if re.search(r"(?:我就想|我想|我觉得|我相信|我认为|所以就想|从那时我就想)$", body):
        return True
    # 中文条件从句（如果/假如/要是...）缺少主句连接词（就/那么/会/将/能/可以/应当/必须/那）
    if re.search(r"(?:如果|假如|要是|倘若)", body):
        after = re.split(r"(?:如果|假如|要是|倘若)", body, maxsplit=1)[1]
        if not re.search(r"(?:就|那么|将会|就会|会|将|能|能够|可以|应当|应该|必须|还要|也要|只能|才能)", after):
            return True
    # 中文“把...”悬空宾语结尾（如 “而避免呢把我们每个农夫。”）
    if re.search(r"把[\u3400-\u9fff]{1,10}$", body) and not re.search(r"把[\u3400-\u9fff]{1,6}(?:当|做|作|看|变|转|送|放|留|给|还|交|带|拿|提|推|拉|打|杀|救|治|改|换|删|加|减|乘|除|分|合|成|为|到|在|向|往)", body[-12:]):
        return True
    return False


def is_unsourced_expansion(
    raw_source: str,
    full_target: str,
    *,
    is_final: bool = False,
) -> bool:
    """检测短片段/未完结源文突然长出无源结论或异常扩写（中英双向，保护正常意译）。"""
    src = (raw_source or "").strip()
    tgt = (full_target or "").strip()
    if not src or not tgt:
        return False
    src_han = _han_count(src)
    src_en = _en_word_count(src)
    tgt_han = _han_count(tgt)
    tgt_en = _en_word_count(tgt)
    src_clauses = _count_clauses(src)
    tgt_clauses = _count_clauses(tgt)
    open_src = _is_open_or_unfinished_source(src)

    # 1) 极短英文片段（1–2 词）突然长出整句中文结论（如 "available." -> 28 汉字）
    if src_en in (1, 2) and src_han == 0 and tgt_han > 0:
        if tgt_han > max(12, src_en * 5):
            return True
        if src_en == 1 and tgt_clauses >= 2 and tgt_han >= 8:
            return True

    # 2) 极短中文片段（1–3 汉字）突然长出整句英文（如 "作。" -> 15 英文词）
    if src_han in (1, 2, 3) and src_en == 0 and tgt_en > 0:
        if tgt_en > max(8, src_han * 3):
            return True

    # 3) EN -> ZH 扩写检测
    if src_en >= 3 and src_han == 0 and tgt_han > 0:
        if open_src:
            if tgt_clauses > src_clauses and tgt_han > max(10, int(src_en * 2.8)):
                return True
            if tgt_han > max(16, int(src_en * 4.2)):
                return True
        else:
            if tgt_han > max(18, int(src_en * 4.2)):
                return True
            if tgt_clauses >= src_clauses + 2 and tgt_han > max(14, int(src_en * 3.2)):
                return True

    # 4) ZH -> EN 扩写检测（含仅有如果从句无主句的中文句，以及“后来我就想,”等开放短引导句脑补结论）
    if src_han >= 4 and src_en == 0 and tgt_en > 0:
        if open_src:
            if src_han <= 8 and tgt_clauses > src_clauses and tgt_en >= max(8, int(src_han * 1.5)):
                return True
            if tgt_clauses > src_clauses and tgt_en > max(10, int(src_han * 1.15)):
                return True
            if tgt_en > max(12, int(src_han * 2.0)):
                return True
        else:
            if tgt_en > max(14, int(src_han * 2.0)):
                return True
            if tgt_clauses >= src_clauses + 2 and tgt_en > max(12, int(src_han * 1.4)):
                return True

    return False


def check_factual_integrity(
    raw_source: str,
    full_target: str,
    *,
    terms: Sequence[TermHint] = (),
    is_final: bool = True,
    committed_target: str = "",
    src_snap: facts.FactSnapshot | None = None,
    tgt_snap: facts.FactSnapshot | None = None,
    check_negation: bool = True,
) -> str:
    """检查日期/时间/季度、结构化数量/单位/比较/绑定/方向/趋势、实体、扩写与分句极性（共享单次快照）。"""
    src = (raw_source or "").strip()
    tgt = (full_target or "").strip()
    if not src or not tgt:
        return ""

    if src_snap is None:
        src_snap = facts.extract_snapshot(src, for_target=False)
    if tgt_snap is None:
        tgt_snap = facts.extract_snapshot(tgt, for_target=True)

    # 1) 结构化事实核验（日期、季度、时间、数量/单位/比较/绑定/多重度、币种、实体、方向、趋势、分句否定移位）
    fact_err = facts.check_facts(
        src,
        tgt,
        terms=terms,
        is_final=is_final,
        committed_target=committed_target,
        src_snap=src_snap,
        tgt_snap=tgt_snap,
        check_negation=check_negation,
    )
    if fact_err:
        return fact_err

    # 2) 异常扩写/未完结片段编造结论核验
    if is_unsourced_expansion(src, tgt, is_final=is_final):
        return "unsourced_expansion"

    # 3) 双向否定新增核验（已由调用方核对过时跳过重复检查）
    if check_negation:
        neg_err = facts.check_negation_alignment(
            src, tgt, is_final=False, src_snap=src_snap, tgt_snap=tgt_snap
        )
        if neg_err == "unsourced_negation":
            return "unsourced_negation"

    return ""


def _source_ends_sentence(raw_source: str) -> bool:
    """源文是否已明确以句末标点结束（排除缩写如 Dr./U.S. 与小数 3.）。"""
    s = (raw_source or "").rstrip().rstrip(_CLOSING_QUOTES).rstrip()
    if not s or s[-1] not in _SENTENCE_END:
        return False
    if s[-1] == ".":
        if _EN_ABBREV_END.search(s) or re.search(r"\d\.$", s):
            return False
    return True


def _peel_trailing_sentence_cluster(text: str) -> tuple[str, str, str]:
    """从候选尾端剥离整串句末标点与嵌套闭引号（如 ?!、？！、."、。”、?!"、。”））。

    返回 ``(prefix, punct_only, full_cluster)``；缩写（Dr./U.S.）、小数（3.）与纯括号不剥离。
    """
    stripped = (text or "").rstrip()
    if not stripped:
        return "", "", ""
    idx = len(stripped)
    seen_punct = False
    while idx > 0:
        ch = stripped[idx - 1]
        if ch in _ALL_SENT_ENDS:
            seen_punct = True
            idx -= 1
        elif ch in _CLOSING_QUOTES:
            idx -= 1
        elif ch.isspace() and idx < len(stripped):
            idx -= 1
        else:
            break
    if not seen_punct:
        return stripped, "", ""
    # 不把前导空白吞进 full_cluster
    while idx < len(stripped) and stripped[idx].isspace():
        idx += 1
    prefix = stripped[:idx].rstrip()
    full_cluster = stripped[idx:]
    punct_only = "".join(ch for ch in full_cluster if ch in _ALL_SENT_ENDS)
    # 反例保护：英文缩写（Dr./U.S./e.g.）或数字小数点（3.）不是句末标点
    if punct_only == "." and full_cluster == ".":
        if _EN_ABBREV_END.search(stripped) or re.search(r"\d\.$", stripped):
            return stripped, "", ""
    if punct_only == "." and not prefix:
        return stripped, "", ""
    return prefix, punct_only, full_cluster


def _ends_with_sentence_cluster(text: str) -> bool:
    _, punct_only, _ = _peel_trailing_sentence_cluster(text)
    return bool(punct_only)


# ---------------------------------------------------------------------------
# 1) Dispatch decision
# ---------------------------------------------------------------------------


def should_dispatch(
    state: FastRowState,
    raw_text: str,
    now: float,
    *,
    is_final: bool,
) -> DispatchPlan | None:
    """Decide whether this ASR packet should trigger a translation request."""
    if is_final:
        tail = delta(state.committed_source, raw_text)
        if (
            tail == ""
            and state.live_tail_target == ""
            and state.committed_target
            and punct_equivalent(state.committed_source, raw_text)
        ):
            return DispatchPlan(
                kind="zero_promote",
                priority=0,
                source_text=raw_text,
                committed_target=state.committed_target,
            )
        return DispatchPlan(
            kind="final",
            priority=0,
            source_text=raw_text,
            committed_target=state.committed_target,
        )

    tail = delta(state.committed_source, raw_text)
    if tail is None:
        tail = unspoken_tail(state.committed_source, raw_text) or None
    if not tail:
        return None

    ks = keys(tail)
    if not ks or all(k in _INTERJECTIONS for k in ks):
        return None
    if state.last_dispatched_source and _defuse(raw_text) == _defuse(state.last_dispatched_source):
        return None

    # First packet: zero-wait launch.
    if not state.last_dispatched_source:
        fire = False
        if english(tail):
            fire = (
                (len(ks) >= 2 and any(k not in _FILLER_KEYS for k in ks))
                or (len(ks) == 1 and len(ks[0]) >= 4 and ks[0] not in _FILLER_KEYS
                    and tail.rstrip()[-1:] in ".?!,")
            )
        elif _is_zh_target(tail):
            fire = len(ks) >= 2
        if not fire:
            return None
        return DispatchPlan(
            kind="speculative",
            priority=1,
            urgent=True,
            source_text=raw_text,
            committed_target=state.committed_target,
        )

    # Subsequent incremental packets.
    added = delta(state.last_dispatched_source, raw_text)
    elapsed = now - state.last_dispatch_at
    if added is None:
        # ASR revised already-dispatched source: only re-send on a real change.
        if _defuse(raw_text) != _defuse(state.last_dispatched_source) and elapsed >= 0.12:
            return DispatchPlan(
                kind="speculative",
                priority=1,
                urgent=False,
                source_text=raw_text,
                committed_target=state.committed_target,
            )
        return None
    if added == "":
        return None

    if re.search(r"[，。？！,?!;:]", added) and elapsed >= 0.08:
        fire = True
    elif _en_word_count(added) >= 2 or _han_count(added) >= 2:
        fire = elapsed >= 0.08
    elif elapsed >= 0.16 and (_en_word_count(added) >= 1 or _han_count(added) >= 1):
        fire = True
    else:
        fire = False
    if not fire:
        return None
    return DispatchPlan(
        kind="speculative",
        priority=1,
        urgent=False,
        source_text=raw_text,
        committed_target=state.committed_target,
    )


def should_dispatch_l0(raw_text: str) -> bool:
    """L0 首包准入门槛：过滤单字虚词/语气词，至少达到有意义的词元才启动本地抢跑。"""
    text = (raw_text or "").strip()
    if not text or len(text) > 80:
        return False
    ks = keys(text)
    if not ks or all(k in _INTERJECTIONS for k in ks):
        return False
    if english(text):
        return (
            (len(ks) >= 2 and any(k not in _FILLER_KEYS for k in ks))
            or (len(ks) == 1 and len(ks[0]) >= 4 and ks[0] not in _FILLER_KEYS
                and text.rstrip()[-1:] in ".?!,")
        )
    if _is_zh_target(text):
        return len(ks) >= 2
    return len(ks) >= 2


# ---------------------------------------------------------------------------
# 2) Streaming tail sanitiser
# ---------------------------------------------------------------------------


def sanitize_stream_tail(
    committed_target: str,
    raw_delta: str,
    target_lang: str,
    *,
    is_stream_end: bool = False,
) -> str:
    """Clean an incremental model delta before painting it as grey draft text."""
    clean = without_echo(raw_delta or "", committed_target or "", "")
    if committed_target:
        if clean == committed_target:
            return ""
        if clean.startswith(committed_target) and len(clean) > len(committed_target):
            clean = clean[len(committed_target):].lstrip()
    if not _defuse(clean):
        return ""
    # Chinese: a single meaningful character paints immediately (no hold-back).
    # English: keep the unfinished trailing word as-is (never chop words).
    # Both languages fall through to numeric safety below.
    if target_lang not in ("zh", "en"):
        return clean
    if not is_stream_end:
        m = re.search(r"\d+$", clean)
        if m:
            clean = clean[: m.start()].rstrip()
    return clean


# ---------------------------------------------------------------------------
# 3) Prefix commit (LocalAgreement-2 + guardrails)
# ---------------------------------------------------------------------------


def _trim_english_lcp(lcp: str, full: str) -> str:
    """Never cut inside an English word: roll back to the previous space."""
    if not lcp:
        return lcp
    if re.search(r"[A-Za-z0-9'’]$", lcp):
        nxt = full[len(lcp): len(lcp) + 1]
        if nxt and re.match(r"[A-Za-z0-9'’]", nxt):
            idx = max(lcp.rfind(" "), lcp.rfind("\t"), lcp.rfind("\n"))
            if idx < 0:
                return ""
            return lcp[:idx].rstrip()
    return lcp


def _trim_chinese_lcp(lcp: str) -> str:
    """在候选未锁边界按完整连词最长匹配迭代剥离，单字判据带 ICU 词边界保护。"""
    out = (lcp or "").rstrip()
    while out:
        boundaries = _zh_word_boundaries(out)
        matched = False
        # 1) 优先按最长完整多字连词/介词剥离，每次命中立刻重新进入循环直到稳定
        for w in _ZH_DANGLING_WORDS:
            if out.endswith(w):
                start = len(out) - len(w)
                if (
                    start == 0
                    or not _HAN.match(out[start - 1])
                    or boundaries is None
                    or start in boundaries
                ):
                    out = out[:start].rstrip()
                    matched = True
                    break
        if matched:
            continue
        # 2) 单字悬空虚词：必须位于独立词边界（避免把“患者/原因/目的/行为”剥残）
        if out and out[-1] in _ZH_DANGLING:
            start = len(out) - 1
            if boundaries is not None:
                is_boundary = (
                    start == 0
                    or not _HAN.match(out[start - 1])
                    or start in boundaries
                )
            else:
                is_boundary = start == 0 or not _HAN.match(out[start - 1])
            if is_boundary:
                out = out[:start].rstrip()
                continue
        break
    return out


def _term_prefix_blocked(terms, *texts: str) -> bool:
    """True when source ends inside a multi-word/multi-character mandatory term."""
    for h in terms or ():
        if not h.mandatory:
            continue
        for name in (h.source, *h.matched):
            if not name:
                continue
            words = keys(name)
            if len(words) < 2:
                continue
            for text in texts:
                tk = keys(text or "")
                for n in range(1, len(words)):
                    if len(tk) >= n and tk[-n:] == words[:n]:
                        return True
    return False


def _guards_ok(
    lcp: str,
    new_src: str,
    stable_src: str,
    raw_source: str,
    terms,
    *,
    committed_source: str = "",
    committed_target: str = "",
) -> bool:
    # --- numeric guardrail -------------------------------------------------
    has_src_digit = bool(re.search(r"\d", new_src or ""))
    has_lcp_digit = bool(re.search(r"\d", lcp or ""))
    if has_src_digit or has_lcp_digit:
        if has_src_digit:
            more = delta(stable_src, raw_source)
            if not more or not re.search(r"[A-Za-z\u3400-\u9fff]", more):
                # No confirmed non-digit continuation: number may still be growing.
                return False
        if facts.check_facts(new_src, lcp, terms=terms, is_final=True):
            return False
    # --- negation guardrail ------------------------------------------------
    full_cand = join(committed_target, lcp)
    if _has_unmet_negation(
        committed_source, stable_src, new_src, committed_target, lcp, full_cand
    ):
        return False
    # --- mandatory glossary guardrail -------------------------------------
    if _term_prefix_blocked(terms, stable_src, new_src):
        return False
    for h in terms or ():
        if not h.mandatory:
            continue
        surfaces = [s for s in (h.source, *h.matched) if s]
        if any(includes_term(s, new_src or "") for s in surfaces):
            if not includes_term(h.target, full_cand):
                return False
    # --- anti-hallucination factual & expansion guardrail ------------------
    fact_err = check_factual_integrity(
        new_src,
        lcp,
        terms=terms,
        is_final=False,
        committed_target="",
    )
    if fact_err:
        return False
    return True


def _safe_cut(stable_src: str, raw_source: str, stable_len: int) -> bool:
    s = (stable_src or "").rstrip()
    if not s:
        return False
    if s[-1] in _CUT_PUNCT:
        return True
    if english(stable_src):
        if stable_src[-1].isspace():
            return True
        nxt = raw_source[stable_len: stable_len + 1]
        if nxt == "." and not raw_source[stable_len + 1: stable_len + 2].isalnum():
            return True
        return bool(nxt) and (nxt.isspace() or nxt in _CUT_PUNCT)
    # Chinese: a Hanzi character boundary is a safe character boundary.
    return bool(_HAN.search(s[-1]))


def _new_segment_substantial(new_src: str) -> bool:
    if not new_src:
        return False
    if _ANY_PUNCT.search(new_src):
        return True
    if _en_word_count(new_src) >= 3:
        return True
    if _han_count(new_src) >= 4:
        return True
    return False


def _source_too_long(src: str) -> bool:
    return _han_count(src) > 18 or _en_word_count(src) > 12


def _safe_left_boundary(new_src: str, cut: int) -> int:
    """将保守截断点向左回退到安全词/标点/汉字边界，绝不切在英文单词或数字中间。"""
    n = len(new_src)
    cut = max(0, min(n, cut))
    if cut <= 0 or cut >= n:
        return cut
    is_en = english(new_src)
    if is_en:
        # 若正好落在单词/数字内部，向左退到最近的空白或标点之后。
        if re.match(r"[A-Za-z0-9'’]", new_src[cut - 1]) and re.match(r"[A-Za-z0-9'’]", new_src[cut]):
            while cut > 0 and re.match(r"[A-Za-z0-9'’]", new_src[cut - 1]):
                cut -= 1
        while cut > 0 and new_src[cut - 1].isspace():
            cut -= 1
        return cut
    # 中文/混合：绝不切在连续数字或英文单词中间。
    if re.match(r"[A-Za-z0-9.,]", new_src[cut - 1]) and re.match(r"[A-Za-z0-9]", new_src[cut]):
        while cut > 0 and re.match(r"[A-Za-z0-9.,]", new_src[cut - 1]):
            cut -= 1
    while cut > 0 and new_src[cut - 1].isspace():
        cut -= 1
    return cut


def _advance_source_for_lcp(
    committed_source: str,
    prev_raw_source: str,
    stable_src: str,
    raw_source: str,
    new_src: str,
    lcp: str,
    full_tail_target: str,
    prev_tail_hypothesis: str,
    *,
    forced: bool,
) -> tuple[str, str]:
    """批次 4：严禁拿译文长度比例估算已翻完的原文字数。

    无词级对齐时，仅当本次 ``lcp`` 完整覆盖整段请求译文（无剩余未锁尾，或已稳定覆盖上一包完整
    源文且源文继续增长）时才推进到真实 ``stable_src``；绝不按 ``len(lcp) / denom`` 切分伪源文前缀。
    """
    rest = (full_tail_target or "")[len(lcp):].strip()
    all_new_src = delta(committed_source, raw_source or "")
    if all_new_src is None:
        all_new_src = unspoken_tail(committed_source, raw_source or "") or new_src

    if not forced:
        if not rest or len(rest) <= 2:
            return stable_src, new_src
        prev_clean = (prev_tail_hypothesis or "").rstrip()
        # LocalAgreement-2 完整覆盖了上一包整段译文且源文继续增长：归属明确为上一包真实 stable_src。
        if (
            prev_clean
            and len(lcp) >= len(prev_clean) - 2
            and len(all_new_src) > len(new_src)
        ):
            return stable_src, new_src

    # 无可靠词级/句级对齐时，保留整次请求来源在预览区，绝不按译文字符比例截断源文锁死跨界前缀。
    return committed_source, ""


def _committed_source_retracted(committed_source: str, raw_source: str) -> bool:
    """判断已锁源文前缀是否被 ASR 实质撤回（而非仅标点/虚词微调）。"""
    if not committed_source:
        return False
    if delta(committed_source, raw_source) is not None:
        return False
    old_ks = [k for k in keys(committed_source) if k not in _INTERJECTIONS]
    new_ks = [k for k in keys(raw_source) if k not in _INTERJECTIONS]
    if not old_ks:
        return False
    if not new_ks:
        return True
    # 若已锁前缀中的实义词在当前源文前部几乎完全消失，则属源文实质撤回
    window = new_ks[: max(len(old_ks) + 3, int(len(old_ks) * 1.5))]
    matched = sum(1 for k in old_ks if k in window)
    if matched / len(old_ks) < 0.5:
        return True
    # 已锁前缀中的关键地理实体被撤回同样视为冲突
    old_ents = extract_geo_entities(committed_source)
    if old_ents and not old_ents.issubset(extract_geo_entities(raw_source)):
        return True
    return False


def validate_final_candidate(
    state: FastRowState,
    raw_source: str,
    raw_tail: str,
    terms: Sequence[TermHint],
    *,
    target_lang: str = "zh",
    stream_complete: bool = True,
    finish_reason: str = "",
    **_ignored_legacy_kwargs,
) -> FinalValidationResult:
    """所有终译出口共用的唯一只读校验器（同文同方向单次 FactSnapshot 提取并向下复用）。

    批次 3 减法：
    - 删除 reference_draft / max_cloud_draft 最长旧草稿否决与字符比例/问句词数拒译；
    - 一次提取 src_snap 与 tgt_snap，透传给否定与事实核验，随本次调用释放；
    - 严禁修改 ``state``；``try_commit_prefix`` 直接消费本结果不再重复全文解析。
    """
    terms_list = list(terms or ())
    committed_target = state.committed_target or ""
    committed_source = state.committed_source or ""

    # 1) 响应完整性校验（以协议真实结束为准：length / 断流 / runaway 一律不可封口或晋升）
    fr = (finish_reason or "").strip().lower()
    if not stream_complete or (fr and fr not in ("stop", "end_turn", "non_stream_ok")):
        reason = f"incomplete_stream:{fr or 'truncated'}"
        return FinalValidationResult(
            ok=False,
            action="retry_complete",
            reject_reason=reason,
        )

    # 2) 源文撤回/锁前缀冲突检测与真实未译增量提取
    retracted = _committed_source_retracted(committed_source, raw_source)
    if retracted:
        return FinalValidationResult(
            ok=False,
            action="reject",
            reject_reason="locked_source_conflict",
            source_retracted=True,
        )

    d = delta(committed_source, raw_source)
    new_src = d if d is not None else (unspoken_tail(committed_source, raw_source) or raw_source)
    substantive = _is_substantive_delta(new_src)

    # 3) 清理未锁尾 & 空尾/孤标点检查（覆盖单词/数字/短答）
    raw_stripped = (raw_tail or "").strip()
    is_punct_only = bool(raw_stripped) and bool(_PUNCT_ONLY_RE.match(raw_stripped))
    cleaned_tail = sanitize_stream_tail(
        committed_target, raw_tail or "", target_lang, is_stream_end=True
    )
    if substantive:
        if not raw_stripped or is_punct_only or not cleaned_tail.strip():
            return FinalValidationResult(
                ok=False,
                action="retry_complete",
                reject_reason="punctuation_only_tail" if is_punct_only else "empty_tail",
                new_src=new_src,
            )
    else:
        if not cleaned_tail.strip() and not committed_target.strip():
            return FinalValidationResult(
                ok=False,
                action="retry_complete",
                reject_reason="empty_translation",
                new_src=new_src,
            )

    # 4) 原样保留候选数字（绝不改写）
    verified_tail = cleaned_tail

    # 若无实质增量且此前暂扣了句末标点串，源文确认结束时恰好恢复一次
    restored_punct = ""
    full_target = join(committed_target, verified_tail)
    if (
        not verified_tail.strip()
        and committed_target
        and _source_ends_sentence(raw_source)
        and (state.withheld_cluster or state.withheld_period)
        and not _ends_with_sentence_cluster(committed_target)
    ):
        restored_punct = state.withheld_cluster or state.withheld_period
        full_target = committed_target + restored_punct

    # 5) 强制术语核验（用户明确指定为强制的 [REQ] 术语；普通 [PREF] 只作提示）
    miss = missing_terms(terms_list, full_target) if terms_list else []
    if miss:
        return FinalValidationResult(
            ok=False,
            action="retry_terms",
            reject_reason="missing_mandatory_terms",
            new_src=new_src,
            verified_tail=verified_tail,
            full_target=full_target,
            retry_terms=tuple(h.target for h in miss),
        )

    # 6) 单次提取 FactSnapshot，在本次只读评估内共享（绝不跨版本缓存）
    src_snap = facts.extract_snapshot(raw_source, for_target=False)
    tgt_snap = facts.extract_snapshot(full_target, for_target=True)

    # 7) 明确命题否定极性核验（复用同一快照）
    neg_err = facts.check_negation_alignment(
        raw_source,
        full_target,
        committed_source=committed_source,
        new_src=new_src,
        tail_target=verified_tail,
        is_final=True,
        src_snap=src_snap,
        tgt_snap=tgt_snap,
    )
    if neg_err in ("missing_negation", "negation_scope_mismatch"):
        return FinalValidationResult(
            ok=False,
            action="retry_neg",
            reject_reason=neg_err,
            new_src=new_src,
            verified_tail=verified_tail,
            full_target=full_target,
        )
    if neg_err == "unsourced_negation" and not is_unsourced_expansion(
        raw_source, full_target, is_final=True
    ):
        return FinalValidationResult(
            ok=False,
            action="retry_neg",
            reject_reason="unsourced_negation",
            new_src=new_src,
            verified_tail=verified_tail,
            full_target=full_target,
        )

    # 8) 结构化事实冲突核验（复用同一快照，不重复检 negation）
    fact_err = check_factual_integrity(
        raw_source,
        full_target,
        terms=terms_list,
        is_final=True,
        committed_target=committed_target,
        src_snap=src_snap,
        tgt_snap=tgt_snap,
        check_negation=False,
    )
    if fact_err:
        return FinalValidationResult(
            ok=False,
            action="retry_complete",
            reject_reason=fact_err,
            new_src=new_src,
            verified_tail=verified_tail,
            full_target=full_target,
        )

    return FinalValidationResult(
        ok=True,
        action="accept",
        new_src=new_src,
        verified_tail=verified_tail,
        full_target=full_target,
        restored_punct=restored_punct,
    )


def try_deterministic_term_repair(
    tail_target: str,
    terms: Sequence[TermHint],
) -> tuple[str, bool]:
    """仅当未锁尾中逐字残存强制术语的源词面时做确定性替换，绝不凭空插词凑数。"""
    if not tail_target or not terms:
        return tail_target, False
    repaired = tail_target
    changed = False
    for h in terms:
        if not h.mandatory or not h.target:
            continue
        if includes_term(h.target, repaired):
            continue
        for surf in (h.source, *h.matched):
            if not surf:
                continue
            if surf.isascii():
                pat = re.compile(r"(?<![A-Za-z0-9])" + re.escape(surf) + r"(?![A-Za-z0-9])", re.I)
                new_repaired, n = pat.subn(h.target, repaired, count=1)
            else:
                if surf in repaired:
                    new_repaired = repaired.replace(surf, h.target, 1)
                    n = 1
                else:
                    new_repaired, n = repaired, 0
            if n > 0:
                repaired = new_repaired
                changed = True
                break
    return repaired, changed


def try_commit_prefix(
    state: FastRowState,
    raw_source: str,
    full_tail_target: str,
    terms: list[TermHint],
    *,
    is_final: bool,
    validated: FinalValidationResult | None = None,
) -> CommitOutcome:
    """Advance the locked prefix in place and report what changed.

    When ``is_final=True`` and ``validated`` (from ``validate_final_candidate``) is
    passed in, this function consumes that single validation decision directly without
    re-running full-text fact extraction.
    """
    terms = list(terms or ())

    # ------------------------------------------------------------------ Case A
    if is_final:
        if validated is None:
            full_target = join(state.committed_target, full_tail_target)
            if full_target.strip():
                val = validate_final_candidate(
                    state, raw_source, full_tail_target, terms, stream_complete=True
                )
            else:
                val = FinalValidationResult(ok=True, action="accept", verified_tail=full_tail_target, full_target=full_target)
        else:
            val = validated
        if not val.ok:
            return CommitOutcome(
                committed_target=state.committed_target,
                committed_source=state.committed_source,
                live_tail_target=state.live_tail_target,
                committed_len=len(state.committed_target),
                should_publish=False,
                reason="negation_retry" if val.action == "retry_neg" else ("terms_retry" if val.action == "retry_terms" else (val.reject_reason or "validation_failed")),
                sealed=state.sealed,
                retry_negative=(val.action == "retry_neg"),
                retry_terms=val.retry_terms,
                retry_complete=(val.action == "retry_complete"),
                withheld_period=state.withheld_period,
                reject_reason=val.reject_reason,
            )
        tail_use = val.verified_tail if validated is not None else full_tail_target
        restored = val.restored_punct
        if (
            not restored
            and not (tail_use or "").strip()
            and state.committed_target
            and _source_ends_sentence(raw_source)
            and (state.withheld_cluster or state.withheld_period)
            and not _ends_with_sentence_cluster(state.committed_target)
        ):
            restored = state.withheld_cluster or state.withheld_period
        state.committed_target = join(state.committed_target, tail_use) + restored
        state.committed_source = raw_source
        state.committed_heard = state.committed_heard or raw_source
        state.live_tail_target = ""
        state.live_tail_committed = ""
        state.withheld_period = ""
        state.withheld_cluster = ""
        state.sealed = True
        state.final_received = True
        state.prev_tail_hypothesis = ""
        state.prev_raw_source = raw_source
        return CommitOutcome(
            committed_target=state.committed_target,
            committed_source=state.committed_source,
            live_tail_target=state.live_tail_target,
            committed_len=len(state.committed_target),
            should_publish=True,
            reason="sealed",
            sealed=True,
            withheld_period=state.withheld_period,
        )

    # ------------------------------------------------------------------ Case B
    def fail(reason: str = "none") -> CommitOutcome:
        # Every draft packet refreshes the two agreement baselines.
        state.prev_raw_source = raw_source
        state.prev_tail_hypothesis = full_tail_target
        return CommitOutcome(
            committed_target=state.committed_target,
            committed_source=state.committed_source,
            live_tail_target=state.live_tail_target,
            committed_len=len(state.committed_target),
            should_publish=False,
            reason=reason,
            sealed=state.sealed,
            withheld_period=state.withheld_period,
        )

    # 1) Source must be stable across two packets and end on a safe cut.
    stable_len = _lcp_len(state.prev_raw_source or "", raw_source or "")
    stable_src = (raw_source or "")[:stable_len]
    if not stable_src:
        return fail()
    new_src = delta(state.committed_source, stable_src)
    if new_src is None:
        new_src = unspoken_tail(state.committed_source, stable_src) or ""
    if not new_src:
        return fail()
    if not _safe_cut(stable_src, raw_source, stable_len):
        return fail()
    if not _new_segment_substantial(new_src):
        return fail()

    # 2) LocalAgreement-2 between the last two full target tails.
    prev_hyp = state.prev_tail_hypothesis or ""
    raw_lcp = (full_tail_target or "")[: _lcp_len(full_tail_target or "", prev_hyp)]
    is_zh = _is_zh_target(full_tail_target or "")
    cand = ""
    if raw_lcp:
        cand = _trim_chinese_lcp(raw_lcp) if is_zh else _trim_english_lcp(raw_lcp, full_tail_target)
        length_ok = len(cand) >= 3 if is_zh else _en_word_count(cand) >= 2
    else:
        length_ok = False

    lcp = ""
    reason = "local_agreement"
    advance_src = stable_src
    if length_ok and cand:
        cand_adv_src, cand_new_src = _advance_source_for_lcp(
            state.committed_source,
            state.prev_raw_source or "",
            stable_src,
            raw_source,
            new_src,
            cand,
            full_tail_target,
            prev_hyp,
            forced=False,
        )
        if cand_new_src and _guards_ok(
            cand,
            cand_new_src,
            cand_adv_src,
            raw_source,
            terms,
            committed_source=state.committed_source,
            committed_target=state.committed_target,
        ):
            lcp = cand
            advance_src = cand_adv_src
    if not lcp:
        # Forced promotion when the uncommitted clause grows too long (>18 Hanzi / >12 EN words).
        forced = False
        if _source_too_long(new_src):
            m = re.search(r"[，。！？,?!]", full_tail_target or "")
            if m:
                flcp = full_tail_target[: m.end()]
                f_adv_src, f_new_src = _advance_source_for_lcp(
                    state.committed_source,
                    state.prev_raw_source or "",
                    stable_src,
                    raw_source,
                    new_src,
                    flcp,
                    full_tail_target,
                    prev_hyp,
                    forced=True,
                )
                if flcp and f_new_src and _guards_ok(
                    flcp,
                    f_new_src,
                    f_adv_src,
                    raw_source,
                    terms,
                    committed_source=state.committed_source,
                    committed_target=state.committed_target,
                ):
                    lcp = flcp
                    advance_src = f_adv_src
                    reason = "forced"
                    forced = True
        if not forced:
            return fail()

    # 4th guardrail: 源文尚未出现句末标点时，暂扣整串句末标点与嵌套闭引号
    # （如 ?!、？！、."、。”、?!"、。”）），缩写/小数/明确完整问句保留。
    period = ""
    cluster = ""
    stripped = lcp.rstrip()
    if stripped and not (_source_ends_sentence(advance_src) or _source_ends_sentence(raw_source)):
        prefix, punct_only, full_cluster = _peel_trailing_sentence_cluster(stripped)
        if full_cluster:
            period = punct_only
            cluster = full_cluster
            lcp = _trim_chinese_lcp(prefix) if is_zh else prefix.rstrip()
            if not lcp:
                return fail()

    state.committed_target = join(state.committed_target, lcp)
    rest = (full_tail_target or "")[len(lcp):]
    if cluster:
        state.withheld_period = period
        state.withheld_cluster = cluster
        rest = rest.lstrip()
        if rest.startswith(cluster):
            rest = rest[len(cluster):]
        elif period and rest.startswith(period):
            rest = rest[len(period):]
    elif _source_ends_sentence(raw_source) or _ends_with_sentence_cluster(lcp):
        state.withheld_period = ""
        state.withheld_cluster = ""
    else:
        # 继续说话产生新落锁：旧暂扣标点按新证据重算，不再残留
        state.withheld_period = ""
        state.withheld_cluster = ""
    state.live_tail_target = rest.lstrip()
    state.live_tail_committed = state.committed_target
    state.committed_source = advance_src
    state.committed_heard = state.committed_heard or advance_src
    state.prev_tail_hypothesis = state.live_tail_target
    state.prev_raw_source = raw_source
    return CommitOutcome(
        committed_target=state.committed_target,
        committed_source=state.committed_source,
        live_tail_target=state.live_tail_target,
        committed_len=len(state.committed_target),
        should_publish=True,
        reason=reason,
        sealed=state.sealed,
        withheld_period=state.withheld_period,
    )


# ---------------------------------------------------------------------------
# 4) Numeric revision sync (in place)
# ---------------------------------------------------------------------------


def sync_numbers_inplace(
    state: FastRowState, new_raw_source: str
) -> tuple[str, str] | None:
    """Deprecated no-op: spoken number revisions follow normal source revision instead of mutating targets."""
    return None
