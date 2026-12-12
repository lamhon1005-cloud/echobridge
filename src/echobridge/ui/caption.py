"""Realtime translation shared by the subtitle history and floating overlay."""
from __future__ import annotations

import re
import weakref
from bisect import bisect_left
from typing import NamedTuple

from PySide6.QtCore import QTimer

from ..capabilities import (
    has_builtin_translation, uses_caption_en_audit, uses_caption_zh_audit, uses_gemini_zh_audit,
    uses_google_zh_audit, uses_qwen_zh_audit, uses_reading_first_mai_zh,
)
from ..config import AppConfig
from ..events import Event
from ..subtitle import (caption_unit_sentences, chain_text, ends_with_sentence, group_pairs,
                        is_prefix_version, live_caption_units, same_phrase, single_caption_sentence)
from .event_order import RowOrderGuard
from .textflow import align_sentences, split_sentences

_SPOKEN_UNIT = re.compile(r"[A-Za-z0-9]+(?:['’\-][A-Za-z0-9]+)*|[\u3400-\u9fff]")


class CaptionPart(NamedTuple):
    source: str
    text: str
    draft: bool
    seq: int


class RowCaption(NamedTuple):
    source: str
    placeholder: bool
    target: str
    draft: bool


class PairedCaptions:
    """Keep native rows independently revisable while displaying an adjacent pair in one widget."""

    def __init__(self):
        self.partner: dict[int, int] = {}
        self.cells: dict[int, RowCaption] = {}
        self.translations: dict[int, Event] = {}

    def clear(self):
        self.partner.clear()
        self.cells.clear()
        self.translations.clear()

    def drop(self, row):
        self.cells.pop(row, None)
        other = self.partner.pop(row, None)
        if other is not None:
            self.partner.pop(other, None)
            self.translations.pop(max(row, other), None)
        return other

    def note_source(self, ev, sources):
        row = ev.seg_id
        previous = ev.meta.get("caption_previous")
        other = self.partner.get(row)
        if other is not None:
            if (not single_caption_sentence(ev.text)
                    or (row < other and not ends_with_sentence(ev.text))):
                return self.drop(row)
        elif (second := ev.meta.get("caption_next")) is not None and second in sources:
            if second not in self.partner and single_caption_sentence(sources[second][0]):
                self.partner[row] = second
                self.partner[second] = row
        elif previous:
            first, _ = previous
            if (first in sources and first not in self.partner
                    and ends_with_sentence(sources[first][0]) and single_caption_sentence(sources[first][0])):
                self.partner[first] = row
                self.partner[row] = first
        return None

    def store_translation(self, ev, sources):
        row = ev.seg_id
        first, covered = ev.meta["caption_previous"]
        if (self.partner.get(row) != first or sources[first][0] != covered
                or not is_prefix_version(ev.meta["caption_source"], sources[row][0])):
            return False
        old = self.translations.get(row)
        if old and (old.meta["seq"] >= ev.meta["seq"] or (
            old.meta.get("caption_committed") and not ev.meta.get("caption_committed")
            and old.meta["caption_previous"] == ev.meta["caption_previous"]
            and is_prefix_version(ev.meta["caption_source"], old.meta["caption_source"])
        )):
            return False
        self.translations[row] = ev
        return True

    def project(self, row, cell):
        self.cells[row] = cell
        other = self.partner.get(row)
        if other is None or other not in self.cells:
            return None
        first, second = sorted((row, other))
        a, b = self.cells[first], self.cells[second]
        target = chain_text(a.target, b.target)
        if b.target and not a.target:
            target = "… " + b.target
        draft = a.draft or b.draft or not (a.target and b.target)
        joint = self.translations.get(second)
        if (joint and joint.meta["caption_previous"][1] == a.source
                and is_prefix_version(joint.meta["caption_source"], b.source)
                and (draft or (joint.meta.get("caption_committed") and joint.meta["caption_source"] == b.source))):
            target = joint.text
            draft = not joint.meta.get("caption_committed")
        return first, second, RowCaption(chain_text(a.source, b.source),
                                        a.placeholder or b.placeholder, target, draft)


class DraftHandoff:
    """Keep both painted labels together while a corrected source awaits MT."""

    def __init__(self, view):
        self.view = weakref.ref(view)
        self.timers = {}

    def arm(self, row, *, reset: bool = False, timeout_ms: int = 2000):
        if row in self.timers:
            if reset:
                self.timers[row].start(timeout_ms)
            return
        timer = QTimer(self.view())
        timer.setSingleShot(True)
        timer.timeout.connect(lambda: self.expire(row))
        self.timers[row] = timer
        timer.start(timeout_ms)

    def expire(self, row):
        self.drop(row)
        view = self.view()
        if view is not None:
            view._reflow(row)

    def waiting(self, row, has_target):
        if has_target:
            self.drop(row)
        return row in self.timers

    def drop(self, row):
        timer = self.timers.pop(row, None)
        if timer is not None:
            timer.stop()
            timer.deleteLater()

    def clear(self):
        for row in list(self.timers):
            self.drop(row)


def uses_local_mt(cfg: AppConfig) -> bool:
    return (cfg.mode == "interp" and cfg.mt.provider == "llamacpp"
            and not has_builtin_translation(cfg.asr.provider))


class LocalMtPreviews:
    """Track what HY has displayed independently for each subtitle row."""

    def __init__(self):
        self.rows: dict[int, Event] = {}
        self.closed: dict[int, int] = {}
        self.confirmed_source: dict[int, str] = {}

    def apply(self, ev: Event, source: str, order: RowOrderGuard) -> bool:
        row = ev.seg_id
        previous = self.rows.get(row)
        if ended := ev.meta.get("stream_end"):
            self.closed[row] = max(self.closed.get(row, 0), ended)
            if ev.meta.get("discard_preview") and previous and previous.meta["stream_preview"] == ended:
                del self.rows[row]
                return True
            return False

        stream = ev.meta["stream_preview"]
        if stream <= self.closed.get(row, 0) or order.stale_translation(row, ev.meta):
            return False
        if not is_prefix_version(ev.meta.get("cover_text") or "", source):
            return False
        if previous and ((stream, ev.meta["seq"]) <= (previous.meta["stream_preview"], previous.meta["seq"])
                         or rewinds_preview(previous, ev)):
            return False
        self.rows[row] = ev
        return True

    def visible(self, row: int, accepted_seq: int) -> Event | None:
        # segment_preview checks the exact source text again on every reflow.
        preview = self.rows.get(row)
        return preview if preview and preview.meta["seq"] > accepted_seq else None

    def drop(self, row: int):
        self.rows.pop(row, None)
        self.closed.pop(row, None)
        self.confirmed_source.pop(row, None)

    def clear(self):
        self.rows.clear()
        self.closed.clear()
        self.confirmed_source.clear()


def segment_preview(source: str, covered: str, target: str, draft: bool,
                    preview: Event | None) -> list[str]:
    """Split a growing HY response only at observed sentence boundaries."""
    if preview is None:
        return []
    request = preview.meta.get("cover_text") or ""
    if not is_prefix_version(request, source):
        return []
    if target and is_prefix_version(covered, source):
        # A complete draft may already span several aligned display blocks.
        # Keep their layout until the replacement is complete.
        if not draft or len(split_sentences(covered)) > 1 or not preview.text.startswith(target):
            return []
    # HY may produce more sentences than the recognizer. Keep the remainder together
    # under the last covered source sentence, including its original whitespace.
    count = len(split_sentences(request))
    chunks = split_sentences(preview.text)
    if count and len(chunks) > count:
        chunks[count - 1:] = ["".join(chunks[count - 1:])]
    return [part.strip() for part in chunks]


def _aligned_local_groups(source: str, covered: str, target: str, draft: bool,
                         preview: Event | None) -> tuple[list[str], list[str], bool]:
    sources = split_sentences(source)
    parts = segment_preview(source, covered, target, draft, preview)
    if parts:
        covered, target, draft = preview.meta["cover_text"], preview.text, True
    elif not target or not is_prefix_version(covered, source):
        return sources, [], False

    units = split_sentences(covered)
    if len(units) <= len(sources) and all(is_prefix_version(a, b) for a, b in zip(units, sources)):
        return sources, parts or align_sentences(units, target), draft

    # ASR moved a sentence boundary inside words already sent to HY. Keep that
    # bilingual span together until HY supplies the newly punctuated version.
    span = ""
    for i, unit in enumerate(sources):
        span += unit
        if is_prefix_version(covered, span):
            return [span, *sources[i + 1:]], [target], draft
    return sources, [], False


def local_caption_groups(source: str, covered: str, target: str, draft: bool,
                         preview: Event | None, confirmed: str | None = None,
                         cfg: AppConfig | None = None) -> tuple[list[str], list[str], bool]:
    sources, targets, draft = _local_caption_groups(source, covered, target, draft, preview, confirmed)
    if uses_reading_first_mai_zh(cfg):
        t_src = (source or "").strip()
        merged_dst = " ".join(part.strip() for part in targets if part and part.strip())
        return ([t_src] if t_src else []), ([merged_dst] if merged_dst else []), draft
    # 英文两句一块（`caption_unit_sentences`）：本地 MT 这条链路不走
    # `live_caption_units`，块边界原来就是逐句的 `split_sentences`，
    # 一句话一块同样会"滚太快"——上一句还没读完就被下一句顶走。
    grouped, grouped_targets = group_pairs(sources, targets, caption_unit_sentences(cfg))
    return grouped, grouped_targets, draft


def _local_caption_groups(source: str, covered: str, target: str, draft: bool,
                          preview: Event | None, confirmed: str | None = None) -> tuple[list[str], list[str], bool]:
    sources, targets, draft = _aligned_local_groups(source, covered, target, draft, preview)
    if confirmed is None or len(sources) < 2 or source == confirmed:
        return sources, targets, draft

    # Google interim punctuation can oscillate on every packet. Only expose a
    # block boundary if a final source for this row corroborates that prefix.
    boundaries = set()
    prefix = ""
    for sentence in split_sentences(confirmed)[:-1]:
        prefix += sentence
        boundaries.add(prefix)
    groups, translations = [], []
    prefix = group = translation = ""
    for index, unit in enumerate(sources):
        prefix += unit
        group += unit
        if index < len(targets) and targets[index].strip():
            translation = chain_text(translation, targets[index])
        if index == len(sources) - 1 or any(
            is_prefix_version(cut, prefix) and is_prefix_version(prefix, cut) for cut in boundaries
        ):
            groups.append(group)
            translations.append(translation)
            group = translation = ""
    return groups, translations, draft


def rewinds_preview(previous: Event | None, incoming: Event) -> bool:
    # A replacement request can start over in different words. Keep the readable
    # draft until that request delivers its complete translation.
    return (previous is not None and previous.seg_id == incoming.seg_id
            and is_prefix_version(previous.meta.get("cover_text") or "", incoming.meta.get("cover_text") or "")
            and not incoming.text.startswith(previous.text))


def short_caption(cfg: AppConfig, text: str) -> bool:
    limit = 3 if cfg.mt.source_lang == "zh" else 2
    return len(_SPOKEN_UNIT.findall(text)) <= limit


def translation_fits(cfg: AppConfig, covered: str, source: str) -> bool:
    if covered == source:
        return True
    if not is_prefix_version(covered, source):
        return False
    if cfg.asr.provider == "volc" and cfg.mt.source_lang == "en" and short_caption(cfg, covered):
        return is_prefix_version(source, covered)
    return True


def store_caption(parts_by_row: dict[int, dict[int, CaptionPart]], cfg: AppConfig,
                  row_source: str, ev: Event) -> bool:
    units = live_caption_units(row_source, cfg)
    index, source, seq = ev.meta["caption_index"], ev.meta["caption_source"], ev.meta["seq"]
    if not 0 <= index < len(units) or not translation_fits(cfg, source, units[index]):
        return False
    parts = parts_by_row.setdefault(ev.seg_id, {})
    previous = parts.get(index)
    draft = not ev.meta.get("caption_committed")
    if previous and (seq <= previous.seq or (
        draft and not previous.draft and is_prefix_version(source, previous.source)
        and translation_fits(cfg, previous.source, units[index])
    )):
        return False
    parts[index] = CaptionPart(source, ev.text.strip(), draft, seq)
    return True


def caption_target(cfg: AppConfig, index: int, source: str, target: str, draft: bool, row_seq: int,
                   part: CaptionPart | None, preview: Event | None) -> tuple[str, bool]:
    if part and translation_fits(cfg, part.source, source):
        if not target or draft or (not part.draft and part.source == source and part.seq > row_seq):
            target, draft = part.text, part.draft
    if (preview is not None and index == preview.meta.get("caption_index", 0)
            and (part is None or preview.meta["seq"] > part.seq)
            and translation_fits(cfg, preview.meta.get("caption_source") or preview.meta["cover_text"], source)
            and (not target or (
                draft and len(preview.text) > len(target) and is_prefix_version(target, preview.text)
            ))):
        return preview.text, True
    return target, draft


def exact_caption_targets(
    cfg: AppConfig, covered_units: list[str], dst: str, *, partial: bool = False
) -> list[str]:
    """按句块通道对齐整行译文；存在逗号切块或 Gemini 多块合句时拒绝错位假对齐。"""
    if not covered_units or not dst.strip():
        return []
    if len(covered_units) > 1 and uses_caption_zh_audit(cfg):
        # 逗号切出的中文流式块并非真实句界：不能把英文句末标点硬贴到中文逗号上，
        # 否则前一块中段译文会错位跳进下一块（由自然句界回落逻辑整句 1 对 1 收口）。
        if any(not ends_with_sentence(unit) for unit in covered_units[:-1]):
            return []
    if len(covered_units) > 1 and (
        cfg.asr.provider == "gemini_transcribe" or uses_caption_en_audit(cfg)
    ):
        counts = [max(1, len(split_sentences(unit))) for unit in covered_units]
        if len(split_sentences(dst)) != sum(counts):
            return []
    return align_sentences(covered_units, dst, strict=True, partial=partial)


def _gemini_zh_pairs(
    src: str, units: list[str], dst: str, parts: dict[int, CaptionPart],
) -> tuple[list[str], list[str]]:
    """中英句数不同的整行终译只排版一次。沿用原文块，英文只在词间断开。"""
    # 终译中的 "learn from. So ..." 也可能是真的句界。复用缩写判断，
    # 不把 Dr.、3.5 或 1,000 当作断点。
    dst = dst.strip()
    stops = [
        m.end() for m in re.finditer(r"""(?<![A-Za-z.])[A-Za-z.]*[.?!。！？…]["'”’)]*(?=\s)""", dst)
        if ends_with_sentence(m.group())
    ]
    pauses = sorted(stops + [m.end() for m in re.finditer(r"[,;:，；：](?=\s)|—(?=\S)", dst)])
    contrasts = [m.start() for m in re.finditer(r"(?<=[,;.!?])\s+(?=(?:but|however|yet)\b)", dst, re.I)]
    spaces = [m.start() for m in re.finditer(r"(?<!\.)\s+", dst)]

    # 原文块可能是去过首尾空白的逗号分句，按下标从原文取回合并后的完整跨度。
    sources, targets = [], []
    start_src = start_dst = end_src = 0
    for idx, unit in enumerate(units[:-1]):
        begin = src.find(unit, end_src)
        if begin < 0:
            break
        end_src = begin + len(unit)
        # 已上屏的整块译文与终译吻合时，保留它的原有边界。
        part = parts.get(idx)
        cut = 0
        if (part and not part.draft and part.text and not src[start_src:begin].strip()
                and same_phrase(part.source, unit) and dst.startswith(part.text, start_dst)):
            end = start_dst + len(part.text)
            if end < len(dst) and dst[end].isspace():
                cut = end
        if not cut:
            # 剩余长度只用于寻找邻近停顿，不按字符硬切。短句合译且没有停顿时
            # 宁可合并相邻中文块，避免产生单独的空译文或重复一整段英文。
            expected = start_dst + (len(dst) - start_dst) * (end_src - start_src) / (len(src) - start_src)
            radius = min(48, (expected - start_dst) * 0.65, (len(dst) - expected) * 0.65)
            # 中文逗号优先找最近的停顿，不能为了英文句号吞进下一分句的译文。
            candidates = [stops, pauses] if ends_with_sentence(unit) else [pauses]
            if units[idx + 1].startswith(("但", "然而", "可是", "不过")):
                candidates.insert(0, contrasts)
            if len(dst) - start_dst > 100:
                candidates.append(spaces)
            for boundaries in candidates:
                j = bisect_left(boundaries, expected)
                nearby = boundaries[max(0, j - 1):j + 1]
                if nearby:
                    nearest = min(nearby, key=lambda pos: abs(pos - expected))
                    if abs(nearest - expected) <= radius:
                        cut = nearest
                        break
        if start_dst < cut < len(dst):
            sources.append(src[start_src:end_src].strip())
            targets.append(dst[start_dst:cut].strip())
            start_src = end_src
            start_dst = cut
            while start_dst < len(dst) and dst[start_dst].isspace():
                start_dst += 1
    sources.append(src[start_src:].strip())
    targets.append(dst[start_dst:].strip())
    return sources, targets


def final_caption_layout(
    cfg: AppConfig, src: str, covered: str, dst: str, units: list[str],
    covered_units: list[str], parts: dict[int, CaptionPart],
) -> tuple[list[str], list[str], list[str]]:
    """主面板和悬浮条共用的整行终译回退。仅在原句块无法精确对齐时调用。"""
    gemini_zh_en = uses_gemini_zh_audit(cfg) and cfg.mt.target_lang == "en"
    if units and all(
        (p := parts.get(i)) is not None and not p.draft and translation_fits(cfg, p.source, u)
        and (not gemini_zh_en or (p.text and p.source.strip() == u.strip()))
        for i, u in enumerate(units)
    ):
        return units, covered_units, []  # caption_target 保留已完整交付的句块

    sent_src, sent_cov = split_sentences(src), split_sentences(covered)
    audited_en = uses_caption_en_audit(cfg)
    short_en = audited_en and len(units) <= 2 and len(src) <= 260
    if sent_cov and len(sent_src) == len(sent_cov):
        sent_dst = exact_caption_targets(cfg, sent_cov, dst)
        # 一整段只有一个句号时，不能把多个已经显示过的逗号分块重新压成一块。
        if len(sent_dst) == len(sent_src) and not (gemini_zh_en and len(sent_src) == 1 and len(units) > 1):
            return sent_src, sent_cov, sent_dst
        if uses_google_zh_audit(cfg) or uses_qwen_zh_audit(cfg):
            return [src], [covered], [dst]
    if gemini_zh_en and same_phrase(covered, src):
        sources, targets = _gemini_zh_pairs(src, units, dst, parts)
        return sources, sources, targets
    if short_en:
        return [src], [covered], [dst]
    if audited_en:
        return units, covered_units, align_sentences(covered_units, dst)
    return units, covered_units, []
