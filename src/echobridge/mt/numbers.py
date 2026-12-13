"""Local, position-specific corrections for spoken numerical literals."""
from __future__ import annotations

import re
from dataclasses import replace
from difflib import SequenceMatcher

# Never edit the digits in product names, versions or alphanumeric identifiers.
_LITERAL = re.compile(r"(?<![A-Za-z0-9_+−-])(?<![0-9][.,])"
                      r"[+−-]?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?"
                      r"(?![A-Za-z0-9_]|[.,][0-9])")
_SCALE = re.compile(r"\s*(%|％|‰|个百分点|百分比|万亿|千万|百万|十万|亿|万|千|百|"
                    r"percent(?:age points?)?|thousand|million|billion|trillion)", re.I)
# Compare unit families as well as values. A translation may use a different
# scale (e.g. hours -> minutes) or a different currency without a digit error.
_UNITS = {
    "years?": "年", "months?": "个月", "weeks?": "周", "days?": "天", "hours?": "小时",
    "minutes?": "分钟", "seconds?": "秒", "miles?": "英里", "kilometers?|km": "公里",
    "meters?": "米", "feet|foot": "英尺", "inches?": "英寸", "pounds?": "磅",
    "kilograms?|kg": "公斤", "grams?": "克", "dollars?|usd": "美元", "yuan|cny|rmb": "元",
    "euros?": "欧元", "basis points?": "基点", "points?": "点",
}
_UNIT_PATTERNS = [(re.compile(r"(?:" + pattern + r")\b|" + unit, re.I), unit)
                  for pattern, unit in _UNITS.items()]
_TOKEN = re.compile(r"[A-Za-z]+|[\w%％‰$€£¥]", re.UNICODE)


def _value(m):
    return m.group().replace(",", "").replace("−", "-")


def _scale(m):
    if m.string[:m.start()].rstrip().endswith("百分之"):
        return "%"
    unit = _SCALE.match(m.string, m.end())
    if not unit:
        suffix = m.string[m.end():m.end()+24].lstrip()
        for pattern, name in _UNIT_PATTERNS:
            if pattern.match(suffix):
                return name
        return {"$": "美元", "€": "欧元", "£": "英镑", "¥": "元"}.get(m.string[m.start()-1:m.start()], "")
    name = unit[1].casefold()
    return {"％": "%", "percent": "%", "percentage points": "个百分点",
            "thousand": "千", "trillion": "万亿", "million": "百万"}.get(name, name)


def _key(m):
    return _value(m), _scale(m)


def _put(text, matches, changes):
    edits = []
    for i, digits in changes.items():
        m = matches[i]
        if "," in m.group() and "," not in digits:
            integer, dot, fraction = digits.partition(".")
            digits = re.sub(r"(?<=\d)(?=(?:\d{3})+$)", ",", integer) + dot + fraction
        edits.append((m.start(), m.end(), digits))
    for start, end, digits in sorted(edits, reverse=True):
        text = text[:start] + digits + text[end:]
    return text, edits


def _shift(offset, edits):
    return offset + sum(len(value)-(end-start) for start, end, value in edits if end <= offset)


def _skeleton(text, matches):
    # Preserve the words around each value. A newly inserted price earlier in
    # the row must not shift every later value by one position.
    result, positions = [], {}
    start = 0
    for i, m in enumerate(matches):
        result.extend(w.casefold() for w in _TOKEN.findall(text[start:m.start()]))
        positions[len(result)] = i
        result.append("#")
        start = m.end()
    result.extend(w.casefold() for w in _TOKEN.findall(text[start:]))
    return result, positions


def _aligned(old, new, before, after):
    a, src = _skeleton(old, before)
    b, dst = _skeleton(new, after)
    if b[:len(a)] == a:
        return {i: i for i in range(len(before))}
    aligned = {}
    for match in SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks():
        if match.size < 3 or all(w == "#" for w in a[match.a:match.a+match.size]):
            continue
        for k in range(match.size):
            if match.a+k in src:
                aligned[src[match.a+k]] = dst[match.b+k]
    return aligned


def _index(matches, expected, i):
    # Prefer one-to-one order for repeated values, otherwise require uniqueness.
    values = [_key(m) for m in matches]
    if values == expected:
        return i
    if expected.count(expected[i]) == 1 and values.count(expected[i]) == 1:
        return values.index(expected[i])
    # The target may omit a repeated unit. Never guess between two identical
    # amounts or convert an amount to a different unit.
    value, scale = expected[i]
    if sum(n == value for n, _ in expected) == 1:
        positions = [k for k, (n, unit) in enumerate(values) if n == value and not unit]
        if len(positions) == 1 and scale in _UNITS.values():
            return positions[0]
    return None


def revised(state, text, *, final):
    """Return a new reading record. No changes are made to the MT writer's state."""
    source = state.pending if state.fragment else state.source
    if not source or source == text or (text.startswith(source) and not source[-1].isdigit()):
        return state
    before = list(_LITERAL.finditer(source))
    if not before:
        return state
    after = list(_LITERAL.finditer(text))
    expected = [_key(m) for m in before]
    if not after or [_key(m) for m in after[:len(before)]] == expected:
        return state
    changes = {}
    for i, j in _aligned(source, text, before, after).items():
        a, b = before[i], after[j]
        # A partial may still be spelling out the last number or its unit.
        if not final and not text[b.end():].strip().strip(".,"):
            continue
        acquired_unit = (not _scale(a) and not source[a.end():].strip()
                         and _scale(b) in _UNITS.values())
        if (_scale(a) != _scale(b) and not acquired_unit) or _value(a) == _value(b):
            continue
        changes[i] = b.group()
    if not changes:
        return state

    def project(value):
        matches = list(_LITERAL.finditer(value))
        updates = {}
        for i, digits in changes.items():
            pos = _index(matches, expected, i)
            if pos is not None:
                updates[pos] = digits
        return _put(value, matches, updates)

    heard, src_edits = project(state.heard or state.source)
    target, dst_edits = project(state.target)
    breaks = tuple((_shift(a, src_edits), _shift(b, dst_edits)) for a, b in state.breaks)
    return replace(state, source=project(state.source)[0], heard=heard, target=target,
                   pending=project(state.pending)[0], fragment=project(state.fragment)[0],
                   completion=project(state.completion)[0], breaks=breaks)


def verify_translation(source, result):
    """Repair a single changed literal, never a unit conversion or reordered list."""
    a = list(_LITERAL.finditer(source))
    b = list(_LITERAL.finditer(result))
    if not a or len(a) != len(b):
        return result
    mismatches = [i for i in range(len(a)) if _key(a[i]) != _key(b[i])]
    if len(mismatches) != 1:
        return result
    i = mismatches[0]
    if _scale(a[i]) != _scale(b[i]):
        return result
    # Never overwrite a formatted equivalent or a timestamp conversion.
    if _value(a[i]) == _value(b[i]) or re.search(r"\d:\d|\d/\d", source + " " + result):
        return result
    return _put(result, b, {i: a[i].group()})[0]


def numeric_only(before, after):
    """Both views independently reject a patch touching non-numeric text."""
    return before != after and _LITERAL.split(before) == _LITERAL.split(after)
