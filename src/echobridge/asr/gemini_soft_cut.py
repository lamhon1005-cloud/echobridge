"""Gemini Transcribe 纯文本软切/回放/对齐算法（无 WebSocket/线程依赖，可离线单测）。

从 ``gemini_transcribe.py`` 拆出的纯逻辑模块；``gemini_transcribe`` 继续重导出
全部符号，保持既有测试与调用方导入 100% 兼容。
"""
from __future__ import annotations

import re
import unicodedata
from collections import deque
from collections.abc import Sequence

from ..subtitle import ABBREV, SENT_END, ends_with_sentence, open_tail

SOFT_EN_MIN_CHARS = 45        # 英文 2 句软切最小字符数
SOFT_EN_SINGLE_CHARS = 85     # 英文单长句软切最小字符数
SOFT_EN_TRAIL_CHARS = 6       # 英文软切尾缓冲字符数
SOFT_EN_UNPUNCT_CHARS = 180   # 英文无句号逗号/词界兜底阈值
SOFT_EN_SETTLE_CHARS = 24     # 英文 interim 停在完整句尾却暂缺标点时，停稳兜底的最小字符数
SOFT_EN_TICK_RELEASE = 7      # 英文短尾/停稳候选仅靠音频节拍（40ms/次）强制放行所需连续节拍数（≈280ms）

SOFT_ZH_MIN_CHARS = 14        # 中文单句软切最小字数
SOFT_ZH_TWO_CHARS = 20        # 中文双短句软切最小字数
SOFT_ZH_TRAIL_CHARS = 2       # 中文软切尾缓冲字数
SOFT_ZH_UNPUNCT_CHARS = 44    # 中文无句号安全逗号兜底阈值
SOFT_ZH_TICK_RELEASE = 7      # 中文短尾候选仅靠音频节拍强制放行所需连续节拍数（≈280ms）

SOFT_REPLAY_PREFIX_EN = 16    # 英文新回合开头回放判定：至少 16 alnum 且 ≥3 个词
SOFT_REPLAY_PREFIX_ZH = 6     # 中文新回合开头回放判定：至少 6 汉字
SOFT_REPLAY_SUB_EN = 32       # 英文长片段回放识别：连续重合的 alnum 字符数
SOFT_REPLAY_SUB_ZH = 10       # 中文长片段回放识别：连续重合的汉字数
SOFT_REPLAY_RECENT_WINDOW = 6  # 纯文本回放匹配统一使用的最近历史窗口条数
SOFT_REPLAY_FINAL_EDITS_EN = 3  # 回放 final 前缀对齐允许的最小编辑数（英文，长句按长度放宽到最多 10）
SOFT_REPLAY_FINAL_EDITS_ZH = 1  # 回放 final 前缀对齐允许的最大编辑数（中文）
SOFT_REPLAY_FINAL_EDITS_CAP = 10  # 英文长句前缀对齐的编辑数上限（约为句长 10%）
SOFT_REPLAY_SUSPICIOUS_MIN_ZH = 10  # 疑似跨回合旧包重现最小中文骨架长度
SOFT_REPLAY_SUSPICIOUS_MIN_EN = 24  # 疑似跨回合旧包重现最小英文 alnum 长度
_PCM_BYTES_PER_SEC = 32000  # 16kHz 16-bit mono PCM 字节率

BURST_EN_TAIL_MIN = 35        # 突发多句 final 拆分后，英文尾巴低于此值并入前段
BURST_ZH_TAIL_MIN = 12        # 突发多句 final 拆分后，中文尾巴低于此值并入前段

_CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_EN_SENT_END = re.compile(r"[.?!]+[\"”’')\]]*(?=\s|$)")
_ZH_SENT_END = re.compile(r"[。！？!?…]+[\"”’」』）)]*")
_SOFT_SKIP_TAIL = ",.;:!?，。；：！？、…”’」』）)]】》 \t"

# 服务端偶发把 interim 换成 Markdown 列表/标题样式（与转写无关的生成垃圾）。
# 对任意源语种的 interim 生效（中英文源都出现过，如 en 源吐出 "*   *Step 1: ... SAT."）；
# 不作用于 final（既有契约：formatted final 仍要交付，不能隐藏）。
# 覆盖带前导空白、"*   *Option 1" / "*   **Step 1" / "**Step 1" / "*Option" 等常见
# bullet 形态；普通句中/句首的 "*"（如 "*重要*内容"、"2 * 3"、"The *option* value"）不会命中。
_FORMATTED_LIST_RE = re.compile(
    r"^\s*(?:"
    r"[-*+•]\s+\*{1,2}[^\s*]"
    r"|\*{2}[^\s*]"
    r"|\*[A-Z][A-Za-z ]{2,}"
    r")"
)

# 仅用于 authoritative final 的高置信度非语音 LLM 思考链/解题模板拦截：
# 实测 Gemini Live 在 en 源偶发把内部 CoT 泄露为 final（如 "* *Step 1: Identify the core problem.* The user wants to..."）。
# 普通 Markdown 列表（如 "*   **Outline**"）绝不命中，保持既有契约。
_LLM_COT_GARBAGE_FINAL_RE = re.compile(
    r"^\s*[-*+•]?\s*\*{1,2}\s*Step\s+1\s*:\s*(?:Identify|Analyze|Understand|Determine)\b"
    r"|^\s*[-*+•]\s+\*{1,2}[^*\n]{0,40}\*{1,2}\s*The user wants to\b",
    re.I,
)

_ZH_DANGLING_WORDS = (
    "但是", "可是", "因为", "所以", "如果", "虽然", "而且", "并且", "或者", "还是",
    "不过", "然后", "就是", "只是", "不是", "而是", "其实", "另外", "以及", "因此",
    "于是", "那么", "比如", "对方说", "我问", "他说", "我说",
)
_ZH_DANGLING_CHARS = set("的和与及或而但因把被从对之于在给向跟让使将用为连且并若虽既却")

# 现代汉语中「的/地/得 + 单字」可独立收句的常见单字名词/代词/形容词/判断词；
# 其余单字紧跟在「的/地/得」后且位于 interim 临时句号末尾时，极可能是双字词被拦腰截断（如“的工。”/“的医。”）。
_ZH_STANDALONE_AFTER_DE = frozenset(
    "人事件家话路钱书鱼心手头水风雪雨花树车房病药命梦爱错对多少好坏大小长短高低快慢新旧真假"
    "我你他她它谁哪这那点面线声光色味气力权法度理义情态感型类群族队班组局司部院所站场馆店"
    "村镇乡县市省国界球星月日年时分秒夜早晚春夏秋冬"
)

# 回放剥离后的短尾语义判据（通用语言学分类，非样本词表）
_EN_FILLER_OR_RESIDUE_WORDS = frozenset((
    "a", "an", "the", "and", "or", "but", "of", "to", "in", "on", "at", "by",
    "for", "with", "from", "as", "if", "that", "this", "these", "those",
    "it", "its", "is", "are", "was", "were", "be", "been", "being",
    "so", "then", "just", "there", "here", "than", "into", "onto",
    "uh", "um", "erm", "er", "ah", "oh", "hmm", "hm", "mm", "mhm", "huh",
    "well", "like", "okay", "ok", "you", "know",
))
_EN_NEGATION_WORDS = frozenset((
    "no", "not", "never", "none", "nothing", "neither", "nor", "cannot",
    "don't", "doesn't", "didn't", "won't", "wouldn't", "can't", "couldn't",
    "shouldn't", "isn't", "aren't", "wasn't", "weren't", "haven't", "hasn't",
    "hadn't", "mustn't", "needn't", "don’t", "doesn’t", "didn’t", "won’t",
    "wouldn’t", "can’t", "couldn’t", "shouldn’t", "isn’t", "aren’t",
    "wasn’t", "weren’t", "haven’t", "hasn’t", "hadn’t",
))
_EN_SHORT_REPLY_OR_CMD = frozenset((
    "yes", "yeah", "yep", "yup", "nope", "nah", "sure", "right", "correct",
    "agreed", "exactly", "true", "false", "done", "ready", "wait", "stop",
    "help", "cancel", "hold", "please", "thanks", "sorry", "go", "run",
    "start", "pause", "resume", "continue", "check", "confirm", "abort",
))
_ZH_FILLER_CHARS = frozenset("嗯啊呃哦唉呢吧嘛啦呀哇呐咯咧呵嘿噢咦")
_ZH_FILLER_WORDS = frozenset((
    "嗯嗯", "啊啊", "呃呃", "哦哦", "那个", "这个", "就是", "然后", "那么", "所以",
    "但是", "不过", "其实", "就是说", "然后呢", "那个啥", "嗯啊",
))
_ZH_SINGLE_SEMANTIC_REPLY = frozenset("不对是好行停走等否错要别有没能会看说来去加减买卖涨跌")
_ZH_NUM_CHARS = frozenset("零〇一二两三四五六七八九十百千万亿")
_NUM_TOKEN_RE = re.compile(r"\d+(?:[.,]\d+)?%?")
_ZH_NUM_RUN_RE = re.compile(r"[零〇一二两三四五六七八九十百千万亿]+")
_DIRECTION_OR_POLARITY_EN = frozenset((
    "left", "right", "east", "west", "north", "south", "up", "down",
    "increase", "decrease", "increased", "decreased", "increasing", "decreasing",
    "rise", "fall", "rising", "falling", "buy", "sell", "buying", "selling",
    "bullish", "bearish", "long", "short", "positive", "negative",
    "higher", "lower", "more", "less", "before", "after", "above", "below",
    "in", "out", "on", "off", "yes", "no", "not", "never",
)) | _EN_NEGATION_WORDS
_DIRECTION_OR_POLARITY_ZH = frozenset((
    "左", "右", "东", "西", "南", "北", "上", "下", "前", "后", "内", "外",
    "增", "减", "涨", "跌", "升", "降", "买", "卖", "多", "空", "正", "负",
    "高", "低", "不", "没", "非", "无", "否", "别", "勿", "未",
))

# 数量、符号与量纲边界保护（通用语言学集合，禁止拆断数字与紧邻符号/单位）
_QTY_ATTACH_SYMBOLS = frozenset("%‰°℃℉")
_QTY_PREFIX_SYMBOLS = frozenset("$€£¥￥+-±")
_EN_UNIT_WORDS = frozenset((
    "k", "m", "b", "t", "x", "bps", "pct", "percent", "percentage", "percentages",
    "hundred", "thousand", "million", "billion", "trillion",
    "s", "sec", "secs", "second", "seconds", "ms", "us", "ns",
    "min", "mins", "minute", "minutes", "h", "hr", "hrs", "hour", "hours",
    "day", "days", "week", "weeks", "month", "months", "year", "years",
    "token", "tokens", "byte", "bytes", "kb", "mb", "gb", "tb",
    "hz", "khz", "mhz", "ghz", "mg", "g", "kg", "ml", "l", "mm", "cm", "km",
    "usd", "eur", "gbp", "cny", "rmb", "jpy",
    "dollar", "dollars", "euro", "euros", "yuan", "yen", "pound", "pounds",
    "point", "points", "pts", "basis", "times", "fold", "degrees", "degree",
    "people", "users", "items", "cases", "patients", "doctors", "shares", "stocks",
))
_ZH_UNIT_WORDS = (
    "个百分点", "百分点", "摄氏度", "人民币", "小时", "分钟", "毫秒", "微秒",
    "美元", "欧元", "英镑", "港元", "日元", "公斤", "千克", "毫升", "厘米", "毫米", "公里", "千米",
    "个", "位", "名", "人", "次", "倍", "成", "分", "秒", "天", "日", "周", "月", "年",
    "万", "亿", "千", "百", "元", "块", "吨", "克", "升", "米", "度", "折",
    "家", "台", "辆", "套", "件", "条", "项", "页", "字", "行", "包", "帧",
)
_ZH_SHORT_REPLY_PHRASES = frozenset((
    "好的", "是的", "不是", "没错", "可以", "不行", "没有", "对的", "同意", "明白",
    "知道", "了解", "谢谢", "抱歉", "没关系", "当然", "确实", "正好", "很好", "太好了",
))
_EN_DANGLING_SINGLE_WORDS = (
    frozenset((
        "and", "or", "but", "so", "of", "to", "in", "on", "at", "by", "for",
        "with", "from", "as", "than", "into", "onto", "that", "this",
        "uh", "um", "erm", "er", "ah", "oh", "hmm", "well", "okay", "ok",
    ))
)


def _is_quantity_unit_boundary(text: str, pos: int) -> bool:
    """判断切点 pos 是否落在数字内部、数字与符号之间、或数字与紧邻单位词之间。"""
    if not text or pos <= 0 or pos >= len(text):
        return False
    left_raw = text[:pos]
    right_raw = text[pos:]
    left = left_raw.rstrip()
    right = right_raw.lstrip()
    if not left or not right:
        return False
    # 1) 数字内部（含小数点/千分位逗号）：12|00、3.|5、1,|200
    if left_raw[-1].isdigit() and right_raw[0].isdigit():
        return True
    if left_raw[-1] in ".," and len(left_raw) >= 2 and left_raw[-2].isdigit() and right_raw[0].isdigit():
        return True
    if right_raw[0] in ".," and len(right_raw) >= 2 and right_raw[1].isdigit() and left_raw[-1].isdigit():
        return True
    # 2) 前缀币种/正负号与数字之间：$|120、-|3.5
    if left[-1] in _QTY_PREFIX_SYMBOLS and right[0].isdigit():
        return True
    # 3) 数字与附着符号之间：35|%
    if left[-1].isdigit() and right[0] in _QTY_ATTACH_SYMBOLS:
        return True
    # 4) 数字与紧邻英文单位词之间：1200 |tokens、60 |hours、15 |million
    ends_with_num = left[-1].isdigit() or left[-1] in _ZH_NUM_CHARS
    if ends_with_num:
        m_en = re.match(r"([A-Za-z]+)", right)
        if m_en and m_en.group(1).lower() in _EN_UNIT_WORDS:
            return True
        for unit in _ZH_UNIT_WORDS:
            if right.startswith(unit):
                return True
    return False


def _has_unclosed_quantity_tail(text: str) -> bool:
    """判断未封口草稿末尾是否停在未闭合的数量/符号片段（待后续包补全单位或符号）。"""
    core = (text or "").rstrip()
    if not core:
        return False
    if core[-1] in ".?!。！？…":
        # "3." 形式的小数点未闭合；普通句号不算未闭合
        if core[-1] == "." and len(core) >= 2 and core[-2].isdigit():
            return True
        return False
    if core[-1] in _QTY_PREFIX_SYMBOLS:
        if len(core) == 1 or not core[-2].isalnum():
            return True
    if core[-1] == "," and len(core) >= 2 and core[-2].isdigit():
        return True
    if core[-1].isdigit():
        return True
    return False


def _strip_duplicate_leading_qty_symbol(tail: str, prev_text: str) -> str:
    """若前一段已以 %/‰ 结尾，剥离后包开头重复出现的同一孤立符号，避免发出孤立 '%' 行。"""
    cleaned = (tail or "").strip()
    if not cleaned or not prev_text:
        return cleaned
    prev_core = prev_text.rstrip().rstrip(",.;:!?，。；：！？、…”’」』）)]】》 \t")
    if not prev_core or prev_core[-1] not in _QTY_ATTACH_SYMBOLS:
        return cleaned
    sym = prev_core[-1]
    if cleaned[0] != sym:
        return cleaned
    rest = cleaned[1:].lstrip(",.;:!?，。；：！？、 \t")
    return rest.strip()


def _classify_truncation(text: str) -> tuple[bool, str]:
    """区分完整句/完整短问句/真实短答与音频或回合截断留下的半句/孤词。

    返回 ``(truncated, incomplete_reason)``。
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return False, ""
    cjk_cnt = len(_CJK_RE.findall(cleaned))
    latin_cnt = len(_LATIN_RE.findall(cleaned))
    cjk = cjk_cnt > 0 and cjk_cnt >= latin_cnt
    has_q_or_excl = cleaned[-1] in "?!？！"
    core = cleaned.rstrip().rstrip(".,;:!?，。；：！？、…\"”’」』）)]】》 \t")
    if not core:
        return False, ""

    if cjk:
        if core in _ZH_SINGLE_SEMANTIC_REPLY or core in _ZH_SHORT_REPLY_PHRASES:
            return False, ""
        if has_q_or_excl and len(core) >= 2 and not _zh_dangling_tail(core):
            return False, ""
        if _has_unclosed_quantity_tail(cleaned):
            return True, "unfinished_quantity"
        if core in _ZH_FILLER_WORDS or all(ch in _ZH_FILLER_CHARS for ch in core):
            return True, "filler_only"
        if _zh_dangling_tail(core):
            return True, "dangling_zh_tail"
        return False, ""

    words = _EN_WORD_RE.findall(core)
    if not words:
        return False, ""
    lows = [w.lower() for w in words]
    # 保护：完整短答与否定短答
    if len(lows) == 1 and (lows[0] in _EN_SHORT_REPLY_OR_CMD or lows[0] in _EN_NEGATION_WORDS):
        return False, ""
    if len(lows) <= 2 and all(w in (_EN_SHORT_REPLY_OR_CMD | _EN_NEGATION_WORDS | {"yet", "really", "too", "all", "good", "fine", "thanks"}) for w in lows):
        return False, ""
    # 保护：完整短问句/感叹句（如 "Why?", "Really?", "Is it ready?"）
    if has_q_or_excl and lows[-1] not in _EN_SETTLED_DETERMINERS and lows[-1] not in _EN_SETTLED_OPENERS:
        return False, ""
    # 连续重复的冠词/功能词残片（如 "Okay, so the the"）
    if len(lows) >= 2 and lows[-1] == lows[-2] and (
        lows[-1] in _EN_SETTLED_DETERMINERS
        or lows[-1] in _EN_FILLER_OR_RESIDUE_WORDS
        or lows[-1] in _EN_SETTLED_OPENERS
    ):
        return True, "repeated_filler_fragment"
    # 单个悬空引导词/冠词/介词/填充词（如 "which", "until"）
    if len(lows) == 1:
        w = lows[0]
        if w in _EN_SETTLED_OPENERS or w in _EN_SETTLED_DETERMINERS or w in _EN_DANGLING_SINGLE_WORDS:
            return True, "dangling_opener_or_word"
        return False, ""
    if _has_unclosed_quantity_tail(cleaned):
        return True, "unfinished_quantity"
    last = lows[-1]
    if last in _EN_SETTLED_DETERMINERS or last in _EN_SETTLED_OPENERS or last in _EN_DANGLING_SINGLE_WORDS:
        return True, "unfinished_clause"
    if not cleaned.endswith((".", "?", "!")) and open_tail(core + "."):
        return True, "unfinished_clause"
    return False, ""


def _nfkc_skeleton(text: str) -> tuple[str, list[int]]:
    """NFKC 归一化骨架（处理全半角字母/数字），每个折叠字符保留原串起始下标。"""
    chars: list[str] = []
    positions: list[int] = []
    for pos, ch in enumerate(text):
        folded = unicodedata.normalize("NFKC", ch)
        for fc in folded:
            if fc.isalnum():
                chars.append(fc.lower())
                positions.append(pos)
    return "".join(chars), positions


def _map_span_in_raw(raw_text: str, piece: str, *, search_from: int = 0) -> tuple[int, int]:
    """将规范化/拆分后的文本片段精确反映射回原始包 ``raw_text`` 的半开区间 ``[start, end)``。

    支持连续空格、换行、标点、小数、正负号、币种、百分号、全半角与多段拆分，
    保证返回区间单调不越界且对原包可逆。
    """
    if not raw_text:
        return (0, 0)
    lo = max(0, min(int(search_from), len(raw_text)))
    target = (piece or "").strip()
    if not target:
        return (lo, lo)

    # 1) 精确子串快路径
    direct = raw_text.find(target, lo)
    if direct >= 0:
        return (direct, direct + len(target))

    sub = raw_text[lo:]
    # 2) 基于 alnum_skeleton（必要时退到 NFKC 骨架处理全半角）的精确 pos_map 反映射
    for skel_fn in (_alnum_skeleton, _nfkc_skeleton):
        raw_skel, raw_pos = skel_fn(sub)
        p_skel, p_pos = skel_fn(target)
        if not p_skel or not raw_skel:
            continue
        idx = raw_skel.find(p_skel)
        if idx < 0:
            continue
        start = lo + raw_pos[idx]
        end = lo + raw_pos[idx + len(p_skel) - 1] + 1

        # 复核前导非 alnum 符号（负号、正号、币种、开引号、左括号等）
        lead_non_alnum = target[:p_pos[0]].strip()
        if lead_non_alnum:
            want = list(lead_non_alnum)
            scan = start - 1
            while want and scan >= lo:
                ch = raw_text[scan]
                if ch.isspace():
                    scan -= 1
                    continue
                if unicodedata.normalize("NFKC", ch) == unicodedata.normalize("NFKC", want[-1]):
                    start = scan
                    want.pop()
                    scan -= 1
                else:
                    break

        # 复核尾随非 alnum 符号（%/‰、句末标点、闭引号、右括号等）
        trail_non_alnum = target[p_pos[-1] + 1:].strip()
        if trail_non_alnum:
            want_t = list(trail_non_alnum)
            scan = end
            t_idx = 0
            while t_idx < len(want_t) and scan < len(raw_text):
                ch = raw_text[scan]
                if ch.isspace():
                    scan += 1
                    continue
                if unicodedata.normalize("NFKC", ch) == unicodedata.normalize("NFKC", want_t[t_idx]):
                    end = scan + 1
                    t_idx += 1
                    scan += 1
                else:
                    break
        return (start, end)

    # 3) 容错兜底：无 alnum 的纯符号或有轻微改写时，按子串/近似位置返回有界区间
    fallback = raw_text.find(target[0], lo)
    if fallback >= 0:
        return (fallback, min(len(raw_text), fallback + len(target)))
    return (lo, min(len(raw_text), lo + len(target)))


def _is_cjk_dominant(text: str) -> bool:
    """按实际文本字符分布判断走 CJK 还是拉丁语软切规则，兼容 auto_language=True。"""
    cjk = len(_CJK_RE.findall(text))
    if cjk == 0:
        return False
    latin = len(_LATIN_RE.findall(text))
    return cjk >= 4 and cjk * 2 >= latin


def _en_sentence_boundary_ok(rest: str, start: int, end: int) -> bool:
    """英文候选句末是否是真句界：跳过缩写、单字母缩写、数字与悬空词。"""
    if rest[start:end].startswith("."):
        prev = rest[max(0, start - 24):start]
        parts = prev.split()
        token = parts[-1] if parts else ""
        tok = token.strip("\"'“”‘’([{")
        low = tok.lower()
        if low in ABBREV or low.rstrip(".") in ABBREV:
            return False
        if len(tok) == 1 and tok.isalpha() and tok.isupper():
            return False
        if start > 0 and rest[start - 1].isdigit():
            return False
    return not open_tail(rest[:end])


_EN_SETTLED_DETERMINERS = frozenset((
    "a", "an", "the", "my", "your", "his", "her", "its", "our", "their",
    "this", "these", "those", "some", "any", "every", "each", "such",
))
_EN_SETTLED_EXPECTING = frozenset((
    "called", "named", "like", "likes", "want", "wants", "need", "needs",
    "make", "makes", "made", "said", "says", "say", "tell", "tells", "told",
    "think", "thinks", "know", "knows", "see", "sees", "going", "gonna",
    "wanna", "gotta",
))
# 仅当「冠词/限定词 + 这些常见修饰形容词/副词」才视为半句（"... was a good"）；
# 冠词 + 名词（"the doctor" / "the problem"）是完整句尾，必须放行。
_EN_SETTLED_DANGLING_MODIFIERS = frozenset((
    "good", "bad", "great", "big", "small", "new", "old", "high", "low",
    "long", "short", "most", "more", "very", "really", "pretty", "quite",
    "much", "many", "few", "next", "last", "first", "same", "other",
    "different", "certain", "whole", "main", "only", "real", "true",
    "best", "worst",
))
_CONTRACTION_SUFFIXES = (
    "'s", "’s", "'re", "’re", "'ve", "’ve", "'d", "’d", "'ll", "’ll", "n't", "n’t",
)
_EN_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’\-]*")
_EN_SETTLED_OPENERS = frozenset((
    "when", "whenever", "if", "because", "that", "which", "who", "whom", "whose",
    "while", "whilst", "although", "though", "since", "unless", "until", "till",
    "whether", "where", "whereas", "before", "after", "as",
))


def _en_settled_end_ok(rest: str) -> bool:
    """英文 interim 暂缺句末标点、但已停在完整句尾（停稳）时是否可整段收口。

    依赖 ``open_tail`` 的悬空词表 + 冠词/系动词/常见待续动词与所有格/缩写的尾部守卫，
    避免把 ``… said it was a good`` / ``The active ingredient's called`` 这类半句切出去。
    """
    core = rest.rstrip().rstrip("\"'”’)]}】》").rstrip()
    if len(core) < SOFT_EN_SETTLE_CHARS:
        return False
    if core[-1] in ",;:—–-([{/&":
        return False
    if core[-1] in ".?!":
        return False  # 句末标点候选由 _find_en_cut_candidate 处理
    if _has_unclosed_quantity_tail(core):
        return False
    if open_tail(core + "."):
        return False
    words = _EN_WORD_RE.findall(core)
    if words:
        raw_last = words[-1]
        last = raw_last.lower()
        if last.endswith(_CONTRACTION_SUFFIXES):
            return False
        if last in _EN_SETTLED_EXPECTING:
            return False
        if (
            len(words) >= 2
            and words[-2].lower() in _EN_SETTLED_DETERMINERS
            and last in _EN_SETTLED_DANGLING_MODIFIERS
        ):
            return False
        # 尾部三词里还有从句引导词（"CAD happens when coronary"）→ 从句未闭合，不当句尾。
        tail3 = words[-3:]
        if any(w.lower() in _EN_SETTLED_OPENERS for w in tail3):
            return False
        # 末三词里出现缩写（we'll / we’ll / there's …）：多半是「主语+助动词+待续谓语/表语」。
        if any(w.lower().endswith(_CONTRACTION_SUFFIXES) for w in tail3):
            return False
        # 末词是两三个字母的缩写/大写缩略语（EV / US / AI）：等它说完搭配词。
        if len(last) <= 2 or (raw_last.isupper() and len(raw_last) <= 4):
            return False
    return True


def _replay_prefix_min(cjk: bool) -> int:
    return SOFT_REPLAY_PREFIX_ZH if cjk else SOFT_REPLAY_PREFIX_EN


def _replay_text_ok(text: str, cjk: bool) -> bool:
    """英文回放前缀必须至少 3 个词，避免 "I think that" 类正常开头被误判。"""
    if cjk or not text:
        return True
    return len(_EN_WORD_RE.findall(text)) >= 3


def _recent_history_slice(history, *, recent_window: int = SOFT_REPLAY_RECENT_WINDOW, allow_remote: bool = False) -> tuple[str, ...]:
    """按统一最近历史窗口裁剪骨架列表；仅在显式提供热尾/同音频重播依据时才允许查远历史。"""
    items = tuple(h for h in (history or ()) if h)
    if not items or allow_remote or recent_window <= 0:
        return items
    return items[-recent_window:]


def _looks_like_replay(
    skel: str,
    history,
    text: str = "",
    *,
    recent_window: int = SOFT_REPLAY_RECENT_WINDOW,
    allow_remote: bool = False,
) -> bool:
    """新回合的 interim 是否在重复本场已交付过的文本（Gemini 服务端回放/复读）。"""
    if len(skel) < 6 or not history:
        return False
    cjk = len(_CJK_RE.findall(skel)) >= 4
    if not _replay_text_ok(text, cjk):
        return False
    sub = SOFT_REPLAY_SUB_ZH if cjk else SOFT_REPLAY_SUB_EN
    prefix_min = _replay_prefix_min(cjk)
    window = _recent_history_slice(
        history, recent_window=recent_window, allow_remote=allow_remote,
    )
    for h in window:
        n = min(len(skel), len(h))
        if n >= prefix_min and skel[:n] == h[:n]:
            return True
        if sub and len(skel) >= sub:
            for i in range(0, len(skel) - sub + 1):
                if skel[i:i + sub] in h:
                    return True
    return False


def _prefix_replay_skel(
    skel: str,
    history,
    text: str = "",
    *,
    recent_window: int = SOFT_REPLAY_RECENT_WINDOW,
    allow_remote: bool = False,
) -> bool:
    """未消费尾巴是否从开头就在复读某条已交付文本（只看开头，不扫句中片段）。

    用于“本回合前面已软切交付”后的残余草稿：句中恰好包含一段旧句（新内容里提到旧话题）
    不触发；只有尾巴整段/大半就是已交付句子的开头才算回放（例如残留的
    "Now, to make sure everybody's"）。
    """
    if not history:
        return False
    cjk = len(_CJK_RE.findall(skel)) >= 4
    prefix_min = _replay_prefix_min(cjk)
    if len(skel) < prefix_min:
        return False
    if not _replay_text_ok(text, cjk):
        return False
    window = _recent_history_slice(
        history, recent_window=recent_window, allow_remote=allow_remote,
    )
    for h in window:
        n = min(len(skel), len(h))
        k = 0
        while k < n and skel[k] == h[k]:
            k += 1
        if k < prefix_min:
            continue
        if k == n or k * 5 >= n * 3:
            return True
    return False


def _find_en_cut_candidate(rest: str, *, min_pos: int = 0) -> tuple[int, str]:
    """英文/拉丁文本的句界候选切点（返回切点下标与原因）。"""
    ends: list[int] = []
    for m in _EN_SENT_END.finditer(rest):
        end = m.end()
        if end <= 0:
            continue
        if _en_sentence_boundary_ok(rest, m.start(), end):
            ends.append(end)
    for idx, end in enumerate(ends):
        if end < min_pos:
            continue
        if idx >= 1 and end >= SOFT_EN_MIN_CHARS:
            return end, "sent2"
        if idx == 0 and end >= SOFT_EN_SINGLE_CHARS:
            return end, "sent1_long"
    if len(rest) >= SOFT_EN_UNPUNCT_CHARS:
        lo = max(min_pos, 100)
        hi = min(len(rest) - SOFT_EN_TRAIL_CHARS, 180)
        for i in range(hi - 1, lo - 1, -1):
            if rest[i] in ",;:—–-" and i + 1 < len(rest) and rest[i + 1].isspace():
                if not _is_quantity_unit_boundary(rest, i + 1):
                    return i + 1, "clause_cap"
        for i in range(min(hi, len(rest) - 1), lo - 1, -1):
            if rest[i].isspace() and i > 0 and not rest[i - 1].isspace():
                if not _is_quantity_unit_boundary(rest, i):
                    return i, "clause_cap"
    return 0, ""


def _zh_dangling_tail(piece: str) -> bool:
    t = piece.rstrip().rstrip("，；,;、：: \t").rstrip()
    if not t:
        return True
    if any(t.endswith(w) for w in _ZH_DANGLING_WORDS):
        return True
    return t[-1] in _ZH_DANGLING_CHARS


def _zh_orphan_cut_guarded(rest: str, end: int) -> bool:
    """判断中文句末候选切点是否可能把连续词拦腰切成孤字（如“的工。”+“作。”）。"""
    piece_core = rest[:end].rstrip().rstrip("。！？!?…\"”’」』）)]，；,;、：: \t")
    tail = rest[end:].strip()
    tail_skel = _alnum_skeleton(tail)[0]
    # 1) 切点后紧跟单个孤字（非独立应答/数字）且尚未展开新句：不在此处拆成两行。
    if len(tail_skel) == 1 and _CJK_RE.fullmatch(tail_skel):
        if tail_skel not in _ZH_SINGLE_SEMANTIC_REPLY and not tail_skel.isdigit():
            return True
    # 2) 句号紧跟在「的/地/得 + 非常见独立单字」后且位于 interim 末尾：等后续字或权威 final，避免抢切半词。
    if (
        not tail_skel
        and len(piece_core) >= 2
        and piece_core[-2] in "的地得"
        and _CJK_RE.fullmatch(piece_core[-1])
        and piece_core[-1] not in _ZH_STANDALONE_AFTER_DE
    ):
        return True
    return False


def _find_zh_cut_candidate(rest: str, *, min_pos: int = 0) -> tuple[int, str]:
    """中文/CJK 文本的强句末候选；超长无句号时退到安全逗号。"""
    ends = [m.end() for m in _ZH_SENT_END.finditer(rest)]
    strong_floor = max(min_pos, SOFT_ZH_MIN_CHARS)
    for end in ends:
        if end >= strong_floor and not _zh_orphan_cut_guarded(rest, end) and not _is_quantity_unit_boundary(rest, end):
            return end, "sent"
    if len(ends) >= 2 and ends[1] >= max(min_pos, SOFT_ZH_TWO_CHARS):
        if not _zh_orphan_cut_guarded(rest, ends[1]) and not _is_quantity_unit_boundary(rest, ends[1]):
            return ends[1], "sent"
    if len(rest) >= SOFT_ZH_UNPUNCT_CHARS:
        lo = max(min_pos, 24)
        hi = min(len(rest) - 6, 46)
        for i in range(hi - 1, lo - 1, -1):
            if rest[i] in "，；,;":
                piece = rest[: i + 1]
                if not _zh_dangling_tail(piece) and not _is_quantity_unit_boundary(rest, i + 1):
                    return i + 1, "comma_cap"
    return 0, ""


def _fuzzy_align_end(skel: str, pattern: str, *, lo: int, hi: int) -> tuple[int, int]:
    """把骨架 pattern 按编辑距离对齐到 skel 中结束于 [lo, hi] 的任意子串。

    半全局对齐：pattern 必须整体消费，起点自由（只用于已有长度/位置凭据的锚点兜底）。
    返回 (pattern 消费完时在 skel 中的结束下标, 编辑距离)；无候选返回 (-1, 大值)。
    """
    n = len(pattern)
    if n <= 0 or not skel:
        return -1, 10 ** 9
    lo = max(1, int(lo))
    hi = min(len(skel), int(hi))
    if lo > hi:
        return -1, 10 ** 9
    prev = [0] * (hi + 1)  # 起点自由：任意位置开始的代价为 0
    for i in range(1, n + 1):
        cur = [0] * (hi + 1)
        cur[0] = i
        pc = pattern[i - 1]
        for j in range(1, hi + 1):
            sub = prev[j - 1] + (0 if skel[j - 1] == pc else 1)
            dele = prev[j] + 1
            ins = cur[j - 1] + 1
            best = sub if sub <= dele else dele
            cur[j] = best if best <= ins else ins
        prev = cur
    best_end, best_cost = -1, 10 ** 9
    for j in range(lo, hi + 1):
        c = prev[j]
        # 同代价优先取更靠后的结束点：多出的那个字符是正文插入（如“给累死”），不是下一句开头。
        if c < best_cost or (c == best_cost and j > best_end):
            best_cost, best_end = c, j
    return best_end, best_cost


def _anchored_prefix_end(skel: str, pattern: str, *, slack: int = 10) -> tuple[int, int]:
    """把 pattern 锚定在 skel 开头（两端起点固定）做前缀对齐，允许个别替换/插入/删除。

    返回 (pattern 消费完时在 skel 中的结束下标, 编辑距离)；结束点被限制在
    [len(pattern) - slack, len(pattern) + slack] 内，避免把“句中重复”误当成开头回放。
    """
    n = len(pattern)
    if n <= 0 or not skel:
        return -1, 10 ** 9
    m = min(len(skel), n + slack)
    prev = list(range(m + 1))  # dp[0][j] = j：开头允许少量插入（计代价），但不放弃代价约束
    for i in range(1, n + 1):
        cur = [i] + [0] * m
        pc = pattern[i - 1]
        for j in range(1, m + 1):
            sub = prev[j - 1] + (0 if skel[j - 1] == pc else 1)
            dele = prev[j] + 1
            ins = cur[j - 1] + 1
            best = sub if sub <= dele else dele
            cur[j] = best if best <= ins else ins
        prev = cur
    lo = max(1, n - slack)
    best_end, best_cost = -1, 10 ** 9
    for j in range(lo, m + 1):
        c = prev[j]
        if c < best_cost or (c == best_cost and j > best_end):
            best_cost, best_end = c, j
    return best_end, best_cost


def _is_meaningful_delta(tail: str) -> bool:
    """判断剥离回放前缀后剩余的短尾是否为有实义新内容，而非纯填充或重复残渣。"""
    cleaned = (tail or "").strip()
    if not cleaned:
        return False
    skel, _ = _alnum_skeleton(cleaned)
    if not skel:
        return False
    # 包含任意阿拉伯数字（如 "42", "3.5%", "2026"）：明确有实义
    if any(ch.isdigit() for ch in skel):
        return True
    cjk_chars = _CJK_RE.findall(cleaned)
    if cjk_chars:
        core = "".join(cjk_chars)
        if len(skel) >= SOFT_REPLAY_SUB_ZH:
            return True
        if len(core) == 1:
            return core in _ZH_SINGLE_SEMANTIC_REPLY
        if core in _ZH_FILLER_WORDS:
            return False
        if all(ch in _ZH_FILLER_CHARS for ch in core):
            return False
        if len(set(core)) == 1 and core[0] in (_ZH_FILLER_CHARS | _ZH_DANGLING_CHARS):
            return False
        return True
    # 拉丁/英文文本
    words = _EN_WORD_RE.findall(cleaned)
    if not words:
        return False
    lows = [w.lower() for w in words]
    if len(skel) >= SOFT_REPLAY_SUB_EN and len(words) >= 3:
        return True
    if any(w in _EN_NEGATION_WORDS or w in _EN_SHORT_REPLY_OR_CMD for w in lows):
        return True
    if any(w.endswith(("n't", "n’t")) for w in lows):
        return True
    content = [w for w in lows if w not in _EN_FILLER_OR_RESIDUE_WORDS and len(w) >= 2]
    if not content:
        return False
    if len(words) >= 2:
        # 至少有一个实义词且非纯重复单字母/残片
        return True
    # 单个英文实义词（如 "Wait.", "Cancelled.", "Confirmed."）需长度 >= 3
    return len(content[0]) >= 3


def _at_word_boundary(text: str, pos_map: list[int], end_skel: int, *, cjk: bool) -> bool:
    """确认骨架结束位置在拉丁文本中未把单个英文词从中间削开。"""
    if cjk or end_skel <= 0 or end_skel >= len(pos_map):
        return True
    last_pos = pos_map[end_skel - 1]
    next_pos = pos_map[end_skel]
    if next_pos == last_pos + 1 and text[last_pos].isascii() and text[next_pos].isascii():
        if text[last_pos].isalnum() and text[next_pos].isalnum():
            return False
    return True


def _strip_replayed_final_text(
    text: str,
    history,
    *,
    recent_window: int = SOFT_REPLAY_RECENT_WINDOW,
    allow_remote: bool = False,
) -> tuple[str, bool]:
    """authoritative final 开头若大段复读本场已交付文本（服务端回放），剥掉已交付前缀。

    - 统一使用最近历史窗口（默认 6 条），除非显式提供热尾重播依据（allow_remote=True）；
    - 只认锚定在 final 开头的骨架重合（英文前缀 >= 32 alnum 且 >= 3 词 / 中文 >= 10 alnum），
      允许个别错别字或增删字（英文按句长放宽但最多 10 处、中文最多 1 处）；
    - 逐条剥掉已交付文本后，依据 `_is_meaningful_delta` 区分纯填充/残渣与有实义短新尾；
    - 未命中回放时原样返回，不改写普通 final。
    返回 (保留文本, 是否命中回放)。
    """
    if not text or not history:
        return text, False
    window = _recent_history_slice(
        history, recent_window=recent_window, allow_remote=allow_remote,
    )
    if not window:
        return text, False
    cjk = _is_cjk_dominant(text)
    min_overlap = SOFT_REPLAY_SUB_ZH if cjk else SOFT_REPLAY_SUB_EN
    slack = 4 if cjk else 10
    remaining = text
    matched = False
    # 一次回放不可能拼 32 句：外层最多剥 4 条，绝不 O(H²·L²)。
    for _ in range(min(4, len(window))):
        skel, pos_map = _alnum_skeleton(remaining)
        if len(skel) < min_overlap:
            break
        if not _replay_text_ok(remaining, cjk):
            break
        # 覆盖前 24 字符与首 16 个 4-gram，避免头部 1–3 字允许改字被预筛误挡。
        head = skel[:24]
        take = 0
        for h in window:
            if not h or len(h) < min_overlap:
                continue
            if not any(
                h[i:i + 4] in head for i in range(0, min(16, len(h) - 3))
            ):
                continue
            if cjk:
                max_cost = SOFT_REPLAY_FINAL_EDITS_ZH
            else:
                max_cost = max(
                    SOFT_REPLAY_FINAL_EDITS_EN,
                    min(SOFT_REPLAY_FINAL_EDITS_CAP, len(h) // 10),
                )
            end_skel, cost = _anchored_prefix_end(skel, h, slack=slack)
            if (
                end_skel >= min_overlap
                and cost <= max_cost
                and _at_word_boundary(remaining, pos_map, end_skel, cjk=cjk)
            ):
                take = max(take, end_skel)
            elif h.startswith(skel) and len(skel) >= min_overlap:
                # final 只是最近历史窗口内某条已交付文本的截断前缀（回放被截断）。
                take = max(take, len(skel))
        if take <= 0:
            break
        matched = True
        if take >= len(skel):
            return "", True
        cut_char = pos_map[take - 1] + 1
        if (
            cut_char < len(remaining)
            and remaining[cut_char] in _QTY_ATTACH_SYMBOLS
            and cut_char > 0
            and remaining[cut_char - 1].isdigit()
        ):
            cut_char += 1
        remaining = _after_history(remaining, cut_char)
        if not remaining:
            return "", True
    if not matched:
        return text, False
    if not _is_meaningful_delta(remaining):
        return "", True
    return remaining, True


def _long_replay_prefix(
    text: str,
    history,
    *,
    recent_window: int = SOFT_REPLAY_RECENT_WINDOW,
    allow_remote: bool = False,
) -> bool:
    """剩余文本是否整段就是最近历史窗口内某条已交付长句的前缀（跨回合回放尾巴兜底）。"""
    skel, _ = _alnum_skeleton(text)
    if not skel or not history:
        return False
    cjk = _is_cjk_dominant(text)
    if not _replay_text_ok(text, cjk):
        return False
    need = SOFT_REPLAY_SUB_ZH if cjk else SOFT_REPLAY_SUB_EN
    if len(skel) < need:
        return False
    window = _recent_history_slice(
        history, recent_window=recent_window, allow_remote=allow_remote,
    )
    for h in window:
        if h and len(h) >= len(skel) and h.startswith(skel):
            return True
    return False


def _min_speech_bytes_for_text(text: str) -> int:
    """按宽容上限语速估算正常口述该长段至少需要的有声 PCM 字节数（16kHz 16-bit）。

    短句/短答返回 0，确保“是、否、对 / Yes / No”等普通短内容不进入长段疑似重现暂扣逻辑。
    """
    cleaned = (text or "").strip()
    if not cleaned:
        return 0
    skel, _ = _alnum_skeleton(cleaned)
    cjk = _is_cjk_dominant(cleaned)
    if cjk:
        if len(skel) < SOFT_REPLAY_SUSPICIOUS_MIN_ZH:
            return 0
        # 宽容上限 12 字/秒，且至少需要 0.8s 有声语音才可能自然说出 >=10 字长段
        min_sec = max(0.8, len(skel) / 12.0)
        return int(min_sec * _PCM_BYTES_PER_SEC)
    words = _EN_WORD_RE.findall(cleaned)
    if len(skel) < SOFT_REPLAY_SUSPICIOUS_MIN_EN or len(words) < 4:
        return 0
    # 宽容上限 6 词/秒，且至少需要 0.8s 有声语音
    min_sec = max(0.8, len(words) / 6.0)
    return int(min_sec * _PCM_BYTES_PER_SEC)


def _match_suspicious_history_reappearance(
    text: str,
    recent_entries,
    turn_voiced_bytes: int,
    *,
    prev_rest: str = "",
) -> tuple[bool, str, str]:
    """区分「是否有新声音」与「本回合有声语音是否足以支持突然出现的长历史文本」。

    仅对同时满足以下条件的候选暂缓软切：
      1) 长度达到长段阈值（短答如“是、否、对”直接放行）；
      2) 与最近 6 条完整历史中的某条高度相似，且数字/极性签名一致（相邻句同开头不同数字绝不误拦）；
      3) 本回合新录入有声语音字节数不足以支持该长段（或单包突发跳变出整段旧文）。

    若旧段后面紧跟可靠的新尾词（`_is_meaningful_delta` 为真），返回 `(True, reason, reliable_tail)`，
    以便只暂扣不确定旧段，继续交付可靠新尾词。
    """
    cleaned = (text or "").strip()
    if not cleaned or not recent_entries:
        return False, "", ""
    skel, pos_map = _alnum_skeleton(cleaned)
    cjk = _is_cjk_dominant(cleaned)
    min_len = SOFT_REPLAY_SUSPICIOUS_MIN_ZH if cjk else SOFT_REPLAY_SUSPICIOUS_MIN_EN
    if len(skel) < min_len:
        return False, "", ""
    if not cjk and len(_EN_WORD_RE.findall(cleaned)) < 4:
        return False, "", ""

    cand_nums = _extract_numeric_signature(cleaned)
    cand_pol = _extract_polarity_direction_tokens(cleaned)
    prev_skel = _alnum_skeleton(prev_rest or "")[0]

    window = list(recent_entries)[-SOFT_REPLAY_RECENT_WINDOW:]
    best_take = 0
    best_matched_text = ""
    for entry in window:
        if isinstance(entry, dict):
            h = str(entry.get("skel") or "")
            h_text = str(entry.get("text") or "")
        else:
            h = str(entry or "")
            h_text = ""
        if not h or len(h) < min_len:
            continue
        # 若历史记录保留了原文，核对数字签名：同开头不同数字（如 60 vs 72）是新内容，绝不暂扣
        if h_text:
            h_nums = _extract_numeric_signature(h_text)
            if h_nums != cand_nums:
                # 仅当 cand 的前缀部分匹配历史且尾巴带新数字时允许剥离前缀；整句同结构换数字直接跳过
                if len(skel) <= len(h) + 4:
                    continue
        if cjk:
            max_cost = max(1, min(3, len(h) // 16))
            slack = 4
        else:
            max_cost = max(SOFT_REPLAY_FINAL_EDITS_EN, min(SOFT_REPLAY_FINAL_EDITS_CAP, len(h) // 10))
            slack = 10

        take = 0
        if len(skel) >= len(h) - slack:
            end_skel, cost = _anchored_prefix_end(skel, h, slack=slack)
            if end_skel >= min_len and cost <= max_cost and _at_word_boundary(cleaned, pos_map, end_skel, cjk=cjk):
                take = end_skel
        if take == 0 and h.startswith(skel) and len(skel) >= min_len:
            take = len(skel)
        if take == 0 and len(h) >= min_len and skel.startswith(h[:min_len]):
            k = 0
            n = min(len(skel), len(h))
            while k < n and skel[k] == h[k]:
                k += 1
            if k >= min_len and (k == n or k * 5 >= len(h) * 3):
                take = k

        if take > best_take:
            # 再次核对被匹配的那一段与历史条目的数字/极性是否一致
            matched_slice = cleaned[: pos_map[take - 1] + 1] if take <= len(pos_map) else cleaned
            if h_text:
                if _extract_numeric_signature(matched_slice) != _extract_numeric_signature(h_text):
                    continue
                if _extract_polarity_direction_tokens(matched_slice) != _extract_polarity_direction_tokens(h_text):
                    continue
            best_take = take
            best_matched_text = matched_slice

    if best_take <= 0:
        return False, "", ""

    need_bytes = _min_speech_bytes_for_text(best_matched_text)
    insufficient_audio = need_bytes > 0 and turn_voiced_bytes < need_bytes
    sudden_jump = (len(skel) - len(prev_skel)) >= min_len and len(prev_skel) < (4 if cjk else 10)
    if not insufficient_audio and not sudden_jump:
        return False, "", ""

    reason = "insufficient_turn_audio" if insufficient_audio else "sudden_history_jump"
    reliable_tail = ""
    if best_take < len(skel):
        tail_raw = _after_history(cleaned, pos_map[best_take - 1] + 1)
        if tail_raw and _is_meaningful_delta(tail_raw):
            reliable_tail = tail_raw
    return True, reason, reliable_tail


def _extract_numeric_signature(text: str) -> tuple[str, ...]:
    nums = list(_NUM_TOKEN_RE.findall(text))
    for m in _ZH_NUM_RUN_RE.findall(text):
        if len(m) >= 2 or any(ch in "一二两三四五六七八九十百千万亿" for ch in m):
            nums.append(m)
    return tuple(nums)


def _extract_polarity_direction_tokens(text: str) -> tuple[str, ...]:
    en_toks = [
        w.lower() for w in _EN_WORD_RE.findall(text)
        if w.lower() in _DIRECTION_OR_POLARITY_EN or w.lower().endswith(("n't", "n’t"))
    ]
    zh_toks = [ch for ch in text if ch in _DIRECTION_OR_POLARITY_ZH]
    return tuple(en_toks + zh_toks)


def _edit_distance(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            sub = prev[j - 1] + (0 if ca == cb else 1)
            dele = prev[j] + 1
            ins = cur[j - 1] + 1
            best = sub if sub <= dele else dele
            cur[j] = best if best <= ins else ins
        prev = cur
    return prev[-1]


def _is_substantive_revision(old_text: str, new_text: str) -> bool:
    """判断同回合权威 final 对应区段相对已软切文本是否发生实质修订（姓名/金额/方向/孤字补全等）。"""
    old_skel = _alnum_skeleton(old_text)[0]
    new_skel = _alnum_skeleton(new_text)[0]
    if not old_skel or not new_skel or old_skel == new_skel:
        return False
    if _extract_numeric_signature(old_text) != _extract_numeric_signature(new_text):
        return True
    if _extract_polarity_direction_tokens(old_text) != _extract_polarity_direction_tokens(new_text):
        return True
    cjk = _is_cjk_dominant(new_text) or _is_cjk_dominant(old_text)
    dist = _edit_distance(old_skel, new_skel)
    base_len = max(len(old_skel), len(new_skel))
    if cjk:
        # 孤字补全、边界补尾（如“实际上在”→“实际上在猝死。”）、增首或省尾（删误吞重复）
        if new_skel.startswith(old_skel) and len(new_skel) > len(old_skel):
            return True
        if new_skel.endswith(old_skel) and len(new_skel) > len(old_skel):
            return True
        if old_skel.startswith(new_skel) and (len(old_skel) - len(new_skel)) >= 2:
            return True
        return dist >= 2 and (dist * 100 >= base_len * 8)
    # 英文：边界补尾/增首/省尾（至少一个词级增删）或编辑距离 >= 3 且变动占比 >= 8%
    if new_skel.startswith(old_skel) and (len(new_skel) - len(old_skel)) >= 2:
        return True
    if new_skel.endswith(old_skel) and (len(new_skel) - len(old_skel)) >= 2:
        return True
    if old_skel.startswith(new_skel) and (len(old_skel) - len(new_skel)) >= 3:
        return True
    return dist >= 3 and (dist * 100 >= base_len * 8)


def _analyze_soft_final_alignment(
    raw_final: str,
    consumed: int,
    anchor: str,
    *,
    prefix_skel: str = "",
    last_piece: str = "",
    prior_prefix_skel: str = "",
) -> dict[str, object]:
    """将同回合权威 final 与已软切交付对齐，区分纯剥离、同回合修订、孤字补全与纯新尾。

    返回值键：
      - ``matched_prefix``: bool（final 开头是否覆盖了本回合已软切前缀）
      - ``is_revision``: bool（是否对最近一段已软切交付产生实质修订）
      - ``revised_text``: str（实质修订后的该段文本）
      - ``tail``: str（剥离已交付前缀后的真正新尾）
      - ``tail_offset``: int（新尾在 ``raw_final`` 中的起始字符偏移）
    """
    if consumed <= 0 and not anchor:
        return {
            "matched_prefix": False,
            "is_revision": False,
            "revised_text": "",
            "revised_span": None,
            "tail": raw_final,
            "tail_offset": 0,
        }
    cjk = _is_cjk_dominant(raw_final)
    skel, pos_map = _alnum_skeleton(raw_final)
    if not skel:
        return {
            "matched_prefix": False,
            "is_revision": False,
            "revised_text": "",
            "revised_span": None,
            "tail": raw_final,
            "tail_offset": 0,
        }

    # 1) 定位已软切前缀在 raw_final 中的结束偏移 end_char
    end_char = -1
    min_sub = 6 if cjk else 10
    probe = anchor
    if probe and probe not in skel and len(probe) > min_sub:
        probe = probe[-min_sub:]
    if probe and probe in skel:
        end_char = _realign_consumed(raw_final, consumed, anchor, cjk=cjk)
    else:
        end_skel = -1
        if prefix_skel:
            strict_slack = 6 if cjk else 12
            end_skel, cost = _anchored_prefix_end(skel, prefix_skel, slack=strict_slack)
            strict_max = max(1, min(8, len(prefix_skel) // 5))
            if end_skel < 1 or cost > strict_max:
                # 宽松同回合修订对齐：处理如“我姓黄…黄浩策略”→“我是洪浩先生…洪浩策略”或金额/方向修订
                loose_slack = max(strict_slack, len(prefix_skel) // 2)
                end_skel, cost = _anchored_prefix_end(skel, prefix_skel, slack=loose_slack)
                loose_max = max(5 if cjk else 4, int(len(prefix_skel) * 0.50))
                if end_skel >= 1 and cost <= loose_max:
                    matched_head = skel[:end_skel]
                    # 要求共享足够多的真实字符集合（防止完全无关的新回合被误吸附）
                    common_chars = sum(
                        min(matched_head.count(ch), prefix_skel.count(ch))
                        for ch in set(prefix_skel)
                    )
                    if common_chars * 100 < len(prefix_skel) * 50:
                        end_skel = -1
                else:
                    end_skel = -1
        elif anchor:
            approx = (
                len(_alnum_skeleton(raw_final[:min(consumed, len(raw_final))])[0])
                if consumed > 0 else len(skel)
            )
            slack = 4 if cjk else 8
            end_skel, cost = _fuzzy_align_end(
                skel, anchor, lo=approx - slack, hi=approx + slack,
            )
            if end_skel < 1 or cost > max(1, len(anchor) // 5):
                end_skel = -1
        if end_skel > 0:
            if end_skel >= len(skel):
                end_char = len(raw_final)
            else:
                end_char = pos_map[end_skel - 1] + 1

    if end_char < 0:
        return {
            "matched_prefix": False,
            "is_revision": False,
            "revised_text": "",
            "revised_span": None,
            "tail": raw_final,
            "tail_offset": 0,
        }

    # 若 end_char 落在数字与紧邻 %/‰/温度符号之间，把附着符号归入前缀，避免 tail 冒出孤立 '%'
    if (
        end_char < len(raw_final)
        and raw_final[end_char] in _QTY_ATTACH_SYMBOLS
        and end_char > 0
        and raw_final[end_char - 1].isdigit()
    ):
        end_char += 1

    # 将切点越过紧贴的句末标点归入前缀，确保修订文本保留自然标点
    prefix_end = end_char
    while prefix_end < len(raw_final) and raw_final[prefix_end] in ",.;:!?，。；：！？、…”’」』）)]】》":
        prefix_end += 1
    aligned_full_prefix = raw_final[:prefix_end].strip()
    had_any_punct_at_cut = bool(
        aligned_full_prefix
        and aligned_full_prefix[-1] in ",.;:!?，。；：！？、…"
    ) or any(ch in ",.;:!?，。；：！？、…" for ch in raw_final[end_char:prefix_end])
    tail = _after_history(raw_final, prefix_end)
    tail_offset = prefix_end
    while tail_offset < len(raw_final) and raw_final[tail_offset] in _SOFT_SKIP_TAIL:
        tail_offset += 1

    # 2) 跨行边界修复（当 raw_final 在原切点处无标点分隔时）：
    #    - 省尾归还：若 aligned_full_prefix 内部已有强句末标点，且标点后是误吞的短半句尾巴，
    #      将该半句归还给 tail，前缀收缩到句末标点并触发修订；
    #    - 边界补尾 + 新句并发：若原切点后紧跟短补尾（到第一个强句末标点），将短补尾并入前缀修订，
    #      句末标点之后的完整新句保留在 tail 中不重叠交付。
    if tail and not had_any_punct_at_cut:
        shrunk = False
        if cjk:
            inner_matches = list(_ZH_SENT_END.finditer(aligned_full_prefix))
            inner_end = inner_matches[-1].end() if inner_matches else 0
        else:
            inner_end = 0
            for m in _EN_SENT_END.finditer(aligned_full_prefix):
                if _en_sentence_boundary_ok(aligned_full_prefix, m.start(), m.end()):
                    inner_end = m.end()
        if 0 < inner_end < len(aligned_full_prefix):
            before_inner = aligned_full_prefix[:inner_end].strip()
            dangling_suf = aligned_full_prefix[inner_end:].strip()
            if cjk:
                ok_shrink = (
                    len(_alnum_skeleton(before_inner)[0]) >= 4
                    and 1 <= len(_alnum_skeleton(dangling_suf)[0]) <= 12
                )
            else:
                ok_shrink = (
                    len(_EN_WORD_RE.findall(before_inner)) >= 3
                    and 1 <= len(_EN_WORD_RE.findall(dangling_suf)) <= 5
                )
            if ok_shrink:
                lead_ws = len(raw_final[:prefix_end]) - len(raw_final[:prefix_end].lstrip())
                prefix_end = lead_ws + inner_end
                aligned_full_prefix = raw_final[:prefix_end].strip()
                tail = _after_history(raw_final, prefix_end)
                tail_offset = prefix_end
                while tail_offset < len(raw_final) and raw_final[tail_offset] in _SOFT_SKIP_TAIL:
                    tail_offset += 1
                shrunk = True

        if not shrunk and tail:
            rest_after = raw_final[prefix_end:]
            first_end_rel = 0
            if cjk:
                m_sent = _ZH_SENT_END.search(rest_after)
                if m_sent is not None:
                    first_end_rel = m_sent.end()
            else:
                for m_sent in _EN_SENT_END.finditer(rest_after):
                    if _en_sentence_boundary_ok(rest_after, m_sent.start(), m_sent.end()):
                        first_end_rel = m_sent.end()
                        break

            last_unclosed = bool(
                last_piece
                and (
                    not ends_with_sentence(last_piece)
                    or (_zh_dangling_tail(last_piece) if cjk else open_tail(last_piece))
                )
            )
            if first_end_rel > 0:
                patch_text = rest_after[:first_end_rel].strip()
                if cjk:
                    patch_len = len(_alnum_skeleton(patch_text)[0])
                    max_patch = 10 if last_unclosed else 6
                    take_patch = 1 <= patch_len <= max_patch
                else:
                    patch_words = len(_EN_WORD_RE.findall(patch_text))
                    max_patch = 4 if last_unclosed else 2
                    take_patch = 1 <= patch_words <= max_patch
                if take_patch:
                    prefix_end += first_end_rel
                    aligned_full_prefix = raw_final[:prefix_end].strip()
                    tail = _after_history(raw_final, prefix_end)
                    tail_offset = prefix_end
                    while tail_offset < len(raw_final) and raw_final[tail_offset] in _SOFT_SKIP_TAIL:
                        tail_offset += 1
            elif last_unclosed:
                # 末尾无句末标点的极短补尾（如“实际上在”→“实际上在猝死”）
                if cjk:
                    tail_len = len(_alnum_skeleton(tail)[0])
                    take_whole = 1 <= tail_len <= 6
                else:
                    tail_words = len(_EN_WORD_RE.findall(tail))
                    take_whole = 1 <= tail_words <= 3
                if take_whole:
                    prefix_end = len(raw_final)
                    aligned_full_prefix = raw_final.strip()
                    tail = ""
                    tail_offset = len(raw_final)

    # 3) 若剥离后仅剩中文孤字残片（非独立应答/数字），直接并入前缀修订，不让孤字独立成行
    if cjk and tail:
        tail_skel = _alnum_skeleton(tail)[0]
        if (
            len(tail_skel) == 1
            and _CJK_RE.fullmatch(tail_skel)
            and tail_skel not in _ZH_SINGLE_SEMANTIC_REPLY
            and not tail_skel.isdigit()
        ):
            aligned_full_prefix = raw_final.strip()
            tail = ""
            tail_offset = len(raw_final)

    # 4) 清理前缀已含 %/‰ 后残留在 tail 开头的重复孤立符号
    if tail:
        cleaned_tail = _strip_duplicate_leading_qty_symbol(tail, aligned_full_prefix or last_piece)
        if cleaned_tail != tail:
            tail = cleaned_tail
            if not tail:
                tail_offset = len(raw_final)

    # 5) 提取对应 last_piece 的修订区间（多段软切时跳过更早几段）
    aligned_last = aligned_full_prefix
    if prior_prefix_skel and last_piece:
        p_skel, p_pos = _alnum_skeleton(aligned_full_prefix)
        if p_skel and len(prior_prefix_skel) < len(p_skel):
            prior_end, prior_cost = _anchored_prefix_end(
                p_skel, prior_prefix_skel, slack=6 if cjk else 12,
            )
            if prior_end > 0 and prior_cost <= max(2, len(prior_prefix_skel) // 4):
                if prior_end < len(p_pos):
                    aligned_last = _after_history(
                        aligned_full_prefix, p_pos[prior_end - 1] + 1,
                    )

    is_rev = bool(last_piece and aligned_last and _is_substantive_revision(last_piece, aligned_last))
    revised_span = _map_span_in_raw(raw_final, aligned_last, search_from=0) if is_rev else None
    return {
        "matched_prefix": True,
        "is_revision": is_rev,
        "revised_text": aligned_last if is_rev else "",
        "revised_span": revised_span,
        "tail": tail,
        "tail_offset": tail_offset,
    }


def _realign_consumed(full: str, approx: int, anchor: str, *, cjk: bool) -> int:
    """用上次软切末尾的 alnum 骨架锚点在 approx 附近重对齐已消费偏移。"""
    if approx <= 0:
        return 0
    if not anchor:
        return min(approx, len(full))
    skel, pos_map = _alnum_skeleton(full)
    if not skel:
        return 0
    # 枚举所有匹配 anchor 的结束位置，选取离 approx 最近且不大幅倒退的匹配，
    # 防止同一段里重复短语（如多次出现 "good opportunity"）误配到前文。
    target_end = min(approx, len(full))
    min_char = max(0, target_end - (18 if cjk else 40))
    max_char = min(len(full), target_end + (18 if cjk else 40))
    best_pos = -1
    best_dist = 10**9
    start = 0
    while True:
        idx = skel.find(anchor, start)
        if idx < 0:
            break
        end_char = pos_map[idx + len(anchor) - 1] + 1
        if min_char <= end_char <= max_char:
            dist = abs(end_char - target_end)
            if dist < best_dist:
                best_dist = dist
                best_pos = end_char
        start = idx + 1
    if best_pos < 0:
        # 锚点被大幅改写：退回尝试更短尾锚点（>=6 CJK / >=10 Latin），仍找不到则做容错对齐。
        min_sub = 6 if cjk else 10
        if len(anchor) > min_sub:
            sub = anchor[-min_sub:]
            return _realign_consumed(full, approx, sub, cjk=cjk)
        if len(anchor) >= min_sub:
            approx_skel = len(_alnum_skeleton(full[:min(approx, len(full))])[0])
            slack = 6 if cjk else 12
            end_skel, cost = _fuzzy_align_end(
                skel, anchor, lo=approx_skel - slack, hi=approx_skel + slack,
            )
            if end_skel > 0 and cost <= max(1, len(anchor) // 5):
                best_pos = pos_map[end_skel - 1] + 1
        if best_pos < 0:
            return min(approx, len(full))
    # 越过紧贴旧句末尾的标点与空白，返回新句起点。
    while best_pos < len(full) and full[best_pos] in _SOFT_SKIP_TAIL:
        best_pos += 1
    return best_pos


def _soft_strip_final(
    raw_final: str, consumed: int, anchor: str, *, prefix_skel: str = ""
) -> str:
    """服务端 final 到达时剥离已软切前缀；若 final 只是本段尾巴（不含前文锚点）则整段保留。

    interim→final 有错别字或增删字时精确锚点会失配：此时用已交付前缀骨架
    （`prefix_skel`，缺失时退到尾锚点）做锚定首部的半全局对齐，只在编辑距离与
    长度偏差都很小时才剥离，既不让整句重发成第二行，也不吞掉真实改写后的新内容。
    """
    if consumed <= 0 and not anchor:
        return raw_final
    cjk = _is_cjk_dominant(raw_final)
    skel, pos_map = _alnum_skeleton(raw_final)
    if not skel:
        return raw_final
    min_sub = 6 if cjk else 10
    probe = anchor
    if probe and probe not in skel and len(probe) > min_sub:
        probe = probe[-min_sub:]
    if probe and probe in skel:
        offset = _realign_consumed(raw_final, consumed, anchor, cjk=cjk)
        return _after_history(raw_final, offset)
    end_skel = -1
    if prefix_skel:
        slack = 6 if cjk else 12
        end_skel, cost = _anchored_prefix_end(skel, prefix_skel, slack=slack)
        if end_skel < 1 or cost > max(1, min(8, len(prefix_skel) // 5)):
            end_skel = -1
    elif anchor:
        # 只有尾锚点（占位落句后迟到的 final）：对齐位置收窄到已消费骨架偏移附近。
        approx = (
            len(_alnum_skeleton(raw_final[:min(consumed, len(raw_final))])[0])
            if consumed > 0 else len(skel)
        )
        slack = 4 if cjk else 8
        end_skel, cost = _fuzzy_align_end(
            skel, anchor, lo=approx - slack, hi=approx + slack,
        )
        if end_skel < 1 or cost > max(1, len(anchor) // 5):
            end_skel = -1
    if end_skel < 0:
        return raw_final
    if end_skel >= len(skel):
        return ""
    return _after_history(raw_final, pos_map[end_skel - 1] + 1)


def _split_burst_final(text: str) -> list[str]:
    """突发多句 final 按 1–2 句拆段，尾巴太短则并入前段（VERBATIM / SMART 通用）。"""
    rest = (text or "").strip()
    if not rest:
        return []
    pieces: list[str] = []
    while rest:
        cjk = _is_cjk_dominant(rest)
        limit = SOFT_ZH_UNPUNCT_CHARS if cjk else SOFT_EN_UNPUNCT_CHARS
        tail_min = BURST_ZH_TAIL_MIN if cjk else BURST_EN_TAIL_MIN
        if len(rest) <= limit:
            break
        cut_pos, _ = (
            _find_zh_cut_candidate(rest) if cjk else _find_en_cut_candidate(rest)
        )
        if not cut_pos or cut_pos >= len(rest):
            break
        tail = rest[cut_pos:].strip()
        if len(tail) < tail_min:
            break
        piece = rest[:cut_pos].strip()
        if not piece:
            break
        pieces.append(piece)
        rest = tail
    if not pieces:
        return [rest]
    pieces.append(rest)
    return pieces


def _alnum_skeleton(text: str) -> tuple[str, list[int]]:
    chars: list[str] = []
    positions: list[int] = []
    for pos, ch in enumerate(text):
        if ch.isalnum():
            chars.append(ch.lower())
            positions.append(pos)
    return "".join(chars), positions


def _after_history(full: str, end_pos: int) -> str:
    # 只越过紧贴旧文的分隔符和收尾符号，保留新话轮的开引号、负号、币种等。
    tail = full[end_pos:].lstrip(",.;:!?，。；：！？、…”’」』）)]】》")
    if tail.startswith(('" ', "' ")):
        tail = tail[1:]
    return tail.strip()


_HAN_GAP = re.compile(r"(?<=[\u3400-\u9fff])[\t \u00a0\u3000]+(?=[\u3400-\u9fff])")


def _normalize_text(text: str, *, chinese: bool = False) -> str:
    value = re.sub(r"\s*\r?\n+\s*", " ", str(text or "")).strip()
    # Gemini 草稿偶尔把一个词写成“结辩环 节”。两边都是汉字才去空格，
    # 保留标点后的空格、英文词间距、数字及中英混排中的分隔。
    return _HAN_GAP.sub("", value) if chinese else value


def _revised_end(full: str, start: int) -> int:
    """找被改写句子的原生句末，跳过小数点和缩写。"""
    for i in range(start, len(full)):
        if full[i] in SENT_END:
            return i + 1
        if full[i] == "." and (i + 1 == len(full) or full[i + 1].isspace() or full[i + 1] in '"”’'):
            if ends_with_sentence(full[max(0, i - 16):i + 1]):
                return i + 1
    return 0


def _smart_delta(prev: str, full: str, *, resumed: bool = False) -> str:
    """只在 SMART 累计定稿中定位已交付边界，按原文下标截取新增内容。"""
    p = (prev or "").strip()
    f = (full or "").strip()
    if not f:
        return ""
    if not p:
        return f
    if f == p:
        return ""
    if f.startswith(p):
        return _after_history(f, len(p))
    sp, _ = _alnum_skeleton(p)
    sf, pos_f = _alnum_skeleton(f)
    if not sp:
        return f
    if not sf or sp.startswith(sf):
        return ""
    if sf.startswith(sp):
        return _after_history(f, pos_f[len(sp) - 1] + 1)

    common = 0
    for before, after in zip(sp, sf):
        if before != after:
            break
        common += 1

    # 历史纠错、缩写：找旧文末尾仍完整保留的片段。限制查找次数，避免对
    # 长会话的累计全文做二次复杂度的全局对齐。
    min_match = 6 if re.search(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]", sp[-12:]) else 10
    for size in range(min(32, len(sp)), min_match - 1, -1):
        # 公共前缀里可能也出现过同一句，不能将它当作被改写的末句。
        index = sf.rfind(sp[-size:], common)
        if index >= 0:
            return _after_history(f, pos_f[index + size - 1] + 1)

    # 旧末句也改了：跳过被改写的部分，等模型自己的句末再取新话。
    # 仅改词、无明确边界时不拼入草稿，也不把旧文重新发给翻译。
    end = _revised_end(f, pos_f[common])
    if common >= min_match:
        return _after_history(f, end) if end else ""

    # 很短的历史可能只有日期、数字或称呼发生变化。只比较句首和句尾，
    # 避免把续接后碰巧同几个字开头的独立话轮误当成旧文。
    if end and len(sp) <= 32:
        revised, _ = _alnum_skeleton(f[:end])
        matched = common
        for before, after in zip(reversed(sp[common:]), reversed(revised[common:])):
            if before != after:
                break
            matched += 1
        if matched >= 4 and matched * 3 >= 2 * max(len(sp), len(revised)):
            return _after_history(f, end)
    # 续接后历史已被服务端清空，第一条独立定稿原样交付。
    return f if resumed else ""


def _match_piece_in_skel(
    skel: str,
    piece_skel: str,
    start: int,
    *,
    cjk: bool,
    allow_shorter_whole: bool = False,
) -> tuple[int, int, int] | None:
    """在 ``skel[start:]`` 中定位单条软切交付对应的骨架区间 ``(s, e, cost)``。"""
    if not piece_skel or start >= len(skel):
        return None
    sub = skel[start:]
    strict_slack = 6 if cjk else 12
    end_s, cost_s = _anchored_prefix_end(sub, piece_skel, slack=strict_slack)
    strict_max = max(1, min(8, len(piece_skel) // 5))
    if end_s >= 1 and cost_s <= strict_max:
        return (start, start + end_s, cost_s)

    loose_slack = max(strict_slack, len(piece_skel) // 2)
    end_l, cost_l = _anchored_prefix_end(sub, piece_skel, slack=loose_slack)
    loose_max = max(5 if cjk else 4, int(len(piece_skel) * 0.50))
    if end_l >= 1 and cost_l <= loose_max:
        head = sub[:end_l]
        common = sum(min(head.count(ch), piece_skel.count(ch)) for ch in set(piece_skel))
        if common * 100 >= len(piece_skel) * 50:
            return (start, start + end_l, cost_l)

    if allow_shorter_whole and len(sub) < len(piece_skel) and len(sub) >= (4 if cjk else 8):
        end_p, cost_p = _anchored_prefix_end(piece_skel, sub, slack=max(6, len(sub) // 2))
        if end_p >= 1 and cost_p <= max(4, int(len(sub) * 0.45)):
            common = sum(min(sub.count(ch), piece_skel[:end_p].count(ch)) for ch in set(sub))
            if common * 100 >= len(sub) * 60:
                return (start, start + len(sub), cost_p)
        common_all = sum(min(sub.count(ch), piece_skel.count(ch)) for ch in set(sub))
        edge_len = min(6, len(sub))
        if common_all * 100 >= len(sub) * 75 and (
            sub[:edge_len] in piece_skel or sub[-edge_len:] in piece_skel
        ):
            return (start, start + len(sub), len(piece_skel) - common_all)

    probe_len = min(len(piece_skel), 10 if cjk else 18)
    anchor_len = min(len(piece_skel), 10 if cjk else 16)
    if probe_len >= (6 if cjk else 10):
        pos_head = sub.find(piece_skel[:probe_len])
        if pos_head > 0:
            end_h, cost_h = _anchored_prefix_end(sub[pos_head:], piece_skel, slack=loose_slack)
            if end_h >= 1 and cost_h <= loose_max:
                head = sub[pos_head:pos_head + end_h]
                common = sum(min(head.count(ch), piece_skel.count(ch)) for ch in set(piece_skel))
                if common * 100 >= len(piece_skel) * 55:
                    return (start + pos_head, start + pos_head + end_h, cost_h)
        pos_tail = sub.find(piece_skel[-anchor_len:])
        if pos_tail > 0:
            est_end = pos_tail + anchor_len
            est_start = max(0, est_end - len(piece_skel))
            cand_slice = sub[est_start:est_end]
            common = sum(min(cand_slice.count(ch), piece_skel.count(ch)) for ch in set(piece_skel))
            if common * 100 >= len(piece_skel) * 50:
                return (start + est_start, start + est_end, len(piece_skel) - common)
    return None


def _snap_prefix_end(text: str, char_end: int) -> int:
    pos = max(0, min(char_end, len(text)))
    if pos < len(text) and text[pos] in _QTY_ATTACH_SYMBOLS and pos > 0 and text[pos - 1].isdigit():
        pos += 1
    while pos < len(text) and text[pos] in ",.;:!?，。；：！？、…”’」』）)]】》":
        pos += 1
    return pos


def reconcile_turn_deliveries(
    raw_final: str,
    deliveries: Sequence[dict[str, object]],
    *,
    raw_final_orig: str = "",
) -> dict[str, object]:
    """按整回合权威 ``raw_final`` 逐条核对本回合全部未确认交付（Gemini/Qwen 共享）。

    返回 ``{"matched": bool, "actions": [...], "tail": str, "tail_offset": int}``：
    - ``actions`` 中每条为 ``{"kind": "retract"|"confirm"|"revise", "delivery": rec, ...}``；
    - 无匹配且未被覆盖的旧交付标为 ``retract``；
    - 相同文本的匹配交付标为 ``confirm``（不重译、仅升级正式确认）；
    - 等长改数、插入否定、变长或缩短等改写标为 ``revise``；
    - 最后一条匹配交付复用 ``_analyze_soft_final_alignment`` 完成边界修复与新尾剥离。
    """
    if not deliveries:
        return {"matched": False, "actions": [], "tail": raw_final, "tail_offset": 0}
    cjk = _is_cjk_dominant(raw_final)
    final_skel, pos_map = _alnum_skeleton(raw_final)
    if not final_skel:
        return {
            "matched": False,
            "actions": [{"kind": "retract", "delivery": rec} for rec in deliveries],
            "tail": raw_final,
            "tail_offset": 0,
        }

    matches: list[tuple[int, int, int] | None] = [None] * len(deliveries)
    cursor = 0
    for idx, rec in enumerate(deliveries):
        d_text = str(rec.get("text") or "")
        d_skel = str(rec.get("skel") or _alnum_skeleton(d_text)[0])
        is_last = idx == len(deliveries) - 1
        m = _match_piece_in_skel(final_skel, d_skel, cursor, cjk=cjk, allow_shorter_whole=is_last)
        if m is not None:
            matches[idx] = m
            cursor = m[1]

    matched_indices = [i for i, m in enumerate(matches) if m is not None]
    if not matched_indices:
        return {
            "matched": False,
            "actions": [{"kind": "retract", "delivery": rec} for rec in deliveries],
            "tail": raw_final,
            "tail_offset": 0,
        }

    char_spans: dict[int, tuple[int, int]] = {}
    first_idx = matched_indices[0]
    last_idx = matched_indices[-1]
    prev_char_end = 0
    raw_pkt_for_span = raw_final_orig or raw_final

    for pos_i, idx in enumerate(matched_indices):
        ms, me, _cost = matches[idx]  # type: ignore[misc]
        c_start = 0 if idx == first_idx else prev_char_end
        if idx != last_idx:
            raw_end = len(raw_final) if me >= len(final_skel) else pos_map[me - 1] + 1
            c_end = _snap_prefix_end(raw_final, raw_end)
            if pos_i + 1 < len(matched_indices):
                nxt_ms = matches[matched_indices[pos_i + 1]][0]  # type: ignore[index]
                nxt_start = pos_map[nxt_ms] if nxt_ms < len(pos_map) else len(raw_final)
                if c_end > nxt_start:
                    c_end = nxt_start
            char_spans[idx] = (c_start, c_end)
            prev_char_end = c_end
        else:
            char_spans[idx] = (c_start, len(raw_final) if me >= len(final_skel) else pos_map[me - 1] + 1)

    # 最后一条匹配交付：若非整句缩短，复用 _analyze_soft_final_alignment 做精细边界修复与新尾剥离
    last_rec = deliveries[last_idx]
    last_text = str(last_rec.get("text") or "")
    last_skel = str(last_rec.get("skel") or _alnum_skeleton(last_text)[0])
    last_c_start, last_est_end = char_spans[last_idx]
    last_ms, last_me, _last_cost = matches[last_idx]  # type: ignore[misc]
    rem_final = raw_final[last_c_start:]
    rem_skel_len = len(final_skel) - last_ms
    is_shorter_whole = last_me >= len(final_skel) and rem_skel_len < len(last_skel)

    tail = ""
    tail_offset = len(raw_final)
    last_aligned_text = rem_final.strip()
    if is_shorter_whole:
        last_c_end = len(raw_final)
        last_aligned_text = raw_final[last_c_start:last_c_end].strip()
    else:
        anchor_len = 10 if cjk else 16
        approx_local = max(1, last_est_end - last_c_start)
        aligned = _analyze_soft_final_alignment(
            rem_final,
            approx_local,
            last_skel[-anchor_len:] if last_skel else "",
            prefix_skel=last_skel,
            last_piece=last_text,
            prior_prefix_skel="",
        )
        if aligned["matched_prefix"]:
            tail = str(aligned["tail"])
            tail_offset = last_c_start + int(aligned["tail_offset"])
            if aligned["is_revision"]:
                last_aligned_text = str(aligned["revised_text"]).strip()
            else:
                last_c_end = last_c_start + int(aligned["tail_offset"])
                cand_end = _snap_prefix_end(raw_final, last_est_end)
                last_aligned_text = raw_final[last_c_start:max(cand_end, last_c_start)].strip()
                if tail:
                    pos_tail = raw_final.find(tail, last_c_start)
                    if pos_tail > last_c_start:
                        last_aligned_text = raw_final[last_c_start:pos_tail].strip()
                        tail_offset = pos_tail
            last_c_end = tail_offset if tail else len(raw_final)
        else:
            last_c_end = _snap_prefix_end(raw_final, last_est_end)
            last_aligned_text = raw_final[last_c_start:last_c_end].strip()
            tail = _after_history(raw_final, last_c_end)
            tail_offset = last_c_end
            while tail_offset < len(raw_final) and raw_final[tail_offset] in _SOFT_SKIP_TAIL:
                tail_offset += 1
    char_spans[last_idx] = (last_c_start, last_c_end)

    actions: list[dict[str, object]] = []
    search_cursor = 0
    for idx, rec in enumerate(deliveries):
        if matches[idx] is None:
            actions.append({"kind": "retract", "delivery": rec})
            continue
        cs, ce = char_spans[idx]
        seg_text = last_aligned_text if idx == last_idx else raw_final[cs:ce].strip()
        old_text = str(rec.get("text") or "").strip()
        new_span = _map_span_in_raw(raw_pkt_for_span, seg_text, search_from=search_cursor) if seg_text else (0, 0)
        if new_span[1] > search_cursor:
            search_cursor = new_span[1]
        if not seg_text:
            actions.append({"kind": "retract", "delivery": rec})
        elif seg_text == old_text:
            actions.append({
                "kind": "confirm",
                "delivery": rec,
                "text": seg_text,
                "new_span": new_span,
            })
        else:
            actions.append({
                "kind": "revise",
                "delivery": rec,
                "text": seg_text,
                "new_span": new_span,
                "substantive": _is_substantive_revision(old_text, seg_text),
            })

    return {
        "matched": True,
        "actions": actions,
        "tail": tail,
        "tail_offset": tail_offset,
    }


def _smart_new_turn(previous: str, current: str, drafts: deque[str]) -> bool:
    """在累计稿大幅缩短时，用本轮连续变化的草稿核对新话轮。"""
    if len(drafts) < 2:
        return False
    before = _alnum_skeleton(previous)[0]
    after = _alnum_skeleton(current)[0]
    if len(after) < 8 or 2 * len(after) > len(before) or after in before:
        return False
    # 沿用旧稿开头、结尾或历史正文的改写仍交由原去重逻辑处理。
    if before.startswith(after[:4]) or after[-8:] in before:
        return False
    # 仅在句首附近比对，容许“好”与“好的”等口语差异。
    first, second = (_alnum_skeleton(t[:64])[0] for t in (drafts[-2], drafts[-1]))
    if first == second:
        # 长草稿可能只在末尾续写，忽略只改了标点或空格的回包。
        if _alnum_skeleton(drafts[-2])[0] == _alnum_skeleton(drafts[-1])[0]:
            return False
    for offset in range(min(3, len(after) - 7)):
        anchor = after[offset:offset + 8]
        if (anchor in first[:10] and anchor in second[:10]
                and anchor not in before and re.search(r"[\u3400-\u9fff]", anchor)):
            return True
    return False
