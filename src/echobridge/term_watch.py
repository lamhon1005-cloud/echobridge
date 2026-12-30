"""专业术语 / 专有名词实时旁路识别（独立并行线程，不占主翻译链路）。

规则（见技术方案 v2.0 §6）：
- L1 本地术语表匹配在 `submit_final()` / `submit_partial()` 调用线程里同步完成，立即发 `terms` 事件；
- L2 AI 抽取放到独立后台线程池（4 并发），有界队列（满 8 丢最旧，草稿让路定稿），
  连续 3 次失败退避 30s；句中说出的稳定前缀也会按节流提前抽取，不等整句定稿；
- AI 抽取与主翻译并行发起，不等待主译文；DeepSeek 使用 `terms.ai_api_key` 独立密钥，
  不与翻译链路的 `deepseek.api_key` 共用；HTTP 连接复用 keep-alive 降低握手延迟；
- 同场（run）会话缓存记住已抽出的词条，后续句子再出现时 0ms 复提；
- `stop()` 必须立即返回，不阻塞主引擎停机收尾。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx

from .mt import glossary as _glossary
from .mt.llm import LANG_NAMES
from .subtitle import _live_sentences, ends_with_sentence, stable_prefix

_AI_WORKERS = 4
_DEEPSEEK_BASE = "https://api.deepseek.com/v1"
_DEEPSEEK_MODEL = "deepseek-flash"
_PARTIAL_AI_INTERVAL_S = 0.85
_PARTIAL_L1_INTERVAL_S = 0.25

_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_ACRONYM_RES = (
    re.compile(r"\b[A-Z]{2,}[0-9]*\b"),
    re.compile(r"\b[A-Z]+[0-9]+[A-Za-z0-9-]*\b"),
)
_PROPER_CAP_RE = re.compile(r"(?<=\s)[A-Z][a-z]+")
_CN_QUOTE_RE = re.compile(r"《[^》]+》|「[^」]+」|“[^”]+”")
_LATIN_WORD_RE = re.compile(r"[A-Za-z0-9']+")
_CJK_CHARS_RE = re.compile(r"[\u3400-\u9fff]")

_PARTIAL_TAIL_CHARS_CJK = 4
_PARTIAL_TAIL_WORDS_LATIN = 2
_DEFER_TAIL_CJK = 3
_DEFER_TAIL_LATIN = 2
_TRANSIENT_BACKOFF_STEPS = ((6, 25.0), (4, 10.0), (2, 3.0))
_AUTH_STATUS = {401, 403, 404}
_TERM_MAX_DST_CHARS = 64
_TERM_MAX_DST_CJK = 24
_TERM_MAX_SRC_CJK = 16
_TERM_MAX_SRC_WORDS = 7
_TERM_MAX_SRC_CHARS = 64

_ZH_GENERIC_STOP = frozenset({
    "门槛", "方式", "问题", "情况", "阶段", "过程", "原因", "结果", "手段", "措施",
    "概念", "方向", "身份", "样板", "意识", "障碍", "场景", "比例", "数据", "资料",
    "研究", "文章", "图片", "医院", "医生", "病人", "患者", "居民", "救护车",
    "生活方式", "抢救", "救治", "治疗", "发作", "启动", "挽救", "教育", "报道",
    "汇报", "农夫", "渔夫",
    # 常见误报短语 / 孤立残词
    "心脏的肌肉", "心肌梗", "梗死",
})

_ERROR_WORDS_RE = re.compile(
    r"\b(?:error(?!\s+(?:rate|count|level|bound|control|correction|budget|margin))"
    r"|exception|timeout|sorry|cannot|invalid|null|none)\b"
    r"|status code|http |i'm sorry",
    re.I,
)
_ZH_ERROR_WORDS = ("报错", "错误", "失败", "无法", "异常")
_SERVICE_ERROR_RE = re.compile(
    r"\b(?:api|http|internal|server|client|gateway|network|connection|request|response|service"
    r"|authentication|authorization|permission|system|unknown|unexpected|fatal|runtime|translation)\b",
    re.I,
)
_SECRET_RE = re.compile(
    r"(?i)(sk-[A-Za-z0-9_\-]{4,}|bearer\s+[A-Za-z0-9_\-\.]+|api[_-]?key[\"'\s:=]+[A-Za-z0-9_\-]+)"
)


def _safe_err_msg(exc: BaseException, limit: int = 160) -> str:
    """错误摘要脱敏截断：绝不把 API Key 或请求头写进日志。"""
    text = f"{type(exc).__name__}: {exc}"
    text = _SECRET_RE.sub("***", text)
    text = " ".join(text.split())
    return text[:limit]

_SYSTEM_PROMPT = """你是实时会议的「专业术语与专有名词」抽取与翻译引擎。用户不会预先告知会议领域，你要根据句子语义自动判断领域并提取术语。

总原则：识别要全、译名要准。适用于各行各业，**不限于医学**：金融、经济、科技/人工智能、工程/制造、能源/材料、法律/合规、教育、文化/娱乐/体育、商业/管理、政策/公共事务等领域的专业术语、专有名词、机构/人名/地名/作品名、研究项目/指南/标准、缩略词，凡是本句出现的都必须提取；不要只挑一两个，不要因为词由常见字组成、句子短、数量看起来少或不是医学话题而自我设限漏掉。没有符合条件的词条时才返回 {{"terms":[]}}。

提取范围（按开关启用）：
- term（专业术语）：各学科/行业（医学、生命科学、金融、经济、科技/互联网/人工智能、工程/制造、能源/材料、法律、教育、文化/体育、商业/管理等）的专业概念、指标、工艺、参数、模型、条款等。由常见词组成的固定专业表达同样属于术语，例如 chest pain（胸痛）、blood flow（血流）、heart attack（心脏病发作）、clinical trial（临床试验）、quantitative easing（量化宽松）、duration（久期）、convertible bond（可转债）、vector database（向量数据库）、lithography machine（光刻机）、federated learning（联邦学习）、force majeure（不可抗力）、non-compete（竞业限制）、tolerance（公差）、injection molding（注塑成型）；医学如 心肌梗死、室颤、电击、除颤、闭塞、坏死、冠状动脉、住院死亡率、心脏猝死。绝不能因为每个单词/汉字都很常见、或不属于当前最热门领域就跳过这些专业概念。
- acronym（缩略词/代号）：各行各业的字母缩写、字母数字混合代号（如 CAD、LDL、MRI、ETF、ROE、GDP、GPU、KV Cache、ISO、HIPAA、HbA1c、VX-118、GPT-5）。缩略词一律提取，并结合句子语境给出正确含义（例如心脏语境下 CAD = 冠心病/冠状动脉疾病，不是计算机辅助设计；金融语境下 ETF = 交易型开放式指数基金）。
- proper_noun（专有名词）：人名、公司/组织/机构、产品/品牌/药物商品名、指南/法规/标准/研究项目或试验名、地名、重大事件、作品/影视/音乐/赛事名等（如 鲁迅、安贞医院、北京紧急救援体系构建、心肌梗死注册研究、世界人工智能大会、巴黎协定、欧冠联赛、芯片法案、The Beatles、The Rolling Stones）。专有名词和缩略词即使只出现一次、即使句子极短也必须提取。

不要提取：
- 纯功能词、代词、介词、连词、普通形容词/副词、泛指普通名词（people、thing、problem、information、answer、way、time 等）；
- 仅作日常口语动作、没有专业含义的普通动词（如「救」「做」「想」「说」；但疾病/治疗方案/专业概念如 心脏猝死、电击、除颤、介入治疗 必须提取）；
- 没有专业含义的纯泛词（如 门槛、方式、生活方式、问题、情况、原因、结果 单独出现时）与口语描述短语（如「心脏的肌肉」）；
- 被语音识别截断的半截词或孤立残片（如「心肌梗」「梗死」）、裸数字/时间/单位、单个汉字（除非是术语的一部分）；没有真正专业术语的句子不要凑数输出。

提取原则：
1. 行业不设限：同一套标准覆盖医学、金融、科技/人工智能、工程/制造、法律、教育、文化/体育、商业/管理、公共事务等所有领域；跨行业的缩略词、专有名词和专业术语同等提取，不得因话题不是医学而漏掉。
2. 逐句扫描，尽量找全本句所有符合条件的专业术语、缩略词和专有名词，不要只挑一两个，也不要因为词简单或句子短而自我设限。
3. 最多返回 {max_terms} 个；超过时优先保留专业术语、缩略词和专有名词，按原文首次出现顺序排列。
4. 同一术语只输出一次；长术语包含短词时优先输出完整术语（如 coronary artery disease 优先于 artery）。
5. 核心术语去修饰尾缀：原文是「心肌梗死患者」时提取核心术语「心肌梗死」，不要把泛指词「患者」粘进术语导致与「心肌梗死」重复。

字段要求：
- src：必须是 source 中连续出现的原样子串，严格保留大小写、单复数、连字符和空格（原文是 plaques 就写 plaques，不要写成 plaque）。
- dst：必须输出 {dst_lang_name} 中最标准、最通用的专业名词/词典译法（如 猝死 → sudden death、闭塞 → occlusion、抢救 → resuscitation、quantitative easing → 量化宽松、duration → 久期），不得输出带句中时态或动词变形的碎片（如 died suddenly、blocked、strikes、resuscitating）。若 target 非空且使用了标准译法，优先原样摘取 target 中连续出现的译文片段；target 仅用于理解领域语境和选词参考。缩略词给通用译名（CAD → 冠心病）；无需翻译的产品/架构代号可保留原名或写「原名（类别）」。
- alt_dst（可选）：当 target 为空且该术语存在 1–2 个常见同义译名/简称时（例如 dst 为 "冠状动脉疾病" 可补充 ["冠心病"]），或主译文使用了口语化/动词化表达（如 died suddenly）时，可放入 alt_dst 供正文高亮匹配，但不要写进 dst；无常见同义写法时可省略或返回 []。
- category：只能是 "term"、"acronym"、"proper_noun" 之一。
- explain：仅当 need_explain 为 true 时，用 {explain_lang_name} 写一句不超过 22 字的语境释义；否则返回空字符串 ""。

语境与去重：
- 结合整句语义判断领域与多义词（如 plaque 在动脉语境 = 斑块，dose = 剂量，arm = 试验组），不要脱离语境直译。
- 跳过 already_matched 与 session_known 中完全相同的词条；但若 session_known 只有较短词（如「冠心病」或「心肌」），而本句出现更完整的专业复合词（如「急性冠心病」「心肌梗死」），必须提取完整复合词。同一概念在 source 中换了新写法时仍按新写法提取。
- 仅输出合法 JSON，禁止 Markdown 代码块和任何额外文字。

示例：
source: "This can cause chest pain, shortness of breath, or even a heart attack."
target: ""
输出：{{"terms":[{{"src":"chest pain","dst":"胸痛","category":"term","explain":""}},{{"src":"shortness of breath","dst":"气短","category":"term","explain":""}},{{"src":"heart attack","dst":"心脏病发作","alt_dst":["心梗","心肌梗死"],"category":"term","explain":""}}]}}

source: "中国半数心肌梗死患者在发作时不知道自己是心肌梗死，可能导致室颤甚至心脏猝死。"
target: "Half of China's myocardial infarction patients don't know they are having a heart attack, which may lead to ventricular fibrillation or even sudden cardiac death."
输出：{{"terms":[{{"src":"心肌梗死","dst":"myocardial infarction","alt_dst":["heart attack"],"category":"term","explain":""}},{{"src":"室颤","dst":"ventricular fibrillation","category":"term","explain":""}},{{"src":"心脏猝死","dst":"sudden cardiac death","category":"term","explain":""}}]}}

source: "The Federal Reserve's quantitative easing lifted the 10-year Treasury duration, while the antitrust bill targets non-compete clauses in tech."
target: "美联储的量化宽松推高了10年期美债久期，而反垄断法案针对科技行业的竞业限制条款。"
输出：{{"terms":[{{"src":"Federal Reserve","dst":"美联储","category":"proper_noun","explain":""}},{{"src":"quantitative easing","dst":"量化宽松","category":"term","explain":""}},{{"src":"10-year Treasury","dst":"10年期美国国债","category":"term","explain":""}},{{"src":"duration","dst":"久期","category":"term","explain":""}},{{"src":"antitrust bill","dst":"反垄断法案","category":"term","explain":""}},{{"src":"non-compete clauses","dst":"竞业限制条款","category":"term","explain":""}}]}}

输出格式：
{{"terms":[{{"src":"...","dst":"...","alt_dst":["..."],"category":"term","explain":""}}]}}"""

_AZURE_TRANSLATION_PROMPT = """
当前原文与译文来自 Azure 实时语音翻译。同一个回合可能包含多个句子。逐句扫描原文，检查后半段以及并列的多个完整术语。短定稿也可能是单独说出的专业概念、机构名称或产品代号。
译文可以提示领域、词义和标准写法。即使译文省略了某个术语或把它译成口语，只要原文存在明确的术语，仍须输出标准译名。使用原文里的完整连续写法作为 src，不从译文反推原文没有的词，也不补写语音识别未交付的词。
犹豫、应答、接话和日常用词本身不算术语。符合条件的词条按原文顺序输出。"""


def _azure_short_final(text: str) -> bool:
    """Azure 对同一回合给出终译时，允许完整的短术语进入现有质量门禁。"""
    if not ends_with_sentence(text):
        return False
    if _CJK_RE.search(text):
        spoken = "".join(ch for ch in text if ch.isalnum())
        return len(spoken) >= 2 and not re.fullmatch(
            r"(?:[嗯啊哦呃唔欸额是对好哈呀嗨哎的]|那么|这个|那个|然后|就是)+", spoken
        )
    words = _LATIN_WORD_RE.findall(text)
    if not words:
        return False
    phrase = " ".join(words).casefold()
    return sum(ch.isalpha() for ch in phrase) >= 4 and phrase not in {
        "okay", "yeah", "right", "well", "sure", "hello", "thank you", "that's right",
    }


class _SentenceBudget:
    """Azure 的一条 SDK 定稿可能含多句。只分配术语名额，整段仍只送一次。"""

    def __init__(self, text: str, limit: int, multi: bool):
        self.limit = limit
        self.sentences = list(_live_sentences(text)) if multi else []
        self.total = min(12, limit * max(1, len(self.sentences))) if multi else limit
        self.counts = [0] * len(self.sentences)

    def take(self, surfaces) -> bool:
        if self.total <= self.limit:
            return True
        for i, sentence in enumerate(self.sentences):
            if self.counts[i] < self.limit and any(_glossary._contains(sentence, s) for s in surfaces):
                self.counts[i] += 1
                return True
        return False


def watch_enabled(cfg: Any) -> bool:
    terms = cfg.terms
    mode = cfg.mode
    if mode == "terms":
        return True
    if mode == "interp":
        return terms.display_mode != "off"
    if mode == "asr":
        return terms.display_mode != "off" and bool(terms.enable_in_asr_mode)
    return False


def _terms_ai_key(terms: Any) -> str:
    """术语 AI 的独立密钥：只读 terms.ai_api_key / 专用环境变量，不复用翻译密钥。"""
    return str(
        getattr(terms, "ai_api_key", "") or os.environ.get("TERMS_AI_API_KEY", "") or ""
    ).strip()


def _llm_ready(cfg: Any) -> bool:
    mt = cfg.mt
    return bool(
        getattr(mt, "provider", "") == "llm"
        and str(getattr(mt, "api_key", "") or "").strip()
        and str(getattr(mt, "base_url", "") or "").strip()
        and str(getattr(mt, "model", "") or "").strip()
    )


def _deepseek_ready(cfg: Any) -> bool:
    return bool(_terms_ai_key(cfg.terms))


def ai_available(cfg: Any) -> bool:
    """术语 AI 抽取源是否已配置可用（不发起网络请求）。"""
    terms = cfg.terms
    choice = terms.ai_provider
    if choice == "auto":
        # auto 只自动选择「独立的 DeepSeek 密钥」；不静默复用翻译链路的 key。
        return _deepseek_ready(cfg)
    if choice == "deepseek":
        return _deepseek_ready(cfg)
    if choice == "llm":
        return _llm_ready(cfg)
    if choice == "custom":
        return bool(
            str(terms.ai_base_url or "").strip()
            and _terms_ai_key(terms)
            and str(terms.ai_model or "").strip()
        )
    return False


def terms_ready(cfg: Any) -> bool:
    """专业术语模式的就绪判定：按 source_mode 检查术语表 / AI 源。"""
    source = cfg.terms.source_mode
    try:
        from .config import resolved_glossary_path
        has_glossary = bool(resolved_glossary_path(cfg))
    except Exception:
        has_glossary = False
    has_ai = ai_available(cfg)
    if source == "glossary":
        return has_glossary
    if source == "ai":
        return has_ai
    return has_glossary or has_ai


def _collapse(text: str) -> str:
    return " ".join((text or "").split())


def _term_key(text: str) -> str:
    return _collapse(text).casefold()


def _lang_name(code: str) -> str:
    return LANG_NAMES.get((code or "").lower(), code or "目标语言")


def _zh_boundary_cut(raw: str, cut: int) -> int:
    """把中文截断点对齐到最近的词边界（系统 ICU 可用时），避免把复合词留在半截。"""
    try:
        from .asr.zh_boundary import word_boundaries

        bounds = word_boundaries(raw)
    except Exception:
        return cut
    if not bounds:
        return cut
    cands = [b for b in bounds if 0 < b <= cut]
    return max(cands) if cands else cut


def _partial_text(text: str, min_cjk: int = 0) -> str:
    """句中草稿：取已稳定的前缀，告别 CJK 盲切 `t[:-2]` 劈开复合术语。

    - 已收口（句末标点）直接全文；
    - 中文：优先退到句内停顿标点，否则至少保留末尾 4 个汉字作安全尾缓冲
      （有系统词典词边界时对齐到 ≤ len-4 的最近边界）；长度不足 min_cjk 返回空；
    - 拉丁语：至少保留末尾 2 个完整单词。
    """
    raw = _collapse(text)
    if len(raw) <= 2:
        return ""
    if ends_with_sentence(raw):
        return raw
    if _CJK_RE.search(raw):
        last_pause = -1
        for i, ch in enumerate(raw):
            if ch in "，、；：！？。":
                last_pause = i
        if last_pause >= 6 and len(raw) - last_pause <= 6:
            out = raw[: last_pause + 1].strip()
        else:
            cut = len(raw) - _PARTIAL_TAIL_CHARS_CJK
            if cut <= 0:
                return ""
            cut = _zh_boundary_cut(raw, cut)
            out = raw[:cut].strip()
        if min_cjk and len(_CJK_CHARS_RE.findall(out)) < int(min_cjk):
            return ""
        return out
    tokens = raw.split()
    if len(tokens) <= _PARTIAL_TAIL_WORDS_LATIN:
        return ""
    return " ".join(tokens[:-_PARTIAL_TAIL_WORDS_LATIN]).strip()


def _near_open_tail(text: str, surface: str) -> bool:
    """未封口草稿中，若词条紧贴当前文本最末尾，可能仍在向更长复合词生长，暂缓本轮发射。"""
    if ends_with_sentence(text):
        return False
    h = _collapse(text)
    s = _collapse(surface)
    if not h or not s:
        return False
    idx = h.casefold().rfind(s.casefold())
    if idx < 0:
        return False
    tail_after = h[idx + len(s):].lstrip()
    if tail_after and tail_after[0] in "，,、；;：:。.!?！？…":
        return False  # 已到标点/停顿边界，不是正在生长的词尾
    if _CJK_RE.search(s):
        return len(_CJK_CHARS_RE.findall(tail_after)) < _DEFER_TAIL_CJK
    return len(_LATIN_WORD_RE.findall(tail_after)) < _DEFER_TAIL_LATIN


def _find_surface_spans(text: str, surface: str) -> list[tuple[int, int]]:
    """返回 surface 在 _collapse(text) 中的所有合法出现区间（CJK 子串 / 拉丁词边界）。"""
    h = _collapse(text)
    s = _collapse(surface)
    if not h or not s:
        return []
    if _CJK_RE.search(s):
        pat = re.compile(re.escape(s), re.I)
    else:
        body = re.escape(s).replace(r"\ ", r"\s+")
        if re.match(r"[A-Za-z0-9]", s[0]):
            body = r"(?<![A-Za-z0-9])" + body
        if re.match(r"[A-Za-z0-9]", s[-1]):
            body = body + r"(?![A-Za-z0-9])"
        pat = re.compile(body, re.I)
    return [(m.start(), m.end()) for m in pat.finditer(h)]


def _item_spans(item: "TermItem", h: str) -> list[tuple[int, int]]:
    spans = _find_surface_spans(h, item.source)
    if not spans:
        seen: list[tuple[int, int]] = []
        for surf in item.src_surfaces or ():
            for span in _find_surface_spans(h, surf):
                if span not in seen:
                    seen.append(span)
        spans = sorted(seen)
    return spans


def _dedupe_subsumed(
    items: list["TermItem"], row_text: str
) -> tuple[list["TermItem"], list[str]]:
    """长词优先吞并被其完全覆盖的短词；返回 (保留列表, 被移除的 key 列表)。

    规则：
    1. 排序优先级：origin=='glossary' > 词长降序 > 首次出现位置升序；
    2. 维护 row_text 的字符区间占用表 occupied；
    3. 若某候选在 row_text 中的**全部**出现区间都已被已保留词覆盖，视为被吞并冗余短词移除；
       否则保留，并标记它的全部出现区间；
    4. 最终按各保留词在 row_text 中首次出现位置恢复阅读顺序。
    """
    h = _collapse(row_text)
    if not items:
        return [], []
    # 同一 key 只保留优先级最高的一条（别名会指向同一词条，避免重复）
    uniq: dict[str, TermItem] = {}
    for it in items:
        prev = uniq.get(it.key)
        if prev is None:
            uniq[it.key] = it
            continue
        prev_rank = (0 if prev.origin == "glossary" else 1, -len(_collapse(prev.source)))
        new_rank = (0 if it.origin == "glossary" else 1, -len(_collapse(it.source)))
        if new_rank < prev_rank:
            uniq[it.key] = it
    entries: list[tuple[int, TermItem, list[tuple[int, int]]]] = []
    for idx, it in enumerate(uniq.values()):
        entries.append((idx, it, _item_spans(it, h)))

    def prio(entry: tuple[int, TermItem, list[tuple[int, int]]]):
        idx, it, spans = entry
        first = spans[0][0] if spans else 10**9
        return (
            0 if it.origin == "glossary" else 1,
            -len(_collapse(it.source)),
            first,
            idx,
        )

    entries.sort(key=prio)
    occupied = [False] * len(h)
    kept: list[tuple[int, TermItem, list[tuple[int, int]]]] = []
    evicted: list[str] = []
    for idx, it, spans in entries:
        if spans and all(
            all(occupied[i] for i in range(max(0, a), min(len(occupied), b)))
            for a, b in spans
            if b > a
        ):
            evicted.append(it.key)
            continue
        for a, b in spans:
            for i in range(max(0, a), min(len(occupied), b)):
                occupied[i] = True
        kept.append((idx, it, spans))
    kept.sort(key=lambda e: (e[2][0][0] if e[2] else 10**9, e[0]))
    return [e[1] for e in kept], evicted


def _validate_term_item(
    src: str,
    dst: str,
    target_lang: str,
    category: str = "term",
    *,
    text: str = "",
) -> str | None:
    """术语质量/安全硬门禁：通过返回 None，拦截时返回原因码。"""
    src = (src or "").strip()
    dst = (dst or "").strip()
    category = category if category in ("proper_noun", "term", "acronym") else "term"
    if not src:
        return "empty_src"
    if "\n" in src or "\r" in src or "\n" in dst or "\r" in dst:
        return "bad_format"
    if not re.search(r"[A-Za-z\u3400-\u9fff]", src):
        return "bad_format"
    cjk_src = len(_CJK_CHARS_RE.findall(src))
    has_latin = bool(re.search(r"[A-Za-z]", src))
    if cjk_src:
        if cjk_src > _TERM_MAX_SRC_CJK:
            return "bad_length"
        if not has_latin and cjk_src < 2:
            return "bad_length"
    if has_latin:
        if len(_LATIN_WORD_RE.findall(src)) > _TERM_MAX_SRC_WORDS or len(src) > _TERM_MAX_SRC_CHARS:
            return "bad_length"
    if src in _ZH_GENERIC_STOP:
        return "stopword"
    if (
        cjk_src == 3
        and text
        and not ends_with_sentence(_collapse(text))
        and _collapse(text).endswith(src)
    ):
        return "fragment_tail"
    if category == "term":
        if not dst:
            return "empty_dst"
        if _term_key(dst) == _term_key(src):
            # 同语言方向（中文→中文 / 英文→英文）保留原词是正常术语输出；
            # 只有跨语言方向下 dst 原样回退 src 才是模型未翻译/空译兜底。
            lang_l = (target_lang or "").strip().lower()
            needs_translation = (
                (lang_l == "en" and cjk_src > 0)
                or (lang_l == "zh" and cjk_src == 0 and has_latin)
            )
            if needs_translation:
                return "same_as_src"
    if len(dst) > _TERM_MAX_DST_CHARS or len(_CJK_CHARS_RE.findall(dst)) > _TERM_MAX_DST_CJK:
        return "too_long"
    if any(ch in dst for ch in "{}[]") or '":' in dst:
        return "bad_format"
    # “误差”类指标的英文名可用 error 收尾。只豁免这个末词，报错信息仍须拦截。
    error_check = dst
    if (src.endswith("误差") and re.fullmatch(r"(?:[A-Za-z-]+ ){1,6}error", dst, re.I)
            and not _SERVICE_ERROR_RE.search(dst)):
        error_check = dst.rsplit(" ", 1)[0]
    if any(word in dst for word in _ZH_ERROR_WORDS) or _ERROR_WORDS_RE.search(error_check):
        return "error_text"
    lang = (target_lang or "").strip().lower()
    if lang == "en" and cjk_src:
        if not re.search(r"[A-Za-z]", dst):
            return "bad_lang"
        if category == "term" and _CJK_RE.search(dst):
            return "bad_lang"
        if category != "term" and _CJK_RE.search(dst):
            cjk_dst = len(_CJK_CHARS_RE.findall(dst))
            nonspace = len(re.sub(r"\s+", "", dst))
            if nonspace and cjk_dst / nonspace > 0.4:
                return "bad_lang"
    elif lang == "zh" and not cjk_src and has_latin:
        if category == "term" and not _CJK_RE.search(dst):
            return "bad_lang"
    return None


def _resolve_surface(text: str, src: str) -> str | None:
    """校验 AI 返回的 src 是否在原文中，返回原文里的实际写法（保留单复数/大小写）。

    先走术语表同款 `_contains`（大小写不敏感、拉丁词边界）；模型偶尔会把原文的
    复数写成单数（plaque / plaques），这里做一次保守的词形回退，命中就按原文写法
    上屏，避免术语因为一个 s 被整条丢弃。
    """
    n = _collapse(src)
    if not n:
        return None
    h = _collapse(text)
    if _glossary._contains(h, n):
        try:
            pat = re.compile(re.escape(n).replace(r"\ ", r"\s+"), re.I)
            m = pat.search(h)
            if m:
                return m.group(0)
        except re.error:
            pass
        return n
    tokens = n.split(" ")
    parts: list[str] = []
    for idx, tok in enumerate(tokens):
        esc = re.escape(tok)
        if idx == len(tokens) - 1 and re.match(r"^[A-Za-z][A-Za-z-]*$", tok):
            low = tok.lower()
            if low.endswith("y") and len(tok) > 1:
                esc = re.escape(tok[:-1]) + r"(?:y|ies)"
            elif low.endswith("f") and len(tok) > 1:
                esc = re.escape(tok[:-1]) + r"(?:f|ves)"
            elif low.endswith("is") and len(tok) > 2:
                esc = re.escape(tok[:-2]) + r"(?:is|es)"
            else:
                esc = esc + r"(?:s|es)?"
        parts.append(esc)
    body = r"\s+".join(parts)
    if re.match(r"[A-Za-z0-9]", n[0]):
        body = r"(?<![A-Za-z0-9])" + body
    if re.match(r"[A-Za-z0-9]", n[-1]):
        body = body + r"(?![A-Za-z0-9])"
    try:
        m = re.search(body, h, re.I)
    except re.error:
        return None
    return m.group(0) if m else None


@dataclass
class TermItem:
    key: str
    source: str
    target: str
    explain: str = ""
    category: str = "term"          # proper_noun | term | acronym
    origin: str = "ai"              # glossary | ai
    src_surfaces: list[str] = field(default_factory=list)
    dst_surfaces: list[str] = field(default_factory=list)
    repeated: bool = False
    provisional: bool = False  # 仅内部使用，允许同一行定稿更正临时译名。

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "source": self.source,
            "target": self.target,
            "explain": self.explain,
            "category": self.category,
            "origin": self.origin,
            "src_surfaces": list(self.src_surfaces),
            "dst_surfaces": list(self.dst_surfaces),
            "repeated": self.repeated,
        }


def _is_error_dict(it: Any) -> bool:
    return isinstance(it, dict) and any(k in it for k in ("error", "code", "status"))


def _clean_term_dicts(items: Any) -> list[dict]:
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for it in items:
        if not isinstance(it, dict) or _is_error_dict(it):
            continue
        if not (it.get("src") or it.get("source")):
            continue
        out.append(it)
    return out


def _parse_json_terms(raw: str) -> list[dict]:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    data: Any = None
    try:
        data = json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                data = json.loads(m.group(0))
            except Exception:
                data = None
        if data is None:
            # 输出被 max_tokens 截断或夹带说明文字时，抢救已经完整的单个词条对象。
            # 但必须先确认是约定的 {"terms": ...} 结构，避免把报错 JSON 片段误当词条。
            if '"terms"' not in text:
                return []
            salvaged: list[dict] = []
            for obj in re.findall(r"\{[^{}]*\}", text):
                try:
                    it = json.loads(obj)
                except Exception:
                    continue
                if not isinstance(it, dict) or _is_error_dict(it):
                    continue
                src = it.get("src", it.get("source"))
                dst = it.get("dst", it.get("target"))
                if isinstance(src, str) and src.strip() and isinstance(dst, str) and dst.strip():
                    salvaged.append(it)
            return salvaged
    if isinstance(data, dict):
        return _clean_term_dicts(data.get("terms"))
    if isinstance(data, list):
        return _clean_term_dicts(data)
    return []


class TermWatcher:
    def __init__(
        self,
        cfg: Any,
        on_terms: Callable[[int, dict, str], None],
        *,
        client_factory: Callable[..., Any] | None = None,
        clock: Callable[[], float] | None = None,
        audit_dir: Path | str | None = None,
    ) -> None:
        self.cfg = cfg
        self._on_terms = on_terms
        self._client_factory = client_factory
        self._clock = clock or time.monotonic
        self._audit_dir: Path | None = Path(audit_dir) if audit_dir else None
        self._audit_path: Path | None = None
        self._audit_lock = threading.Lock()
        self._q: deque[dict] = deque(maxlen=8)
        self._cv = threading.Condition()
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._threads: list[threading.Thread] = []
        self._run = 0
        self._active = False
        self._running = False
        self._draining = False
        self._busy_finals = 0
        self._glossary: _glossary.Glossary | None = None
        self._glossary_sig: tuple[str, str] | None = None
        self._glossary_error = ""
        self._session_cache: dict[str, TermItem] = {}
        self._row_seen: dict[int, dict[str, TermItem]] = {}
        self._row_text: dict[int, str] = {}
        self._latest_rev: dict[int, int] = {}
        self._final_len: dict[int, int] = {}
        self._final_seq: dict[int, int] = {}
        self._partial_seq: dict[int, int] = {}
        self._partial_state: dict[int, dict] = {}
        self._translations: dict[int, tuple[str, float, tuple[int, str] | None]] = {}
        # 迟到的同版 Azure 译文只能唤醒未入队的短句，或补全尚未开始的长句。
        self._azure_pending: dict[int, dict] = {}
        self._failures = 0
        self._backoff_until = 0.0
        self._last_fail_at = -1e9
        self._inflight_ai = 0
        self._coalesce_wave = False
        self._lock = threading.RLock()
        self._http_client: Any = None
        self._http_client_key: tuple[str, str, float] | None = None
        self.reload(cfg, reload_glossary=True)

    # ------------------------------------------------------------------ config
    def reload(self, cfg: Any = None, *, reload_glossary: bool = False) -> None:
        with self._lock:
            if cfg is not None:
                self.cfg = cfg
            self._active = watch_enabled(self.cfg)
            path = ""
            try:
                from .config import resolved_glossary_path
                path = resolved_glossary_path(self.cfg)
            except Exception:
                path = ""
            sig = (str(path or ""), str(self.cfg.terms.glossary_domain or ""))
            if reload_glossary or sig != self._glossary_sig:
                self._glossary_sig = sig
                self._glossary = None
                self._glossary_error = ""
                self._partial_state.clear()
                if path and self.cfg.terms.source_mode in ("glossary", "hybrid"):
                    try:
                        self._glossary = _glossary.Glossary.load(path)
                    except Exception as exc:
                        self._glossary_error = str(exc)
            # 运行中热开启/关闭 AI 抽取：没有活动线程就补起，关闭则让旧线程退出。
            if self._running:
                if self._active:
                    alive = (
                        any(t.is_alive() for t in self._threads)
                        and not self._stop_evt.is_set()
                    )
                    if not alive:
                        self._spawn_worker_locked()
                else:
                    self._stop_evt.set()
                    with self._cv:
                        self._q.clear()
                        self._cv.notify_all()

    def glossary_status(self) -> tuple[int, str]:
        with self._lock:
            if self._glossary is None:
                return 0, self._glossary_error
            return len(self._glossary.terms), ""

    # ------------------------------------------------------------------ lifecycle
    def start(self, run: int) -> None:
        with self._lock:
            self._run = run
            self._running = True
            self._draining = False
            self._session_cache.clear()
            self._row_seen.clear()
            self._row_text.clear()
            self._latest_rev.clear()
            self._final_len.clear()
            self._final_seq.clear()
            self._partial_seq.clear()
            self._partial_state.clear()
            with self._cv:
                self._q.clear()
            self._translations.clear()
            self._azure_pending.clear()
            self._failures = 0
            self._backoff_until = 0.0
            self._last_fail_at = -1e9
            self._inflight_ai = 0
            self._coalesce_wave = False
            with self._audit_lock:
                self._audit_path = None
            self._active = watch_enabled(self.cfg)
            if not self._active:
                return
            self._audit_session()
            self._spawn_worker_locked()

    # ------------------------------------------------------------------ audit
    def _audit_session(self) -> None:
        if self._audit_dir is None:
            return
        try:
            provider = self._provider() or {}
        except Exception:
            provider = {}
        terms = self.cfg.terms
        self._audit(
            "term_session",
            run=self._run,
            provider=str(getattr(terms, "ai_provider", "") or "auto"),
            model=str(provider.get("model") or getattr(terms, "ai_model", "") or ""),
            src_lang=str(getattr(self.cfg.mt, "source_lang", "") or "auto"),
            dst_lang=str(getattr(self.cfg.mt, "target_lang", "") or "auto"),
            source_mode=str(getattr(terms, "source_mode", "") or ""),
            max_terms=int(getattr(terms, "ai_max_terms_per_sentence", 8) or 8),
        )

    def _audit(self, kind: str, **fields: Any) -> None:
        """轻量 JSONL 审计：任何异常都不影响主链路，绝不写任何密钥。"""
        directory = self._audit_dir
        if directory is None:
            return
        try:
            with self._audit_lock:
                if self._audit_path is None:
                    directory.mkdir(parents=True, exist_ok=True)
                    stamp = time.strftime("%Y%m%d-%H%M%S")
                    self._audit_path = (
                        directory / f"terms-audit-{stamp}-{uuid.uuid4().hex[:8]}.jsonl"
                    )
                record = {"kind": kind, "t": round(time.perf_counter(), 6), **fields}
                with self._audit_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
        except Exception:
            pass

    def _app_log(self, msg: str) -> None:
        """向 logs/app.log 落一条脱敏摘要（同时兼容无控制台 / 控制台运行）。"""
        line = f"[terms] {time.strftime('%H:%M:%S')} {msg}"
        try:
            print(line, flush=True)
        except Exception:
            pass
        if self._audit_dir is not None:
            try:
                path = self._audit_dir / "app.log"
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except Exception:
                pass

    def _record_ai_error(
        self,
        exc: Exception,
        *,
        row_id: int = 0,
        rev: int = 0,
        provisional: bool = False,
        from_job: bool = False,
    ) -> float:
        """失败分级处理：鉴权硬错熔断本场；瞬时错误阶梯退避 + 并发失败合并计数。

        并发合并：4 个并行 worker 同批超时只算 1 次失败（首个失败置 wave，
        其余仍在该 wave 内失败的不再累加；全部在途请求结束后 wave 复位）。
        串行/单独失败每次正常计数，不受 1s 时间窗影响。
        """
        status: int | None = None
        resp = getattr(exc, "response", None)
        if resp is not None:
            try:
                raw_status = getattr(resp, "status_code", None)
                status = int(raw_status) if raw_status is not None else None
            except (TypeError, ValueError):
                status = None
        if status is None:
            raw_status = getattr(exc, "status_code", None)
            try:
                status = int(raw_status) if raw_status is not None else None
            except (TypeError, ValueError):
                status = None
        err_type = type(exc).__name__
        msg = _safe_err_msg(exc)
        now = self._clock()
        backoff_s = 0.0
        with self._lock:
            suppressed = False
            if from_job:
                self._inflight_ai = max(0, self._inflight_ai - 1)
                if self._coalesce_wave:
                    suppressed = True
                    if self._inflight_ai <= 0:
                        self._coalesce_wave = False
                elif self._inflight_ai > 0:
                    self._coalesce_wave = True
            if status in _AUTH_STATUS:
                # 鉴权/配置硬错：本场直接熔断，不再盲重试
                self._backoff_until = float("inf")
                failures = self._failures
            elif suppressed:
                failures = self._failures
            else:
                self._failures += 1
                failures = self._failures
                for threshold, delay in _TRANSIENT_BACKOFF_STEPS:
                    if failures >= threshold:
                        backoff_s = delay
                        break
                if backoff_s > 0:
                    self._backoff_until = max(self._backoff_until, now + backoff_s)
        self._audit(
            "term_call_err",
            row_id=row_id,
            rev=0 if provisional else rev,
            provisional=provisional,
            err_type=err_type,
            status_code=status,
            msg=msg,
            failures=failures,
            backoff_s=backoff_s,
        )
        if status in _AUTH_STATUS or backoff_s > 0:
            self._app_log(
                f"AI 抽取失败 status={status} type={err_type} failures={failures} "
                f"backoff={backoff_s or '-'}s msg={msg}"
            )
        return backoff_s

    def _spawn_worker_locked(self) -> None:
        """调用方持有 self._lock：起一组新的并行 worker 线程。"""
        with self._lock:
            old = self._stop_evt
            if old is not None:
                old.set()
            self._threads = [t for t in self._threads if t.is_alive()]
            with self._cv:
                self._busy_finals = 0
                self._stop_evt = threading.Event()
                self._cv.notify_all()
            evt = self._stop_evt
            new_threads: list[threading.Thread] = []
            for idx in range(max(1, _AI_WORKERS)):
                t = threading.Thread(
                    target=self._worker, args=(evt,), name=f"term-watch-{idx + 1}", daemon=True
                )
                new_threads.append(t)
            self._threads.extend(new_threads)
            self._thread = new_threads[0]
            for t in new_threads:
                t.start()

    def begin_drain(self) -> None:
        """跟随引擎排空，在识别器关闸前只接收定稿。"""
        with self._cv:
            self._draining = True
            for i in range(len(self._q) - 1, -1, -1):
                if self._q[i].get("provisional"):
                    del self._q[i]

    def stop(self, *, deadline: float | None = None) -> None:
        # 复用原有 50 ms 线程退出预算，不为慢请求另加等待。
        end = time.monotonic() + 0.05
        if deadline is not None:
            end = min(end, deadline)
        if self._draining and self._running:
            with self._cv:
                self._cv.wait_for(lambda: not self._q and not self._busy_finals,
                                  timeout=max(0.0, end - time.monotonic()))
                pending = len(self._q) + self._busy_finals
            if pending:
                self._audit("term_drain_timeout", unfinished_finals=pending)
        with self._lock:
            self._active = False
            self._running = False
            self._stop_evt.set()
            threads = list(self._threads)
            self._translations.clear()
            self._azure_pending.clear()
        with self._cv:
            self._q.clear()
            self._cv.notify_all()
        for t in threads:
            remaining = end - time.monotonic()
            if remaining <= 0:
                break
            if t.is_alive() and t is not threading.current_thread():
                t.join(timeout=remaining)
        self._threads = [t for t in threads if t.is_alive()]
        self._thread = self._threads[0] if self._threads else None
        self._close_http_client()

    def _close_http_client(self) -> None:
        with self._lock:
            client = self._http_client
            self._http_client = None
            self._http_client_key = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

    @property
    def active(self) -> bool:
        return self._active

    def invalidate(self) -> None:
        with self._lock:
            self._active = False
            self._running = False
            self._stop_evt.set()
        with self._cv:
            self._q.clear()
            self._cv.notify_all()

    # ------------------------------------------------------------------ inputs
    def _match_l1(self, text: str, *, multi: bool = False) -> tuple[list[TermItem], set[str], dict[str, list[str]]]:
        """L1 本地术语表匹配：返回条目、命中键（含别名）与别名表。"""
        items: list[TermItem] = []
        l1_keys: set[str] = set()
        l1_aliases: dict[str, list[str]] = {}
        if self.cfg.terms.source_mode not in ("glossary", "hybrid"):
            return items, l1_keys, l1_aliases
        with self._lock:
            gl = self._glossary
            domain = self.cfg.terms.glossary_domain or None
            src_lang = self.cfg.mt.source_lang or "auto"
            dst_lang = self.cfg.mt.target_lang or "auto"
            if gl is not None:
                try:
                    matched = gl.match(
                        text, src_lang=src_lang, dst_lang=dst_lang, domain=domain
                    )
                except Exception:
                    matched = []
            else:
                matched = []
        budget = _SentenceBudget(text, 8, multi and len(matched) > 8)
        for term in matched:
            if len(items) >= budget.total:
                break
            key = _term_key(term.source)
            if key in l1_keys or not budget.take(term.surfaces):
                continue
            l1_keys.add(key)
            aliases: list[str] = []
            for alias in getattr(term, "aliases", ()) or ():
                if str(alias).strip():
                    l1_keys.add(_term_key(alias))
                    aliases.append(_term_key(alias))
            if aliases:
                l1_aliases[key] = aliases
            surfaces = list(term.matched_surfaces(text)) or [term.source]
            items.append(TermItem(
                key=key,
                source=term.source,
                target=term.target,
                explain=term.note or "",
                category="term",
                origin="glossary",
                src_surfaces=surfaces,
                dst_surfaces=[x for x in (term.target, term.source) if x],
            ))
        return items, l1_keys, l1_aliases

    def _cache_hits_locked(
        self, text: str, l1_keys: set[str], skip_keys: set[str] | None = None
    ) -> list[TermItem]:
        """会话缓存：本场已经确认的词在新句命中，立即复提（0ms）。

        改为**最长非重叠匹配**：即使缓存里同时存在「心肌」「梗死」「心肌梗死」，
        新句里出现「心肌梗死」时只命中「心肌梗死」，不会再顺带吐出被包含的短词。
        调用方持锁。
        """
        skip = skip_keys or set()
        h = _collapse(text)
        if not h:
            return []
        candidates: list[tuple[TermItem, list[tuple[int, int]]]] = []
        for key, cached in self._session_cache.items():
            if key in l1_keys or key in skip:
                continue
            spans = _find_surface_spans(h, cached.source)
            if not spans:
                continue
            candidates.append((cached, spans))
        if not candidates:
            return []
        candidates.sort(
            key=lambda cs: (
                0 if cs[0].origin == "glossary" else 1,
                -len(_collapse(cs[0].source)),
                cs[1][0][0],
            )
        )
        occupied = [False] * len(h)
        hits: list[TermItem] = []
        for cached, spans in candidates:
            if all(
                all(occupied[i] for i in range(max(0, a), min(len(occupied), b)))
                for a, b in spans
                if b > a
            ):
                continue
            for a, b in spans:
                for i in range(max(0, a), min(len(occupied), b)):
                    occupied[i] = True
            hits.append(TermItem(
                key=cached.key,
                source=cached.source,
                target=cached.target,
                explain=cached.explain,
                category=cached.category,
                origin=cached.origin,
                src_surfaces=[cached.source],
                dst_surfaces=list(cached.dst_surfaces) or [x for x in (cached.target, cached.source) if x],
                repeated=True,
            ))
        return hits

    def _build_job(
        self,
        row_id: int,
        text: str,
        rev: int,
        l1_keys: set[str],
        cache_hits: list[TermItem],
        *,
        provisional: bool = False,
        seq: int = 0,
        final_seq: int = 0,
    ) -> dict:
        session_keys = sorted({c.key for c in cache_hits})
        return {
            "run": self._run,
            "row_id": row_id,
            "text": text,
            "rev": rev,
            "provisional": bool(provisional),
            "seq": int(seq),
            "final_seq": int(final_seq),
            "already_matched": sorted(l1_keys),
            "session_known": session_keys,
            "known": sorted(set(l1_keys) | set(session_keys)),
            "l1_keys": sorted(l1_keys),
            "session_keys": session_keys,
        }

    def _enqueue_job(self, job: dict) -> None:
        """入队：草稿任务按行覆盖、队列满时给同句定稿让路；定稿永远优先于草稿。"""
        provisional = bool(job.get("provisional"))
        with self._cv:
            if self._stop_evt.is_set() or (provisional and self._draining):
                return
            if provisional:
                for i in range(len(self._q) - 1, -1, -1):
                    old = self._q[i]
                    if old.get("provisional") and old.get("row_id") == job["row_id"]:
                        del self._q[i]
                        break
                maxlen = self._q.maxlen
                if maxlen is not None and len(self._q) >= maxlen:
                    return  # 队列被定稿占满时草稿直接放弃，不挤掉定稿
            else:
                for i in range(len(self._q) - 1, -1, -1):
                    old = self._q[i]
                    if old.get("row_id") == job["row_id"] and (
                        old.get("provisional") or old.get("rev", 0) < job.get("rev", 0)
                    ):
                        del self._q[i]
                if len(self._q) == self._q.maxlen:
                    # 优先丢其它行的草稿。全是定稿时保持原有有界策略。
                    for i, old in enumerate(self._q):
                        if old.get("provisional"):
                            del self._q[i]
                            break
            self._q.append(job)
            self._cv.notify()

    def _drop_provisional_jobs(self, row_id: int) -> None:
        with self._cv:
            for i in range(len(self._q) - 1, -1, -1):
                old = self._q[i]
                if old.get("provisional") and old.get("row_id") == row_id:
                    del self._q[i]

    def _reconcile_final_locked(self, row_id: int, text: str, l1_keys: set[str]) -> bool:
        """词表和别名按定稿重新匹配。AI 草稿只保留在定稿中仍有原文依据的词。"""
        seen = self._row_seen.get(row_id)
        if not seen:
            return False
        for key, item in list(seen.items()):
            if item.origin == "ai" and key not in l1_keys and _glossary._contains(text, item.source):
                spans = _find_surface_spans(text, item.source)
                if spans:
                    a, b = spans[0]
                    item.source = text[a:b]
                    item.src_surfaces = [item.source]
                    continue
            seen.pop(key)
            # 仅撤销本行写入的缓存，不删除其它行后来已确认的同名词。
            if self._session_cache.get(item.key) is item:
                self._session_cache.pop(item.key)
        return True

    def submit_final(self, row_id: int, text: str, rev: int, *, paired_target: str | None = None) -> None:
        if not self._active or not (text or "").strip():
            return
        text = text.strip()
        mode = self.cfg.mode
        if mode == "asr" and not self.cfg.terms.enable_in_asr_mode:
            return
        # 识别降级后配置仍可指向 Azure。引擎仅对实际来自 Azure 的段传入配对标记，
        # 空串代表译文未到，None 代表这段没有 Azure 配对能力。
        azure_pair = paired_target is not None and self._uses_azure_terms()
        items, l1_keys, l1_aliases = self._match_l1(text, multi=azure_pair)
        with self._lock:
            if rev < self._latest_rev.get(row_id, -1):
                return
            self._azure_pending.pop(row_id, None)
            if rev > self._latest_rev.get(row_id, -1):
                self._latest_rev[row_id] = rev
            if len(self._latest_rev) > 400:
                for k in list(self._latest_rev)[:200]:
                    self._latest_rev.pop(k, None)
                    self._azure_pending.pop(k, None)
            collapsed_len = len(_collapse(text))
            self._final_len[row_id] = max(self._final_len.get(row_id, 0), collapsed_len)
            self._final_seq[row_id] = self._final_seq.get(row_id, 0) + 1
            self._note_row_text_locked(row_id, text, replace=True)
            if len(self._final_len) > 400:
                for k in list(self._final_len)[:200]:
                    self._final_len.pop(k, None)
                    self._final_seq.pop(k, None)
            self._partial_state.pop(row_id, None)
            self._partial_seq.pop(row_id, None)
            had_items = self._reconcile_final_locked(row_id, _collapse(text), l1_keys)
            seen_before = self._row_seen.get(row_id, {})
            cache_hits = self._cache_hits_locked(text, l1_keys, set(seen_before))
            all_items = items + cache_hits
            if all_items:
                seen = self._row_seen.setdefault(row_id, {})
                for item in all_items:
                    prev = seen.get(item.key)
                    if prev is None or (item.origin == "glossary" and prev.origin != "glossary"):
                        seen[item.key] = item
                    if item.origin == "glossary":
                        # 别名也登记到本行，L2 返回别名写法时同样按 L1 优先合并
                        for alias_key in l1_aliases.get(item.key, ()):
                            seen.setdefault(alias_key, item)
                    if not item.repeated:
                        self._session_cache[item.key] = item
                # 行表有界
                if len(self._row_seen) > 400:
                    for k in list(self._row_seen)[:200]:
                        self._row_seen.pop(k, None)
            # 定稿收口：统一整行全量快照（长词吞并短词后，旧短词在两端自动消失）
            snapshot, evicted = self._row_snapshot_locked(row_id)
        if snapshot or had_items:
            self._emit(row_id, rev, False, snapshot, evicted=evicted)
        # 定稿到达后，同句还没开跑的草稿任务直接作废，由定稿任务接管。
        self._drop_provisional_jobs(row_id)
        # L2 入队
        if self.cfg.terms.source_mode in ("ai", "hybrid"):
            normal = self._should_ai(text)
            if not normal and not (azure_pair and _azure_short_final(text)):
                return
            with self._lock:
                if not self._active or self._clock() < self._backoff_until:
                    return
                if rev < self._latest_rev.get(row_id, rev):
                    return
                job = self._build_job(row_id, text, rev, l1_keys, cache_hits)
                if azure_pair:
                    job["paired_target"] = paired_target.strip()
                    cached = self._translations.get(row_id)
                    if not job["paired_target"] and cached and cached[2] == (rev, text):
                        job["paired_target"] = cached[0]
                    if not job["paired_target"]:
                        self._azure_pending[row_id] = job
                        if not normal:
                            job["wait_for_pair"] = True
                            return
                self._enqueue_job(job)

    def submit_partial(self, row_id: int, text: str, *, paired_target: str | None = None) -> None:
        """句中说出的稳定前缀：L1/缓存同步出词，L2 节流提前抽取，不等整句定稿。"""
        if not self._active or self._draining or not (text or "").strip():
            return
        if self.cfg.mode == "asr" and not self.cfg.terms.enable_in_asr_mode:
            return
        stable = _partial_text(text, int(getattr(self.cfg.terms, "ai_min_chars_cjk", 0) or 0))
        if not stable:
            return
        now = self._clock()
        with self._lock:
            if len(stable) <= self._final_len.get(row_id, 0):
                return
            self._note_row_text_locked(row_id, text)
            state = self._partial_state.get(row_id)
            if state is None:
                state = {
                    "text": "",
                    "l1_text": "",
                    "l1_at": 0.0,
                    "l1_keys": set(),
                    "ai_text": "",
                    "ai_at": 0.0,
                }
                self._partial_state[row_id] = state
                if len(self._partial_state) > 400:
                    for k in list(self._partial_state)[:200]:
                        if k != row_id:
                            self._partial_state.pop(k, None)
                    state = self._partial_state[row_id]
            if state["text"] == stable:
                return
            state["text"] = stable
            run_l1 = (
                stable != state["l1_text"]
                and (
                    not state["l1_text"]
                    or now - float(state["l1_at"] or 0.0) >= _PARTIAL_L1_INTERVAL_S
                    or ends_with_sentence(stable)
                )
            )
        if run_l1:
            items, l1_keys, l1_aliases = self._match_l1(stable)
            new_items: list[TermItem] = []
            snapshot: list[TermItem] = []
            evicted: list[str] = []
            with self._lock:
                if len(stable) <= self._final_len.get(row_id, 0):
                    return
                self._note_row_text_locked(row_id, text)
                seen = self._row_seen.setdefault(row_id, {})
                upgraded: set[str] = set()
                for item in items:
                    prev = seen.get(item.key)
                    if prev is None:
                        new_items.append(item)
                    elif prev.origin != "glossary":
                        # L2 抢先返回了同名词条：L1 命中后按术语表译法升级并重发。
                        if item.key not in upgraded:
                            new_items.append(item)
                            upgraded.add(item.key)
                    seen[item.key] = item
                    if item.origin == "glossary":
                        for alias_key in l1_aliases.get(item.key, ()):
                            seen.setdefault(alias_key, item)
                    # 草稿绝不写入 _session_cache：防未确认短词毒化整场缓存
                hits = self._cache_hits_locked(stable, l1_keys, set(seen))
                for hit in hits:
                    seen.setdefault(hit.key, hit)
                    new_items.append(hit)
                if len(self._row_seen) > 400:
                    for k in list(self._row_seen)[:200]:
                        self._row_seen.pop(k, None)
                state = self._partial_state.get(row_id)
                if state is not None:
                    state["l1_text"] = stable
                    state["l1_at"] = now
                    state["l1_keys"] = set(l1_keys)
                if new_items:
                    snapshot, evicted = self._row_snapshot_locked(row_id)
            if new_items and snapshot:
                self._emit(row_id, 0, False, snapshot, evicted=evicted)
        # L2 草稿抽取
        if self.cfg.terms.source_mode not in ("ai", "hybrid"):
            return
        if not self._should_ai(stable):
            return
        with self._lock:
            if len(stable) <= self._final_len.get(row_id, 0):
                return
            state = self._partial_state.get(row_id)
            if state is None:
                return
            if now < self._backoff_until:
                return
            last_ai = str(state.get("ai_text") or "")
            if stable == last_ai:
                return
            boundary = ends_with_sentence(stable)
            if last_ai:
                if _CJK_RE.search(stable):
                    grown = len(_CJK_RE.findall(stable)) - len(_CJK_RE.findall(last_ai))
                    need = 4
                else:
                    grown = len(_LATIN_WORD_RE.findall(stable)) - len(_LATIN_WORD_RE.findall(last_ai))
                    need = 3
                if grown < (2 if boundary else need):
                    return
                if now - float(state.get("ai_at") or 0.0) < _PARTIAL_AI_INTERVAL_S:
                    return
            l1_keys = set(state.get("l1_keys") or ())
            cache_hits = self._cache_hits_locked(stable, l1_keys, set(self._row_seen.get(row_id, {})))
            self._partial_seq[row_id] = self._partial_seq.get(row_id, 0) + 1
            seq = self._partial_seq[row_id]
            if len(self._partial_seq) > 400:
                for k in list(self._partial_seq)[:200]:
                    if k != row_id:
                        self._partial_seq.pop(k, None)
            state["ai_text"] = stable
            state["ai_at"] = now
            job = self._build_job(
                row_id,
                stable,
                0,
                l1_keys,
                cache_hits,
                provisional=True,
                seq=seq,
                final_seq=self._final_seq.get(row_id, 0),
            )
            if paired_target is not None and self._uses_azure_terms():
                job["paired_target"] = paired_target.strip()
        self._enqueue_job(job)

    def submit_translation(
        self, row_id: int, text: str, *, azure_ref: tuple[int, str] | None = None
    ) -> None:
        if not self._active or not (text or "").strip():
            return
        with self._lock:
            self._translations[row_id] = (text.strip(), self._clock(), azure_ref)
            if len(self._translations) > 200:
                oldest = sorted(self._translations, key=lambda k: self._translations[k][1])[:100]
                for k in oldest:
                    self._translations.pop(k, None)
            job = self._azure_pending.get(row_id)
            if (not job or azure_ref != (job["rev"], job["text"])
                    or self._latest_rev.get(row_id) != job["rev"] or not self._uses_azure_terms()):
                return
            self._azure_pending.pop(row_id)
            job["paired_target"] = text.strip()
            if (job.get("wait_for_pair") and self.cfg.terms.source_mode in ("ai", "hybrid")
                    and self._clock() >= self._backoff_until):
                self._enqueue_job(job)

    # ------------------------------------------------------------------ helpers
    def _uses_azure_terms(self) -> bool:
        return self.cfg.mode == "interp" and self.cfg.asr.provider == "azure_translate"

    def _should_ai(self, text: str) -> bool:
        cjk = bool(_CJK_RE.search(text))
        plain = re.sub(r"[\s\W_]+", "", text, flags=re.UNICODE)
        if cjk:
            if len(plain) >= int(self.cfg.terms.ai_min_chars_cjk):
                return True
        else:
            words = re.findall(r"[A-Za-z0-9']+", text)
            if len(words) >= int(self.cfg.terms.ai_min_words_latin):
                return True
        # 短句专名豁免
        if any(r.search(text) for r in _ACRONYM_RES):
            return True
        if _PROPER_CAP_RE.search(text):
            return True
        if _CN_QUOTE_RE.search(text):
            return True
        return False

    def _provider(self) -> dict[str, Any] | None:
        terms = self.cfg.terms
        choice = terms.ai_provider
        if choice == "auto":
            choice = "deepseek"
        if choice == "deepseek":
            key = _terms_ai_key(terms)
            if not key:
                return None
            return {
                "base_url": str(terms.ai_base_url or "").strip() or _DEEPSEEK_BASE,
                "api_key": key,
                "model": str(terms.ai_model or "").strip() or _DEEPSEEK_MODEL,
                "thinking_disabled": True,
            }
        if choice == "llm":
            if not _llm_ready(self.cfg):
                return None
            return {
                "base_url": str(self.cfg.mt.base_url or "").strip(),
                "api_key": str(self.cfg.mt.api_key or "").strip(),
                "model": str(self.cfg.mt.model or "").strip(),
            }
        if choice == "custom":
            base = str(terms.ai_base_url or "").strip()
            key = _terms_ai_key(terms)
            model = str(terms.ai_model or "").strip()
            if not base or not key or not model:
                return None
            return {
                "base_url": base,
                "api_key": key,
                "model": model,
            }
        return None

    def _messages(
        self, text: str, dst_text: str, known: list[str], session_known: list[str] | None = None,
        *, max_terms: int | None = None, azure_pair: bool = False,
    ) -> list[dict]:
        terms = self.cfg.terms
        dst_lang = self.cfg.mt.target_lang or "zh"
        explain_lang = dst_lang if _lang_name(dst_lang) else "中文"
        per_sentence = int(terms.ai_max_terms_per_sentence)
        max_terms = max_terms or per_sentence
        proper = "启用" if terms.ai_extract_proper_nouns else "禁用"
        domain = "启用" if terms.ai_extract_domain_terms else "禁用"
        system = _SYSTEM_PROMPT.format(
            max_terms=max_terms,
            dst_lang_name=_lang_name(dst_lang),
            explain_lang_name=_lang_name(explain_lang),
        )
        system += f"\n\n当前开关：专有名词={proper}，专业术语/缩略词={domain}。"
        system += f"\n目标语言：{_lang_name(dst_lang)}。"
        system += f"\n需要简释：{'true' if terms.panel_show_explain else 'false'}。"
        if azure_pair:
            system += "\n" + _AZURE_TRANSLATION_PROMPT
            if max_terms > per_sentence:
                system += f"每句最多 {per_sentence} 条，整段最多 {max_terms} 条。"
        payload = {
            "source": text,
            "target": dst_text or "",
            "already_matched": known[:20],
            "session_known": (known if session_known is None else session_known)[:20],
            "max_terms": max_terms,
        }
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ]

    def _shared_client(self, provider: dict, headers: dict, timeout: float) -> Any:
        """按 (base_url, key, timeout) 复用 httpx.Client，避免每次调用重做 TCP+TLS 握手。"""
        key = (
            str(provider["base_url"]).rstrip("/"),
            str(provider["api_key"]),
            round(float(timeout), 2),
        )
        with self._lock:
            client = self._http_client
            if client is not None and self._http_client_key == key:
                return client
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
            client = httpx.Client(
                base_url=key[0],
                timeout=httpx.Timeout(timeout, connect=min(3.0, timeout)),
                headers=headers,
                limits=httpx.Limits(max_keepalive_connections=8, keepalive_expiry=30.0),
            )
            self._http_client = client
            self._http_client_key = key
            return client

    def _call_ai(self, provider: dict, messages: list[dict]) -> str:
        timeout = float(self.cfg.terms.ai_timeout_s)
        headers = {
            "Authorization": f"Bearer {provider['api_key']}",
            "Content-Type": "application/json",
        }
        try:
            max_terms = int(provider.get("max_terms", self.cfg.terms.ai_max_terms_per_sentence))
        except (TypeError, ValueError):
            max_terms = 8
        body = {
            "model": provider["model"],
            "messages": messages,
            "temperature": 0.1,
            # 输出上限随每句术语上限放大，避免词条多时 JSON 被截断导致整条解析失败。
            "max_tokens": max(600, min(1600, 120 * max_terms + 120)),
            "stream": False,
        }
        if provider.get("thinking_disabled"):
            body["thinking"] = {"type": "disabled"}
        if self._client_factory is not None:
            client = self._client_factory(timeout=timeout, headers=headers)
            try:
                base = provider["base_url"].rstrip("/")
                r = client.post(base + "/chat/completions", json=body)
                r.raise_for_status()
                data = r.json()
                return str(data["choices"][0]["message"]["content"] or "")
            finally:
                try:
                    client.close()
                except Exception:
                    pass
        client = self._shared_client(provider, headers, timeout)
        r = client.post("/chat/completions", json=body)
        r.raise_for_status()
        data = r.json()
        return str(data["choices"][0]["message"]["content"] or "")

    def _note_row_text_locked(
        self, row_id: int, text: str, *, replace: bool = False
    ) -> None:
        """记录该行原文文本，供长词吞并判断用（有界 400 行）。

        草稿取「最新最长」防止迟到短草稿回退；定稿是权威文本，直接替换
        （即使定稿被改写得更短，也以定稿写法为准）。
        """
        h = _collapse(text)
        if not h:
            return
        if replace or len(h) >= len(self._row_text.get(row_id, "")):
            self._row_text[row_id] = h
            if len(self._row_text) > 400:
                for k in list(self._row_text)[:200]:
                    self._row_text.pop(k, None)

    def _row_snapshot_locked(self, row_id: int) -> tuple[list[TermItem], list[str]]:
        """调用方持锁：跑行内长词吞并并返回整行保留词条（已从 seen 移除被吞并短词）。"""
        seen = self._row_seen.get(row_id)
        if not seen:
            return [], []
        text = self._row_text.get(row_id, "")
        kept, evicted = _dedupe_subsumed(list(seen.values()), text)
        if evicted:
            ev = set(evicted)
            for k in list(seen):
                val = seen[k]
                if getattr(val, "key", k) in ev:
                    seen.pop(k, None)
                    if self._session_cache.get(val.key) is val:
                        self._session_cache.pop(val.key)
        return kept, evicted

    def _emit(
        self,
        row_id: int,
        rev: int,
        merge: bool,
        items: list[TermItem],
        *,
        evicted: list[str] | None = None,
        run: int | None = None,
    ) -> None:
        run = self._run if run is None else run
        if not self._active or run != self._run:
            return
        self._audit(
            "term_emit",
            row_id=row_id,
            rev=int(rev or 0),
            merge=bool(merge),
            items=[
                [it.source, it.target, it.origin, bool(it.repeated)]
                for it in items
            ],
            evicted=list(evicted or []),
        )
        meta = {
            "run": run,
            "rev": int(rev or 0),
            "merge": bool(merge),
            "items": [it.to_dict() for it in items],
        }
        try:
            self._on_terms(row_id, meta, self.cfg.mode)
        except Exception:
            pass

    def _current_translation(self, row_id: int) -> str:
        """只取已经到达的主译文；不等它，AI 与翻译并行跑。"""
        with self._lock:
            item = self._translations.get(row_id)
        return item[0] if item else ""

    # ------------------------------------------------------------------ worker
    def _worker(self, stop_evt: threading.Event) -> None:
        while not stop_evt.is_set():
            with self._cv:
                while not self._q and not stop_evt.is_set():
                    self._cv.wait(timeout=0.2)
                if stop_evt.is_set():
                    return
                job = self._q.popleft()
                final = not job.get("provisional")
                if final:
                    self._busy_finals += 1
            try:
                self._process_job(job, stop_evt)
            except Exception:
                pass
            finally:
                if final:
                    with self._cv:
                        if stop_evt is self._stop_evt:
                            self._busy_finals -= 1
                            self._cv.notify_all()

    def _process_job(self, job: dict, stop_evt: threading.Event | None = None) -> None:
        if job.get("run") != self._run or not self._active:
            return
        if stop_evt is None:
            stop_evt = self._stop_evt
        text = job["text"]
        row_id = job["row_id"]
        rev = job["rev"]
        provisional = bool(job.get("provisional"))
        if stop_evt.is_set():
            return

        job_len = len(_collapse(text))
        job_final_seq = int(job.get("final_seq") or 0)

        def stale() -> bool:
            with self._lock:
                if stop_evt.is_set() or job.get("run") != self._run or not self._active:
                    return True
                if provisional:
                    # 同一句的草稿结果按「之后是否已有新定稿接管」或「已定稿文本已覆盖当前长度」判过期：
                    # 较新的草稿任务入队不作废已在路上的旧草稿；且同一 row_id 首段 final 后继续续写更长内容时，
                    # 新的续写草稿不会被首段 final 永久屏蔽。
                    return (
                        self._draining or self._final_seq.get(row_id, 0) > job_final_seq
                        or job_len <= self._final_len.get(row_id, 0)
                    )
                return rev < self._latest_rev.get(row_id, rev)

        if stale():
            return
        with self._lock:
            if self._azure_pending.get(row_id) is job:
                self._azure_pending.pop(row_id)
            dst_text = job["paired_target"] if "paired_target" in job else self._current_translation(row_id)
        provider = self._provider()
        if provider is None:
            return
        with self._lock:
            if self._clock() < self._backoff_until:
                return
        known = list(job.get("l1_keys") or job.get("already_matched") or job.get("known") or [])
        session = list(job.get("session_keys") or job.get("session_known") or [])
        with self._lock:
            cached = [k for k, it in self._session_cache.items() if _glossary._contains(text, it.source)]
            for k in cached:
                if k not in session:
                    session.append(k)
            # 本行已出现（含草稿）的词条也告知模型只作同义/去重提示，不写入全局会话缓存
            for item in self._row_seen.get(row_id, {}).values():
                if not provisional and item.provisional and item.category == "acronym":
                    # 缩略词的含义可能依赖定稿才出现的上下文。
                    continue
                if item.key not in session:
                    session.append(item.key)
        azure_pair = "paired_target" in job and self._uses_azure_terms()
        budget = _SentenceBudget(text, int(self.cfg.terms.ai_max_terms_per_sentence),
                                 not provisional and azure_pair)
        if budget.total > budget.limit:
            provider = dict(provider, max_terms=budget.total)
        messages = self._messages(text, dst_text, known, session, max_terms=budget.total,
                                  azure_pair=azure_pair)
        with self._lock:
            if stale():
                return
            self._inflight_ai += 1
        started = time.perf_counter()
        try:
            raw = self._call_ai(provider, messages)
        except Exception as exc:
            with self._lock:
                if not stop_evt.is_set() and job["run"] == self._run:
                    self._record_ai_error(
                        exc, row_id=row_id, rev=rev, provisional=provisional, from_job=True,
                    )
            return
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 1)
        with self._lock:
            if stop_evt.is_set() or job["run"] != self._run:
                return
            self._inflight_ai = max(0, self._inflight_ai - 1)
            if self._inflight_ai <= 0:
                self._coalesce_wave = False
            self._failures = 0
            self._last_fail_at = -1e9
        if stale():
            return
        parsed = _parse_json_terms(raw)
        reasons: dict[str, int] = {}
        deferred_tail = 0
        if not parsed:
            raw_text = (raw or "").strip()
            if raw_text and not (
                '"terms"' in raw_text and re.search(r"\[\s*\]", raw_text)
            ):
                reasons["parse_rejected"] = 1
            # 合法空列表代表没有新增词。已在最终原文中核对过的草稿仍需进入会话缓存。
            if provisional or reasons or not raw_text:
                self._audit(
                    "term_call_ok", row_id=row_id, rev=0 if provisional else rev,
                    provisional=provisional, elapsed_ms=elapsed_ms, in_chars=len(text),
                    raw_count=0, kept_count=0, deferred_tail=0, rejected_reasons=reasons,
                )
                return
        terms_cfg = self.cfg.terms
        dst_lang = str(getattr(self.cfg.mt, "target_lang", "") or "").strip()
        out: list[TermItem] = []
        out_keys: set[str] = set()
        snapshot: list[TermItem] = []
        evicted: list[str] = []
        changed = False
        with self._lock:
            if stale():
                return
            self._note_row_text_locked(row_id, text, replace=not provisional)
            seen_row = self._row_seen.setdefault(row_id, {})
            for raw_item in parsed:
                if len(out) >= budget.total:
                    break
                src = str(raw_item.get("src") or raw_item.get("source") or "").strip()
                if not src:
                    reasons["empty_src"] = reasons.get("empty_src", 0) + 1
                    continue
                category = str(raw_item.get("category") or "term").strip()
                if category not in ("proper_noun", "term", "acronym"):
                    category = "term"
                dst = str(raw_item.get("dst") or raw_item.get("target") or "").strip()
                if not dst and category in ("proper_noun", "acronym"):
                    dst = src
                resolved = _resolve_surface(text, src)
                if not resolved:
                    reasons["not_in_source"] = reasons.get("not_in_source", 0) + 1
                    continue
                src = resolved
                explain = str(raw_item.get("explain") or "").strip()[:24]
                key = _term_key(src)
                # L1 优先：同一 key 已由术语表命中时，保留 L1 译法
                l1_item = seen_row.get(key)
                if l1_item is not None and l1_item.origin == "glossary":
                    if not l1_item.explain and explain:
                        l1_item.explain = explain
                        changed = True
                    continue
                if l1_item is not None and (provisional or not l1_item.provisional):
                    # 已由定稿或会话缓存确认，保留原译法。
                    continue
                if not terms_cfg.ai_extract_proper_nouns and category == "proper_noun":
                    reasons["flag_off"] = reasons.get("flag_off", 0) + 1
                    continue
                if not terms_cfg.ai_extract_domain_terms and category in ("term", "acronym"):
                    reasons["flag_off"] = reasons.get("flag_off", 0) + 1
                    continue
                reason = _validate_term_item(src, dst, dst_lang, category, text=text)
                if reason:
                    reasons[reason] = reasons.get(reason, 0) + 1
                    continue
                if provisional and _near_open_tail(text, src):
                    deferred_tail += 1
                    continue
                raw_alt = raw_item.get("alt_dst")
                alt_dst: list[str] = []
                if isinstance(raw_alt, list):
                    for alt in raw_alt[:3]:
                        s = str(alt or "").strip()
                        if s and s not in alt_dst:
                            alt_dst.append(s)
                elif isinstance(raw_alt, str) and raw_alt.strip():
                    alt_dst.append(raw_alt.strip())
                dst_candidates: list[str] = []
                for cand in (dst, *alt_dst, src):
                    if cand and cand not in dst_candidates:
                        dst_candidates.append(cand)
                dst_surfaces: list[str]
                if dst_text:
                    dst_surfaces = [
                        cand for cand in dst_candidates if _glossary._contains(dst_text, cand)
                    ]
                else:
                    dst_surfaces = dst_candidates
                item = TermItem(
                    key=key,
                    source=src,
                    target=dst,
                    explain=explain,
                    category=category,
                    origin="ai",
                    src_surfaces=[src],
                    dst_surfaces=dst_surfaces,
                    repeated=False,
                    provisional=provisional,
                )
                if l1_item is not None and l1_item.to_dict() == item.to_dict():
                    continue
                if not budget.take((src,)):
                    reasons["sentence_limit"] = reasons.get("sentence_limit", 0) + 1
                    continue
                if key not in out_keys:
                    out.append(item)
                    out_keys.add(key)
                seen_row[key] = item
                # 会话缓存在整行快照吞并之后统一写入（仅定稿 + 未被吞并的词）
            if len(self._row_seen) > 400:
                for k in list(self._row_seen)[:200]:
                    self._row_seen.pop(k, None)
            snapshot, evicted = self._row_snapshot_locked(row_id)
            if not provisional:
                evicted_set = set(evicted)
                for item in snapshot:
                    if (item.origin == "ai" and not item.repeated and item.key not in evicted_set
                            and _glossary._contains(text, item.source)):
                        item.provisional = False
                        self._session_cache[item.key] = item
        self._audit(
            "term_call_ok",
            row_id=row_id,
            rev=0 if provisional else rev,
            provisional=provisional,
            elapsed_ms=elapsed_ms,
            in_chars=len(text),
            raw_count=len(parsed),
            kept_count=len(out),
            deferred_tail=deferred_tail,
            rejected_reasons=reasons,
        )
        if (
            snapshot
            and (out or evicted or changed)
            and not stop_evt.is_set()
            and job.get("run") == self._run
            and self._active
        ):
            self._emit(row_id, 0 if provisional else rev, False, snapshot, evicted=evicted, run=job["run"])


def probe_ai(cfg, text: str = "We discussed the Transformer KV Cache latency.") -> list[dict]:
    """设置页「测试术语抽取」用：同步调一次 AI 并返回解析后的原始条目。"""
    watcher = TermWatcher(cfg, lambda *_: None)
    try:
        provider = watcher._provider()
        if provider is None:
            raise RuntimeError("AI 术语抽取未配置（请填写独立的 AI 密钥/地址/模型）")
        raw = watcher._call_ai(provider, watcher._messages(text, "", []))
        items = _parse_json_terms(raw)
        if isinstance(items, dict):
            items = items.get("terms") or []
        return items if isinstance(items, list) else []
    finally:
        watcher.stop()
