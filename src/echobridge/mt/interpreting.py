"""DeepSeek interpreting. One writer (the MT consumer) owns each spoken prefix."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from ..subtitle import ends_with_sentence
from .glossary import TermHint

# Keep lexical boundaries and significant symbols. 15, 15.5, 150 and -15 differ.
_TOKEN = re.compile(r"[+-]?\d+(?:[.,]\d+)*%?|[a-zA-Z]+(?:['’][a-zA-Z]+)*|[\w%‰°$€£¥+−]", re.UNICODE)
_SPACE = re.compile(r"\s+")
_BREAK = re.compile(r"[，；：。？！!?]|(?<!\d)[,:;]|[,;:](?!\d)|\.(?=\s|$)")
_UNSAFE = re.compile(
    r"(?:[+\-−\d零一二三四五六七八九十百千万亿点]|百分之|如果|除非|不|没有|未|并非|将|的|把|在|和|就|才|却|仍|还|也|都|更|很|只|再|因为|"
    r"\b(?:if|unless|not|no|the|an?|of|to|and|or|but|for|in|on|at|with|is|are|was|will|can|would|"
    r"one|two|three|four|five|six|seven|eight|nine|ten|hundred|thousand|million|billion))$", re.I)
_ZH_BOUNDARY = re.compile(
    r"(?:今年|去年|明年|[上下]半年|季度|以来|期间|目前|(?<=[0-9零一二三四五六七八九十])[年月日]|我们认为|我们预计|我们决定|表示|指出)"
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
    return new[n-1][2], new[n][1] if n < len(new) else len(current)


def delta(previous: str, current: str) -> str | None:
    """None denotes a revision, '' means only punctuation or spacing changed."""
    span = covered(previous, current)
    return current[span[1]:].strip() if span is not None else None


def join(prefix: str, part: str) -> str:
    part = part.strip()
    if not prefix or not part:
        return prefix or part
    if prefix[-1].isspace():
        return prefix + part
    space = (prefix[-1].isascii() and part[0].isascii()
             and part[0] not in ",.;:?!%)]}'" and prefix[-1] not in "([{-/")
    return prefix + (" " if space else "") + part


def english(text):
    return bool(re.search(r"[a-zA-Z]{2}", text)) and not re.search(r"[\u3400-\u9fff]", text)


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


class Boundaries:
    """Protect multi-word matches even if only the start of a term has arrived."""

    def __init__(self, glossary, src, dst, domain):
        self.fast_en = dst == "zh" and (src or "auto").lower().split("-")[0] in {"auto", "en"}
        self.starts = {}
        for term in glossary or ():
            if term.matches_direction(src, dst) and term.matches_domain(domain):
                for name in term.surfaces:
                    words = keys(name)
                    if len(words) > 1:
                        self.starts.setdefault(words[0], []).append(words)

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
        cuts.extend(m.end() for m in _ZH_BOUNDARY.finditer(stable) if m.end() <= len(text)-2)
        if len(stable) >= 6 and re.search(r"[\u3400-\u9fff]", stable):
            # Time adjuncts and established topic/predicate boundaries. Check
            # real word offsets rather than slicing a fixed number of Hanzi.
            from ..asr.zh_boundary import word_boundaries
            points = word_boundaries(text) or set()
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
            opener = cut in openers
            if not cjk and not opener and not _BREAK.search(candidate[-1:]):
                # Do not release a short dependent fragment just because its next
                # word starts a relative clause.
                clause = _BREAK.split(candidate)[-1].strip()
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
                # A trailing discourse marker can acquire its predicate on the
                # very next interim. Send the preceding clause on its own.
                tail = _BREAK.split(candidate.rstrip("，,；;：:"))[-1].strip()
                if re.fullmatch(r"(?:那么|所以|就是(?:说)?|然后|这个|那个|我{2,}|你{2,}|他{2,})[啊呃嗯呢]*", tail):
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
            if (_UNSAFE.search(candidate.rstrip(",，;；:："))
                    or (not opener and re.search(
                        r"\b(?:enough|until|when|which|who|some|very|more|most|less|than|such)$", candidate, re.I))
                    or any(a < cut < b for a, b in spans)):
                continue
            if not ends_with_sentence(candidate) and re.search(r"\b(?:Mr|Dr|Ms|Prof)\.?$", candidate):
                continue
            return candidate
        return ""


@dataclass
class Continuation:
    history: list
    source: str
    target: str
    fragment: str = ""
    correction: bool = False
    retry_terms: tuple[str, ...] = ()
    carry: bool = False
    compare_only: bool = False
    split_word: bool = False
    edits: tuple = ()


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
    # Only the newest small draft can be replaced. Older display groups
    # and terminology, numbers, and polarity stay locked.
    editable: tuple[str, str, float] | None = None

    def editable_prefix(self, text, now):
        if not self.editable or self.fragment:
            return None
        source, target, deadline = self.editable
        if now > deadline or len(self.target) - len(target) > 8:
            return None
        tail = delta(source, text)
        if not tail or not english(tail) or len(keys(tail)) > 14:
            return None
        if not may_compare(self.source[len(source):], tail):
            return None
        # layout() will open the last group again if it begins at this boundary.
        prior = self.breaks[:-1] if self.breaks and self.breaks[-1][1] == len(target) else self.breaks
        return Spoken(source, target, prior)

    def recoverable_piece(self, text):
        """An edit before an in-flight clause cannot mark that clause as read.

        Match only at the end of the previously completed source, never by
        searching for a later repetition of the interrupted phrase.
        """
        if not self.fragment or not self.source or not self.pending:
            return ""
        piece = delta(self.source, self.pending)
        if not piece or delta(self.source, text) is not None:
            return ""
        _, tail = revision(self.source, text)
        return piece if delta(piece, tail) is not None else ""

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

    def layout(self, next_source: str):
        target, end = self.confirmed(next_source)
        if (self.source and next_source != self.source and delta(self.source, next_source)
                and (ends_with_sentence(target)
                     or len(target) - (self.breaks[-1][1] if self.breaks else 0) >= 115)):
            return self.breaks + ((end, len(target)),)
        return self.breaks


def restarted(old, new):
    before, after = keys(old), keys(new)
    if len(before) > 12 or len(after) < 5:
        return False
    match = SequenceMatcher(None, before, after, autojunk=False).find_longest_match()
    return match.size < 2 and len(after) > len(before)


def _minor_english_change(a, b, op):
    """Ignore restarts, repaired spacing and standalone discourse fillers."""
    _, i, j, k, end = op
    before, after = a[i:j], b[k:end]
    if not may_compare(" ".join(before), " ".join(after)):
        return False
    if "".join(before) == "".join(after):
        return True
    if not before or not after:
        words = before or after
        stream, pos = (a, i) if before else (b, k)
        if (words == stream[max(0, pos-len(words)):pos]
                or words == stream[pos+len(words):pos+2*len(words)]):
            return True
        if " ".join(words) in {"uh", "um", "um uh", "you know", "i mean"}:
            return True
    return False


def factual_edit(edits):
    facts = re.compile(r"[+-]?\d+(?:[.,]\d+)*%?|\b(?:no|not|never|without|unless|cannot)\b|n['’]t\b", re.I)
    return any(facts.findall(a.lower()) != facts.findall(b.lower()) for a, b in edits)


def _changed_spans(old, new, changes, covered_end):
    """Pair nearby ASR edits with just enough context to distinguish meaning."""
    a = list(_TOKEN.finditer(old))
    b = list(_TOKEN.finditer(new))[:covered_end]
    spans = []
    for _, i, j, x, y in changes:
        if spans and x - spans[-1][3] <= 3:
            i, _, x, _ = spans.pop()
        spans.append((i, j, x, y))

    def extract(text, words, start, end):
        if not words:
            return ""
        lo, hi = max(0, start-3), min(len(words), end+3)
        return text[words[lo].start():words[hi-1].end()]

    return [(extract(old, a, i, j), extract(new, b, x, y)) for i, j, x, y in spans]


def revision(old: str, new: str, *, edits=None) -> tuple[str, str]:
    """Localize confirmed revisions at clause boundaries, retaining any new tail."""
    a, b = keys(old), keys(new)
    ops = SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
    changes = [op for op in ops
               if op[0] != "equal" and not (op[0] == "insert" and op[1] == len(a))]
    if changes and english(old) and english(new):
        changes = [op for op in changes if not _minor_english_change(a, b, op)]
        if not changes:
            if ops[-1][0] == "insert" and ops[-1][1] == len(a):
                return "", new[list(_TOKEN.finditer(new))[ops[-1][3]].start():].strip()
            return "", ""
    if not changes:
        return "", ""
    # If the recognizer retracts only an already read tail, don't replay the whole row.
    if len(changes) == 1 and changes[0][0] == "delete" and changes[0][2] == len(a):
        return "", ""
    tokens = list(_TOKEN.finditer(new))
    start, stop = changes[0][3], changes[-1][4]
    left = tokens[start].start() if start < len(tokens) else len(new)
    right = tokens[stop-1].end() if stop else 0
    # A final changed number followed by new speech appears as one replace opcode.
    if (len(changes) == 1 and start < len(b) and changes[0][1] == len(a)-1
            and changes[0][0] == "replace" and a[-1][:1].isdigit() and b[start][:1].isdigit()):
        end = tokens[start].end()
        return new[left:end], new[end:].lstrip(" ,，;；。.!?！？")
    # Do not ask for a retranslation of scattered clauses across an entire
    # row. Show the model only paired contexts around each actual edit.
    if edits is not None and len(a) >= 12 and ops[-1][0] in ("equal", "insert"):
        limit = ops[-1][3] if ops[-1][0] == "insert" else len(b)
        edits.extend(_changed_spans(old, new, changes, limit))
        tail = new[tokens[limit].start():] if limit < len(b) else ""
        return " … ".join(after for _, after in edits), tail
    # Standalone numerical correction is readable without repeating the clause.
    if len(changes) == 1 and stop == start+1 and changes[0][0] == "replace" and re.fullmatch(
            r"[+-]?\d+(?:[.,]\d+)*%?", b[start]):
        fix = new[left:right]
    else:
        left = max((m.end() for m in _BREAK.finditer(new) if m.end() <= left), default=0)
        right = next((m.end() for m in _BREAK.finditer(new) if m.start() >= right and m.end() > left), len(new))
        fix = new[left:right].strip()
        # Widely separated edits should not bring all intervening clauses back.
        if len(fix) > 100 and len(changes) > 1:
            affected = []
            for _, _, _, first, last in changes:
                pos = tokens[first].start() if first < len(tokens) else len(new)
                stop = tokens[last-1].end() if last > first else pos
                lo = max((m.end() for m in _BREAK.finditer(new) if m.end() <= pos), default=0)
                hi = next((m.end() for m in _BREAK.finditer(new) if m.start() >= stop), len(new))
                if affected and lo <= affected[-1][1]:
                    lo = affected.pop()[0]
                affected.append((lo, hi))
            fix = " … ".join(new[lo:hi].strip() for lo, hi in affected)
    last = ops[-1]
    if last[0] == "insert" and last[1] == len(a) and english(new):
        # A punctuation-free fast passage may run for many seconds. The
        # unspoken suffix must not be swallowed by the correction span.
        tail_start = tokens[last[3]].start()
        if right > tail_start:
            fix = new[left:tail_start].strip()
            right = tail_start
    if last[0] == "insert" and last[1] == len(a):
        right = max(right, tokens[last[3]].start())
        return fix, new[right:].strip()
    return fix, ""


def overlaps_final(previous, candidate):
    """Gemini can replay the last finalized words at the start of a new interim.

    On ambiguity wait for the final, which can also confirm a genuine repetition.
    """
    if not previous or not candidate:
        return False
    if (not ends_with_sentence(previous) and previous[-1] == candidate[0]
            and re.match(r"[\u3400-\u9fff]", candidate[0])):
        return True
    prev, curr = keys(previous)[-80:], keys(candidate)[:80]
    return any(prev[-n:] == curr[:n] for n in range(min(len(prev), len(curr)), 3, -1))


def correction_parts(fix, tail):
    """Don't ask a single continuation to recover several clauses after a revision."""
    parts = [(fix, True)] if fix and not filler_only(fix) else []
    if tail:
        # Keep a cut-off last sentence apart from any preceding complete utterance.
        last = max((m.end() for m in re.finditer(r"[。！？!?]|\.(?=\s|$)", tail)), default=0)
        if last and tail[last:].strip() and len(keys(tail[:last])) >= 4:
            parts.extend([(tail[:last], False), (tail[last:].strip(), False)])
        else:
            parts.append((tail, False))
    return parts


def filler_only(fix):
    """An isolated hesitation or discourse marker is never an audible correction."""
    return bool(fix) and all(w in {"呃", "啊", "嗯", "哦", "呢", "嘛", "uh", "um"} for w in keys(fix))


def may_compare(source, fix):
    # Do not let the language model waive a change in quantity or polarity.
    return not re.search(r"[\d%‰]|没有|不|否|未|无|非|不能|除非|禁止|\b(?:no|not|never|unless|without)\b|n['’]t\b",
                         source + " " + fix, re.I)


def unchanged_correction(locked, proposed):
    """Only suppress a complete repeated clause. A short number or negation is significant."""
    words = keys(proposed)
    if len(words) < 3:
        return False
    return any(keys(part) == words for part in _BREAK.split(locked))


def short_correction(locked, result):
    """Avoid reading a long, unchanged lead-in twice in a factual correction."""
    before = list(_TOKEN.finditer(locked))
    after = list(_TOKEN.finditer(result))
    if len(after) < 6:
        return result
    prefix = 0
    for start in range(len(before)):
        if start and not _BREAK.search(locked[before[start-1].end():before[start].start()]):
            continue
        shared = 0
        for a, b in zip(before[start:], after):
            if a.group().casefold() != b.group().casefold():
                break
            shared += 1
        if shared > prefix:
            prefix = shared
    if 5 <= prefix < len(after):
        return result[after[prefix].start():].rstrip(",，;；")
    return result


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
    out = text.strip()
    for prefix in (locked, fragment):
        if not prefix:
            continue
        if preview and prefix.startswith(out):
            return ""
        if out.startswith(prefix) and (prefix == fragment or len(prefix) >= 4) and len(out) > len(prefix):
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
    # Common conjunctions continuing an unfinished clause should not start a new sentence.
    if locked.rstrip().endswith((",", ";", ":")) and re.match(
            r"^(?:And|But|Or|So|Because|Which|That|While|With|As|If|When|Where|Including|Since)\b", out):
        out = out[0].lower() + out[1:]
    return out


def readable(raw, step):
    out = without_echo(raw, step.target, step.fragment, preview=True, carry=step.carry,
                       split_word=step.split_word)
    # Wait for a following token before exposing a number or a partial English word.
    out = re.sub(r"[\w'’\-.,%]+$", "", out, flags=re.ASCII).rstrip()
    out = re.sub(r"\s+(?:to|in|the|an?|with|or|and|at|of|for)$", "", out, flags=re.I)
    out = out.rstrip("。.")
    if len(out) < 4 or _UNSAFE.search(out):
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
                return Spoken(aligned, state.target, state.breaks, period=state.period)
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
        when, last = self.sent.get(row, (float("-inf"), ""))
        # Avoid skipping a phrase boundary when the recognizer updates at
        # ~400 ms intervals. Keep explicit slower user settings intact.
        interval = cfg.interval_s
        if interval == 0.45 and self.boundaries.fast_en and english(text):
            interval = 0.30
        if now - when < interval:
            return ""
        stable = self.boundaries.stable(old, text, cfg.min_chars)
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
            if addition is None and not ends_with_sentence(stable) and delta(stable, old) is None:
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
