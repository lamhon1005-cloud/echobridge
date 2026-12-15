"""按「每块最多 N 行」把一段文字切成多个显示块。

**只做界面排版，不动识别和翻译。** 模型那边仍是一整段，译文也只翻一次；
这里只是把同一段文字摊成几个高度可控的块，往回找的时候不用在一屏里数句子。

为什么不在识别层按句切（试过，已回退）：云端根本不按句子给结果——
百度连续朗读 24 秒只回一条 FIN_TEXT，中间结果里连标点都没有；Google 的假设
又会被反复补句号。按句切只能靠猜，猜错就是切碎或吞字。
按行切是能算准的：字号和可用宽度都在界面手里。
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher

#: 每块几句。**两个视图共用同一个值**。
#:
#: 字幕流（右侧，坐着回看）和字幕条（悬浮，投出去看）是同一份事件的两种排版，
#: 块边界必须停在同一批句子上。原来字幕条是「一段一块」——那是在"一行=一句"的
#: 时候定的，后来 `RowAssembler` 把行改成连续句子流（一行三句很常见），
#: 字幕条就把三句塞进一个块，主面板却是三块，两边彻底对不上。
BLOCK_SENTENCES = 1

from ..capabilities import uses_direct_turn_interp, uses_reading_first_mai_zh
from ..subtitle import _prefix_index, caption_unit_sentences, group_sentences, is_prefix_version, open_tail

# CJK 字/标点各自成一个可断点；连续非空白（英文单词、数字）算一个整体；空白单独成 token。
# 这样中文按字断、英文按词断，不会把 "safety" 拆成 "safe" + "ty"。
_TOKEN = re.compile(
    r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]"
    r"|[^\s\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]+"
    r"|\s+"
)


# 不能出现在行首的标点（中文排版里"标点悬挂"的最简版）
_CLOSE = "，。、；：！？…·,.;:!?)]}》」』”’"


def _han_tokens(text: str) -> list[str]:
    """Prefer system word breaks between Han characters. Preserve Latin words and numbers."""
    from ..asr.zh_boundary import word_boundaries
    points = word_boundaries(text)
    if not points:
        return _TOKEN.findall(text)
    words = []
    for match in _TOKEN.finditer(text):
        tok = match.group()
        if (words and (tok in _CLOSE or (
                match.start() not in points and re.fullmatch(r"[\u3400-\u9fff]", tok)
                and re.search(r"[\u3400-\u9fff]$", words[-1])))):
            words[-1] += tok
        else:
            words.append(tok)
    return words


def wrap_lines(text: str, measure, width: int, *, balance_tail: bool = True,
               han_words: bool = False) -> list[str]:
    """按像素宽度折行。

    measure(s) 返回 s 的像素宽度（QFontMetrics.horizontalAdvance）。
    单词比一整行还宽时（长 URL、无空格长串）按字符硬切，不会让 Qt 再折一次。
    """
    if not text:
        return []
    width = max(24, int(width))
    out: list[str] = []

    # 按段处理：用户自己敲的换行不能被"尾行平衡"跨段搞乱
    for para in str(text).split("\n"):
        lines: list[str] = []
        line = ""
        for tok in (_han_tokens(para) if han_words else _TOKEN.findall(para)):
            if tok.isspace():
                if line:
                    line += tok
                continue
            if line and measure(line + tok) > width:
                # 行尾空格先留着：平衡尾行时要靠它认词边界
                lines.append(line)
                line = tok
            else:
                line += tok
            while len(line) > 1 and measure(line) > width:
                cut = _fit_chars(line, measure, width)
                lines.append(line[:cut])
                line = line[cut:]
        if line.strip() or not lines:
            lines.append(line)

        # Keep a growing line steady. Once it closes, avoid leaving just a
        # word and its punctuation on the last line of either window.
        if (balance_tail and not han_words) or (han_words and re.search(r"[，。！？；：,!?;:]$", para)):
            lines = _balance_last_line(lines, measure, width, han_words=han_words)
        lines = [ln.rstrip() for ln in lines]
        out.extend(_avoid_leading_punct(lines))

    return out


def _avoid_leading_punct(lines: list[str]) -> list[str]:
    """别让一行以标点开头。

    折行是按宽度硬算的，行尾正好占满时，下一个"。"就会被挤到下一行、
    独自占一行——截图里"…下个月的重点工作安排"下面孤零零一个"。"就是这么来的。
    处理办法是把上一行最后一个字一起挪下来（保持每行仍不超宽）。
    """
    for i in range(1, len(lines)):
        cur, prev = lines[i], lines[i - 1]
        if cur and cur[0] in _CLOSE and len(prev) > 1:
            lines[i - 1] = prev[:-1]
            lines[i] = prev[-1] + cur
    return lines


def _balance_last_line(lines: list[str], measure, width: int, *, han_words: bool = False) -> list[str]:
    """最后一行别只剩两三个字。

    贪心折行的通病：前一行塞得满满的，最后一个词或标点被挤到下一行，
    屏幕上就是「…扣分合计 215.5」/「分。」这种尾巴。
    这里按**整词**从上一行往下挪（连同词间空格），尾行至少占五分之一宽。
    按字符挪会出两种事故：把 "27" 拆成 "2"/"7"、"items pending" 粘成 "itemspending"。
    """
    if len(lines) < 2:
        return lines
    target = width * 0.2
    prev, last = lines[-2], lines[-1]
    # System dictionaries also return individual characters for unfamiliar
    # compounds. Prefer a nearby clause break over splitting a short tail.
    if han_words and measure(last.rstrip()) < width * 0.4:
        clause = re.search(r"[，。！？；：,!?;:]\s*(?=[\u3400-\u9fff])[^，。！？；：,!?;:]*$", prev)
        if clause:
            cut = clause.start() + 1
            moved = (prev[cut:] + last).lstrip()
            if measure(prev[:cut]) >= width * 0.6 and target <= measure(moved.rstrip()) <= width:
                lines[-2], lines[-1] = prev[:cut], moved
                return lines
    if measure(last.rstrip()) >= target:
        return lines

    toks = _han_tokens(prev) if han_words else _TOKEN.findall(prev)
    while measure(last.rstrip()) < target:
        j = len(toks)
        while j > 0 and toks[j - 1].isspace():
            j -= 1
        if j == 0:
            break
        start = j - 1
        while start > 0 and toks[start - 1].isspace():
            start -= 1
        if len("".join(toks[:start]).strip()) < 2:
            break
        moved = "".join(toks[start:]) + last
        if han_words and measure(moved.strip()) > width:
            break
        last = moved
        toks = toks[:start]

    lines[-2], lines[-1] = "".join(toks), last.lstrip()
    return lines


def split_blocks(text: str, measure, width: int, max_lines: int) -> list[str]:
    """切成若干块，每块最多 max_lines 行。

    块内用 \\n 把行固定下来：Qt 的 QLabel 还会自己折行，行宽已经算到刚好放得下，
    再折就会多出一行——这正是要避免的。
    """
    lines = wrap_lines(text, measure, width)
    if not lines:
        return []
    n = max(1, int(max_lines))
    return ["\n".join(lines[i : i + n]) for i in range(0, len(lines), n)]
# 句末标点：中日文句号/问号/叹号/省略号，或英文句点（后面必须跟空白或结尾）。
# 英文缩写不能当句末——"Mr. Smith"、"U.S. policy" 被切开，每块句数就乱了。
_SENT_END = re.compile(r"[。！？!?…]+[”’」』）)]*|\.(?=\s|$)")
_AZURE_SENT_END = re.compile(_SENT_END.pattern + r"|[；;]")
_AZURE_UNITS = re.compile(r"[\u3400-\u9fff]|[A-Za-z0-9]+(?:['’\-][A-Za-z0-9]+)*")
_AZURE_OPEN_CLAUSE = re.compile(r"(?:就是|只是|但是|不过|因为|如果|我|你|他|她|它)[。！？.!?\s]*$")
_AZURE_EN_CONTINUATION = re.compile(r"^\s*(?:which|whose|whom|because|although|whereas|whether|of|than)\b", re.I)
_AZURE_EN_QUESTION = re.compile(r"^\s*(?:what|who|whom|whose|when|where|why|how|which)\b", re.I)
_AZURE_EN_ANSWER = re.compile(r"^\s*(?:ok(?:ay)?|yes|no|well|sure|right|yeah|it is|it's|the name)\b", re.I)
_ABBREV = {
    "mr", "mrs", "ms", "dr", "prof", "st", "vs", "etc", "no", "inc", "ltd",
    "co", "jr", "sr", "e.g", "i.e", "u.s", "fig", "al", "approx",
}


def _sentences(text: str, punctuation: re.Pattern[str] = _SENT_END) -> list[tuple[str, bool]]:
    """切句，附带「这句是否已收口（有句末标点）」。

    最后那句通常还在长，标 closed=False：它不参与「满 N 句封块」的计数，
    否则一句话说到一半就被封进块里，后半句只能另起一块。

    **假句末只防英文**。云端在 VAD 停顿处补的句号（`…that's an.` / `…don't have the.`）
    看着像句末，切下去就是"块 4 停在小写单词上、块 5 从 an 开头"。
    但这条判据**不能套到中文上**：`_OPEN_CJK` 里有"的"，于是
    `那是需要得到邀请的。` 被判成没说完、和下一句并成一句——
    译文句数少一个，`align_blocks` 按句对齐时后面整排错一格
    （第 5 块吃两句译文、第 8 块空白）。

    两层用途本来就不同：
    * 识别层（`RowAssembler`）判"要不要换行"，判错代价是并成一行，所以**宁保守**；
    * 显示层判"块边界在哪"，块是给人读的，`…的。` 就是完整句，**要忠实地切**。

    所以这里只在句末是英文句点时才查 `open_tail`；中文 `。！？…` 一律切。
    """
    out: list[tuple[str, bool]] = []
    start = 0
    for m in punctuation.finditer(text):
        punct = m.group(0)
        if punct.startswith("."):
            word = re.search(r"([A-Za-z.]+)$", text[: m.start()])
            if word and word.group(1).lower().strip(".") in _ABBREV:
                continue
            cand = text[start : m.end()]
            if open_tail(cand):
                continue
        else:
            cand = text[start : m.end()]
        out.append((cand, True))
        start = m.end()
    tail = text[start:]
    if tail.strip():
        out.append((tail, False))
    return out


def split_sentences(text: str) -> list[str]:
    """按句末标点切句（标点留在句尾）。只用于排版分组。"""
    return [s for s, _ in _sentences(text)]


def display_units(text: str, cfg=None) -> list[str]:
    """显示块单位：英文本两句一块，中文一句一块（`caption_unit_sentences`）。

    只在**不走 `live_caption_units` 的链路**用（本地 MT、模式=仅识别、其它云端
    翻译）：那些链路的块边界原本就是 `split_sentences`，一句一块同样"滚太快"。
    """
    if uses_direct_turn_interp(cfg):
        # Gemini 直通路径：1 个 ASR 回合 = 1 块，不做二次分句拆块。
        t = (text or "").strip()
        return [t] if t else []
    if uses_reading_first_mai_zh(cfg):
        t = (text or "").strip()
        return [t] if t else []
    n = caption_unit_sentences(cfg)
    sentences = split_sentences(text)
    return group_sentences(sentences, n) if n > 1 else sentences


def align_sentences(
    chunks: list[str], dst: str, *, strict: bool = False, partial: bool = False
) -> list[str]:
    """按原文块序分配译文，句界不随字号和窗口尺寸改变。

    块本身可能**不止一句**（英文本 `live_caption_units` 两句一块）：那就按句数
    分配——两块四句 ↔ 四句译文，第一块吃前两句。句数凑不齐时才退回
    「一句译文对一块」（老行为）或按比例切，不会因为多出来的一句让整排空掉。

    `partial=True` 表示这条译文还在流（草稿）：比原文短时只往前发，不借上一句
    的译文给还没翻到的块。
    """
    if not chunks or not dst.strip():
        return []
    counts = [max(1, len(split_sentences(chunk))) for chunk in chunks]
    if sum(counts) > len(chunks):
        return _align_sentence_text(chunks, counts, dst, partial=partial)
    if strict and len(chunks) > 1:
        targets = split_sentences(dst)
        if len(targets) == len(chunks):
            return targets
        anchored = _align_by_punctuation(chunks, targets)
        if anchored:
            return anchored
        # 抓不到问号/叹号锚点时：草稿（还在流）按句数往前发，别整排空掉；
        # 终稿维持 `[]`——Azure 双边对齐要靠空表判"这一组不能拆"。
        return _align_sentence_text(chunks, counts, dst, partial=True) if partial else []
    return _align_sentence_text(chunks, [1] * len(chunks), dst, partial=partial)


class AzureSentenceEvidence:
    """同一个音频段先前收到的原译文配对，用于证实段内句界。"""

    def __init__(self) -> None:
        self._sources: dict[str, str] = {}
        self._targets: dict[str, str] = {}
        self._paused: dict[tuple[str, str], int] = {}
        self._confirmed: dict[tuple[str, str], tuple[str, str]] = {}

    @staticmethod
    def _key(text: str) -> str:
        return " ".join(text.rstrip(".!?。！？…;；”’」』）) \t\r\n").casefold().split())

    def note(self, source: str, target: str, *, speech_pause_ms: int = 0) -> None:
        if not source or not target:
            return
        if speech_pause_ms:
            key = (source, target)
            if key not in self._paused and len(self._paused) >= 32:
                self._paused.pop(next(iter(self._paused)))
            self._paused[key] = max(speech_pause_ms, self._paused.get(key, 0))
        for index, key, text in (
            (self._sources, self._key(target), source),
            (self._targets, self._key(source), target),
        ):
            if key and not is_prefix_version(index.get(key, ""), text):
                if key not in index and len(index) >= 64:
                    index.pop(next(iter(index)))
                index[key] = text

    @classmethod
    def _punctuated_prefixes(cls, text: str) -> dict[str, str]:
        prefix = ""
        prefixes = {}
        for chunk, _ in _sentences(text, _AZURE_SENT_END)[:-1]:
            prefix += chunk
            prefixes[cls._key(prefix)] = prefix
        return prefixes

    @staticmethod
    def _offset(prefix: str, text: str) -> int:
        if not is_prefix_version(prefix, text):
            return 0
        end = _prefix_index(prefix, text)
        while end < len(text) and text[end] in "。！？!?…；;，,.”’」』）)":
            end += 1
        return end if text[end:].strip() else 0

    @classmethod
    def _revised_target_offset(cls, previous: str, current: str, *, confirmed: bool) -> int:
        """定位改写后的译文边界。原文和这个停顿必须已经确认过。"""
        old = _AZURE_UNITS.findall(previous.casefold())
        if len(old) < 8:
            return 0
        spans = list(_AZURE_UNITS.finditer(current))
        new = [span.group().casefold() for span in spans]
        tail = old[-5:]
        positions = [i for i in range(len(tail), len(new)) if new[i - len(tail):i] == tail]
        if len(positions) != 1:
            if not confirmed or positions:
                return 0
            # 已上屏的句界允许译文句尾改写，但只认一个高度吻合、带句界的前缀。
            matches = []
            for prefix in cls._punctuated_prefixes(current).values():
                words = _AZURE_UNITS.findall(prefix.casefold())
                if len(words) == len(old) and SequenceMatcher(None, old, words, autojunk=False).ratio() >= 0.90:
                    matches.append(prefix)
            return cls._offset(matches[0], current) if len(matches) == 1 else 0
        position = positions[0]
        end = spans[position - 1].end()
        separators = ".。!,，！?？;；" if confirmed else ".。!！?？;；"
        if end == len(current) or current[end] not in separators:
            return 0
        if SequenceMatcher(None, old, new[:position], autojunk=False).ratio() < 0.85:
            return 0
        return cls._offset(current[:end], current)

    @classmethod
    def _following_target_offset(cls, previous: tuple[str, str], source_tail: str, target: str) -> int:
        """前句译文改写较大时，从已配对的下一句定位原切点。"""
        old_source, old_target = previous
        anchor_size = 5
        source_head = _AZURE_UNITS.findall(old_source.casefold())[:anchor_size]
        target_head = _AZURE_UNITS.findall(old_target.casefold())[:anchor_size]
        if (len(source_head) < anchor_size or len(target_head) < anchor_size
                or _AZURE_UNITS.findall(source_tail.casefold())[:anchor_size] != source_head):
            return 0
        spans = list(_AZURE_UNITS.finditer(target))
        tokens = [span.group().casefold() for span in spans]
        matches = [span.start() for i, span in enumerate(spans) if tokens[i:i + anchor_size] == target_head]
        if len(matches) != 1:
            return 0
        anchor = matches[0]
        end = max((len(prefix) for prefix in cls._punctuated_prefixes(target).values()
                   if len(prefix) <= anchor), default=0)
        # 译文可在已核实的下一句前加一个衔接词，切点仍在这个词之前。
        return end if len(_AZURE_UNITS.findall(target[end:anchor])) <= 1 else 0

    def cuts(self, source: str, target: str, allow_new_cuts: bool) -> list[tuple[int, int]]:
        sources = self._punctuated_prefixes(source)
        targets = self._punctuated_prefixes(target)
        proposed = []
        if allow_new_cuts:
            proposed = [
                *self._paused,
                *((prefix, self._targets.get(key, "")) for key, prefix in sources.items()),
                *((self._sources.get(key, ""), prefix) for key, prefix in targets.items()),
            ]
        candidates: dict[tuple[int, int], tuple[int, str, str]] = {}
        for left, right in dict.fromkeys([*self._confirmed, *proposed]):
            src_end = self._offset(left, source)
            if not src_end:
                continue
            confirmed = (left, right) in self._confirmed
            paused_ms = self._paused.get((left, right), 0)
            dst_end = self._offset(right, target)
            rephrased = not dst_end
            if not dst_end and paused_ms and (confirmed or paused_ms >= 260):
                dst_end = self._revised_target_offset(right, target, confirmed=confirmed)
            if not dst_end and confirmed:
                dst_end = self._following_target_offset(self._confirmed[left, right], source[src_end:], target)
            if not dst_end:
                continue
            punctuated = self._key(source[:src_end]) in sources, self._key(target[:dst_end]) in targets
            if not confirmed and not all(punctuated):
                # 两边均无标点时，要求更清楚的停顿。较短停顿需至少一边已经有句界。
                minimum_pause = 140 if any(punctuated) else 260
                if paused_ms < minimum_pause:
                    continue
                if not punctuated[0] and _AZURE_EN_CONTINUATION.match(source[src_end:]):
                    continue
                # 英文问句和下一话轮靠得很近时，先前草稿可能还缺最后一个词。
                if (rephrased and not punctuated[0] and target[:dst_end].rstrip().endswith(("?", "？"))
                        and _AZURE_EN_QUESTION.match(left) and not _AZURE_EN_ANSWER.match(source[src_end:])):
                    continue
                # 两边还没写出句界时，给下一小句多一点上下文再切。
                minimum_tail = 2 if any(punctuated) else 4
                # 有停顿时也保留明显未说完的部分，例如停在连词或主语之后。
                if any(
                    len(_AZURE_UNITS.findall(prefix)) < 5
                    or len(_AZURE_UNITS.findall(rest)) < minimum_tail
                    or open_tail(self._key(prefix) + "。")
                    or _AZURE_OPEN_CLAUSE.search(prefix)
                    for prefix, rest in ((left, source[src_end:]), (right, target[dst_end:]))
                ):
                    continue
            cuts = (src_end, dst_end)
            # 当前版本还能核对的旧切点优先，避免定稿换一套标点时字幕折回。
            score = 4 * confirmed + sum(punctuated) + bool(paused_ms)
            if cuts not in candidates or score > candidates[cuts][0]:
                candidates[cuts] = (score, left, right)
        accepted: dict[tuple[int, int], tuple[str, str]] = {}
        for (i, j), (_, left, right) in sorted(candidates.items(), key=lambda item: -item[1][0]):
            if any((i - old_i) * (j - old_j) <= 0 for old_i, old_j in accepted):
                continue
            accepted[i, j] = (left, right)
        # 只保留当前两边仍吻合的切点，后续补标点不会让这一组重新合并。
        self._confirmed = {boundary: (source[i:], target[j:]) for (i, j), boundary in accepted.items()}
        return sorted(accepted)


def azure_sentence_pairs(
    source: str, covered: str, target: str, evidence: AzureSentenceEvidence | None = None,
    *, allow_new_cuts: bool = True, cfg=None,
) -> tuple[list[str], list[str], list[str]]:
    """同一 SDK 结果中的双语句界不明确时保留原译文整组。"""
    chunks = split_sentences(source)
    if not target or not (covered == source or is_prefix_version(covered, source)):
        return display_units(source, cfg), [], []
    if evidence is not None:
        # 英文有时把一个中文复句拆成两句，也会把另外两句合起来。
        # 两边标点数碰巧相等时，仍需逐个核对切点。
        cuts = evidence.cuts(covered, target, allow_new_cuts)
        start_src = start_cover = start_dst = 0
        sources, covers, destinations = [], [], []
        for end_cover, end_dst in cuts:
            end_src = end_cover if source == covered else evidence._offset(covered[:end_cover], source)
            if end_src <= start_src:
                break
            sources.append(source[start_src:end_src])
            covers.append(covered[start_cover:end_cover])
            destinations.append(target[start_dst:end_dst])
            start_src, start_cover, start_dst = end_src, end_cover, end_dst
        return (
            [*sources, source[start_src:]],
            [*covers, covered[start_cover:]],
            [*destinations, target[start_dst:]],
        )
    translated = split_sentences(covered)
    dst = align_sentences(translated, target, strict=True)
    # 草稿正文可能还在长。只有每块覆盖的是相同位置，才能按块直接更新。
    if dst and len(chunks) >= len(translated) and all(
        is_prefix_version(old, current) for old, current in zip(translated, chunks)
    ):
        return chunks, translated, dst
    return [source], [covered], [target]


def _align_by_punctuation(sources: list[str], targets: list[str]) -> list[str]:
    """句数不同时，只用按顺序唯一匹配的问号或感叹号定位句界。"""
    def ending(text: str) -> str:
        return text.rstrip().rstrip('”’」』）)"').rstrip()[-1:].translate(
            str.maketrans("？！", "?!")
        )

    boundaries = [ending(text) for text in sources[:-1]]
    if any(mark not in ("?", "!") for mark in boundaries):
        return []
    cuts = [(i + 1, ending(text)) for i, text in enumerate(targets[:-1])]
    anchors = [(i, mark) for i, mark in cuts if mark in ("?", "!")]
    if [mark for _, mark in anchors] != boundaries:
        return []
    positions = [0, *(i for i, _ in anchors), len(targets)]
    return ["".join(targets[a:b]) for a, b in zip(positions, positions[1:])]


def _align_sentence_text(
    chunks: list[str], counts: list[int], dst: str, *, partial: bool = False
) -> list[str]:
    if len(chunks) == 1:
        return [dst]
    sentences = split_sentences(dst)
    short = all(counts) and len(sentences) < sum(counts)
    if all(counts) and len(sentences) == sum(counts):
        out = []
        pos = 0
        for count in counts:
            out.append("".join(sentences[pos : pos + count]))
            pos += count
        return out

    if short and partial:
        # **译文还在流**（草稿）且比原文短：只按块内句数往前发，发到没有为止，
        # 后面的块留空。不能按比例切——那会把上一句的译文切半段挂到下一块上，
        # 屏幕上就是「这句原文 + 上一句的译文」，而悬浮条那边是 `…`，两个视图
        # 当场不一致（实测英医学素材：每段 0.2–1.4 秒）。
        # 终稿不这么办：终稿比原文短说明模型合了句，按比例摊开才不至于空一块。
        out = []
        pos = 0
        for count in counts:
            if pos >= len(sentences):
                out.append("")
                continue
            take = sentences[pos : pos + count]
            out.append("".join(take))
            pos += len(take)
        return out

    # 句数对不上（终稿合句 / 译文句更多）：保留全部文本，按长度比例分配，
    # 切点吸标点。
    total = sum(len(c) for c in chunks) or 1
    out = []
    pos = 0
    for i, chunk in enumerate(chunks):
        cut = len(dst)
        if i < len(chunks) - 1 and pos < len(dst):
            cut = _snap_cut(dst, pos, pos + round(len(dst) * len(chunk) / total))
        out.append(dst[pos:cut])
        pos = cut
    return out


#: 次级停顿（逗号、顿号、分号、冒号）。有这些说明是**正常语言**，
#: 只是这句话还没说完；一个都没有才是本地小模型那种「一口气吐字不带标点」。
_SOFT_PUNCT = re.compile(r"[，,、；;：:]")


def _split_sentence_blocks(
    text: str, measure, width: int, max_sentences: int, sentence_lines: int
) -> list[tuple[str, int]]:
    """每块最多 max_sentences 句，返回 (块文本, 这块里有几句)。

    **句子是原子单位，一句就是一块，多高都不拆。** 01 截图里
    "There are hundreds of outlets on this campus, … every single day."
    占三行，iTour 照样是一块；改成按行拆就会断在 "…who don't have the"
    这种小写单词上，等于把刚修好的句界又拆坏一次。

    正在说的那句话（末尾没句号）**同样不拆**——它只是还没说完，
    拆开就是屏幕上多一个以 "questions, that's an." 开头的小写块。
    只有**一个标点都没有**的长串（本地小模型常见）才按行拆，
    那种文本本来就没有句界可依，不拆会撑满整屏。
    """
    cap = max(1, int(sentence_lines))
    blocks: list[tuple[str, bool, int]] = []   # (文本, 是否已折行, 句数)
    buf: list[str] = []
    closed = 0

    def _seal() -> None:
        nonlocal buf, closed
        if buf:
            blocks.append(("".join(buf).lstrip(), False, len(buf)))
            buf = []
            closed = 0

    for sent, is_closed in _sentences(text):
        lines = wrap_lines(sent, measure, width)
        # 未收口的长句：没有句界可依，按行拆。
        if not is_closed and len(lines) > cap and not _SOFT_PUNCT.search(sent):
            _seal()
            for i in range(0, len(lines), cap):
                blocks.append(("\n".join(lines[i : i + cap]), True, 0))
            continue
        # **已收口但长得离谱的**也要拆。正常一句话 2–4 行，`cap*4` 碰不到；
        # 但 Azure/百度会把"到最后才补一个句号"的整段（实测 510 字符、20 行）
        # 报成一句，`_sentences` 认它是完整句、这里又是"完整句不拆"，
        # 结果整屏一块、读都没法读。这种超过 4 倍行数的"句子"已经不是句子了。
        if is_closed and len(lines) > cap * 4:
            _seal()
            for i in range(0, len(lines), cap):
                blocks.append(("\n".join(lines[i : i + cap]), True, 0))
            continue
        buf.append(sent)
        if is_closed:
            closed += 1
            if closed >= max_sentences:
                _seal()

    _seal()

    out: list[tuple[str, int]] = []
    for body, prewrapped, count in blocks:
        text_out = body if prewrapped else "\n".join(wrap_lines(body, measure, width))
        if text_out.strip():
            out.append((text_out, count))
    return out


def split_by_sentences(
    text: str, measure, width: int, max_sentences: int, sentence_lines: int
) -> list[str]:
    """每块最多 max_sentences 句；单句太长时按 sentence_lines 行再拆。"""
    if max_sentences <= 0:
        return split_blocks(text, measure, width, sentence_lines)
    return [b for b, _ in _split_sentence_blocks(text, measure, width, max_sentences, sentence_lines)]


def align_blocks(
    src: str,
    dst: str,
    measure_src,
    measure_dst,
    width: int,
    max_lines: int,
    max_sentences: int = 0,
    covered: str = "",
    partial: bool = False,
) -> tuple[list[str], list[str]]:
    """按原文分块，句数对不上时把整行译文作为独立展示块。

    按视觉行拆开的长句也不能逐块配译文。显式按行排版时仍按行数比例分配。

    `covered` 是**这条译文实际翻到的原文**（`cover_text`）。行还在长的时候它比
    `src` 短，后面那几个块根本没送过翻译；不传的话按比例分配会把上一句的译文
    切一段"借"给它们——屏幕上就是「一句原文 + 牛头不对马嘴的半句译文」，
    而悬浮字幕条那边是空着的（`…`），两个视图当场不一致。
    """
    if max_sentences > 0:
        src_blocks = _split_sentence_blocks(src, measure_src, width, max_sentences, max_lines)
    else:
        src_blocks = [(c, 0) for c in split_blocks(src, measure_src, width, max_lines)]
    if not src_blocks:
        return [], []
    src_chunks = [c for c, _ in src_blocks]

    dst_lines = wrap_lines(dst, measure_dst, width)
    if not dst_lines:
        return src_chunks, []

    if max_sentences > 0:
        limit = len(src_chunks)
        if covered and covered != src and not is_prefix_version(covered, src):
            covered = ""                     # 不是前缀：这条译文已经不适用，交给调用方
        if covered and covered != src:
            limit = len(_split_sentence_blocks(covered, measure_src, width, max_sentences, max_lines))
            limit = max(1, min(limit, len(src_chunks)))
        targets = _align_sentence_text(
            src_chunks[:limit], [n for _, n in src_blocks[:limit]], dst, partial=partial
        )
        targets += [""] * (len(src_chunks) - len(targets))
        return src_chunks, ["\n".join(wrap_lines(t, measure_dst, width)) if t else "" for t in targets]

    weights = [c.count("\n") + 1 for c in src_chunks]
    total = max(1, sum(weights))
    out = []
    pos = 0
    acc = 0
    for i, w in enumerate(weights):
        acc += w
        target = len(dst_lines) if i == len(weights) - 1 else int(round(len(dst_lines) * acc / total))
        take = max(0, target - pos)
        out.append("\n".join(dst_lines[pos : pos + take]))
        pos += take
    return src_chunks, out


def _snap_cut(text: str, start: int, target: int, window: int = 12) -> int:
    """把译文切点挪到标点之后；挪不动就按目标位置硬切。

    只在句数对不上时用：整段译文按原文长度比例分配，切点落在一个词/句中间
    会很难看，优先吸到 `。！？…` 之后，其次是 `，；,;` 之后。
    """
    n = len(text)
    start = max(0, min(start, n))
    target = max(start + 1, min(target, n - 1))
    lo = max(start + 1, target - window)
    hi = min(n - 1, target + window)
    best_sent = best_soft = -1
    for i in range(lo, hi + 1):
        ch = text[i - 1]
        if ch in "。！？…!?":
            best_sent = i
        elif ch in "，；,;：:":
            best_soft = i
    if best_sent > 0:
        return best_sent
    if best_soft > 0:
        return best_soft
    return target


def _fit_chars(s: str, measure, width: int) -> int:
    """s 里最多前几个字符能放进一行（至少 1）。"""
    lo, hi = 1, len(s)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if measure(s[:mid]) <= width:
            lo = mid
        else:
            hi = mid - 1
    return max(1, lo)
