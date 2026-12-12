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
    r"(?:[+\-−\d零一二三四五六七八九十百千万亿点]|百分之|如果|除非|不|没有|未|并非|将|的|把|在|和|"
    r"\b(?:if|unless|not|no|the|an?|of|to|and|or|but|for|in|on|at|with|is|are|was|will|can|would|"
    r"one|two|three|four|five|six|seven|eight|nine|ten|hundred|thousand|million|billion))$", re.I)
_ZH_BOUNDARY = re.compile(
    r"(?:今年|去年|明年|[上下]半年|季度|以来|期间|目前|[年月日]|我们认为|我们预计|我们决定|表示|指出)"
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


class Boundaries:
    """Protect multi-word matches even if only the start of a term has arrived."""

    def __init__(self, glossary, src, dst, domain):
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
        stable = text[:common]
        cuts.extend(m.end() for m in _ZH_BOUNDARY.finditer(stable) if m.end() <= len(text)-2)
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
                if re.match(r"(?:and|but|or|for|to|in|on|with|of|that|which|who|where|when|"
                            r"as|if|from|at|by|because|unless|while|is|are|was|were|has|have|"
                            r"will|can|should|would|we|they|it|you|I|the|a|an)\b", tail, re.I):
                    cuts.append(m.end())
            if not cuts and len(words) >= 10:
                cuts.extend(m.end() for m in words[5:-2] if m.end() <= common)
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
            if not cjk and len(candidate.split()) < 3:
                continue
            if cjk and len(keys(candidate)) < minimum:
                continue
            if (not cjk and previous and cut == len(text) and cut > common + 1
                    and ends_with_sentence(candidate) and len(candidate.split()) > 5):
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
                    or re.search(r"\b(?:enough|until|when|which|who|some|very|more|most|less|than|such)$", candidate, re.I)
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


@dataclass
class Spoken:
    source: str = ""
    target: str = ""
    # End offsets of completed display groups. Growing text cannot redistribute them.
    breaks: tuple = ()
    pending: str = ""
    fragment: str = ""
    period: str = ""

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


def revision(old: str, new: str) -> tuple[str, str]:
    """Localize confirmed revisions at clause boundaries, retaining any new tail."""
    a, b = keys(old), keys(new)
    ops = SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
    changes = [op for op in ops
               if op[0] != "equal" and not (op[0] == "insert" and op[1] == len(a))]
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
    if last[0] == "insert" and last[1] == len(a):
        right = max(right, tokens[last[3]].start())
        return fix, new[right:].strip()
    return fix, ""


def without_echo(text: str, locked: str, fragment: str, *, preview=False) -> str:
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
    # Common conjunctions continuing an unfinished clause should not start a new sentence.
    if locked.rstrip().endswith((",", ";", ":")) and re.match(
            r"^(?:And|But|Or|So|Because|Which|That|While|With|As|If|When|Where|Including|Since)\b", out):
        out = out[0].lower() + out[1:]
    return out


def readable(raw, step):
    out = without_echo(raw, step.target, step.fragment, preview=True)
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
    return bool(re.search(left + re.escape(expected) + right, _SPACE.sub(" ", output.casefold())))


def missing_terms(hints, output):
    return [h for h in hints if h.mandatory and not includes_term(h.target, output)]


@dataclass
class Session:
    boundaries: Boundaries
    rows: dict[int, Spoken] = field(default_factory=dict)
    latest: dict[int, tuple[int, str]] = field(default_factory=dict)
    sent: dict[int, tuple[float, str]] = field(default_factory=dict)
    terms: dict[str, TermHint] = field(default_factory=dict)

    def preferred(self, hints):
        # Promote previously used preferred matches for this meeting only.
        return [TermHint(h.source, h.target, True, h.matched, h.accept)
                if h.source in self.terms and self.terms[h.source].target == h.target else h for h in hints]

    def remember(self, hints, out):
        # Only approved pairs that were actually used. Never derive a glossary
        # by guessing word alignment inside arbitrary translated sentences.
        for hint in hints:
            if includes_term(hint.target, out):
                self.terms[hint.source] = hint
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
        if now - when < cfg.interval_s:
            return ""
        stable = self.boundaries.stable(old, text, cfg.min_chars)
        if not stable or stable == last or not any(_units(stable)):
            return ""
        if last:
            addition = delta(last, stable)
            if addition is None and not ends_with_sentence(stable):
                return ""
            if addition is not None:
                if not addition or (len(addition) < cfg.grow_chars and not ends_with_sentence(stable)):
                    return ""
                if not ends_with_sentence(stable) and len(keys(addition)) < 3:
                    return ""
        return stable
