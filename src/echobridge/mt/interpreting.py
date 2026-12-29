"""DeepSeek interpreting. One writer (the MT consumer) owns each spoken prefix."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from ..subtitle import ends_with_sentence
from .glossary import TermHint
from . import numbers

# Keep lexical boundaries and significant symbols. 15, 15.5, 150 and -15 differ.
_TOKEN = re.compile(r"[+-]?\d+(?:[.,]\d+)*%?|[a-zA-Z]+(?:['’][a-zA-Z]+)*|[\w%‰°$€£¥+−]", re.UNICODE)
_SPACE = re.compile(r"\s+")
_BREAK = re.compile(r"[，；：。？！!?]|(?<!\d)[,:;]|[,;:](?!\d)|\.(?=\s|$)")
_UNSAFE = re.compile(
    r"(?:[+\-−\d零一二三四五六七八九十百千万亿点]|百分之|如果|除非|不|没有|未|并非|将|的|把|在|和|就|才|却|仍|还|也|都|更|很|只|再|因为|"
    r"\b(?:if|unless|not|no|the|an?|of|to|and|or|but|for|in|on|at|with|is|are|was|will|can|would|"
    r"one|two|three|four|five|six|seven|eight|nine|ten|hundred|thousand|million|billion))$", re.I)
_ZH_BOUNDARY = re.compile(
    r"(?:(?:今|去|明)年(?:[春夏秋冬][季天]|[上中下]旬|[初底末])?|[上下]半年|季度|以来|期间|目前|(?<=[0-9零一二三四五六七八九十])[年月日]|我们认为|我们预计|我们决定|表示|指出)"
    r"|(?=我们|他们|将会|已经|正在|同比|环比|增长|下降|提高|降低|包括|但是|其中|并且|所以|因为)")


def keys(text: str) -> list[str]:
    return [m.group().casefold() for m in _TOKEN.finditer(text)]


def _units(text):
    # Ignore hesitation sounds, but keep semantic negation, signs and units.
    for m in _TOKEN.finditer(text):
        word = m.group().casefold().replace("’", "'")
        if word not in {"呃", "嗯", "啊", "uh", "um"}:
            yield word, m.start(), m.end()


def covered(previous, current):
    """Map the consumed prefix to current ASR offsets, allowing repaired word spacing."""
    if not previous:
        return 0, 0
    if previous == current:
        return len(current.rstrip("。.,，;；!?！？ ")), len(current)
    old = list(_units(previous))
    new = list(_units(current))
    if not old:
        return None
    n = len(old)
    if [w[0] for w in old] != [w[0] for w in new[:n]]:
        # A joined or split Latin word must still end at a complete token.
        def spelling(word):
            return word if word.isascii() and word.isalpha() else "|" + word + "|"

        expected = "".join(spelling(w) for w, _, _ in old)
        length = 0
        for n, (word, _, _) in enumerate(new, 1):
            part = spelling(word)
            if not expected.startswith(part, length):
                return None
            length += len(part)
            if length == len(expected):
                break
        else:
            return None
    end = new[n-1][2]
    start = new[n][1] if n < len(new) else len(current)
    # The opening delimiter belongs to the *next* phrase. Keep it with
    # its contents both for matching and for downstream translation.
    if n < len(new) and start > end and current[start-1] in "《「『“":
        start -= 1
    return end, start


def delta(previous: str, current: str) -> str | None:
    """None denotes a revision, '' means only punctuation or spacing changed."""
    span = covered(previous, current)
    return current[span[1]:].strip() if span is not None else None


def revised_clause_span(previous: str, current: str):
    """Locate a Chinese clause after a one-token correction near its end.

    The unique suffix check cannot succeed when the last word itself changed.
    Require the same punctuated boundary, a long unchanged lead and no change
    to numbers. Never search ahead to a later occurrence of the old word.
    """
    if not _BREAK.search(previous[-1:]) or not re.search(r"[\u3400-\u9fff]", previous):
        return None
    before = list(_units(previous))
    after = list(_units(current))
    n = len(before)
    if n < 6 or len(after) <= n:
        return None
    end, start = after[n-1][2], after[n][1]
    if not _BREAK.search(current[end:start]):
        return None
    changed = [i for i, (a, b) in enumerate(zip(before, after)) if a[0] != b[0]]
    if len(changed) != 1 or changed[0] < n-2:
        return None
    i = changed[0]
    if not all(re.fullmatch(r"[\u3400-\u9fffa-z]", word) and word not in "零一二三四五六七八九十百千万亿两"
               for word in (before[i][0], after[i][0])):
        return None
    return end, start


_ZH_NUM_RE = re.compile(r"\d+(?:[.,]\d+)*|[零一二三四五六七八九十百千万亿两]")


def revised_tail_span(previous: str, current: str) -> tuple[int, int] | None:
    """在中文已译前缀末尾发生多字/短句词修订（如“医务人员→医生”“弃医从医→弃了从医”）时，
    按匹配的同类标点边界定位后续新句，避免 display_source 与草稿翻译同步卡死直到 final。

    严格保护数字与否定极性：数字或否定变化时返回 None，绝不静默跳过。
    """
    if not _BREAK.search(previous[-1:]) or not re.search(r"[\u3400-\u9fff]", previous):
        return None
    before_units = list(_units(previous))
    after_units = list(_units(current))
    n = len(before_units)
    if n < 4 or len(after_units) <= max(2, n - 3):
        return None
    before_keys = [w for w, _, _ in before_units]
    prev_nums = _ZH_NUM_RE.findall(previous)
    prev_neg = negative_statement(previous)
    lo = max(3, n - 4)
    hi = min(len(after_units) - 1, n + 4)
    for k in range(lo, hi + 1):
        end = after_units[k - 1][2]
        start = after_units[k][1]
        if not _BREAK.search(current[end:start]):
            continue
        if not current[start:].strip():
            continue
        cand_text = current[:start].rstrip()
        if _ZH_NUM_RE.findall(cand_text) != prev_nums:
            continue
        if negative_statement(cand_text) != prev_neg:
            continue
        cand_keys = [w for w, _, _ in after_units[:k]]
        # 要求句首前缀锚定，防止前面整体插入新句导致错位
        if before_keys[0] != cand_keys[0]:
            continue
        if n >= 6 and before_keys[:2] != cand_keys[:2]:
            continue
        sm = SequenceMatcher(None, before_keys, cand_keys, autojunk=False)
        matched = sum(blk.size for blk in sm.get_matching_blocks())
        if n < 6:
            # 短前缀（4–5 字，如“弃医从医,”→“弃了从医,”）：只允许 1 个汉字同长替换
            if k != n or matched < n - 1:
                continue
            diffs = [(a, b) for a, b in zip(before_keys, cand_keys) if a != b]
            if not all(re.fullmatch(r"[\u3400-\u9fff]", w) for pair in diffs for w in pair):
                continue
        elif matched / max(n, k) < 0.65:
            continue
        return end, start
    return None


def _display_unfreeze_tail(previous: str, current: str) -> str:
    """仅用于显示层（display_source）：当中文流式持续增长但已译前缀遭多字修订时，
    按句首锚定与后续标点提取新文字，避免屏幕识别字幕卡死十余秒直到 final。
    """
    before = list(_units(previous))
    after = list(_units(current))
    n = len(before)
    if n < 4 or len(after) < n + 6:
        return ""
    before_keys = [w for w, _, _ in before]
    after_keys = [w for w, _, _ in after]
    prefix_need = min(3, n)
    if before_keys[:prefix_need] != after_keys[:prefix_need]:
        return ""
    for k in range(max(prefix_need, n - 4), len(after)):
        end = after[k - 1][2]
        start = after[k][1]
        if _BREAK.search(current[end:start]) and current[start:].strip():
            return current[start:].strip()
    return ""


def join(prefix: str, part: str) -> str:
    part = part.strip()
    if not prefix or not part:
        return prefix or part
    if prefix[-1].isspace():
        return prefix + part
    space = (prefix[-1].isascii() and part[0].isascii()
             and part[0] not in ",.;:?!%)]}'" and prefix[-1] not in "([{-/")
    return prefix + (" " if space else "") + part


def join_reading(prefix: str, part: str, transcript: str) -> str:
    """Keep first-read words, but let a newly confirmed sentence particle attach."""
    if (prefix.endswith(("。", "！", "？", "!", "?"))
            and re.match(r"^[了着过的吗呢嘛啊呀啦吧][，,。！？!?]", part)
            and transcript.rstrip().endswith(part)):
        before = transcript.rstrip()[:-len(part)].rstrip()
        if before and before[-1] == prefix[-2:-1]:
            prefix = prefix[:-1]
    return join(prefix, part)


def english(text):
    return bool(re.search(r"[a-zA-Z]{2}", text)) and not re.search(r"[\u3400-\u9fff]", text)


def needs_english_complement(clause, tail):
    """Let a short relative clause acquire its object before rendering it.

    In Chinese the object often precedes the head noun. Cutting on either
    side of the relative marker can force the translator to repeat that noun.
    Keep the hold local, so longer clauses can still stream.
    """
    if len(clause.split()) > 12:
        return False
    if re.match(r"(?:that|which|who)(?:['’]s)?\b", tail, re.I):
        return True
    return bool(re.search(r"\b(?:that|which|who)(?:['’]s)?(?:\s+\S+){0,3}$", clause, re.I)
                and re.match(r"(?:a|an|the|this|these|those|your|his|her|our|their)\b", tail, re.I))


def english_cuts(text, common, cuts):
    """Offer a half-clause without waiting for punctuation in a fast run."""
    # Count from the latest real break. A long earlier sentence must not
    # turn a new two-word stub into a standalone translation.
    anchor = max(cuts, default=0)
    words = list(re.finditer(r"\S+", text[anchor:]))
    if len(words) < 6:
        return
    for index in range(len(words) - 2, 3, -1):
        word = words[index]
        cut = anchor + word.end()
        if cut > common or not text[cut:cut+1].isspace():
            continue
        tail = text[cut:].lstrip()
        if re.fullmatch(r"(?:the|an?)", tail, re.I):
            continue
        if re.match(r"(?:not|never|no|n't|of|to|from|with|in|on|for|at|by|about|than)\b", tail, re.I):
            continue
        if re.search(r"\b(?:i|we|they|he|she|you|it|this|that|our|its|their|my|your|his|her|"
                     r"as|by|from|about|would|has|have|had|been|being|could|should|does|do|did|"
                     r"over|under|between|around|roughly|approximately|only|just|also|very|more|"
                     r"first|last|next|such|which|who|because|without|into|through|before|after)$",
                     text[:cut], re.I):
            continue
        # Prefer the start of a new constituent. Otherwise require more
        # context on both sides of an unpunctuated cut.
        if (index >= 5 and len(words) >= index + 3) or re.match(
                r"(?:we|you|they|it|i|he|she|the|a|an|and|but|so|as|because|"
                r"said|says|is|are|has|have|was|were|will|would|can|that|which)\b", tail, re.I):
            cuts.append(cut)


_ZH_NEGATIVE = re.compile(
    r"并非|并不|并未|从未|绝不|不再|不应|不得(?!不)|不需要|不允许|不能|不会|不是|不可能|没有|无法|未能|未曾|无需|无须")
_ZH_QUESTION = re.compile(r"会不会|能不能|是不是|有没有|可不可以|应不应该|要不要|是否")
_EN_NEGATIVE = re.compile(
    r"\b(?:no|not|never|neither|nor|none|nothing|nobody|nowhere|cannot|without|unable|"
    r"impossible|unlikely|lack\w*|fail\w*|refus\w*|absen\w*|prevent\w*|prohibit\w*|avoid\w*|"
    r"unnecessary|free of|hardly|rarely|yet to)\b|n['’]t\b", re.I)


def negative_statement(text):
    words = _ZH_QUESTION.sub("", text)
    return bool(_ZH_NEGATIVE.search(re.sub(r"不得不|不能不|不是不|不是没有办法", "", words)))


def has_negative(text):
    return bool(_EN_NEGATIVE.search(text))


def chinese_cuts(text, stable, points, cuts):
    """Wait for confirming words on the right of an unpunctuated clause."""
    for m in re.finditer(
            r"(?=大约|大概|约为|那么|然后|但这|可是|不过|其实|同时|因此|接下来|也就是说|换句话说|"
            r"总的来说|接着|此外|另外|比如说|事实上|结果是|另一方面|相反|这[个些就]主要|这意味着|"
            r"这说明|那[个些]主要|我相信|我认为|我觉得|大家知道|各位可以)"
            r"|(?<=\d)[个万亿千百年月天元美金人次吨点%]{0,4}(?:左右|上下|以上|以下)"
            r"|对吧|是吧|之后|以前|的时候|(?:完成|结束|实现|发生|打开|恢复|开始|回来|通过)了", stable):
        cut = m.end()
        before = _BREAK.split(text[:cut])[-1]
        if (cut < 5 or cut > len(text)-2 or len(before) < 4 or (points and cut not in points)
                or re.search(r"(?:如果|除非|只要|无论|不仅|从[^到至，。]{0,8}|(?:超过|不到|约为|接近))$", before)
                or re.match(r"(?:的|吗|呢|到|至|和|或|以及)", text[cut:])):
            continue
        cuts.append(cut)
    if not points:
        return
    # A repeated subject often starts the next clause before punctuation arrives.
    # Also consider a new demonstrative topic, once its predicate has started.
    for cut in sorted(points, reverse=True):
        if cut < 9 or cut > len(stable) or cut > len(text)-4:
            continue
        prefix = _BREAK.split(text[:cut])[-1]
        if len(prefix) < 9 or re.search(r"(?:从[^至到]{0,8}|如果|除非|不是说|因为|尽管|或|与|但|这|那|个|是|为|向|比)$", prefix):
            continue
        tail = text[cut:]
        if (re.match(r"(?:这|那)(?:个|些)?(?:主要|就是|其实|已经|还是|属于|可能|还有|也是|说明)", tail)
                or any(prefix[-14:].replace("的", "").endswith(tail[:n]) and cut+n in points
                       for n in range(4, min(12, len(tail), len(prefix))+1)
                       if re.fullmatch(r"[\u3400-\u9fff]+", tail[:n]))):
            cuts.append(cut)
            break


def recognition_terms(glossary, src, dst, domain, existing):
    """Source surfaces only. Respect manual phrases, direction, domain and required terms."""
    phrases = list(existing or ())
    seen = {s.strip().casefold() for s in phrases}
    for term in sorted(glossary, key=lambda t: not t.mandatory):
        if not term.matches_direction(src, dst) or not term.matches_domain(domain):
            continue
        for surface in term.surfaces:
            if len(phrases) >= 1000:
                return phrases
            surface = surface.strip()
            if surface and surface.casefold() not in seen:
                phrases.append(surface)
                seen.add(surface.casefold())
    return phrases


def fixed_translation(piece, terms, target_lang):
    """A complete, unambiguous mandatory term needs no generative rewrite."""
    if len(terms) != 1 or not terms[0].mandatory or target_lang not in ("zh", "en"):
        return ""
    hint = terms[0]
    stem = piece.rstrip(".,!?;:，。！？；：")
    if not any(term_text(stem).casefold() == term_text(name).casefold() for name in hint.matched):
        return ""
    before, after = ".,!?;:", "。，！？；："
    if target_lang == "en":
        before, after = after, before
    marks = piece[len(stem):].translate(str.maketrans(before, after))
    return hint.target if hint.target.endswith(tuple(after)) else hint.target + marks


def term_text(text):
    # ASR inserts spaces between Latin abbreviations and Hanzi, e.g. A 股.
    return re.sub(r"(?<=[A-Za-z])\s+(?=[\u3400-\u9fff])|(?<=[\u3400-\u9fff])\s+(?=[A-Za-z])", "", text)


class Boundaries:
    """Protect multi-word matches even if only the start of a term has arrived."""

    def __init__(self, glossary, src, dst, domain):
        self.fast_en = dst == "zh" and (src or "auto").lower().split("-")[0] in {"auto", "en"}
        self.fast_zh = dst == "en" and (src or "auto").lower().split("-")[0] in {"auto", "zh"}
        self.starts = {}
        for term in glossary or ():
            if term.matches_direction(src, dst) and term.matches_domain(domain):
                for name in term.surfaces:
                    words = keys(name)
                    if len(words) > 1:
                        self.starts.setdefault(words[0], []).append(words)

    def preview(self, previous, text, *, live_han=False, live_first=False):
        """Show confirmed whole words, withholding an unfinished glossary entry."""
        tokens = list(_TOKEN.finditer(text))
        before = keys(previous)
        count = 0
        for m, old in zip(tokens, before):
            if m.group().casefold() != old:
                break
            count += 1
        # Gemini already supplies a rolling transcript. A Chinese update does
        # not need another network packet just to reveal its last characters.
        # Keep the existing protection for a number or incomplete Latin token.
        if live_han and tokens and re.fullmatch(r"[\u3400-\u9fff]", tokens[-1].group()):
            count = len(tokens)
        # A brand-new row has no previous packet to confirm against: an empty
        # `previous` means "first packet", not "nothing confirmed".  Gemini
        # rolling English interims (en->zh) otherwise came back as "" for the
        # whole first packet (and for every early revision), which reached the
        # views as `spoken_source=""` and ate the first urgent translation.
        # Only the first packet takes this path; the glossary-prefix and
        # trailing-number guards below still apply.
        if live_first and not before and tokens:
            count = len(tokens)
        if count and re.search(r"\d", tokens[count-1].group()):
            count -= 1
        if not count:
            return ""
        if self.starts:
            words = [m.group().casefold() for m in tokens[:count]]
            for pos, key in enumerate(words):
                if any(len(term) > len(words)-pos and term[:len(words)-pos] == words[pos:]
                       for term in self.starts.get(key, ())):
                    count = pos
                    break
        end = tokens[count].start() if count < len(tokens) else len(text)
        return text[:end].strip() if count else ""

    def stable(self, previous: str, text: str, minimum: int) -> str:
        # Require more evidence than a short, punctuated first ASR guess.
        # Avoid treating a decimal, an initial or a provisional title as a break.
        common = 0
        for a, b in zip(previous, text):
            if a != b:
                break
            common += 1
        cuts = [m.end() for m in _BREAK.finditer(text) if not (
            m.group() == "." and (m.end() == len(text) and text[m.start()-1:m.start()].isdigit()
                                  or re.search(r"\b(?:Mr|Mrs|Ms|Prof|Dr|e\.g|i\.e|[A-Z])$", text[:m.start()])))]
        if self.fast_en and english(text):
            english_cuts(text, common, cuts)
        stable = text[:common]
        points = set()
        cuts.extend(m.end() for m in _ZH_BOUNDARY.finditer(stable) if m.end() <= len(text)-2)
        if len(stable) >= 6 and re.search(r"[\u3400-\u9fff]", stable):
            # Time adjuncts and established topic/predicate boundaries. Check
            # real word offsets rather than slicing a fixed number of Hanzi.
            from ..asr.zh_boundary import word_boundaries
            points = word_boundaries(text) or set()
            if self.fast_zh:
                chinese_cuts(text, stable, points, cuts)
            for m in re.finditer(r"时候|阶段|之前|之后|以来|期间|(?=非常|特别|主要是|可以|需要|应该|必须|可能|仍然|通常|正在)", stable):
                before = _BREAK.split(text[:m.end()])[-1]
                if (m.end() in points and m.end() <= len(text)-2 and m.end() >= 6
                        and not re.search(r"若|除非|只有|只要|如果|不|没有|无|并非|才|就$", before)):
                    cuts.append(m.end())
        # An English predicate introducing a condition can be read before
        # the condition itself. Do not close that condition on a list comma.
        openers = set()
        for m in re.finditer(r"\bwhen\b(?=\s+\S+)", text, re.I):
            before = _BREAK.split(text[:m.start()])[-1].split()
            if m.end() <= common and 2 <= len(before) <= 7:
                cuts.append(m.end())
                openers.add(m.end())
        words = list(re.finditer(r"\S+(?=\s)", text))
        if len(words) >= 5:
            # Prefer a constituent boundary. Word count alone can cut between
            # a modifier and a noun, or between an auxiliary and negation.
            for m in words[3:]:
                if m.end() > common:
                    break
                tail = text[m.end():].lstrip()
                if re.match(r"(?:not|never|no|n't)\b", tail, re.I):
                    continue
                # A following complement often belongs before its head in Chinese.
                # Keep it attached until a clause boundary, especially after a comma.
                if re.match(r"(?:and|but|or|that|which|who|where|when|"
                            r"as|if|because|unless|while|is|are|was|were|has|have|"
                            r"will|can|should|would|we|they|I)\b", tail, re.I):
                    cuts.append(m.end())
            if len(words) >= 13:
                # A single long run without a useful clause boundary.
                anchor = max(cuts, default=0)
                if len(text[anchor:].split()) >= 13:
                    cuts.extend(m.end() for m in words[5:-3]
                                if anchor < m.end() <= common and not re.match(
                                    r"\s+(?:not|never|no|of|to|with|in|on|for|at|by|from)\b", text[m.end():], re.I))
        tokens = list(_TOKEN.finditer(text))
        values = [m.group().casefold() for m in tokens]
        spans = []
        if self.starts:
            for i, key in enumerate(values):
                for term in self.starts.get(key, ()):
                    n = min(len(term), len(values)-i)
                    if values[i:i+n] == term[:n]:
                        end = tokens[i+n-1].end() if n == len(term) else len(text)+1
                        spans.append((tokens[i].start(), end))
        # Avoid breaking across protected terms or parts of mixed-language words.
        for cut in sorted(set(cuts), reverse=True):
            # A discourse marker may also be part of a longer word. Check
            # every unpunctuated Han cut, including the early regex candidates.
            if (self.fast_zh and points and cut not in points
                    and re.fullmatch(r"[\u3400-\u9fff]{2}", text[cut-1:cut+1])):
                continue
            candidate = text[:cut].strip()
            if len(candidate) < minimum:
                break
            cjk = bool(re.search(r"[\u3400-\u9fff]", candidate))
            # Initial dependent clauses and paired alternatives often require
            # local reordering. Keep short ones together until the first break.
            if (not _BREAK.search(candidate) and re.match(
                    r"^(?:(?:whether|unless|if|although|while|either|neither|even if|not only)\b"
                    r"|如果|除非|无论|不论|尽管|虽然|只有|只要|不但|不仅)", candidate, re.I)
                    and len(keys(candidate)) < (18 if cjk else 12)):
                continue
            if not cjk and candidate.endswith(","):
                sentence = re.split(r"[.!?]", candidate)[-1]
                if re.search(r"\b(?:when|whenever|unless|if)\b", sentence, re.I):
                    continue
            if (self.fast_zh and re.search(r"(?:年|月|周|季度)$", candidate)
                    and re.match(r"春|夏|秋|冬|上半|下半|初|末|底|中旬|上旬|下旬|同期|\d", text[cut:].lstrip())):
                continue
            opener = cut in openers
            if not cjk and not opener and not _BREAK.search(candidate[-1:]):
                # Do not release a short dependent fragment just because its next
                # word starts a relative clause.
                clause = _BREAK.split(candidate)[-1].strip()
                if self.fast_en and needs_english_complement(clause, text[cut:].lstrip()):
                    continue
                # Keep a short percentage subject with its predicate. The
                # Chinese continuation otherwise often repeats the whole ratio.
                if (len(clause.split()) <= 9 and re.search(r"\d\s*%|\bpercent\b", clause, re.I)
                        and re.match(r"\s+(?:is|are|was|were|has|have|will|would)\b", text[cut:], re.I)):
                    continue
                if re.search(r"\b(?:because|when|if|since)\s+the\s+\w+$", clause, re.I):
                    continue
                if len(clause.split()) < 5 or re.search(
                        r"\b(?:be|been|any|these|those|each|every|their|our|his|her|its|your|"
                        r"that|this|which|because|just|also|only|little|bit|there|will|should|could|would|"
                        r"have|has|had|do|does|did|over|under|about|between|an?|the)$", clause, re.I):
                    continue
            if not cjk and len(candidate.split()) < 3:
                continue
            if cjk and len(keys(candidate)) < minimum:
                continue
            if cjk:
                if (self.fast_zh and not _BREAK.search(candidate[-1:])
                        and len(_BREAK.split(candidate)[-1].strip()) == 1):
                    continue
                # A monosyllabic predicate can still acquire an initial character
                # just as a tag question is punctuated. Wait for the next update.
                if (self.fast_zh and re.search(
                        r"(?:非常|特别|比较|相当)[\u3400-\u9fff][,，]\s*(?:对吧|是吧|对吗)[？?]?$", text)
                        and cut > max(text.rfind("，"), text.rfind(","))):
                    continue
                if (self.fast_zh and cut > common and cut == len(text)
                        and re.search(r"(?:这个|那个|这些|那些|这种|那种|一[个种]|这次|那次)[。.]$", candidate)):
                    continue
                # A trailing discourse marker can acquire its predicate on the
                # very next interim. Send the preceding clause on its own.
                tail = _BREAK.split(candidate.rstrip("，,；;：:"))[-1].strip()
                if re.fullmatch(r"(?:那么|所以|那这个|那那个|就是(?:说)?|然后|这个|那个|我{2,}|你{2,}|他{2,})[啊呃嗯呢]*", tail):
                    continue
            if previous and cjk and cut > common and not ends_with_sentence(candidate):
                # Commas on a new ASR guess are speculative. Require a second
                # observation of the words, including any numerical qualifier.
                if delta(candidate, previous) is None:
                    continue
            if cjk and re.search(r"\d|不|无|没有|并非|否认", candidate) and delta(candidate, previous) is None:
                continue
            if not cjk and ends_with_sentence(candidate):
                # Accept a new sentence stop immediately when earlier words
                # were stable. Don't commit a speculative one-word interjection.
                start = max((m.end() for m in _BREAK.finditer(candidate[:-1])), default=0)
                n = len(candidate[start:].split())
                if n == 1 and cut > common and not text[cut:].strip():
                    continue
                if cut > common + 1 and cut == len(text) and n > 5 and common <= start:
                    continue
            if cut > common and ends_with_sentence(candidate) and len(keys(candidate)) < 5:
                continue
            # A quantity often gains a unit, range or qualifier one update later.
            if (cut > common and cjk and not text[cut:]
                    and re.search(r"\d[%‰]?[^\d\s，。！？,.;]{0,2}[，。！？,.;]?$", candidate)):
                continue
            if re.search(r"\d[.,]?$", candidate) and not text[cut:]:
                continue
            # Sentence-final 的 followed by a new question is not an unfinished modifier.
            closed = (self.fast_zh and candidate.endswith(("的，", "的,"))
                      and negative_statement(candidate) and _ZH_QUESTION.match(text[cut:].lstrip()))
            if ((not closed and _UNSAFE.search(candidate.rstrip(",，;；:：")))
                    or (not opener and re.search(
                        r"\b(?:enough|until|when|which|who|some|very|more|most|less|than|such)$", candidate, re.I))
                    or any(a < cut < b for a, b in spans)):
                continue
            if not ends_with_sentence(candidate) and re.search(r"\b(?:Mr|Dr|Ms|Prof)\.?$", candidate):
                continue
            return candidate
        return ""


# Only speculate over low-risk words. Other cases keep the normal term,
# number, negation and dependent-clause checks in the main translation path.
_RISK = re.compile(
    r"\d|[%‰+−]|不|并非|没有|未|无|否|如果|除非|只有|只要|尽管|虽然|即使|"
    r"[零两一二三四五六七八九十百千万亿]|"
    r"\b(?:not|no|never|without|neither|nor|unless|if|whether|although|either|"
    r"one|two|three|four|five|six|seven|eight|nine|ten|hundred|thousand|million|billion)\b|n't\b", re.I)


@dataclass(frozen=True)
class Offer:
    """Unpublished alternatives, all anchored at the same spoken boundary."""
    anchor: str
    options: tuple[str, ...]
    lookahead: str
    pace: str
    pause: bool

    def matches(self, text, latest):
        # The next word is part of the evidence for a safe boundary. Ignore
        # punctuation changes but never use a retracted grammatical cue.
        expected = keys(self.lookahead)[:1]
        tail = delta(text, latest)
        if not expected:
            return bool(tail is not None and (not tail or latest.startswith(text)))
        if tail is None:
            return False
        actual = keys(tail)[:1]
        if actual == expected:
            return True
        # The determiner is context only. A change in number or definiteness
        # of the upcoming object cannot alter a translated verbal lead-in.
        return bool(actual and _EN_OPEN.search(self.options[-1])
                    and expected[0] in _DETERMINERS and actual[0] in _DETERMINERS)

    def decode(self, raw, target):
        match = re.fullmatch(r"([A-F])\s*[|｜]\s*([^|｜\r\n]+)", raw.strip())
        if not match:
            return None
        i = ord(match[1]) - ord('A')
        out = match[2].strip()
        if (i >= len(self.options) or not out or re.search(r"\d|[%‰【】{}|｜]", out)
                or re.match(r"^(?:option|选项|译文|translation)\b", out, re.I)
                or (target == "zh" and not re.search(r"[\u3400-\u9fff]", out))
                or (target == "en" and not english(out))):
            return None
        return self.options[i], out


# ICU/whitespace boundaries alone still split titles, compounds and modifiers.
# Require evidence of a new constituent, not just a plausible end on the left.
_ZH_NEXT = re.compile(
    r"^(?:[，。？！,!?]|正在|可以|应当|应该|会在|已经|将要|持续|需要|能够|就是|还是|"
    r"可能|每天|每年|天天|一直|经常|通常|目前|开始|继续|主要|仍然|分别|也会|其实|"
    r"最近|现在|接下来|在这|在那|我们|他们|大家|如何|怎么|为什么|哪些|通过|为了|希望|[他她它](?:也|还|又|要|想|会|用|以|把|正|是|在))")
_EN_NEXT = re.compile(
    r"^(?:[,!?]|(?:is|are|was|were|has|have|had|will|can|would|should|could|may|might|"
    r"said|says|say|reported|believe|think|expect|want|need|work|who|which|that|when|"
    r"because|but|and|we|you|they|i|he|she|it|there)\b)", re.I)
_DETERMINERS = frozenset("a an the this these that those".split())
_EN_OPEN = re.compile(
    r"\b(?:ask|talk|speak|think|feel|hear|learn|know|worry|tell|care|write)\s+about$|"
    r"\b(?:look|looking|looks|aim|aiming|glance|focus|focused|work|working|rely|depend|"
    r"concentrate|agree|build|based)$", re.I)


def before_predicate(piece, following):
    return bool(following and re.match(
        r"(?:said|says|reported|believe|think|expect|will|would|are|is|was|were)\b",
        following, re.I) and not _BREAK.search(piece[-1:]))


def early_options(previous, text, zh, minimum, starts):
    """Candidate prefixes must survive two ASR hypotheses and have right context."""
    if zh:
        from ..asr.zh_boundary import word_boundaries
        points = word_boundaries(text) or set()
    else:
        points = {m.end() for m in re.finditer(r"[A-Za-z]+(?:['’][a-z]+)?(?=\s)", text)}
    options = []
    for end in sorted(points):
        if end > len(previous) or text[:end] != previous[:end]:
            break
        part, tail = text[:end].rstrip(), text[end:].strip()
        if not tail or len(part) < minimum or part in options:
            continue
        if _BREAK.search(part) or _RISK.search(part) or any(k in starts for k in keys(part)):
            break
        if _UNSAFE.search(part) or len(keys(part)) < (5 if zh else 3):
            continue
        if zh:
            # Quoted names are indivisible. Never cut between the delimiters.
            ordinary = re.sub(r"《[\u3400-\u9fff ]+》|“[\u3400-\u9fff ]+”|「[\u3400-\u9fff ]+」|『[\u3400-\u9fff ]+』", "名", part)
            if (not re.fullmatch(r"[\u3400-\u9fff ]+", ordinary)
                    or re.search(r"(?:因为|但是|而且|以及|为了|对于|作为|比较|非常|这个|那个|或者|"
                                 r"与|对|从|比|向|给|被|都|又|也|更|为|是|有|着|而|以|每|个|来)$", part)
                    or not _ZH_NEXT.match(tail)):
                continue
        else:
            cue = tail.split(maxsplit=1)[0].casefold()
            opener = _EN_OPEN.search(part) and (cue in _DETERMINERS or cue in {"your", "our", "at", "on", "to"})
            if (not english(part) or not (_EN_NEXT.match(tail) or opener)
                    or (not opener and needs_english_complement(part, tail))
                    or re.search(r"\b(?:as|by|it|we|they|he|she|its|my|your|our|their|some|than|"
                                 r"more|most|just|also|has|had|would|could|should|may|might|do|does|"
                                 r"did|same|next|that|you|i)$|['’](?:ll|s|re|ve|d)$", part, re.I)):
                continue
        options.append(part)
    return tuple(options[-6:])


@dataclass
class Continuation:
    history: list
    source: str
    target: str
    fragment: str = ""
    retry_terms: tuple[str, ...] = ()
    carry: bool = False
    split_word: bool = False
    negative: bool = False
    retry_negative: bool = False
    offer: Offer | None = None
    subject: bool = False


@dataclass
class Spoken:
    source: str = ""
    target: str = ""
    # End offsets of completed display groups. Growing text cannot redistribute them.
    breaks: tuple = ()
    pending: str = ""
    fragment: str = ""
    period: str = ""
    completion: str = ""
    # Keep the original spoken input separate from the current ASR alignment.
    heard: str = ""
    # Right-hand ASR evidence visible when this prefix was spoken, never
    # translated or displayed on its own.
    following: tuple[str, ...] = ()
    # R8: provenance metadata for locked prefix ownership checks.
    source_span: tuple[int, int] = (0, 0)
    committed_rev: int = 0
    generation: int = 0

    def repaired_span(self, text):
        """Resume at the same offset after ASR changes the last one/two Hanzi.

        Require independent evidence on BOTH sides. Never jump to the next
        punctuation, which can drop the entire object of a verb.
        """
        if len(self.following) < 3 or not self.source or self.fragment:
            return None
        old = keys(self.source)
        n = len(old)
        new = list(_units(text))
        if n < 7 or len(new) < n + len(self.following):
            return None
        words = [w for w, _, _ in new]
        if old[:-2] != words[:n-2] or tuple(words[n:n+len(self.following)]) != self.following:
            return None
        changed = [(a, b) for a, b in zip(old[-2:], words[n-2:n]) if a != b]
        if not changed or any(not re.fullmatch(r"[\u3400-\u9fff]", w) or _RISK.search(w)
                              for pair in changed for w in pair):
            return None
        return new[n-1][2], new[n][1]

    def confirmed(self, text):
        """Commit a withheld sentence stop only after checking the latest ASR boundary."""
        span = covered(self.source, text)
        if not span or not self.period:
            return self.target, span[1] if span else len(self.source)
        start, end = span
        gap = text[start:end]
        mark = self.period if re.search(r"[。.?!！？]", gap) else ""
        if re.search(r"[,，;；:：]", gap):
            mark = "，" if self.period == "。" else ","
        return self.target + mark, end

    def layout(self, next_source: str, *, reading_zh=False):
        target, end = self.confirmed(next_source)
        if reading_zh and self.source:
            # The windows display heard, which can be shorter than the raw
            # transcript (spaces, replayed text, earlier ASR revisions). Never
            # use a raw transcript offset to slice that first reading.
            spoken = self.heard or self.source
            previous = self.breaks[-1] if self.breaks else (0, 0)
            span = covered(self.source, next_source)
            if span:
                boundary = next_source[:span[1]].rstrip()
                more = next_source[span[1]:].strip()
            else:
                # A correction earlier in the row can also retract the
                # apparent sentence stop immediately before the new tail.
                more = (unspoken_tail(self.source, next_source)
                        if anchored_extension(self.source, next_source) else "")
                boundary = next_source.rstrip()[:-len(more)].rstrip() if more else ""
                # On revision _interpret releases a withheld stop on the old
                # reading. Include that stop in the previous target block.
                if self.period and not self.fragment and not ends_with_sentence(target):
                    target += self.period
            # A comma and a short closing phrase still belong together.
            long_group = len(target) - previous[1] >= 115 and len(keys(more)) >= 4
            if (more and len(spoken) > previous[0] and len(target) > previous[1]
                    and (ends_with_sentence(boundary)
                         or (long_group and _BREAK.search(boundary[-1:])))):
                return self.breaks + ((len(spoken), len(target)),)
            return self.breaks
        if (self.source and next_source != self.source and delta(self.source, next_source)
                and (ends_with_sentence(target)
                     or len(target) - (self.breaks[-1][1] if self.breaks else 0) >= 115)):
            return self.breaks + ((end, len(target)),)
        return self.breaks


def unspoken_tail(old, new):
    """Map the end of already spoken source to the revised ASR transcript.

    Use the final aligned token rather than re-translating any earlier edits.
    A changed last word and following speech can form a single replace opcode.
    """
    a, b = keys(old), keys(new)
    if not a:
        return new
    ops = SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
    op, i, j, x, y = ops[-1]
    tokens = list(_TOKEN.finditer(new))
    if op == "insert":
        return new[tokens[x].start():].strip()
    if (op == "equal" and 1 < len(a) < len(b) and ends_with_sentence(old)
            and a[:-1] == b[:len(a)-1] and ends_with_sentence(new[:tokens[len(a)].start()].strip())):
        # A later sentence can end with the old last word. Matching it there
        # would swallow the entire new sentence after a one-word revision.
        return new[tokens[len(a)].start():].strip()
    if op != "replace":
        return ""
    if y-x <= j-i:
        return ""
    # Prefer a new sentence/phrase following a changed last token.
    start = tokens[x].start()
    end = next((m.end() for m in _BREAK.finditer(new, start) if m.end() <= tokens[-1].start()), None)
    if end is not None:
        return new[end:].strip()
    if i and (j-i == 1 or english(new)):
        return new[tokens[x+j-i].start():].strip()
    return ""


def anchored_extension(previous, text):
    """Require a unique unchanged end of the spoken clause before resuming a revised draft."""
    a, b = keys(previous), keys(text)
    for n in range(min(len(a), 8), 2, -1):
        matches = [i for i in range(len(b)-n+1) if b[i:i+n] == a[-n:]]
        if matches:
            return len(matches) == 1 and matches[0] + n < len(b)
    return False


def speech_only(text):
    """Discard editorial prefixes even if the provider invents one."""
    return re.sub(r"^\s*(?:【|\[)?(?:correction\b|更正|勘误)\s*[·:：\-]\s*(.*?)\s*[】\]]?$",
                  r"\1", text, flags=re.I | re.S)


def overlap_prefix(previous, candidate):
    """Gemini interims sometimes start with a replay of the preceding final."""
    if not previous or not candidate:
        return ""
    prev, curr = keys(previous)[-80:], keys(candidate)[:80]
    for n in range(min(len(prev), len(curr)), 3, -1):
        if prev[-n:] == curr[:n]:
            return candidate[:list(_TOKEN.finditer(candidate))[n-1].end()]
    # A punctuated replay can be only the last character of a word.
    # Require a break inside a known word, never suppress a whole answer.
    if (len(prev) >= 4 and ends_with_sentence(previous) and prev[-1] == candidate[0]
            and re.match(r"[\u3400-\u9fff][，,。！？!?]", candidate)):
        from ..asr.zh_boundary import word_boundaries
        body = previous.rstrip("。！？!?… .")
        points = word_boundaries(body)
        if points and body.endswith(candidate[0]) and len(body)-1 not in points:
            return candidate[0]
    if (not ends_with_sentence(previous) and previous[-1] == candidate[0]
            and re.match(r"[\u3400-\u9fff]", candidate[0])):
        return candidate[0]
    return ""


def join_turn(head: str, tail: str, *, draft: bool) -> str:
    """A Gemini interim may repeat the seam, while finals are consecutive."""
    if draft and head:
        overlap = overlap_prefix(head, tail)
        if not overlap:
            # The next partial may restart with a multi-character stem.
            # A compound can be two dictionary words. Require either an
            # internal word break or a short completion with a sentence stop.
            for n in (3, 2):
                if len(tail) > n and head.endswith(tail[:n]) and re.fullmatch(
                        r"[\u3400-\u9fff]+", tail[:n+1]):
                    from ..asr.zh_boundary import word_boundaries
                    points = word_boundaries(tail)
                    short_completion = (len(head) >= n + 4
                                        and re.match(r"[\u3400-\u9fff]{2,3}[。！？!?]", tail[n:]))
                    if (points and n not in points) or short_completion:
                        overlap = tail[:n]
                    break
        if overlap:
            # Keep punctuation immediately after the replayed characters.
            tail = tail[len(overlap):].lstrip()
    return head + tail


def carry_over(history, state):
    """Context for a new row that starts midway through the preceding sentence."""
    if history and not state.source:
        src, target = history[-1]
        if (src and target and not ends_with_sentence(src) and not ends_with_sentence(target)
                and not _BREAK.search(src[-1:])):
            return src[-120:], target[-160:]
    return "", ""


def broken_word(src, piece):
    return bool(re.search(r"[\u3400-\u9fff]$", src)
                and re.match(r"[\u3400-\u9fff][。？！?!，,]", piece))


def without_echo(text: str, locked: str, fragment: str, *, preview=False, carry=False, split_word=False) -> str:
    """Suppress an echoed context before streaming even its first few words."""
    out = speech_only(text.strip())
    if preview and re.fullmatch(r"[【\[]?(?:[Cc]orrection|更正|勘误)?[：:·\- ]*", out):
        return ""
    for prefix in (locked, fragment):
        if not prefix:
            continue
        # English continuations may echo the lead-in with a lower-case initial.
        ignore_case = len(prefix.split()) >= 3 and prefix.isascii()
        expected = prefix.lower() if ignore_case else prefix
        actual = out.lower() if ignore_case else out
        if preview and expected.startswith(actual):
            return ""
        if actual.startswith(expected) and (prefix == fragment or len(prefix) >= 4) and len(out) > len(prefix):
            rest = out[len(prefix):]
            if not (prefix[-1].isascii() and prefix[-1].isalnum() and rest[0].isalnum() and rest[0].isascii()):
                out = rest.strip()
    if split_word and locked:
        # A one-Hanzi tail followed by a stop can make the model say the
        # preceding translated word twice. Keep a genuine repeated clause.
        word = re.search(r"\b[A-Za-z]{4,}$", locked)
        if word:
            echo = re.match(re.escape(word.group()) + r"[.?!,]\s*", out, re.I)
            if echo and out[echo.end():].strip():
                out = out[echo.end():].lstrip()
            elif preview and (echo or word.group().lower().startswith(out.lower())):
                return ""
            elif echo:
                return out[echo.end()-1:].strip() or "."
    if carry and locked:
        # An ASR row can end inside a word. Strip only a verbatim replay
        # of the preceding *unfinished* clause, never a short shared prefix.
        tail = _BREAK.split(locked)[-1].strip()
        if len(keys(tail)) >= 4:
            if preview and tail.casefold().startswith(out.casefold()):
                return ""
            if (out[:len(tail)].casefold() == tail.casefold() and len(out) > len(tail)
                    and out[len(tail)] in " ?!。！？,，."):
                out = out[len(tail):].lstrip()
    # Never force proper nouns to lower case on a mid-sentence continuation.
    if locked.rstrip().endswith((",", ";", ":")) and re.match(
            r"^(?:On|In|At|By|For|To|The|A|An|It|They|You|He|She|We|Our|Their|This|These|Every|"
            r"How|What|Why|Who|There|Then|Now|From|Of|Also|And|But|Or|So|Because|Which|That|While|"
            r"With|As|If|When|Where|Including|Since)\b", out):
        out = out[0].lower() + out[1:]
    return out


def readable(raw, step):
    out = without_echo(raw, step.target, step.fragment, preview=True, carry=step.carry,
                       split_word=step.split_word)
    # Wait for a following token before exposing a number or a partial English word.
    out = re.sub(r"[\w'’\-.,%]+$", "", out, flags=re.ASCII).rstrip()
    out = re.sub(r"\s+(?:to|in|the|an?|with|or|and|at|of|for)$", "", out, flags=re.I)
    out = out.rstrip("。.")
    if len(out) < 4 or _UNSAFE.search(out) or (english(out) and len(out.split()) == 1):
        return ""
    return out


def includes_term(term, output):
    # "CAD" must not match inside "decade". Chinese accepts word adjacency.
    expected = _SPACE.sub(" ", term.casefold()).strip()
    if not expected:
        return False
    left = r"(?<![a-z0-9])" if expected[0].isascii() and expected[0].isalnum() else ""
    right = r"(?![a-z0-9])" if expected[-1].isascii() and expected[-1].isalnum() else ""
    forms = re.escape(expected)
    # A plural of a multiword common noun isn't a missed term. Keep model
    # numbers, acronyms, mixed-case names, and single-word codes strict.
    if re.fullmatch(r"(?:[a-z]+ ){1,5}[a-z]{4,}", term) and not expected.endswith(("s", "x", "z")):
        forms += "s?"
    return bool(re.search(left + forms + right, _SPACE.sub(" ", output.casefold())))


def missing_terms(hints, output):
    return [h for h in hints if h.mandatory and not includes_term(h.target, output)]


@dataclass
class Session:
    boundaries: Boundaries
    rows: dict[int, Spoken] = field(default_factory=dict)
    latest: dict[int, tuple[int, str]] = field(default_factory=dict)
    sent: dict[int, tuple[float, str]] = field(default_factory=dict)
    terms: dict[str, TermHint] = field(default_factory=dict)
    aliases: set[str] = field(default_factory=set)
    last_final: tuple[int, str] = (0, "")
    short_replay: tuple[int, str] = (0, "")
    previews: dict[int, str] = field(default_factory=dict)
    number_views: dict[int, tuple[Spoken, Spoken]] = field(default_factory=dict)

    pause_until: float = 0.0
    onset: dict[int, float] = field(default_factory=dict)
    tried: dict[int, tuple[float, str]] = field(default_factory=dict)

    def revoke_row(self, row: int) -> None:
        """Revoke locked prefix and cached previews for a revised row."""
        self.rows.pop(row, None)
        self.latest.pop(row, None)
        self.sent.pop(row, None)
        self.previews.pop(row, None)
        self.number_views.pop(row, None)
        self.onset.pop(row, None)
        self.tried.pop(row, None)

    def offer(self, row, previous, text, now, cfg):
        b = self.boundaries
        state = self.rows.get(row) or Spoken()
        if (not cfg.enabled or state.fragment or row not in self.onset
                or (b.fast_zh and state.source and not _BREAK.search(state.source[-1:]))
                or (not state.source and self.replay_prefix(row, text))):
            return None
        tail = delta(state.source, text)
        old = delta(state.source, previous)
        if not tail or not old or len(tail) > 150:
            return None
        zh = b.fast_zh and bool(re.search(r"[\u3400-\u9fff]", tail))
        if not (zh or (b.fast_en and english(tail))):
            return None
        sent_at = self.sent.get(row, (self.onset[row], ""))[0]
        tried_at, last = self.tried.get(row, (-float("inf"), ""))
        elapsed = now - sent_at
        paused = now < self.pause_until
        fast = len(keys(tail)) >= (6 if zh else 4) * max(1., elapsed)
        closed = (zh and not state.source and re.fullmatch(r"[\u3400-\u9fff]{2,3}[。！？!?]", tail)
                  and old.rstrip(",，。！？!?") == tail[:-1]
                  and _BREAK.search(old[-1:]) and not re.search(r"^(?:这个|那个|然后|那么|所以|因为|但是|就是|嗯|啊|呃)", tail))
        delay = 0.55 if paused or closed else (0.75 if fast else 1.05)
        if elapsed < max(cfg.interval_s, delay) or now-tried_at < max(cfg.interval_s, 1.25):
            return None
        # A short opening sentence can be complete even if it falls below
        # the default draft minimum. Require right context or two punctuated readings.
        short = re.match(r"^([^，,。！？!?\.]{2,22}[。！？!?])(?=\s*\S)", tail)
        opening = tail if closed else (short[1] if short and old.startswith(short[1]) else "")
        if (not state.source and opening and cfg.min_chars <= 4
                and not _RISK.search(opening) and not _UNSAFE.search(opening[:-1])
                and not any(k in b.starts for k in keys(opening))
                and 2 <= len(keys(opening)) < (4 if zh else 3)):
            options = (opening,)
        else:
            options = early_options(old, tail, zh, cfg.min_chars, b.starts)
        if not options or options[-1] == last:
            return None
        lookahead = tail[len(options[-1]):].strip()
        # Supply the grammatical cue, not an entire unconfirmed clause.
        words = list(_TOKEN.finditer(lookahead))
        limit = 4 if zh else 2
        if len(words) > limit:
            lookahead = lookahead[:words[limit-1].end()]
        return Offer(state.source, options, lookahead[:48], "fast" if fast else "normal", paused)

    def number_preview(self, row, text, final, meta):
        # Spoken numeric changes follow normal source revision instead of mutating
        # locked translations in place. Clear any obsolete preview view only.
        self.number_views.pop(row, None)

    def replay_prefix(self, row, text):
        last, word = self.short_replay
        if (row == last and word and text.startswith(word)
                and _BREAK.match(text, len(word))):
            return word
        return overlap_prefix(self.last_final[1], text)

    def display_source(self, row, previous, text, final, candidate, gemini):
        """Keep raw ASR events for timing and archival, stabilize only the reading surface."""
        shown = self._source_prefix(row, previous, text, final, candidate, gemini)
        prior = self.previews.get(row, "")
        # A temporary prefix disagreement must not clear the line or roll it
        # back to a much shorter prefix. Await the next stable continuation.
        if final:
            self.previews.pop(row, None)
        else:
            if len(shown) < len(prior) and row not in self.number_views:
                # A shorter but newly confirmed hypothesis can replace a bad
                # guess. A plain rollback must not erase a readable suffix.
                if not (gemini and self.boundaries.fast_zh and shown
                        and delta(shown, prior) is None and covered(shown, previous)):
                    return prior
            self.previews[row] = shown
        return shown

    def _source_prefix(self, row, previous, text, final, candidate, gemini):
        state = self.rows.get(row)
        if row in self.number_views:
            owner, view = self.number_views.get(row, (None, None))
            if owner is state:
                state = view
        if final:
            shown = text
        else:
            shown = self.boundaries.preview(
                previous, text, live_han=gemini and self.boundaries.fast_zh,
                live_first=gemini and not self.boundaries.fast_zh,
            )
            if candidate and len(candidate) > len(shown):
                shown = candidate
        if not state or not state.source:
            if gemini and not final and self.boundaries.fast_zh and row == self.last_final[0]+1:
                # A very short echo needs evidence from the very first
                # packet. Ordinary repeated answers and finals stay intact.
                if (not previous and re.fullmatch(r"[\u3400-\u9fff]{2,3}[。！？!?]", text)
                        and self.last_final[1].endswith(text)
                        and re.search(r"[\u3400-\u9fff]{2}$", self.last_final[1][:-len(text)])):
                    self.short_replay = (row, text[:-1])
                overlap = self.replay_prefix(row, shown)
                if overlap:
                    shown = delta(overlap, shown) or ""
            return shown
        locked = state.heard or state.source
        if not shown or delta(shown, state.source) is not None:
            return locked
        reading_zh = gemini and self.boundaries.fast_zh
        span = covered(state.source, shown)
        if not span and reading_zh and locked != state.source:
            span = covered(locked, shown)
        if not span and reading_zh and not state.fragment:
            span = (state.repaired_span(shown) or revised_clause_span(state.source, shown)
                    or revised_tail_span(state.source, shown))
        if span:
            # Preserve the speaker's first wording and any confirmed punctuation.
            end, start = span
            gap = shown[end:start].strip() if not _BREAK.search(locked[-1:]) else ""
            locked += gap
            tail = shown[start:]
        else:
            if not final and not anchored_extension(state.source, shown):
                if reading_zh:
                    unfrozen = _display_unfreeze_tail(state.source, shown)
                    if unfrozen:
                        return join_reading(locked, unfrozen, shown)
                return locked
            if final and not anchored_extension(state.source, shown):
                # Final dropped the unowned old head completely (disjoint tokens):
                # do not glue the deleted old prefix back in front of the new sentence.
                src_k = keys(state.source)
                shown_k = keys(shown)
                if src_k and shown_k and src_k[0] != shown_k[0] and not (set(src_k) & set(shown_k)):
                    return shown
            tail = unspoken_tail(state.source, shown)
        return join_reading(locked, tail, shown) if reading_zh else join(locked, tail)

    def align(self, state, text):
        """ASR may retract a spoken, glossary-confirmed acronym after its full name.

        Only bridge a deleted alias, never a conflicting replacement. Do not
        align to a later occurrence of the same acronym in another sentence.
        """
        if not self.aliases or not state.source or state.fragment or delta(state.source, text) is not None:
            return state
        for m in re.finditer(r"(?:also called|also known as|abbreviated as|简称|又称)\s*"
                             r"([A-Z][A-Z0-9-]{1,11})\b", state.source):
            if m[1] not in self.aliases or not includes_term(m[1], state.target):
                continue
            tail = delta(state.source[:m.start(1)], text)
            if not tail or not re.match(r"(?:is|are|was|were|has|have)\b|[是为]", tail, re.I):
                continue
            aligned = state.source[:m.start(1)] + state.source[m.end(1):]
            if delta(aligned, text) is not None:
                return Spoken(aligned, state.target, state.breaks, period=state.period, heard=state.heard or state.source)
        return state

    def preferred(self, hints, piece="", previous=""):
        result = []
        for hint in hints:
            # For an explicit abbreviation after its full name, preserve the
            # acronym. Repeating the translated name would erase the distinction.
            alias = next((a for a in hint.matched if re.fullmatch(r"[A-Z][A-Z0-9-]{1,11}", a)
                          and re.search(r"(?:also (?:called|known as)|abbreviated as|or|简称|又称)\s*"
                                        + re.escape(a) + r"(?![A-Za-z0-9])", piece, re.I)), "")
            if alias and includes_term(hint.target, previous):
                result.append(TermHint(alias, alias, True, (alias,)))
            elif hint.source in self.terms and self.terms[hint.source].target == hint.target:
                result.append(TermHint(hint.source, hint.target, True, hint.matched, hint.accept))
            else:
                result.append(hint)
        return result

    def remember(self, hints, out):
        # Only approved pairs that were actually used. Never derive a glossary
        # by guessing word alignment inside arbitrary translated sentences.
        for hint in hints:
            if includes_term(hint.target, out):
                self.terms[hint.source] = hint
                if hint.source == hint.target and re.fullmatch(r"[A-Z][A-Z0-9-]{1,11}", hint.source):
                    self.aliases.add(hint.source)
        if len(self.terms) > 256:
            self.terms.pop(next(iter(self.terms)))

    def observe(self, row, vid, text, now, cfg, partial):
        old_vid, old = self.latest.get(row, (-1, ""))
        if vid < old_vid:
            return ""
        self.latest[row] = vid, text
        if not partial or not cfg.enabled:
            return ""
        self.onset.setdefault(row, now)
        when, last = self.sent.get(row, (float("-inf"), ""))
        # Avoid skipping a phrase boundary when the recognizer updates at
        # ~400 ms intervals. Keep explicit slower user settings intact.
        interval = cfg.interval_s
        if interval == 0.45 and self.boundaries.fast_en and english(text):
            interval = 0.30
        if now - when < interval:
            return ""
        stable = self.boundaries.stable(old, text, cfg.min_chars)
        if stable and self.boundaries.fast_zh and not english(stable):
            # Check the new phrase alone. A long locked prefix must not
            # let a short new name through on its very first ASR guess.
            fresh = delta(last, stable)
            if (fresh and ends_with_sentence(fresh) and len(keys(fresh)) <= 4
                    and delta(stable, old) is None):
                return ""
        if stable and english(stable):
            # A single word after a complete sentence can be a speculative
            # ASR interjection. Require the next clause before speaking it.
            piece = delta(last, stable)
            if piece and len(keys(piece)) == 1 and len(text[len(stable):].split()) < 3:
                return ""
            if piece and not _BREAK.search(piece[-1:]) and len(keys(piece)) < 4:
                # After an earlier translation, a connector plus the first
                # noun modifier alone is too little to say with confidence.
                if re.match(r"(?:because|if|unless|for|since|as|when|which)\b", piece, re.I):
                    return ""
            if last and piece is None and len(keys(stable)) < 4:
                return ""
        if not stable or stable == last or not any(_units(stable)):
            return ""
        if last:
            addition = delta(last, stable)
            if (addition is None and (self.boundaries.fast_zh or not ends_with_sentence(stable))
                    and delta(stable, old) is None):
                return ""
            if addition is not None:
                if not addition or (len(addition) < cfg.grow_chars and not ends_with_sentence(stable)):
                    return ""
                if not ends_with_sentence(stable) and len(keys(addition)) < 3:
                    # A two-word list item before a comma can stand alone.
                    if not (self.boundaries.fast_en and english(addition) and addition.endswith(",")
                            and len(keys(addition)) == 2 and delta(stable, old) is not None):
                        return ""
        return stable
