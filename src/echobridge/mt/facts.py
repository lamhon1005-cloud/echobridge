"""Bidirectional (ZH <-> EN) structured factual integrity checker.

Pure-logic, offline-testable linguistic and semantic fact verification shared by:
- ``fast_interpreting.check_factual_integrity``
- ``fast_interpreting.validate_final_candidate``
- ``fast_interpreting.try_commit_prefix``
- ``numbers.verify_translation``

Design principles:
1. Calendar/time/quarter parser runs first and claims character spans so
   calendar numerals never leak into ordinary quantity matching.
2. Quantities carry normalized value, unit family, canonical value (for unit
   conversion such as 90 min <-> 1.5 h, 1.5 billion <-> 15亿), comparator,
   multiplicity, and clause/local semantic anchors.
3. Directional ranges (from A to B), trend polarity (increase vs decline),
   and clause-level anchor->quantity and anchor->polarity bindings survive
   clause reordering while catching swaps and scope shifts.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import math
import re

from .glossary import TermHint
from .interpreting import has_negative, includes_term, negative_statement


# ---------------------------------------------------------------------------
# Public data structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DateFact:
    year: int | None
    month: int | None
    day: int | None
    span: tuple[int, int]
    raw: str
    ambiguous_md: tuple[int, int] | None = None


@dataclass(frozen=True)
class QuarterFact:
    quarter: int
    year: int | None
    span: tuple[int, int]
    raw: str


@dataclass(frozen=True)
class TimeFact:
    hour24: int | None
    hour12: int | None
    minute: int
    period: str  # "am" | "pm" | ""
    span: tuple[int, int]
    raw: str


@dataclass(frozen=True)
class QuantityFact:
    value: float
    unit_family: str       # "", "percent", "percentage_point", "time", "length", "weight", "currency", "times", "permille"
    canonical_unit: str
    canonical_value: float
    is_strong: bool
    span: tuple[int, int]
    raw: str
    comparator: str = ""   # "", "lt", "le", "gt", "ge"
    currency: str = ""
    clause_idx: int = 0
    anchors: frozenset[str] = frozenset()
    unit_unknown: bool = False   # 紧随未知计量单位或复合速率单位，不得当作同一空单位比对
    unknown_unit_raw: str = ""   # 归一后的字面未知单位名（两侧完全相同时才可做同单位比对）


@dataclass(frozen=True)
class ClauseFact:
    index: int
    text: str
    span: tuple[int, int]
    is_negative: bool
    anchors: frozenset[str]


@dataclass(frozen=True)
class FactSnapshot:
    text: str
    dates: tuple[DateFact, ...]
    quarters: tuple[QuarterFact, ...]
    times: tuple[TimeFact, ...]
    consumed_spans: tuple[tuple[int, int], ...]
    quantities: tuple[QuantityFact, ...]
    currencies: frozenset[str]
    geo_entities: frozenset[str]
    geo_directions: tuple[tuple[str, str], ...]
    value_ranges: tuple[tuple[float, float, str], ...]
    trends: frozenset[str]
    clauses: tuple[ClauseFact, ...]
    has_vague_qty: bool


# ---------------------------------------------------------------------------
# Basic script & number helpers
# ---------------------------------------------------------------------------

_HAN = re.compile(r"[\u3400-\u9fff]")

_ZH_DIGITS: dict[str, int] = {
    "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}
_ZH_SMALL_UNIT = {"十": 10, "百": 100, "千": 1000}
_ZH_BIG_UNIT = {"万": 10000, "亿": 100000000}


def _parse_zh_number(raw: str) -> float | None:
    if not raw:
        return None
    int_part, _, frac_part = raw.partition("点")
    # Year-like digit-by-digit Chinese string e.g. 二零二七
    if (
        not frac_part
        and len(int_part) == 4
        and all(ch in _ZH_DIGITS for ch in int_part)
        and int_part[0] in ("一", "二")
    ):
        return float(
            _ZH_DIGITS[int_part[0]] * 1000
            + _ZH_DIGITS[int_part[1]] * 100
            + _ZH_DIGITS[int_part[2]] * 10
            + _ZH_DIGITS[int_part[3]]
        )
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


def _parse_zh_small_int(raw: str) -> int | None:
    if not raw:
        return None
    if raw.isdigit():
        return int(raw)
    if raw == "正":
        return 1
    if raw == "腊":
        return 12
    v = _parse_zh_number(raw)
    if v is None or v != int(v):
        return None
    return int(v)


def _overlaps(span: tuple[int, int], taken: Sequence[tuple[int, int]]) -> bool:
    s, e = span
    return any(s < te and e > ts for ts, te in taken)


def _merge_spans(spans: list[tuple[int, int]]) -> tuple[tuple[int, int], ...]:
    if not spans:
        return ()
    ordered = sorted(spans)
    merged: list[tuple[int, int]] = [ordered[0]]
    for s, e in ordered[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return tuple(merged)


# ---------------------------------------------------------------------------
# 1) Calendar, Quarter, and Clock Time Parser (with span consumption)
# ---------------------------------------------------------------------------

_EN_MONTH_MAP: dict[str, int] = {
    "january": 1, "jan": 1,
    "february": 2, "feb": 2,
    "march": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5,
    "june": 6, "jun": 6,
    "july": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sept": 9, "sep": 9,
    "october": 10, "oct": 10,
    "november": 11, "nov": 11,
    "december": 12, "dec": 12,
}

_EN_MONTH_FULL_ALT = (
    r"January|February|March|April|May|June|July|August|September|October|November|December"
)
_EN_MONTH_ABBR_ALT = (
    r"Jan\.?|Feb\.?|Mar\.?|Apr\.?|Jun\.?|Jul\.?|Aug\.?|Sept\.?|Sep\.?|Oct\.?|Nov\.?|Dec\.?"
)
_EN_MONTH_ANY = rf"(?:{_EN_MONTH_FULL_ALT}|{_EN_MONTH_ABBR_ALT})"
_YEAR_RE = r"(?:19\d{2}|20\d{2}|21\d{2})"
_DAY_RE = r"(?:3[01]|[12]\d|0?[1-9])(?:st|nd|rd|th)?"

# Explicit compound EN date patterns (longest first)
_EN_DATE_MDY = re.compile(
    rf"(?<![A-Za-z])(?P<month>{_EN_MONTH_ANY})\s+(?P<day>{_DAY_RE})\s*,?\s+(?P<year>{_YEAR_RE})(?![\dA-Za-z])",
    re.I,
)
_EN_DATE_DMY = re.compile(
    rf"(?<![\dA-Za-z])(?P<day>{_DAY_RE})\s+(?:of\s+)?(?P<month>{_EN_MONTH_ANY})\s*,?\s+(?P<year>{_YEAR_RE})(?![\dA-Za-z])",
    re.I,
)
_EN_DATE_MY = re.compile(
    rf"(?<![A-Za-z])(?P<month>{_EN_MONTH_ANY})\s*,?\s+(?P<year>{_YEAR_RE})(?![\dA-Za-z])",
    re.I,
)
_EN_DATE_MD = re.compile(
    rf"(?<![A-Za-z])(?P<month>{_EN_MONTH_ANY})\s+(?P<day>{_DAY_RE})(?![\dA-Za-z])",
    re.I,
)
_EN_DATE_DM = re.compile(
    rf"(?<![\dA-Za-z])(?P<day>{_DAY_RE})\s+(?:of\s+)?(?P<month>{_EN_MONTH_ANY})(?![A-Za-z])",
    re.I,
)
# Standalone English month (requires disambiguation for May/March/April/June/Mar)
_EN_MONTH_SOLO = re.compile(
    rf"(?<![A-Za-z])(?P<month>{_EN_MONTH_ANY})(?![A-Za-z])",
    re.I,
)

# Disambiguation cues for English months
_TIME_PREP_BEFORE_RE = re.compile(
    r"(?:\b(?:in|by|on|before|after|during|until|till|through|since|from|to|of|for|around|between|"
    r"last|next|this|early|late|mid|end\s+of|start\s+of|beginning\s+of)\s+|mid-)$",
    re.I,
)
_MAY_MODAL_AFTER_RE = re.compile(
    r"^\s+(?:i|we|you|he|she|it|they|there|not|be|have|also|still|well|just|only|even|never|"
    r"soon|already|need|require|cause|lead|help|take|include|seem|become|want|find|get|go|come|"
    r"work|happen|change|increase|decrease|remain|continue|vary|depend|result|affect|impact|"
    r"allow|enable|make|give|use|see|know|think|feel|look|appear|prove|turn|show|offer|provide|"
    r"bring|create|reduce|raise|lower|delay|prevent|avoid|face|experience|undergo|lose|gain|"
    r"ask|tell|say|call|start|stop|close|open|pass|fail|win|pay|cost|save|spend|grow|fall|rise)\b",
    re.I,
)
_MARCH_VERB_BEFORE_RE = re.compile(
    r"\b(?:a|the|to|will|would|can|could|shall|should|must|did|does|do|long|protest|forced|peaceful|victory)\s+$",
    re.I,
)
_MARCH_VERB_AFTER_RE = re.compile(
    r"^\s+(?:forward|on|onward|into|through|against|toward|towards|past|down|up|away|out|together)\b",
    re.I,
)
_PERSON_TITLE_BEFORE_RE = re.compile(r"\b(?:mr|mrs|ms|miss|dr|prof|aunt|uncle|cousin)\.?\s+$", re.I)
_PERSON_VERB_AFTER_RE = re.compile(
    r"^\s+(?:said|says|told|asked|replied|wrote|worked|works|lives|lived|went|came|called|met|is|was|has|had)\b",
    re.I,
)
_PERSON_SURNAME_AFTER_RE = re.compile(r"^\s+[A-Z][a-z]{2,}\b")

# Numeric date formats
_ISO_DATE_RE = re.compile(
    rf"(?<![\dA-Za-z])(?P<year>{_YEAR_RE})[-/.](?P<month>1[0-2]|0?[1-9])[-/.](?P<day>3[01]|[12]\d|0?[1-9])(?![\dA-Za-z])"
)
_SLASH_DATE_Y_RE = re.compile(
    rf"(?<![\dA-Za-z])(?P<a>\d{{1,2}})[/-](?P<b>\d{{1,2}})[/-](?P<year>{_YEAR_RE})(?![\dA-Za-z])"
)
_SLASH_DATE_MD_RE = re.compile(
    r"(?<![\dA-Za-z/.-])(?P<a>0?[1-9]|[12]\d|3[01])/(?P<b>0?[1-9]|[12]\d|3[01])(?![\dA-Za-z/-]|\.\d)"
)

# Chinese date patterns
_ZH_YEAR_PART = r"(?:(?:19|20|21)\d{2}|[一二][零〇一二三四五六七八九]{3})"
_ZH_MONTH_PART = r"(?:1[0-2]|0?[1-9]|十[一二]?|[正一二三四五六七八九腊])"
_ZH_DAY_PART = r"(?:3[01]|[12]\d|0?[1-9]|[二三]?十[一二三四五六七八九]?|[一二三四五六七八九])"

_ZH_DATE_YMD = re.compile(
    rf"(?P<year>{_ZH_YEAR_PART})\s*年\s*(?P<month>{_ZH_MONTH_PART})\s*月\s*(?P<day>{_ZH_DAY_PART})\s*[日号]"
)
_ZH_DATE_YM = re.compile(
    rf"(?P<year>{_ZH_YEAR_PART})\s*年\s*(?P<month>{_ZH_MONTH_PART})\s*月(?!份?多|[以之]?[前后内外]?个)"
)
_ZH_DATE_MD = re.compile(
    rf"(?<![0-9个])(?P<month>{_ZH_MONTH_PART})\s*月\s*(?P<day>{_ZH_DAY_PART})\s*[日号]"
)
_ZH_MONTH_SOLO = re.compile(
    rf"(?<![0-9零〇一二两三四五六七八九十百千万亿每上下本半满新岁日风蜜个])(?P<month>{_ZH_MONTH_PART})\s*月份?(?!个)"
)
_ZH_YEAR_SOLO = re.compile(
    rf"(?<![0-9])(?P<year>{_ZH_YEAR_PART})\s*年(?!龄|轻|级|纪|代|限|度|薪|假|底|初|中|末|前|后|内|里|间|来)"
)
_EN_YEAR_WITH_PREP = re.compile(
    rf"\b(?:in|by|since|from|to|before|after|during|until|till|through|of)\s+(?P<year>{_YEAR_RE})(?![\dA-Za-z])",
    re.I,
)
_ZH_YEAR_PLAIN_REF = re.compile(rf"(?<![0-9])(?P<year>{_YEAR_RE})\s*年")

# Quarter patterns
_EN_QUARTER_Q = re.compile(
    rf"(?<![A-Za-z0-9])(?:(?P<year1>{_YEAR_RE})\s+)?[Qq](?P<q>[1-4])(?:\s+(?:of\s+)?(?P<year2>{_YEAR_RE}))?(?![A-Za-z0-9])"
)
_EN_QUARTER_WORD = re.compile(
    rf"(?<![A-Za-z])(?P<ord>first|1st|second|2nd|third|3rd|fourth|4th)\s+quarter(?:\s+(?:of\s+)?(?P<year>{_YEAR_RE}))?(?![A-Za-z])",
    re.I,
)
_ZH_QUARTER = re.compile(
    rf"(?:(?P<year>{_ZH_YEAR_PART})\s*年\s*)?(?:第\s*(?P<q1>[1-4一二三四])\s*季度|(?<![上下这每哪某前近后])(?P<q2>[1-4一二三四])\s*季度)"
)
_ORD_TO_Q = {
    "first": 1, "1st": 1, "1": 1, "一": 1,
    "second": 2, "2nd": 2, "2": 2, "二": 2,
    "third": 3, "3rd": 3, "3": 3, "三": 3,
    "fourth": 4, "4th": 4, "4": 4, "四": 4,
}

# Clock time patterns
_EN_TIME_AMPM = re.compile(
    r"(?<![\dA-Za-z])(?P<h>1[0-2]|0?[1-9])(?::(?P<m>[0-5]\d))?\s*(?P<ap>a\.?m\.?|p\.?m\.?)(?![A-Za-z])",
    re.I,
)
_EN_TIME_OCLOCK = re.compile(
    r"(?<![\dA-Za-z])(?P<h>1[0-2]|0?[1-9])(?::(?P<m>[0-5]\d))?\s*(?:o['’]clock\s+)?in\s+the\s+(?P<tod>morning|afternoon|evening|night)(?![A-Za-z])",
    re.I,
)
_EN_TIME_24H = re.compile(
    r"(?<![\dA-Za-z:])(?P<h>2[0-3]|[01]?\d):(?P<m>[0-5]\d)(?![\d:])"
)
_ZH_TIME_PERIOD = re.compile(
    r"(?P<tod>凌晨|清晨|早晨|早上|上午|中午|午后|下午|傍晚|晚上|晚间|夜间)\s*"
    r"(?P<h>2[0-3]|1\d|0?[0-9]|十[一二]?|[零〇一二两三四五六七八九])\s*(?:[点时](?:(?P<m>[0-5]?\d|[一二三四五]?十[一二三四五六七八九]?|半|一刻|三刻)分?)?|:?(?P<m2>[0-5]\d)?)"
)
_ZH_TIME_PLAIN = re.compile(
    r"(?<![0-9零〇一二两三四五六七八九十百千万亿])(?P<h>2[0-3]|1\d|0?[0-9])\s*[点时](?:(?P<m>[0-5]?\d|半)\s*分?)?"
)

_ZH_AM_PERIODS = frozenset({"凌晨", "清晨", "早晨", "早上", "上午"})
_ZH_PM_PERIODS = frozenset({"午后", "下午", "傍晚", "晚上", "晚间", "夜间"})


def _clean_day(raw: str) -> int | None:
    d = re.sub(r"(?:st|nd|rd|th)$", "", raw.strip(), flags=re.I)
    if d.isdigit():
        val = int(d)
        return val if 1 <= val <= 31 else None
    return None


def _is_valid_en_solo_month(text: str, m: re.Match[str]) -> bool:
    raw = m.group("month")
    key = raw.rstrip(".").lower()
    before = text[max(0, m.start() - 32): m.start()]
    after = text[m.end(): min(len(text), m.end() + 32)]
    has_prep = bool(_TIME_PREP_BEFORE_RE.search(before))

    if key == "may":
        if has_prep:
            return True
        # Lowercase 'may' without temporal preposition is almost always modal
        if raw.islower():
            return False
        if _MAY_MODAL_AFTER_RE.search(after):
            return False
        # Sentence-initial "May ..." followed by pronoun/verb is modal
        if m.start() == 0 or text[:m.start()].rstrip().endswith((".", "!", "?", ";")):
            if re.match(r"^\s+[A-Za-z]+", after) and not re.match(r"^\s+(?:sales|revenue|figures|numbers|orders|data|results|and|or|,)", after, re.I):
                return False
        # Co-occurring with another month (e.g. "April and May")
        if re.search(rf"\b(?:{_EN_MONTH_FULL_ALT})\b", before + after, re.I):
            return True
        return False

    if key in ("march", "mar"):
        if _MARCH_VERB_BEFORE_RE.search(before) or _MARCH_VERB_AFTER_RE.search(after):
            return False
        if key == "mar" and not raw.endswith(".") and raw.islower():
            return False
        if raw.islower() and not has_prep:
            return False
        return True

    if key in ("april", "june"):
        if not has_prep:
            if _PERSON_TITLE_BEFORE_RE.search(before):
                return False
            if _PERSON_VERB_AFTER_RE.search(after) or _PERSON_SURNAME_AFTER_RE.search(after):
                return False
        return True

    # Short abbreviations without period in lowercase (e.g., "aug", "jun") require prep or capitalization
    if len(key) <= 4 and not raw.endswith(".") and raw.islower() and not has_prep:
        return False
    return True


def _extract_quarters(text: str, taken: list[tuple[int, int]]) -> list[QuarterFact]:
    out: list[QuarterFact] = []
    for m in _EN_QUARTER_Q.finditer(text):
        span = m.span()
        if _overlaps(span, taken):
            continue
        q = int(m.group("q"))
        yr_s = m.group("year1") or m.group("year2")
        yr = int(yr_s) if yr_s else None
        out.append(QuarterFact(quarter=q, year=yr, span=span, raw=m.group(0)))
        taken.append(span)
    for m in _EN_QUARTER_WORD.finditer(text):
        span = m.span()
        if _overlaps(span, taken):
            continue
        q = _ORD_TO_Q[m.group("ord").lower()]
        yr = int(m.group("year")) if m.group("year") else None
        out.append(QuarterFact(quarter=q, year=yr, span=span, raw=m.group(0)))
        taken.append(span)
    for m in _ZH_QUARTER.finditer(text):
        span = m.span()
        if _overlaps(span, taken):
            continue
        q_raw = m.group("q1") or m.group("q2")
        q = _ORD_TO_Q[q_raw]
        yr = _parse_zh_small_int(m.group("year")) if m.group("year") else None
        out.append(QuarterFact(quarter=q, year=yr, span=span, raw=m.group(0)))
        taken.append(span)
    return out


def _extract_times(text: str, taken: list[tuple[int, int]]) -> list[TimeFact]:
    out: list[TimeFact] = []
    # 1) English AM/PM
    for m in _EN_TIME_AMPM.finditer(text):
        span = m.span()
        if _overlaps(span, taken):
            continue
        h = int(m.group("h"))
        minute = int(m.group("m")) if m.group("m") else 0
        ap = "am" if m.group("ap").lower().startswith("a") else "pm"
        h24 = (0 if h == 12 else h) if ap == "am" else (12 if h == 12 else h + 12)
        out.append(TimeFact(hour24=h24, hour12=h, minute=minute, period=ap, span=span, raw=m.group(0)))
        taken.append(span)
    # 2) English "6 in the evening"
    for m in _EN_TIME_OCLOCK.finditer(text):
        span = m.span()
        if _overlaps(span, taken):
            continue
        h = int(m.group("h"))
        minute = int(m.group("m")) if m.group("m") else 0
        tod = m.group("tod").lower()
        ap = "am" if tod == "morning" else "pm"
        h24 = (0 if h == 12 else h) if ap == "am" else (12 if h == 12 else h + 12)
        out.append(TimeFact(hour24=h24, hour12=h, minute=minute, period=ap, span=span, raw=m.group(0)))
        taken.append(span)
    # 3) Chinese period + hour (e.g. 下午6点, 上午6点, 晚上8点半)
    for m in _ZH_TIME_PERIOD.finditer(text):
        span = m.span()
        if _overlaps(span, taken):
            continue
        tod = m.group("tod")
        h = _parse_zh_small_int(m.group("h"))
        if h is None or h > 23:
            continue
        m_raw = m.group("m") or m.group("m2") or ""
        if m_raw == "半":
            minute = 30
        elif m_raw == "一刻":
            minute = 15
        elif m_raw == "三刻":
            minute = 45
        elif m_raw:
            mv = _parse_zh_small_int(m_raw)
            minute = mv if (mv is not None and 0 <= mv <= 59) else 0
        else:
            minute = 0
        if tod in _ZH_AM_PERIODS:
            ap = "am"
            h24 = 0 if (h == 12 and tod == "凌晨") else (h if h < 12 else h % 12)
            h12 = 12 if h24 == 0 else h24
        elif tod == "中午":
            ap = "pm"
            h24 = 12 if h == 12 else (h + 12 if h < 12 else h)
            h12 = 12 if h24 == 12 else h24 - 12
        else:
            ap = "pm"
            h24 = h + 12 if 1 <= h <= 11 else h
            h12 = 12 if h24 == 12 else (h24 - 12 if h24 > 12 else h24)
        out.append(TimeFact(hour24=h24, hour12=h12, minute=minute, period=ap, span=span, raw=m.group(0)))
        taken.append(span)
    # 4) 24h HH:MM (e.g. 18:00, 06:30)
    for m in _EN_TIME_24H.finditer(text):
        span = m.span()
        if _overlaps(span, taken):
            continue
        h = int(m.group("h"))
        minute = int(m.group("m"))
        ap = "pm" if h >= 12 else "am"
        h12 = 12 if h in (0, 12) else (h - 12 if h > 12 else h)
        out.append(TimeFact(hour24=h, hour12=h12, minute=minute, period=ap, span=span, raw=m.group(0)))
        taken.append(span)
    # 5) Chinese plain 24h/12h "18点" / "6点"
    for m in _ZH_TIME_PLAIN.finditer(text):
        span = m.span()
        if _overlaps(span, taken):
            continue
        # Avoid decimal-like "3点5" or "百分点"
        if m.start() > 0 and text[m.start() - 1] in ("百", "分"):
            continue
        h = int(m.group("h"))
        m_raw = m.group("m") or ""
        minute = 30 if m_raw == "半" else (int(m_raw) if m_raw.isdigit() else 0)
        if h >= 13:
            ap = "pm"
            h24 = h
            h12 = h - 12
        elif h == 0:
            ap = "am"
            h24 = 0
            h12 = 12
        else:
            ap = ""
            h24 = None
            h12 = h
        out.append(TimeFact(hour24=h24, hour12=h12, minute=minute, period=ap, span=span, raw=m.group(0)))
        taken.append(span)
    return out


# Chinese weekday tokens: consume spans before quantity extraction so "周五" never leaks "5"
_ZH_WEEKDAY_RE = re.compile(
    r"(?:(?:星期|礼拜)[一二三四五六日天]"
    r"|(?<![一二两三四五六七八九十百千万亿\d])周(?:[二三四五六日天]|一(?![共起直样般定切边面步下些个次位项])))"
    r"(?![点时分秒岁年月日个块元万亿倍次])"
)


# “每周 + 数词 + 量词”中的数词应留给数量提取。只在频率短语里消歧，
# 避免把“周五下午”“每周五开始”等真正的星期当成数字。
_ZH_WEEKLY_COUNT = re.compile(
    r"每个?(?:周|星期|礼拜)([一二三四五六])"
    r"(?=天(?!气|空)|小时|分钟|[辆班名批份台场件人趟次位项组套箱张])"
)


def _extract_weekdays(text: str, taken: list[tuple[int, int]]) -> None:
    counts = {m.end(1) for m in _ZH_WEEKLY_COUNT.finditer(text)}
    for m in _ZH_WEEKDAY_RE.finditer(text):
        if m.end() in counts:
            continue
        span = m.span()
        if not _overlaps(span, taken):
            taken.append(span)


def _extract_dates(text: str, taken: list[tuple[int, int]]) -> list[DateFact]:
    out: list[DateFact] = []

    def add(year: int | None, month: int | None, day: int | None, span: tuple[int, int], raw: str, amb: tuple[int, int] | None = None) -> None:
        if _overlaps(span, taken):
            return
        if month is not None and not (1 <= month <= 12):
            return
        if day is not None and not (1 <= day <= 31):
            return
        out.append(DateFact(year=year, month=month, day=day, span=span, raw=raw, ambiguous_md=amb))
        taken.append(span)

    # 1) ISO YYYY-MM-DD
    for m in _ISO_DATE_RE.finditer(text):
        add(int(m.group("year")), int(m.group("month")), int(m.group("day")), m.span(), m.group(0))

    # 2) Chinese YMD, YM, MD
    for m in _ZH_DATE_YMD.finditer(text):
        y = _parse_zh_small_int(m.group("year"))
        mo = _parse_zh_small_int(m.group("month"))
        d = _parse_zh_small_int(m.group("day"))
        add(y, mo, d, m.span(), m.group(0))

    for m in _ZH_DATE_YM.finditer(text):
        y = _parse_zh_small_int(m.group("year"))
        mo = _parse_zh_small_int(m.group("month"))
        add(y, mo, None, m.span(), m.group(0))

    for m in _ZH_DATE_MD.finditer(text):
        mo = _parse_zh_small_int(m.group("month"))
        d = _parse_zh_small_int(m.group("day"))
        add(None, mo, d, m.span(), m.group(0))

    # 3) English MDY, DMY, MY, MD, DM
    for m in _EN_DATE_MDY.finditer(text):
        mo = _EN_MONTH_MAP[m.group("month").rstrip(".").lower()]
        d = _clean_day(m.group("day"))
        y = int(m.group("year"))
        add(y, mo, d, m.span(), m.group(0))

    for m in _EN_DATE_DMY.finditer(text):
        mo = _EN_MONTH_MAP[m.group("month").rstrip(".").lower()]
        d = _clean_day(m.group("day"))
        y = int(m.group("year"))
        add(y, mo, d, m.span(), m.group(0))

    for m in _EN_DATE_MY.finditer(text):
        mo = _EN_MONTH_MAP[m.group("month").rstrip(".").lower()]
        y = int(m.group("year"))
        add(y, mo, None, m.span(), m.group(0))

    for m in _EN_DATE_MD.finditer(text):
        mo = _EN_MONTH_MAP[m.group("month").rstrip(".").lower()]
        d = _clean_day(m.group("day"))
        add(None, mo, d, m.span(), m.group(0))

    for m in _EN_DATE_DM.finditer(text):
        mo = _EN_MONTH_MAP[m.group("month").rstrip(".").lower()]
        d = _clean_day(m.group("day"))
        add(None, mo, d, m.span(), m.group(0))

    # 4) Numeric slash/dash dates (preserve US/EU ambiguity when both <= 12)
    for m in _SLASH_DATE_Y_RE.finditer(text):
        a, b, y = int(m.group("a")), int(m.group("b")), int(m.group("year"))
        if a > 12 and 1 <= b <= 12 and a <= 31:
            add(y, b, a, m.span(), m.group(0))
        elif b > 12 and 1 <= a <= 12 and b <= 31:
            add(y, a, b, m.span(), m.group(0))
        elif 1 <= a <= 12 and 1 <= b <= 12:
            if a == b:
                add(y, a, b, m.span(), m.group(0))
            else:
                add(y, None, None, m.span(), m.group(0), amb=(a, b))

    for m in _SLASH_DATE_MD_RE.finditer(text):
        a, b = int(m.group("a")), int(m.group("b"))
        if a > 12 and 1 <= b <= 12 and a <= 31:
            add(None, b, a, m.span(), m.group(0))
        elif b > 12 and 1 <= a <= 12 and b <= 31:
            add(None, a, b, m.span(), m.group(0))
        elif 1 <= a <= 12 and 1 <= b <= 12:
            if a == b:
                add(None, a, b, m.span(), m.group(0))
            else:
                add(None, None, None, m.span(), m.group(0), amb=(a, b))

    # 5) Standalone months (EN with disambiguation, ZH excluding duration/idioms)
    for m in _EN_MONTH_SOLO.finditer(text):
        if _overlaps(m.span(), taken):
            continue
        if not _is_valid_en_solo_month(text, m):
            continue
        mo = _EN_MONTH_MAP[m.group("month").rstrip(".").lower()]
        add(None, mo, None, m.span(), m.group(0))

    for m in _ZH_MONTH_SOLO.finditer(text):
        if _overlaps(m.span(), taken):
            continue
        mo = _parse_zh_small_int(m.group("month"))
        if mo is not None and 1 <= mo <= 12:
            add(None, mo, None, m.span(), m.group(0))

    # 6) Standalone years (e.g. "2027年" or "in 2027")
    for m in _ZH_YEAR_PLAIN_REF.finditer(text):
        if _overlaps(m.span(), taken):
            continue
        # Skip "2027年..." already consumed, or age/duration contexts? 4-digit 1900-2199 + 年 is a calendar year.
        y = int(m.group("year"))
        add(y, None, None, m.span(), m.group(0))

    for m in _EN_YEAR_WITH_PREP.finditer(text):
        yr_span = m.span("year")
        if _overlaps(yr_span, taken):
            continue
        y = int(m.group("year"))
        add(y, None, None, yr_span, m.group("year"))

    return out


# ---------------------------------------------------------------------------
# 2) Quantities, Unit Families, Comparators, Trends, Directions
# ---------------------------------------------------------------------------

_ARABIC_QTY_RE = re.compile(
    r"(?<![A-Za-z0-9_+−-])"
    r"(?:(百分之)\s*)?"
    r"([+−-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)"
    r"(?![A-Za-z0-9_]|[.,]\d)"
    r"(?:\s*(万亿|千万|百万|十万|亿|万|千|百|%|％|‰|个百分点|百分点|百分比|"
    r"percentage\s+points?|percent|trillion|billion|million|thousand|hundred|(?<=\d)[kKmMbB]\b))?",
    re.I,
)

_SCALE_MULT = {
    "万亿": 1e12, "千万": 1e7, "百万": 1e6, "十万": 1e5,
    "亿": 1e8, "万": 1e4, "千": 1e3, "百": 1e2,
    "trillion": 1e12, "billion": 1e9, "million": 1e6,
    "thousand": 1e3, "hundred": 1e2,
    "k": 1e3, "m": 1e6, "b": 1e9,
}

_PCT_SCALES = frozenset({"%", "％", "percent", "百分比"})
_PP_SCALES = frozenset({"percentage point", "percentage points", "个百分点", "百分点"})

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
    "hundred": 100, "thousand": 1000, "million": 1_000_000,
    "billion": 1_000_000_000, "trillion": 1_000_000_000_000,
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
    r"(?:[\s-]+percentage[\s-]+points?|[\s-]+percent)?"
    r")(?![A-Za-z])",
    re.I,
)
_EN_WEAK_NUM_WORDS = frozenset({
    "one", "first", "second", "third", "fourth", "fifth",
    "sixth", "seventh", "eighth", "ninth", "tenth",
    "once", "half", "quarter",
})
_VAGUE_QTY_RE = re.compile(
    r"(?:数十|几十|几百|几千|几万|数千|数万|数十万|数百万|成千上万|十多|二十多|三十多|四十多|五十多|六十多|七十多|八十多|九十多|"
    r"\b(?:dozens|hundreds|thousands|millions|billions|tens\s+of|several|a\s+few|a\s+couple)\b)",
    re.I,
)

# Unit family suffix matcher: (regex, family, canonical_unit, multiplier_to_base)
_UNIT_SUFFIX_SPECS: tuple[tuple[re.Pattern[str], str, str, float], ...] = (
    # Percentage points vs percent (must check percentage points BEFORE percent!)
    (re.compile(r"^(?:[\s-]*(?:percentage\s+points?|个百分点|百分点))(?![A-Za-z])", re.I), "percentage_point", "pp", 1.0),
    (re.compile(r"^(?:[\s-]*(?:%|％|percent|百分比))(?![A-Za-z])", re.I), "percent", "%", 1.0),
    (re.compile(r"^(?:[\s-]*‰)"), "permille", "‰", 1.0),
    # Time family -> canonical base: second
    (re.compile(r"^(?:[\s-]*(?:seconds?|secs?|秒钟|秒))(?![A-Za-z])", re.I), "time", "second", 1.0),
    (re.compile(r"^(?:[\s-]*(?:minutes?|mins?|分钟|分(?!之)))", re.I), "time", "minute", 60.0),
    (re.compile(r"^(?:[\s-]*(?:hours?|hrs?|个小时|小时|钟头))(?![A-Za-z])", re.I), "time", "hour", 3600.0),
    (re.compile(r"^(?:[\s-]*(?:days?|天|日))(?![A-Za-z])", re.I), "time", "day", 86400.0),
    (re.compile(r"^(?:[\s-]*(?:weeks?|周(?!年)|星期|礼拜))(?![A-Za-z])", re.I), "time", "week", 604800.0),
    (re.compile(r"^(?:[\s-]*(?:months?|个月))(?![A-Za-z])", re.I), "time", "month", 2592000.0),
    (re.compile(r"^(?:[\s-]*(?:years?|yrs?|周年|年))(?![A-Za-z])", re.I), "time", "year", 31536000.0),
    # Length family -> canonical base: meter
    (re.compile(r"^(?:[\s-]*(?:kilometers?|kilometres?|km|公里|千米))(?![A-Za-z])", re.I), "length", "km", 1000.0),
    (re.compile(r"^(?:[\s-]*(?:meters?|metres?|m\b|米))(?![A-Za-z])", re.I), "length", "meter", 1.0),
    (re.compile(r"^(?:[\s-]*(?:centimeters?|centimetres?|cm|厘米))(?![A-Za-z])", re.I), "length", "cm", 0.01),
    (re.compile(r"^(?:[\s-]*(?:miles?|英里))(?![A-Za-z])", re.I), "length", "mile", 1609.344),
    (re.compile(r"^(?:[\s-]*(?:feet|foot|英尺))(?![A-Za-z])", re.I), "length", "foot", 0.3048),
    (re.compile(r"^(?:[\s-]*(?:inches?|英寸))(?![A-Za-z])", re.I), "length", "inch", 0.0254),
    # Weight family -> canonical base: gram
    (re.compile(r"^(?:[\s-]*(?:kilograms?|kg|公斤|千克))(?![A-Za-z])", re.I), "weight", "kg", 1000.0),
    (re.compile(r"^(?:[\s-]*(?:grams?|g\b|克))(?![A-Za-z])", re.I), "weight", "gram", 1.0),
    (re.compile(r"^(?:[\s-]*(?:pounds?|lbs?|磅))(?![A-Za-z])", re.I), "weight", "pound", 453.592),
    (re.compile(r"^(?:[\s-]*(?:tons?|tonnes?|吨))(?![A-Za-z])", re.I), "weight", "ton", 1_000_000.0),
    # Frequency/times
    (re.compile(r"^(?:[\s-]*(?:times|次|回|遍))(?![A-Za-z])", re.I), "times", "times", 1.0),
)

_CURRENCY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("USD", re.compile(r"(?:\b(?:u\.?s\.?\s*)?dollars?\b|\busd\b|(?<!\w)US\$|\$|美元|美金)", re.I)),
    ("CNY", re.compile(r"(?:\b(?:rmb|cny|yuan)\b|¥|人民币|元人民币|块人民币|(?<=[\d零〇一二两三四五六七八九十百千万亿万])元(?!素|件|旦|年|首|老|气|宵|勋|帅))", re.I)),
    ("EUR", re.compile(r"(?:\b(?:euros?|eur)\b|€|欧元)", re.I)),
    ("GBP", re.compile(r"(?:\b(?:pounds?|gbp)\b|£|英镑)", re.I)),
    ("JPY", re.compile(r"(?:\b(?:yen|jpy)\b|日元)", re.I)),
    ("HKD", re.compile(r"(?:\bhkd\b|港元|港币)", re.I)),
)

# Comparator patterns (checked in a local window before/after a quantity)
_COMP_BEFORE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("le", re.compile(r"(?:\b(?:at\s+most|no\s+more\s+than|not\s+more\s+than|up\s+to|within|maximum\s+of)\s*$|不超过\s*$|不高于\s*$|不多于\s*$|至多\s*$|最多\s*$|不晚于\s*$)", re.I)),
    ("ge", re.compile(r"(?:\b(?:at\s+least|no\s+less\s+than|not\s+less\s+than|minimum\s+of)\s*$|至少\s*$|不少于\s*$|不低于\s*$|不小于\s*$|起码\s*$|不早于\s*$)", re.I)),
    ("lt", re.compile(r"(?:\b(?:below|under|less\s+than|fewer\s+than|lower\s+than)\s*$|低于\s*$|小于\s*$|少于\s*$|不到\s*$|不足\s*$)", re.I)),
    ("gt", re.compile(r"(?:\b(?:above|over|more\s+than|greater\s+than|higher\s+than|exceeding|beyond)\s*$|超过\s*$|大于\s*$|高于\s*$|多于\s*$|超出\s*$)", re.I)),
)
_COMP_AFTER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("le", re.compile(r"^\s*(?:以内|之内|以下|内\b|or\s+less\b|or\s+fewer\b)", re.I)),
    ("ge", re.compile(r"^\s*(?:以上|及以上|or\s+more\b|and\s+above\b)", re.I)),
)

# Trend direction cues
_TREND_UP_RE = re.compile(
    r"(?:\b(?:increase(?:d|s|ing)?|rise(?:s|n)?|rose|rising|grow(?:s|n|ing)?|grew|"
    r"surge(?:d|s|ing)?|climb(?:ed|s|ing)?|jump(?:ed|s|ing)?|expand(?:ed|s|ing)?|"
    r"went\s+up|go(?:es|ing)?\s+up)\b|"
    r"增加|增长|上升|上涨|提高|提升|攀升|扩大|增多|增至|升至|涨至)",
    re.I,
)
_TREND_DOWN_RE = re.compile(
    r"(?:\b(?:decrease(?:d|s|ing)?|decline(?:d|s|ing)?|drop(?:ped|s|ping)?|"
    r"fall(?:s|en|ing)?|fell|shrink(?:s|ing)?|shrank|shrunk|plunge(?:d|s|ing)?|"
    r"slump(?:ed|s|ing)?|reduce(?:d|s|ing)?|went\s+down|go(?:es|ing)?\s+down)\b|"
    r"减少|下降|下跌|降低|回落|缩减|下滑|萎缩|降至|跌至)",
    re.I,
)

# Geographic entities (shared with fast_interpreting)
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

# Directional / ordinal / semantic subject anchors for clause binding
_ANCHOR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # Spatial directions
    ("DIR:NORTH", re.compile(r"\b(?:north(?:ern|bound)?)\b|北区|北部|北方|城北|北侧|北边|北门|北面", re.I)),
    ("DIR:SOUTH", re.compile(r"\b(?:south(?:ern|bound)?)\b|南区|南部|南方|城南|南侧|南边|南门|南面", re.I)),
    ("DIR:EAST", re.compile(r"\b(?:east(?:ern|bound)?)\b|东区|东部|东方|城东|东侧|东边|东门|东面", re.I)),
    ("DIR:WEST", re.compile(r"\b(?:west(?:ern|bound)?)\b|西区|西部|西方|城西|西侧|西边|西门|西面", re.I)),
    ("DIR:CENTER", re.compile(r"\b(?:central|downtown)\b|中区|中部|市中心", re.I)),
    # Ordinal subjects
    ("ORD:1", re.compile(r"\b(?:first|1st)\b|第一|首个|首份|甲(?=车间|队|组|方|班|厂|区)", re.I)),
    ("ORD:2", re.compile(r"\b(?:second|2nd)\b|第二|次个|乙(?=车间|队|组|方|班|厂|区)", re.I)),
    ("ORD:3", re.compile(r"\b(?:third|3rd)\b|第三|丙(?=车间|队|组|方|班|厂|区)", re.I)),
    ("ORD:4", re.compile(r"\b(?:fourth|4th)\b|第四|丁(?=车间|队|组|方|班|厂|区)", re.I)),
    # Lettered teams/workshops/plans (strict uppercase to avoid article "a")
    ("TAG:A", re.compile(r"(?<![A-Za-z])(?:Workshop|Team|Plan|Group|Phase|Line|Site|Unit|Option|Stage|Building|Hall|Zone)\s+A(?![A-Za-z])|A(?:车间|队|组|方案|期|线|区|栋|馆)")),
    ("TAG:B", re.compile(r"(?<![A-Za-z])(?:Workshop|Team|Plan|Group|Phase|Line|Site|Unit|Option|Stage|Building|Hall|Zone)\s+B(?![A-Za-z])|B(?:车间|队|组|方案|期|线|区|栋|馆)")),
    ("TAG:C", re.compile(r"(?<![A-Za-z])(?:Workshop|Team|Plan|Group|Phase|Line|Site|Unit|Option|Stage|Building|Hall|Zone)\s+C(?![A-Za-z])|C(?:车间|队|组|方案|期|线|区|栋|馆)")),
    # High-frequency cross-lingual business/meeting/everyday concepts for polarity & quantity binding
    ("CONCEPT:BUDGET", re.compile(r"\bbudgets?\b|预算", re.I)),
    ("CONCEPT:CONTRACT", re.compile(r"\bcontracts?\b|合同|合约", re.I)),
    ("CONCEPT:REQUEST", re.compile(r"\b(?:requests?|applications?)\b|申请|请求", re.I)),
    ("CONCEPT:PLAN", re.compile(r"\b(?:plans?|proposals?)\b|方案|计划|提案", re.I)),
    ("CONCEPT:ORDER", re.compile(r"\borders?\b|订单", re.I)),
    ("CONCEPT:REPORT", re.compile(r"\breports?\b|报告", re.I)),
    ("CONCEPT:PROJECT", re.compile(r"\bprojects?\b|项目", re.I)),
    ("CONCEPT:FLIGHT", re.compile(r"\bflights?\b|航班", re.I)),
    ("CONCEPT:HOTEL", re.compile(r"\bhotels?\b|酒店|宾馆", re.I)),
    ("CONCEPT:PACKAGE", re.compile(r"\b(?:packages?|parcels?)\b|包裹|快递", re.I)),
    ("CONCEPT:PAYMENT", re.compile(r"\bpayments?\b|付款|支付|款项", re.I)),
    ("CONCEPT:INVOICE", re.compile(r"\binvoices?\b|发票", re.I)),
    ("CONCEPT:LOAN", re.compile(r"\bloans?\b|贷款", re.I)),
    ("CONCEPT:VISA", re.compile(r"\bvisas?\b|签证", re.I)),
    ("CONCEPT:PERMIT", re.compile(r"\b(?:permits?|licen[cs]es?)\b|许可|执照", re.I)),
    ("CONCEPT:SERVER", re.compile(r"\bservers?\b|服务器", re.I)),
    ("CONCEPT:DATABASE", re.compile(r"\bdatabases?\b|数据库", re.I)),
    ("CONCEPT:SYSTEM", re.compile(r"\bsystems?\b|系统", re.I)),
    ("CONCEPT:PATCH", re.compile(r"\b(?:patch(?:es)?|updates?)\b|补丁|更新", re.I)),
    ("CONCEPT:TEST", re.compile(r"\btest(?:s|ing)?\b|测试|验收", re.I)),
    ("CONCEPT:MEETING", re.compile(r"\bmeetings?\b|会议", re.I)),
    ("CONCEPT:REVENUE", re.compile(r"\b(?:revenues?|incomes?)\b|营收|收入", re.I)),
    ("CONCEPT:PROFIT", re.compile(r"\bprofits?\b|利润", re.I)),
    ("CONCEPT:COST", re.compile(r"\b(?:costs?|expenses?)\b|费用|成本", re.I)),
    ("CONCEPT:PRICE", re.compile(r"\bprices?\b|价格", re.I)),
    ("CONCEPT:POLICY", re.compile(r"\bpolic(?:y|ies)\b|政策", re.I)),
    ("CONCEPT:DEAL", re.compile(r"\bdeals?\b|交易", re.I)),
    ("CONCEPT:EQUIPMENT", re.compile(r"\b(?:equipment|devices?|machines?)\b|设备|机器", re.I)),
    ("CONCEPT:TICKET", re.compile(r"\btickets?\b|票|门票|机票", re.I)),
    ("CONCEPT:DOCTOR", re.compile(r"\bdoctors?\b|医生", re.I)),
    ("CONCEPT:PATIENT", re.compile(r"\bpatients?\b|患者|病人", re.I)),
)


# ---------------------------------------------------------------------------
# 3) Negation & Clause Polarity Helpers
# ---------------------------------------------------------------------------

# Comparative limit expressions are handled by the comparator checker, not bare negation.
_ZH_COMP_LIMIT_RE = re.compile(r"不(?:超过|高于|多于|低于|少于|小于|晚于|早于)")
_EN_COMP_LIMIT_RE = re.compile(r"\bno\s+(?:more|less|fewer|later|earlier)\s+than\b|\bnot\s+(?:more|less|fewer)\s+than\b", re.I)

_EN_NEG = re.compile(
    r"\b(?:no|not|never|neither|nor|none|nothing|nobody|nowhere|cannot|without|"
    r"unable|impossible|unlikely|lack\w*|fail\w*|refus\w*|den(?:y|ied|ies|ying)|"
    r"reject\w*|absen\w*|prevent\w*|prohibit\w*|ban(?:ned|s)?|forbid\w*|avoid\w*|"
    r"unnecessary|unapproved|invalid|incomplete|free\s+of|hardly|rarely|yet\s+to)\b|n['’]t\b",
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
_EN_DOUBLE_NEG_RE = re.compile(r"\b(?:not\s+un\w+|cannot\s+help|hardly\s+un\w+|not\s+impossible|not\s+unlikely)\b", re.I)
_ZH_RHETORICAL_RE = re.compile(r"难道[^。！？!?]{0,20}(?:不|没|非)[^。！？!?]{0,16}[吗呢]?[？?]\s*$")
# 严格命题否定（仅用于 unsourced_negation）：不因孤立的“不”字（如“不客气/时间不多了/不错/不大”）误判肯否翻转
_ZH_STRICT_NEG = re.compile(
    r"没(?:有)?(?!关系|事|问题)|沒(?:有)?(?!關係|事|問題)|"
    r"并未|並未|尚未|未(?:能|曾|获|经|被|通过|批准|签署|完成|达到|满足|确认|接受|同意)|"
    r"不会|不能|不得|不可(?:能|以)?|不应|不需要|不必|并不是|不是|并非|並?非(?!常)|"
    r"决不|绝不|从不|从未|不再|无法|無法|毫无|毫無|拒绝|否认|禁止|勿|莫"
)
_ZH_BARE_NEG = re.compile(
    r"不(?!(?:同(?!意)|[断少久仅但过管论妨如光错得禁免止只单凡]|斷|僅|過|論|錯|單))|"
    r"没|沒|未(?!来|來|必)|无(?!论|线|数)|無(?!論|線|數)|非(?!常)|勿|莫|"
    r"缺乏|缺少|欠缺|不足|不够|难以|很难|被拒(?!收)|拒绝|驳回|否决|否认|禁止|避免|失败|失效|无效|缺席|失去|取消|放弃"
)
_ZH_BARE_NEG_SRC = re.compile(
    r"不(?!(?:同(?!意)|[断少久仅但过管论妨如光错得禁免止只单凡]|斷|僅|過|論|錯|單))|"
    r"[没沒](?:有)?|未(?!来|來|必)|並?非(?!常)|并?非(?!常)|無(?:法|論?)|无(?:法)|"
    r"缺乏|缺少|欠缺|不足|不够|被拒(?!收)|拒绝|驳回|否决|否认|禁止"
)
_CLOSING_QUOTES = "\"'”’）)】」』》]"

_EN_CLAUSE_SPLIT_RE = re.compile(
    r"[,.!?;]+|\b(?:and|but|while|whereas|yet|however|because|since|cuz|'cause)\b", re.I
)
_ZH_CLAUSE_SPLIT_RE = re.compile(
    r"[，。！？；,;!?]+|(?:但是|可是|不过|然而|而且|并且|同时|因为|由于|但|而(?!且))"
)


def is_rhetorical_question(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    return bool(_ZH_RHETORICAL_RE.search(s) or _EN_RHETORICAL_YN.search(s))


def _strip_non_polarity_neg_tokens(text: str) -> str:
    cleaned = _ZH_COMP_LIMIT_RE.sub(" ", text)
    cleaned = _EN_COMP_LIMIT_RE.sub(" ", cleaned)
    cleaned = _ZH_QUESTION_RE.sub("", cleaned)
    cleaned = _ZH_DOUBLE_NEG_RE.sub("", cleaned)
    cleaned = _EN_DOUBLE_NEG_RE.sub("", cleaned)
    cleaned = _EN_TAG_QUESTION.sub("?", cleaned)
    cleaned = _EN_RHETORICAL_WHY_NOT.sub("", cleaned)
    return cleaned


def text_has_negation(text: str, *, is_target: bool = False) -> bool:
    if not text:
        return False
    cleaned = _strip_non_polarity_neg_tokens(text)
    if is_target:
        return bool(
            has_negative(cleaned)
            or negative_statement(cleaned)
            or _EN_NEG.search(cleaned)
            or _ZH_BARE_NEG.search(cleaned)
        )
    return bool(
        negative_statement(cleaned)
        or _EN_NEG.search(cleaned)
        or _ZH_BARE_NEG_SRC.search(cleaned)
    )


def text_has_strict_negation(text: str) -> bool:
    if not text:
        return False
    cleaned = _strip_non_polarity_neg_tokens(text)
    return bool(_EN_STRICT_NEG.search(cleaned) or _ZH_STRICT_NEG.search(cleaned))


def _split_clauses_with_spans(text: str) -> list[tuple[str, tuple[int, int]]]:
    s = text or ""
    if not s.strip():
        return []
    splitter = _ZH_CLAUSE_SPLIT_RE if _HAN.search(s) else _EN_CLAUSE_SPLIT_RE
    spans: list[tuple[str, tuple[int, int]]] = []
    pos = 0
    for m in splitter.finditer(s):
        # Do not split inside numeric commas like 800,000 or "March 21, 2027"
        tok = m.group(0)
        if tok == ",":
            if m.start() > 0 and m.end() < len(s) and s[m.start() - 1].isdigit() and s[m.end()].isdigit():
                continue
            if re.search(rf"\b{_EN_MONTH_ANY}\s+{_DAY_RE}$", s[:m.start()], re.I) and re.match(rf"\s*{_YEAR_RE}\b", s[m.end():]):
                continue
        if tok == ".":
            if m.start() > 0 and m.end() < len(s) and s[m.start() - 1].isdigit() and s[m.end()].isdigit():
                continue
            # Do not split on abbreviations like U.S. or Jan.
            if re.search(r"\b(?:U\.S|U\.K|E\.U|Mr|Mrs|Ms|Dr|Prof|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)$", s[:m.start()], re.I):
                continue
        seg = s[pos:m.start()].strip()
        if seg:
            seg_start = s.find(seg, pos, m.start())
            spans.append((seg, (seg_start, seg_start + len(seg))))
        pos = m.end()
    tail = s[pos:].strip()
    if tail:
        seg_start = s.find(tail, pos)
        spans.append((tail, (seg_start, seg_start + len(tail))))
    return spans or [(s.strip(), (0, len(s)))]


def _extract_anchors_for_span(
    text: str,
    span: tuple[int, int],
    dates: Sequence[DateFact],
    quarters: Sequence[QuarterFact],
) -> frozenset[str]:
    s, e = span
    chunk = text[s:e]
    anchors: set[str] = set()
    for name, pat in _ANCHOR_PATTERNS:
        if pat.search(chunk):
            anchors.add(name)
    for canon, abbr_pat, full_pat in _GEO_ENTITY_PATTERNS:
        if (abbr_pat is not None and abbr_pat.search(chunk)) or full_pat.search(chunk):
            anchors.add(f"GEO:{canon}")
    for d in dates:
        if d.span[0] >= s and d.span[1] <= e:
            if d.month is not None:
                anchors.add(f"MONTH:{d.month}")
            if d.year is not None:
                anchors.add(f"YEAR:{d.year}")
    for q in quarters:
        if q.span[0] >= s and q.span[1] <= e:
            anchors.add(f"Q:{q.quarter}")
    return frozenset(anchors)


# ---------------------------------------------------------------------------
# 4) Quantity & Direction Extraction (skipping consumed calendar/time spans)
# ---------------------------------------------------------------------------


def _parse_en_number_phrase(phrase: str) -> tuple[float, str, str] | None:
    """Returns (value, unit_family, canonical_unit) or None."""
    tokens = [t for t in re.split(r"[\s-]+", phrase.strip().lower()) if t and t != "and"]
    if not tokens:
        return None
    family, cunit = "", ""
    if len(tokens) >= 2 and tokens[-2] == "percentage" and tokens[-1].startswith("point"):
        family, cunit = "percentage_point", "pp"
        tokens = tokens[:-2]
    elif tokens[-1] == "percent":
        family, cunit = "percent", "%"
        tokens = tokens[:-1]
    if not tokens:
        return None
    if tokens == ["half"]:
        return 0.5, family, cunit
    if tokens == ["quarter"]:
        return 0.25, family, cunit
    if tokens == ["twice"]:
        return 2.0, "times", "times"
    if tokens == ["once"]:
        return 1.0, "times", "times"
    total = 0.0
    current = 0.0
    matched = False
    for tok in tokens:
        if tok in _EN_WORD_VALS:
            current += _EN_WORD_VALS[tok]
            matched = True
        elif tok == "hundred":
            current = (current or 1.0) * 100.0
            matched = True
        elif tok in _EN_SCALE_VALS:
            total += (current or 1.0) * _EN_SCALE_VALS[tok]
            current = 0.0
            matched = True
        else:
            return None
    if not matched:
        return None
    return total + current, family, cunit


_COMPOUND_RATE_AFTER_RE = re.compile(
    r"^(?:\s*(?:per\s+[A-Za-z]+|/\s*[A-Za-z]+|每[小时秒分钟天日周月年平方米公里米克千克公斤升人户次]))",
    re.I,
)
_UNKNOWN_UNIT_AFTER_RE = re.compile(
    r"^(?:[\s-]*(?:"
    r"°\s*[CFKcfk]?|℃|℉|"
    r"degrees?\s+(?:fahrenheit|celsius|kelvin|centigrade)\b|"
    r"(?:fahrenheit|celsius|kelvin)\b|"
    r"(?:kWh|MWh|GWh|Wh|kW|MW|GW|mAh|Ah|TB|GB|MB|KB|PB|TiB|GiB|MiB|KiB|"
    r"Hz|kHz|MHz|GHz|THz|mg|ug|µg|μg|ng|ml|mL|dL|mm|nm|um|µm|μm|km/h|m/s|"
    r"psi|mph|kph|rpm|fps|bps|kbps|Mbps|Gbps|kcal|kJ|MJ|mol|mmol|ppm|ppb|dB|"
    r"bar|bars|atm|Pa|kPa|MPa|GPa|oz|qt|pt|gal|yd|yds|sqft|sqm)\b|"
    r"(?:milligrams?|micrograms?|nanograms?|milliliters?|millilitres?|liters?|litres?|"
    r"millimeters?|millimetres?|micrometers?|nanometers?|kilowatts?|megawatts?|watts?|"
    r"kilowatt[-\s]?hours?|watt[-\s]?hours?|volts?|amperes?|amps?|joules?|calories?|"
    r"kilocalories?|knots?|acres?|hectares?|gallons?|ounces?|pints?|quarts?|yards?|"
    r"bytes?|kilobytes?|megabytes?|gigabytes?|terabytes?|petabytes?|hertz|decibels?)\b|"
    r"(?:摄氏度|华氏度|开尔文|千瓦时|兆瓦时|瓦时|兆瓦|千瓦|瓦特|微克|毫克|纳克|"
    r"毫升|公升|升(?!级|高|温|降|幅|值|迁|学)|毫米|微米|纳米|海里|加仑|盎司|品脱|"
    r"平方公里|平方米|平方厘米|立方米|立方厘米|公顷|亩|字节|千字节|兆字节|吉字节|太字节|"
    r"焦耳|千焦|卡路里|大卡|千卡|帕斯卡|千帕|兆帕|安培|毫安|伏特|千伏|赫兹|千赫|兆赫|吉赫|分贝|"
    r"每小时|每秒|每分钟)"
    r"))",
    re.I,
)


def _detect_unit_after(text: str, pos: int) -> tuple[str, str, float, int]:
    """Detect unit family right after a numeric token. Returns (family, canonical_unit, mult, consumed_len)."""
    tail = text[pos: pos + 32]
    for pat, fam, cunit, mult in _UNIT_SUFFIX_SPECS:
        m = pat.match(tail)
        if m:
            # 已知单位后面紧跟速率/复合分母（如 "meters per second", "公里每小时"）时不是单纯长度/时间
            if _COMPOUND_RATE_AFTER_RE.match(text[pos + m.end(): pos + m.end() + 24]):
                return "", "", 1.0, 0
            return fam, cunit, mult, m.end()
    return "", "", 1.0, 0


def _detect_unknown_unit_after(text: str, pos: int) -> tuple[str, int]:
    """Detect an unrecognized physical/storage/temperature/rate unit token (read-only, no conversion table)."""
    tail = text[pos: pos + 40]
    # 1) 已知简单单位 + 复合速率后缀（如 "meters per second", "公里每小时"）
    for pat, _fam, _cunit, _mult in _UNIT_SUFFIX_SPECS:
        m = pat.match(tail)
        if m:
            m_rate = _COMPOUND_RATE_AFTER_RE.match(tail[m.end():])
            if m_rate:
                end = m.end() + m_rate.end()
                return " ".join(tail[:end].strip().lower().split()), end
    # 2) 其他未内置换算的物理/存储/温度/SI 单位
    m_unk = _UNKNOWN_UNIT_AFTER_RE.match(tail)
    if m_unk:
        raw_u = " ".join(m_unk.group(0).strip().lower().split())
        return raw_u, m_unk.end()
    return "", 0


def _detect_currency_around(text: str, start: int, end: int) -> str:
    prefix = text[max(0, start - 6): start]
    suffix = text[end: min(len(text), end + 20)]
    for code, pat in _CURRENCY_PATTERNS:
        if pat.search(prefix) or pat.search(suffix):
            return code
    return ""


def _detect_comparator(text: str, start: int, end: int, clause_span: tuple[int, int]) -> str:
    cs, ce = clause_span
    before = text[max(cs, start - 24): start]
    after = text[end: min(ce, end + 16)]
    for code, pat in _COMP_BEFORE_PATTERNS:
        if pat.search(before):
            return code
    for code, pat in _COMP_AFTER_PATTERNS:
        if pat.search(after):
            return code
    return ""


def _clause_index_for_pos(pos: int, clauses: Sequence[ClauseFact]) -> int:
    for c in clauses:
        if c.span[0] <= pos <= c.span[1]:
            return c.index
    return 0


def _extract_quantities(
    text: str,
    consumed: Sequence[tuple[int, int]],
    clauses: Sequence[ClauseFact],
    *,
    for_target: bool = False,
) -> list[QuantityFact]:
    out: list[QuantityFact] = []
    qty_taken: list[tuple[int, int]] = list(consumed)

    def make_fact(
        val: float,
        fam: str,
        cunit: str,
        mult: float,
        is_strong: bool,
        span: tuple[int, int],
        unit_end: int,
        raw: str,
        unit_unknown: bool = False,
        unknown_unit_raw: str = "",
    ) -> QuantityFact:
        cidx = _clause_index_for_pos(span[0], clauses)
        cspan = clauses[cidx].span if clauses else (0, len(text))
        curr = _detect_currency_around(text, span[0], unit_end) if (fam == "" and not unit_unknown) else ""
        if curr:
            fam = "currency"
            cunit = curr
        comp = _detect_comparator(text, span[0], unit_end, cspan)
        anchors = clauses[cidx].anchors if clauses else frozenset()
        return QuantityFact(
            value=val,
            unit_family=fam,
            canonical_unit=cunit,
            canonical_value=val * mult,
            is_strong=is_strong,
            span=(span[0], unit_end),
            raw=raw,
            comparator=comp,
            currency=curr,
            clause_idx=cidx,
            anchors=anchors,
            unit_unknown=unit_unknown,
            unknown_unit_raw=unknown_unit_raw,
        )

    # 1) Arabic numerals
    for m in _ARABIC_QTY_RE.finditer(text):
        span = m.span()
        if _overlaps(span, qty_taken):
            continue
        pct_prefix = bool(m.group(1))
        num_str = m.group(2).replace(",", "").replace("−", "-")
        scale_raw = (m.group(3) or "").strip().lower()
        try:
            val = float(num_str)
        except ValueError:
            continue
        fam, cunit, mult = "", "", 1.0
        unit_unknown = False
        unknown_unit_raw = ""
        unit_end = m.end()
        if scale_raw in _PP_SCALES:
            fam, cunit = "percentage_point", "pp"
        elif pct_prefix or scale_raw in _PCT_SCALES:
            fam, cunit = "percent", "%"
        elif scale_raw == "‰":
            fam, cunit = "permille", "‰"
        else:
            if scale_raw in _SCALE_MULT:
                val *= _SCALE_MULT[scale_raw]
            dfam, dcunit, dmult, dlen = _detect_unit_after(text, unit_end)
            if dfam:
                fam, cunit, mult = dfam, dcunit, dmult
                unit_end += dlen
            else:
                unk_u, ulen = _detect_unknown_unit_after(text, unit_end)
                if unk_u:
                    unit_unknown = True
                    unknown_unit_raw = unk_u
                    unit_end += ulen
        out.append(
            make_fact(
                val, fam, cunit, mult, True, span, unit_end, text[span[0]:unit_end],
                unit_unknown=unit_unknown, unknown_unit_raw=unknown_unit_raw,
            )
        )
        qty_taken.append((span[0], unit_end))

    # 2) Chinese written numerals
    for m in _ZH_NUM_SPAN_RE.finditer(text):
        span = m.span()
        if _overlaps(span, qty_taken):
            continue
        pct_prefix = bool(m.group(1))
        num_span = m.group(2)
        cheng = bool(m.group(3))
        if num_span in ("百", "千", "万", "亿") and not pct_prefix and not cheng:
            continue
        end_pos = m.end()
        nxt = text[end_pos: end_pos + 1]
        prev_ch = text[m.start() - 1: m.start()] if m.start() > 0 else ""
        # Skip ordinal "第一/第二..." (handled as anchors, not quantities)
        if prev_ch == "第" and not pct_prefix and not cheng:
            continue
        if num_span == "一" and not pct_prefix and not cheng:
            if for_target or (nxt in _ZH_INDEF_YI_FOLLOW):
                continue
        if num_span in ("两", "二") and not pct_prefix and not cheng and for_target:
            # Keep "两次" (explicit count 2), filter vague "两三/两下/两边/两面/两者"
            if nxt in ("三", "下", "边", "面", "者"):
                continue
        if len(num_span) == 1 and num_span == "零" and for_target:
            if nxt in ("售", "件", "食", "花", "钱", "星", "散", "碎", "乱", "落", "头", "丁", "工", "用") or prev_ch in ("凋", "飘", "孤", "零"):
                continue
        val = _parse_zh_number(num_span)
        if val is None:
            continue
        fam, cunit, mult = "", "", 1.0
        unit_end = end_pos
        if cheng:
            val *= 10.0
            fam, cunit = "percent", "%"
        elif pct_prefix:
            fam, cunit = "percent", "%"
        else:
            dfam, dcunit, dmult, dlen = _detect_unit_after(text, unit_end)
            if dfam:
                fam, cunit, mult = dfam, dcunit, dmult
                unit_end += dlen
        # Explicit Chinese counts (e.g. 六家, 九家, 两次, 四小时, 三台) are strong when >1 or with unit/classifier
        is_strong = bool(pct_prefix or cheng or fam or (val >= 2))
        out.append(make_fact(val, fam, cunit, mult, is_strong, span, unit_end, text[span[0]:unit_end]))
        qty_taken.append((span[0], unit_end))

    if "一半" in text:
        idx = text.find("一半")
        if not _overlaps((idx, idx + 2), qty_taken):
            out.append(make_fact(0.5, "", "", 1.0, False, (idx, idx + 2), idx + 2, "一半"))

    # 3) English written numerals (including hyphenated compounds like "four-hour")
    for m in _EN_NUM_WORD_RE.finditer(text):
        span = m.span()
        if _overlaps(span, qty_taken):
            continue
        phrase = m.group(0).strip().lower()
        if for_target and phrase in ("one", "second", "once", "first"):
            continue
        # Skip ordinal words acting as subject identifiers (e.g. "first request", "second plan")
        if phrase in ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth"):
            continue
        if phrase == "quarter":
            before_q = text[max(0, span[0] - 20): span[0]]
            after_q = text[span[1]: min(len(text), span[1] + 16)]
            if not (
                re.search(r"(?:^|[\s,(])(?:a|one)\s+$", before_q, re.I)
                or re.match(r"^\s+(?:of|past|to|mile|inch|hour|pound|liter|litre|cup|teaspoon|tablespoon)\b", after_q, re.I)
            ):
                continue
        parsed = _parse_en_number_phrase(phrase)
        if parsed is None:
            continue
        val, fam, cunit = parsed
        mult = 1.0
        unit_end = m.end()
        if not fam:
            dfam, dcunit, dmult, dlen = _detect_unit_after(text, unit_end)
            if dfam:
                fam, cunit, mult = dfam, dcunit, dmult
                unit_end += dlen
        is_strong = phrase not in _EN_WEAK_NUM_WORDS
        out.append(make_fact(val, fam, cunit, mult, is_strong, span, unit_end, text[span[0]:unit_end]))
        qty_taken.append((span[0], unit_end))

    out.sort(key=lambda q: q.span[0])
    return out


def _extract_geo_directions(text: str) -> tuple[tuple[str, str], ...]:
    """Extract explicit directional geo pairs: from A to B / 从A到B."""
    found: list[tuple[str, str]] = []
    # Locate all geo mentions with spans
    mentions: list[tuple[int, int, str]] = []
    for canon, abbr_pat, full_pat in _GEO_ENTITY_PATTERNS:
        for pat in (abbr_pat, full_pat):
            if pat is None:
                continue
            for m in pat.finditer(text):
                mentions.append((m.start(), m.end(), canon))
    mentions.sort()
    # Deduplicate overlapping mentions
    clean: list[tuple[int, int, str]] = []
    for s, e, c in mentions:
        if clean and s < clean[-1][1]:
            continue
        clean.append((s, e, c))

    for i in range(len(clean) - 1):
        s1, e1, g1 = clean[i]
        s2, e2, g2 = clean[i + 1]
        if g1 == g2:
            continue
        before1 = text[max(0, s1 - 12): s1]
        between = text[e1: s2]
        # EN: from <G1> to <G2>
        if re.search(r"\bfrom\s+$", before1, re.I) and re.match(r"^\s+to\s+$", between, re.I):
            found.append((g1, g2))
            continue
        # ZH: 从/由 <G1> [移动动词]到/至/往 <G2> (e.g. 从东京改到巴黎, 从上海航行到伦敦, 由北京飞往深圳)
        if re.search(r"(?:从|由)\s*$", before1) and re.match(
            r"^\s*[\u3400-\u9fff]{0,4}(?:到|至|往)\s*$",
            between,
        ):
            found.append((g1, g2))
    return tuple(found)


def _extract_value_ranges(text: str, quantities: Sequence[QuantityFact]) -> tuple[tuple[float, float, str], ...]:
    """Extract ordered numeric ranges: from <Q1> to <Q2> / 从<Q1>增加到<Q2>."""
    ranges: list[tuple[float, float, str]] = []
    for i in range(len(quantities) - 1):
        q1, q2 = quantities[i], quantities[i + 1]
        if q1.clause_idx != q2.clause_idx:
            continue
        if q1.unit_family and q2.unit_family and q1.unit_family != q2.unit_family:
            continue
        before1 = text[max(0, q1.span[0] - 12): q1.span[0]]
        between = text[q1.span[1]: q2.span[0]]
        is_en = bool(re.search(r"\bfrom\s+$", before1, re.I) and re.match(r"^\s+to\s+$", between, re.I))
        is_zh = bool(
            re.search(r"(?:从|由)\s*$", before1)
            and re.match(
                r"^\s*(?:增加到|增长到|上升到|上涨到|提高到|提升到|增至|升至|涨至|"
                r"减少到|下降到|下跌到|降低到|回落到|降至|跌至|减至|变动到|变为|变成|到|至)\s*$",
                between,
            )
        )
        if is_en or is_zh:
            fam = q1.unit_family or q2.unit_family
            ranges.append((q1.canonical_value, q2.canonical_value, fam))
    return tuple(ranges)


def _extract_trends(text: str) -> frozenset[str]:
    trends: set[str] = set()
    if _TREND_UP_RE.search(text):
        trends.add("up")
    if _TREND_DOWN_RE.search(text):
        # Disambiguate "declined" as refusal (e.g. "offer was declined", "request was declined") vs numeric trend
        has_non_refusal_down = False
        for m in _TREND_DOWN_RE.finditer(text):
            w = m.group(0).lower()
            if w.startswith("decline"):
                before = text[max(0, m.start() - 24): m.start()].lower()
                if re.search(r"\b(?:was|were|been|is|are|has\s+been)\s+$", before):
                    continue
            has_non_refusal_down = True
            break
        if has_non_refusal_down:
            trends.add("down")
    return frozenset(trends)


def extract_currencies(text: str) -> set[str]:
    if not text:
        return set()
    return {code for code, pat in _CURRENCY_PATTERNS if pat.search(text)}


def extract_geo_entities(text: str) -> set[str]:
    if not text:
        return set()
    found: set[str] = set()
    for canon, abbr_pat, full_pat in _GEO_ENTITY_PATTERNS:
        if (abbr_pat is not None and abbr_pat.search(text)) or full_pat.search(text):
            found.add(canon)
    return found


def extract_snapshot(text: str, *, for_target: bool = False) -> FactSnapshot:
    s = (text or "").strip()
    if not s:
        return FactSnapshot(
            text="", dates=(), quarters=(), times=(), consumed_spans=(),
            quantities=(), currencies=frozenset(), geo_entities=frozenset(),
            geo_directions=(), value_ranges=(), trends=frozenset(),
            clauses=(), has_vague_qty=False,
        )
    taken: list[tuple[int, int]] = []
    quarters = _extract_quarters(s, taken)
    times = _extract_times(s, taken)
    dates = _extract_dates(s, taken)
    _extract_weekdays(s, taken)
    consumed = _merge_spans(taken)

    raw_clauses = _split_clauses_with_spans(s)
    clauses: list[ClauseFact] = []
    for idx, (ctext, cspan) in enumerate(raw_clauses):
        anchors = _extract_anchors_for_span(s, cspan, dates, quarters)
        is_neg = text_has_negation(ctext, is_target=for_target)
        clauses.append(ClauseFact(index=idx, text=ctext, span=cspan, is_negative=is_neg, anchors=anchors))

    quantities = _extract_quantities(s, consumed, clauses, for_target=for_target)
    currencies = frozenset(extract_currencies(s))
    geos = frozenset(extract_geo_entities(s))
    geo_dirs = _extract_geo_directions(s)
    val_ranges = _extract_value_ranges(s, quantities)
    trends = _extract_trends(s)
    has_vague = bool(_VAGUE_QTY_RE.search(s))

    return FactSnapshot(
        text=s,
        dates=tuple(dates),
        quarters=tuple(quarters),
        times=tuple(times),
        consumed_spans=consumed,
        quantities=tuple(quantities),
        currencies=currencies,
        geo_entities=geos,
        geo_directions=geo_dirs,
        value_ranges=val_ranges,
        trends=trends,
        clauses=tuple(clauses),
        has_vague_qty=has_vague,
    )


def extract_quantities_compat(text: str, *, for_target: bool = False) -> list[tuple[float, str, bool]]:
    """Backward-compatible wrapper returning ``[(value, unit_family, is_strong)]``
    with calendar/time/quarter spans already excluded."""
    snap = extract_snapshot(text, for_target=for_target)
    out: list[tuple[float, str, bool]] = []
    for q in snap.quantities:
        unit = "%" if q.unit_family == "percent" else ("‰" if q.unit_family == "permille" else q.canonical_unit)
        out.append((q.value, unit, q.is_strong))
    return out


# ---------------------------------------------------------------------------
# 5) Matching & Verification Logic
# ---------------------------------------------------------------------------


def _dates_compatible(src: DateFact, tgt: DateFact, *, is_final: bool) -> bool:
    # Year check
    if src.year is not None and tgt.year is not None:
        if src.year != tgt.year:
            return False
    elif is_final and (src.year is not None) != (tgt.year is not None):
        return False

    # Ambiguous numeric MD check (e.g. 03/04 vs 3月4日 or 4月3日)
    if src.ambiguous_md is not None and tgt.ambiguous_md is not None:
        return set(src.ambiguous_md) == set(tgt.ambiguous_md)
    if src.ambiguous_md is not None:
        if tgt.month is not None and tgt.day is not None:
            a, b = src.ambiguous_md
            return (tgt.month, tgt.day) in ((a, b), (b, a))
        return not is_final
    if tgt.ambiguous_md is not None:
        if src.month is not None and src.day is not None:
            a, b = tgt.ambiguous_md
            return (src.month, src.day) in ((a, b), (b, a))
        return not is_final

    # Month check
    if src.month is not None and tgt.month is not None:
        if src.month != tgt.month:
            return False
    elif is_final and (src.month is not None) != (tgt.month is not None):
        return False
    elif not is_final and src.month is None and tgt.month is not None:
        return False

    # Day check
    if src.day is not None and tgt.day is not None:
        if src.day != tgt.day:
            return False
    elif is_final and (src.day is not None) != (tgt.day is not None):
        return False
    elif not is_final and src.day is None and tgt.day is not None:
        return False

    return True


def _bipartite_max_match(n_left: int, n_right: int, edges: list[list[int]]) -> int:
    match_r = [-1] * n_right

    def dfs(u: int, seen: list[bool]) -> bool:
        for v in edges[u]:
            if seen[v]:
                continue
            seen[v] = True
            if match_r[v] == -1 or dfs(match_r[v], seen):
                match_r[v] = u
                return True
        return False

    matched = 0
    for u in range(n_left):
        if dfs(u, [False] * n_right):
            matched += 1
    return matched


def _date_subsumed_by(coarse: DateFact, specific: DateFact) -> bool:
    """True when ``coarse`` is a less specific restatement of ``specific`` (e.g. '6月份' -> '6月15日')."""
    if coarse.ambiguous_md is not None or specific.ambiguous_md is not None:
        return False
    if coarse.year is not None and specific.year != coarse.year:
        return False
    if coarse.month is not None and specific.month != coarse.month:
        return False
    if coarse.day is not None and specific.day != coarse.day:
        return False
    return (
        (coarse.year is None and specific.year is not None)
        or (coarse.month is None and specific.month is not None)
        or (coarse.day is None and specific.day is not None)
    )


def _check_dates(src: FactSnapshot, tgt: FactSnapshot, *, is_final: bool) -> str:
    if not src.dates and not tgt.dates:
        return ""
    has_calendar_md = any(
        (d.month is not None or d.day is not None or d.ambiguous_md is not None)
        for d in (*src.dates, *tgt.dates)
    )
    if tgt.dates and not src.dates:
        return "date_mismatch" if has_calendar_md else "ungrounded_number"
    if is_final and src.dates and not tgt.dates:
        return "date_mismatch" if has_calendar_md else "missing_number"
    # Semantic coverage (not raw mention multiplicity):
    # - Every target date must be compatible with at least one source date.
    # - On final, every source date must be covered by a compatible target date,
    #   or be a coarser restatement of a more specific source date that IS covered.
    for td in tgt.dates:
        if not any(_dates_compatible(sd, td, is_final=is_final) for sd in src.dates):
            return "date_mismatch" if has_calendar_md else "ungrounded_number"
    if is_final:
        covered_src = [
            any(_dates_compatible(sd, td, is_final=True) for td in tgt.dates)
            for sd in src.dates
        ]
        for i, sd in enumerate(src.dates):
            if covered_src[i]:
                continue
            if any(
                covered_src[j] and _date_subsumed_by(sd, sd_other)
                for j, sd_other in enumerate(src.dates)
                if j != i
            ):
                continue
            return "date_mismatch" if has_calendar_md else "missing_number"
    return ""


def _quarters_compatible(src: QuarterFact, tgt: QuarterFact, *, is_final: bool) -> bool:
    if src.quarter != tgt.quarter:
        return False
    if src.year is not None and tgt.year is not None and src.year != tgt.year:
        return False
    if is_final and (src.year is not None) != (tgt.year is not None):
        return False
    return True


def _check_quarters(src: FactSnapshot, tgt: FactSnapshot, *, is_final: bool) -> str:
    if not src.quarters and not tgt.quarters:
        return ""
    if tgt.quarters and not src.quarters:
        return "quarter_mismatch"
    if is_final and src.quarters and not tgt.quarters:
        return "quarter_mismatch"
    edges = [
        [j for j, sq in enumerate(src.quarters) if _quarters_compatible(sq, tq, is_final=is_final)]
        for tq in tgt.quarters
    ]
    matched = _bipartite_max_match(len(tgt.quarters), len(src.quarters), edges)
    if matched < len(tgt.quarters):
        return "quarter_mismatch"
    if is_final and matched < len(src.quarters):
        return "quarter_mismatch"
    return ""


def _times_compatible(src: TimeFact, tgt: TimeFact) -> tuple[bool, str]:
    if src.minute != tgt.minute:
        return False, "time_mismatch"
    if src.hour24 is not None and tgt.hour24 is not None:
        if src.hour24 == tgt.hour24:
            return True, ""
        if src.hour12 == tgt.hour12 and src.period and tgt.period and src.period != tgt.period:
            return False, "time_period_mismatch"
        return False, "time_mismatch"
    # One side is 12h without am/pm
    if src.hour12 is not None and tgt.hour12 is not None and src.hour12 == tgt.hour12:
        if src.period and tgt.period and src.period != tgt.period:
            return False, "time_period_mismatch"
        return True, ""
    return False, "time_mismatch"


def _check_times(src: FactSnapshot, tgt: FactSnapshot, *, is_final: bool) -> str:
    if not src.times and not tgt.times:
        return ""
    if tgt.times and not src.times:
        return "time_mismatch"
    if is_final and src.times and not tgt.times:
        return "time_mismatch"
    # Check for explicit AM/PM inversion first so we report the precise error code
    for tt in tgt.times:
        any_ok = False
        saw_period_flip = False
        for st in src.times:
            ok, reason = _times_compatible(st, tt)
            if ok:
                any_ok = True
                break
            if reason == "time_period_mismatch":
                saw_period_flip = True
        if not any_ok:
            return "time_period_mismatch" if saw_period_flip else "time_mismatch"
    edges = [
        [j for j, st in enumerate(src.times) if _times_compatible(st, tt)[0]]
        for tt in tgt.times
    ]
    matched = _bipartite_max_match(len(tgt.times), len(src.times), edges)
    if matched < len(tgt.times) or (is_final and matched < len(src.times)):
        return "time_mismatch"
    return ""


def _qty_equivalent(a: QuantityFact, b: QuantityFact) -> bool:
    # Percentage vs percentage points are strictly distinct unit families!
    if {a.unit_family, b.unit_family} == {"percent", "percentage_point"}:
        return False
    # 未知单位不得与另一个未知单位或不同量纲视作相等；仅当两者字面未知单位完全相同时才按同单位比值。
    if a.unit_unknown or b.unit_unknown:
        if a.unit_unknown and b.unit_unknown and a.unknown_unit_raw == b.unknown_unit_raw:
            return math.isclose(a.value, b.value, rel_tol=1e-4, abs_tol=1e-6)
        return False
    # If both have an explicit non-empty unit family, families must match
    if a.unit_family and b.unit_family:
        if a.unit_family != b.unit_family:
            return False
        if a.unit_family == "currency" and a.currency and b.currency and a.currency != b.currency:
            return False
        # 同单位保持严格公差；跨单位制换算（如 miles -> km）允许常规口译四舍五入（1.5%）。
        tol = 1e-3 if a.canonical_unit == b.canonical_unit else 0.015
        return math.isclose(a.canonical_value, b.canonical_value, rel_tol=tol, abs_tol=1e-6)
    # 0.5 <-> 50%, 0.25 <-> 25%
    if a.unit_family == "percent" and b.unit_family == "":
        return math.isclose(a.value / 100.0, b.value, rel_tol=1e-4, abs_tol=1e-6) or math.isclose(a.value, b.value, rel_tol=1e-4, abs_tol=1e-6)
    if b.unit_family == "percent" and a.unit_family == "":
        return math.isclose(b.value / 100.0, a.value, rel_tol=1e-4, abs_tol=1e-6) or math.isclose(a.value, b.value, rel_tol=1e-4, abs_tol=1e-6)
    return math.isclose(a.value, b.value, rel_tol=1e-4, abs_tol=1e-6)


def _qty_unknown_uncomparable(a: QuantityFact, b: QuantityFact) -> bool:
    """任一侧为未知单位且两者不属同一字面未知单位时，对应关系不清，保留回包而不误判冲突。"""
    if not (a.unit_unknown or b.unit_unknown):
        return False
    if a.unit_unknown and b.unit_unknown and a.unknown_unit_raw and a.unknown_unit_raw == b.unknown_unit_raw:
        return False
    return True


def _compound_family_sum_matches(
    src_qtys: Sequence[QuantityFact], tgt_qtys: Sequence[QuantityFact], fam: str
) -> bool:
    """同一已知量纲的复合拆分求和匹配（如 1.5 hours <-> 1小时30分钟）。"""
    if not fam or fam not in ("time", "length", "weight"):
        return False
    s_vals = [q.canonical_value for q in src_qtys if q.unit_family == fam and not q.unit_unknown]
    t_vals = [q.canonical_value for q in tgt_qtys if q.unit_family == fam and not q.unit_unknown]
    if not s_vals or not t_vals or (len(s_vals) == 1 and len(t_vals) == 1):
        return False
    return math.isclose(sum(s_vals), sum(t_vals), rel_tol=0.015, abs_tol=1e-6)


def _qty_unit_conflict(a: QuantityFact, b: QuantityFact) -> bool:
    """True when two quantities share the same raw number but disagree on unit family or unit scale."""
    if not math.isclose(a.value, b.value, rel_tol=1e-4, abs_tol=1e-6):
        return False
    if {a.unit_family, b.unit_family} == {"percent", "percentage_point"}:
        return True
    if a.unit_family and b.unit_family:
        if a.unit_family != b.unit_family:
            return True
        if not math.isclose(a.canonical_value, b.canonical_value, rel_tol=1e-3, abs_tol=1e-6):
            return True
    return False


def _comparators_conflict(c1: str, c2: str) -> bool:
    if not c1 or not c2:
        return False
    upper = {"lt", "le"}
    lower = {"gt", "ge"}
    return (c1 in upper and c2 in lower) or (c1 in lower and c2 in upper)


def _check_quantities_and_bindings(
    src: FactSnapshot,
    tgt: FactSnapshot,
    *,
    is_final: bool,
    committed_snap: FactSnapshot | None = None,
) -> str:
    # 1) Check each target quantity against source (and draft-only committed exemptions)
    committed_qtys = committed_snap.quantities if (committed_snap is not None and not is_final) else ()
    compound_ok_fams = {
        fam for fam in ("time", "length", "weight")
        if _compound_family_sum_matches(src.quantities, tgt.quantities, fam)
    }
    for tq in tgt.quantities:
        if tq.unit_family in compound_ok_fams:
            continue
        if committed_qtys and any(_qty_equivalent(tq, cq) for cq in committed_qtys):
            continue
        if any(_qty_equivalent(tq, sq) for sq in src.quantities):
            continue
        # 未知单位与不同单位间对应关系不清（如 2 kWh -> 2000 瓦时、32°F -> 0°C、1 TB -> 1000 GB）：
        # 保留回包，不误报 ungrounded_number；同字面未知单位（2 kWh -> 5 kWh）仍按明确冲突拦截。
        if any(_qty_unknown_uncomparable(tq, sq) for sq in src.quantities):
            continue
        # Distinguish unit mismatch (same raw number, conflicting unit) from ungrounded number
        if any(_qty_unit_conflict(tq, sq) for sq in src.quantities):
            return "unit_mismatch"
        if not tq.is_strong and src.has_vague_qty:
            continue
        return "ungrounded_number"

    # 2) Multiplicity check: match target quantities to distinct source quantities
    if tgt.quantities and src.quantities:
        tgt_check = [
            tq for tq in tgt.quantities
            if tq.unit_family not in compound_ok_fams
            and not (committed_qtys and any(_qty_equivalent(tq, cq) for cq in committed_qtys))
            and not (not tq.is_strong and src.has_vague_qty and not any(_qty_equivalent(tq, sq) for sq in src.quantities))
            and not (not any(_qty_equivalent(tq, sq) for sq in src.quantities) and any(_qty_unknown_uncomparable(tq, sq) for sq in src.quantities))
        ]
        if tgt_check:
            edges = [
                [j for j, sq in enumerate(src.quantities) if _qty_equivalent(tq, sq)]
                for tq in tgt_check
            ]
            matched = _bipartite_max_match(len(tgt_check), len(src.quantities), edges)
            if matched < len(tgt_check):
                return "ungrounded_number"

    if is_final:
        strong_src = [
            sq for sq in src.quantities
            if sq.is_strong
            and sq.unit_family not in compound_ok_fams
            and not (not any(_qty_equivalent(sq, tq) for tq in tgt.quantities) and any(_qty_unknown_uncomparable(sq, tq) for tq in tgt.quantities))
        ]
        if strong_src:
            edges = [
                [j for j, tq in enumerate(tgt.quantities) if _qty_equivalent(sq, tq)]
                for sq in strong_src
            ]
            matched = _bipartite_max_match(len(strong_src), len(tgt.quantities), edges)
            if matched < len(strong_src):
                # Check if any unmatched strong source quantity had a unit conflict
                for idx, sq in enumerate(strong_src):
                    if not edges[idx] and any(_qty_unit_conflict(sq, tq) for tq in tgt.quantities):
                        return "unit_mismatch"
                return "missing_number"

    # 3) Comparator conflict check on matched quantities
    for tq in tgt.quantities:
        if not tq.comparator:
            continue
        eq_srcs = [sq for sq in src.quantities if _qty_equivalent(tq, sq)]
        if eq_srcs and all(sq.comparator and _comparators_conflict(sq.comparator, tq.comparator) for sq in eq_srcs):
            return "comparator_mismatch"

    # 4) Anchor -> Quantity binding check (survives clause reordering, catches swaps!)
    # Only enforce on anchors that appear uniquely in one clause on both sides and carry quantities.
    if len(src.quantities) >= 2 and len(tgt.quantities) >= 2:
        src_anchor_qtys: dict[str, list[QuantityFact]] = {}
        tgt_anchor_qtys: dict[str, list[QuantityFact]] = {}
        src_anchor_clauses: dict[str, set[int]] = {}
        tgt_anchor_clauses: dict[str, set[int]] = {}
        for sq in src.quantities:
            for a in sq.anchors:
                src_anchor_qtys.setdefault(a, []).append(sq)
                src_anchor_clauses.setdefault(a, set()).add(sq.clause_idx)
        for tq in tgt.quantities:
            for a in tq.anchors:
                tgt_anchor_qtys.setdefault(a, []).append(tq)
                tgt_anchor_clauses.setdefault(a, set()).add(tq.clause_idx)

        # Restrict to discriminating anchors (anchors that appear in a single clause, not shared across all clauses)
        common_anchors = set(src_anchor_qtys) & set(tgt_anchor_qtys)
        # 单一共享对象锚点在同句枚举并列数量（如 "Prices are 15 dollars and 50 dollars." -> "价格分别是50美元和15美元。"）
        # 仅发生并列调序而非多对象错绑；只有存在 >=2 个对象锚点或双侧多子句独立绑定时才判 binding_mismatch。
        distinct_src_anchors = {a for a, cs in src_anchor_clauses.items() if len(cs) == 1}
        distinct_tgt_anchors = {a for a, cs in tgt_anchor_clauses.items() if len(cs) == 1}
        if len(distinct_src_anchors & distinct_tgt_anchors) >= 2 or (
            len(src_anchor_clauses) >= 2 and len(tgt_anchor_clauses) >= 2
        ):
            for a in common_anchors:
                if len(src_anchor_clauses[a]) != 1 or len(tgt_anchor_clauses[a]) != 1:
                    continue
                # Also ensure this anchor isn't the same across every single quantity in the sentence
                if len(src_anchor_qtys[a]) == len(src.quantities) and len(tgt_anchor_qtys[a]) == len(tgt.quantities):
                    continue
                s_list = src_anchor_qtys[a]
                t_list = tgt_anchor_qtys[a]
                # Every target quantity bound to anchor `a` must match some source quantity bound to `a`
                if any(not any(_qty_equivalent(tq, sq) for sq in s_list) for tq in t_list):
                    return "binding_mismatch"

    return ""


def _check_directions_and_trends(src: FactSnapshot, tgt: FactSnapshot) -> str:
    # 1) Geo direction inversion (from A to B vs from B to A)
    if src.geo_directions and tgt.geo_directions:
        for sg1, sg2 in src.geo_directions:
            if (sg2, sg1) in tgt.geo_directions and (sg1, sg2) not in tgt.geo_directions:
                return "direction_mismatch"

    # 2) Numeric range inversion (from 800,000 to 900,000 vs from 900,000 to 800,000)
    if src.value_ranges and tgt.value_ranges:
        for sv1, sv2, sfam in src.value_ranges:
            if math.isclose(sv1, sv2, rel_tol=1e-4, abs_tol=1e-6):
                continue
            for tv1, tv2, tfam in tgt.value_ranges:
                if sfam and tfam and sfam != tfam:
                    continue
                if math.isclose(sv1, tv2, rel_tol=1e-3, abs_tol=1e-6) and math.isclose(sv2, tv1, rel_tol=1e-3, abs_tol=1e-6):
                    return "direction_mismatch"

    # 3) Trend polarity inversion (only up vs only down, when neither side negates the trend)
    if len(src.trends) == 1 and len(tgt.trends) == 1 and src.trends != tgt.trends:
        if not text_has_negation(src.text) and not text_has_negation(tgt.text, is_target=True):
            return "trend_mismatch"

    return ""


def check_negation_alignment(
    raw_source: str,
    full_target: str,
    *,
    committed_source: str = "",
    new_src: str = "",
    tail_target: str = "",
    is_final: bool = True,
    src_snap: FactSnapshot | None = None,
    tgt_snap: FactSnapshot | None = None,
) -> str:
    """Bidirectional clause-level negation & polarity binding check (reuses pre-extracted snapshots).

    Returns ``""`` if ok, or one of:
    - ``"missing_negation"``
    - ``"unsourced_negation"``
    - ``"negation_scope_mismatch"``
    """
    src = (raw_source or "").strip()
    tgt = (full_target or "").strip()
    if not src or not tgt:
        return ""

    # Rhetorical question preservation (e.g. "Isn't that great?" -> "那太棒了吧？")
    if is_rhetorical_question(src) and tgt.rstrip().rstrip(_CLOSING_QUOTES).endswith(("?", "？")):
        return ""
    if is_rhetorical_question(src) or is_rhetorical_question(tgt):
        if tgt.rstrip().rstrip(_CLOSING_QUOTES).endswith(("?", "？")):
            return ""

    if src_snap is None:
        src_snap = extract_snapshot(src, for_target=False)
    if tgt_snap is None:
        tgt_snap = extract_snapshot(tgt, for_target=True)

    # 1) Clause-level anchor -> polarity binding (survives reordering, catches negation shift!)
    src_anchor_map: dict[str, list[ClauseFact]] = {}
    tgt_anchor_map: dict[str, list[ClauseFact]] = {}
    for sc in src_snap.clauses:
        for a in sc.anchors:
            src_anchor_map.setdefault(a, []).append(sc)
    for tc in tgt_snap.clauses:
        for a in tc.anchors:
            tgt_anchor_map.setdefault(a, []).append(tc)

    if len(src_snap.clauses) >= 2 and len(tgt_snap.clauses) >= 1:
        for a in set(src_anchor_map) & set(tgt_anchor_map):
            if len(src_anchor_map[a]) == 1 and len(tgt_anchor_map[a]) == 1:
                sc = src_anchor_map[a][0]
                tc = tgt_anchor_map[a][0]
                if sc.is_negative != tc.is_negative:
                    return "negation_scope_mismatch"

    src_neg_total = sum(1 for c in src_snap.clauses if c.is_negative)
    tgt_neg_total = sum(1 for c in tgt_snap.clauses if c.is_negative)

    # 2) Unsourced negation: single-sided negation without clause-anchor correspondence
    #    is insufficient to prove polarity inversion (e.g. "unrelieved stress" -> "无法缓解的压力").
    #    Only reject when a unique shared subject/entity/concept anchor flips from affirmative to strict negation.
    if src_neg_total == 0 and not text_has_negation(src, is_target=False):
        if not (_ZH_DOUBLE_NEG_RE.search(src) or _EN_DOUBLE_NEG_RE.search(src)):
            for a in set(src_anchor_map) & set(tgt_anchor_map):
                if len(src_anchor_map[a]) == 1 and len(tgt_anchor_map[a]) == 1:
                    sc = src_anchor_map[a][0]
                    tc = tgt_anchor_map[a][0]
                    if not sc.is_negative and tc.is_negative and text_has_strict_negation(tc.text):
                        return "unsourced_negation"

    # 3) Missing negation (final or incremental new_src)
    if is_final:
        check_new = new_src if new_src else src
        src_has_neg = (src_neg_total > 0) if (check_new == src) else text_has_negation(check_new, is_target=False)
        if src_has_neg:
            if tgt_neg_total == 0 and not text_has_negation(tgt, is_target=True):
                return "missing_negation"
            if (
                committed_source
                and text_has_negation(committed_source, is_target=False)
                and tail_target
                and not text_has_negation(tail_target, is_target=True)
            ):
                return "missing_negation"
        if len(src_snap.clauses) >= 2 and src_neg_total >= 2:
            if len(tgt_snap.clauses) >= 2 and tgt_neg_total < src_neg_total:
                return "missing_negation"

    return ""


def check_facts(
    raw_source: str,
    full_target: str,
    *,
    terms: Sequence[TermHint] = (),
    is_final: bool = True,
    committed_target: str = "",
    src_snap: FactSnapshot | None = None,
    tgt_snap: FactSnapshot | None = None,
    committed_snap: FactSnapshot | None = None,
    check_negation: bool = True,
) -> str:
    """Unified structured factual integrity check (single-pass snapshot reuse).

    Returns empty string ``""`` when valid, or a specific machine-readable error code:
    - ``"date_mismatch"``
    - ``"quarter_mismatch"``
    - ``"time_period_mismatch"`` / ``"time_mismatch"``
    - ``"unit_mismatch"``
    - ``"comparator_mismatch"``
    - ``"binding_mismatch"``
    - ``"direction_mismatch"``
    - ``"trend_mismatch"``
    - ``"ungrounded_number"`` / ``"missing_number"``
    - ``"currency_mismatch"``
    - ``"ungrounded_entity"``
    - ``"negation_scope_mismatch"`` / ``"unsourced_negation"`` / ``"missing_negation"``
    """
    src = (raw_source or "").strip()
    tgt = (full_target or "").strip()
    if not src or not tgt:
        return ""

    if src_snap is None:
        src_snap = extract_snapshot(src, for_target=False)
    if tgt_snap is None:
        tgt_snap = extract_snapshot(tgt, for_target=True)
    # Final validation NEVER exempts stale committed_target facts!
    if committed_snap is None and committed_target and not is_final:
        committed_snap = extract_snapshot(committed_target, for_target=True)

    # 1) Calendar, Quarter, Clock Time
    err = _check_dates(src_snap, tgt_snap, is_final=is_final)
    if err:
        return err
    err = _check_quarters(src_snap, tgt_snap, is_final=is_final)
    if err:
        return err
    err = _check_times(src_snap, tgt_snap, is_final=is_final)
    if err:
        return err

    # 2) Currency consistency (check before quantity matching for precise currency_mismatch code)
    if tgt_snap.currencies - src_snap.currencies:
        return "currency_mismatch"
    if is_final and src_snap.currencies and tgt_snap.currencies and not (src_snap.currencies & tgt_snap.currencies):
        return "currency_mismatch"

    # 3) Quantities, units, comparators, multiplicity, anchor bindings
    err = _check_quantities_and_bindings(
        src_snap, tgt_snap, is_final=is_final, committed_snap=committed_snap
    )
    if err:
        return err

    # 4) Geographic entities: keep ungrounded fabrication guard (respecting glossary),
    #    drop literal missing_entity rejection (mandatory wordings belong to [REQ] terms).
    committed_ents = set(committed_snap.geo_entities) if committed_snap is not None else set()
    glossary_allowed: set[str] = set()
    for h in terms or ():
        surfaces = [sf for sf in (h.source, *h.matched) if sf]
        if any(includes_term(sf, src) for sf in surfaces):
            glossary_allowed |= extract_geo_entities(h.target)
    if set(tgt_snap.geo_entities) - set(src_snap.geo_entities) - committed_ents - glossary_allowed:
        return "ungrounded_entity"

    # 5) Directions (geo from-to, numeric range from-to) & trend polarity
    err = _check_directions_and_trends(src_snap, tgt_snap)
    if err:
        return err

    # 6) Clause-level negation scope (reusing the SAME snapshots, zero duplicate extraction!)
    if check_negation:
        neg_err = check_negation_alignment(
            src, tgt, is_final=is_final, src_snap=src_snap, tgt_snap=tgt_snap
        )
        if neg_err == "negation_scope_mismatch":
            return neg_err

    return ""
