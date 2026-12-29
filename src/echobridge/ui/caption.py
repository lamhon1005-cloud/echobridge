"""Realtime translation shared by the subtitle history and floating overlay."""
from __future__ import annotations

import re
import weakref
from bisect import bisect_left
from typing import NamedTuple

from PySide6.QtCore import QTimer

from ..capabilities import (
    has_builtin_translation, uses_caption_en_audit, uses_caption_zh_audit, uses_gemini_zh_audit,
    uses_google_zh_audit, uses_qwen_zh_audit, uses_reading_first_mai_zh, uses_spoken_reading_groups,
)
from ..config import AppConfig
from ..events import Event
from ..mt.numbers import numeric_only
from ..subtitle import (caption_unit_sentences, chain_text, ends_with_sentence, group_pairs,
                        is_prefix_version, live_caption_units, same_phrase, single_caption_sentence)
from .event_order import RowOrderGuard
from .reading_groups import GroupView, ReadingGroupStore
from .textflow import align_sentences, split_sentences

_SPOKEN_UNIT = re.compile(r"[A-Za-z0-9]+(?:['’\-][A-Za-z0-9]+)*|[\u3400-\u9fff]")


def display_safe_text(text: str) -> str:
    """把缺字形的罕见连字符换成等形 ASCII 连字符，避免 Windows 字体回退一次性卡顿。

    U+2011（non-breaking hyphen）在默认界面字体（Microsoft YaHei UI）里没有字形：
    Windows 平台插件第一次对它做 shaping / horizontalAdvance 会在 UI 线程做一次
    DirectWrite 字体回退枚举，实测 ~0.75–0.95s（round2 S3-zhfin：
    `panel._reflow(seg12)` 同步阻塞 954.6ms 就发生在 "so‑called" 上；之后同进程再测
    0.04ms）。我们自己折行，窄空格连字符与普通连字符同形，直接归一为 "-"；
    一对一替换不改变字符数，已锁亮字偏移等按长度折算的逻辑不受影响。
    """
    text = text or ""
    return text.replace("\u2011", "-") if "\u2011" in text else text


def chunk_committed_lengths(total: str, chunks: list[str], committed_len: int | None) -> list[int | None]:
    """把整行已锁亮字数折算成每个展示块前部应保持亮字的字符数。

    只有展示块拼接后与整行正文（忽略空白与折行）一致时才换算；
    对不上（或拿不到 committed_len）时全部返回 None，调用方退回旧样式。
    """
    if committed_len is None or not chunks:
        return [None] * len(chunks)
    total = total or ""
    try:
        committed = max(0, min(len(total), int(committed_len)))
    except (TypeError, ValueError):
        committed = 0
    # 展示文本经 display_safe_text 归一（字符数不变）；比对与计数口径要同步归一，
    # 否则含 U+2011 等罕见连字符的行会永远对不上而丢掉锁区亮字。
    flat_total = "".join(ch for ch in display_safe_text(total) if not ch.isspace())
    flat_chunks = "".join(ch for chunk in chunks for ch in display_safe_text(chunk) if not ch.isspace())
    if flat_total != flat_chunks:
        return [None] * len(chunks)
    need = sum(1 for ch in total[:committed] if not ch.isspace())
    out: list[int | None] = []
    seen = 0
    for chunk in chunks:
        remaining = need - seen
        count = sum(1 for ch in chunk if not ch.isspace())
        if remaining <= 0:
            out.append(0)
        elif remaining >= count:
            out.append(len(chunk))
        else:
            got = 0
            pos = len(chunk)
            for index, ch in enumerate(chunk):
                if ch.isspace():
                    continue
                got += 1
                if got == remaining:
                    pos = index + 1
                    break
            out.append(pos)
        seen += count
    return out


class SpokenCaptions(dict):
    """Both windows share reading groups from the first source event; MT breaks only align translations."""

    def __init__(self, *args, enabled: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self._enabled: bool = enabled
        self._store = ReadingGroupStore()
        self._committed_len: dict[int, int] = {}

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    def clear(self) -> None:
        super().clear()
        self._store.clear()
        self._committed_len.clear()

    def pop(self, key, *args):
        self._store.drop(key)
        self._committed_len.pop(key, None)
        return super().pop(key, *args)

    def handles(self, row: int) -> bool:
        return self._store.has_row(row) or row in self

    def row_state(self, row: int):
        return self._store.rows.get(row)

    def note_source(self, event, *, enabled: bool | None = None) -> bool:
        active = self._enabled if enabled is None else enabled
        row = event.seg_id
        # 仅对口译事件（带 spoken_source）或已接管的口译行建立/更新共享分组，不截胡普通句块路径。
        if not self._store.has_row(row):
            if not active or "spoken_source" not in event.meta:
                return False
        shown = event.meta.get("spoken_source") or event.text
        if not (shown or "").strip():
            return self._store.has_row(row)
        self._store.note_source(row, shown, event.text, final=event.kind == "final")
        return True

    def sync_numbers(self, event, targets):
        # 清理跳过前缀保护的数字专用改写通道：数字改口走普通原文修订重译。
        return

    def revoke_for_revision(self, row: int, keep_target_len: int = 0) -> None:
        """合法事实修订到达时撤销 keep_target_len 之后的旧亮字锁与旧分组。"""
        keep = max(0, int(keep_target_len or 0))
        if keep <= 0:
            self._committed_len.pop(row, None)
            self._store.drop(row)
            super().pop(row, None)
        else:
            prev_len = self._committed_len.get(row, 0)
            self._committed_len[row] = min(prev_len, keep)
            self._store.drop(row)

    def check_accept(
        self, event, previous, *, revision: dict | None = None, replace_draft: bool = False
    ) -> tuple[bool, str]:
        """纯校验译文/草稿是否允许被 SpokenCaptions 受理（绝不修改任何状态）。"""
        breaks = event.meta.get("spoken_breaks")
        row = event.seg_id
        has_committed = "spoken_committed_len" in event.meta
        new_len = 0
        numeric_ok = False
        has_revision = revision is not None
        reset_draft = bool(replace_draft and not has_revision)
        keep_len = max(0, int(revision.get("keep_target_len") or 0)) if has_revision else 0
        if has_committed and not reset_draft:
            # 亮字锁 + 灰字尾：已锁亮字永不被改写，亮字区只增不减（合法事实修订或普通草稿替换除外）。
            prev_len = self._committed_len.get(row, 0)
            eff_prev_len = min(prev_len, keep_len) if has_revision else prev_len
            prev_locked = (previous or "")[:eff_prev_len]
            try:
                new_len = min(len(event.text), max(0, int(event.meta["spoken_committed_len"])))
            except (TypeError, ValueError):
                new_len = 0
            if prev_locked and not event.text.startswith(prev_locked):
                return False, "revision_keep_prefix_violation" if has_revision else "locked_prefix_violation"
            if new_len < eff_prev_len:
                return False, "revision_committed_len_shrunk" if has_revision else "committed_len_shrunk"
            # 草稿流式防缩回兜底：未推进落锁且非合法修订时，拒收把已显译文截短成真前缀的中间草稿。
            if (
                event.kind == "draft_translation"
                and not has_revision
                and new_len <= prev_len
                and previous
                and len(event.text) < len(previous)
                and previous.startswith(event.text)
            ):
                return False, "draft_truncation"
        managed = row in self or self._store.has_row(row)
        if managed and not has_revision and not reset_draft:
            if row in self and breaks is None:
                return False, "missing_spoken_breaks"
            # 带 spoken_committed_len 时已由上面的前缀/单调校验替代整串 startswith。
            if not has_committed and previous and not event.text.startswith(previous):
                return False, "managed_prefix_violation"
        return True, ""

    def accept(
        self,
        event,
        previous,
        *,
        source_fallback: str = "",
        revision: dict | None = None,
        replace_draft: bool = False,
    ):
        ok, _ = self.check_accept(event, previous, revision=revision, replace_draft=replace_draft)
        if not ok:
            return False
        breaks = event.meta.get("spoken_breaks")
        row = event.seg_id
        has_committed = "spoken_committed_len" in event.meta
        has_revision = revision is not None
        reset_draft = bool(replace_draft and not has_revision)
        if reset_draft:
            self._store.drop(row)
            super().pop(row, None)
        if has_committed:
            try:
                new_len = min(len(event.text), max(0, int(event.meta["spoken_committed_len"])))
            except (TypeError, ValueError):
                new_len = 0
            if has_revision or reset_draft:
                self._committed_len[row] = new_len
            else:
                self._committed_len[row] = max(new_len, self._committed_len.get(row, 0))
        if breaks is not None:
            self[row] = breaks
            if self._enabled and not self._store.has_row(row):
                seed = (source_fallback or event.meta.get("cover_text") or "").strip()
                if seed:
                    self._store.note_source(row, seed, seed, final=event.kind == "translation")
        if self._store.has_row(row) and breaks is not None:
            self._store.note_translation(
                row,
                event.text,
                breaks,
                event.meta.get("cover_text") or "",
                event.meta.get("spoken_heard") or "",
                draft=event.kind == "draft_translation",
            )
        return True

    def groups_with_ids(self, row, source, target) -> tuple[list[tuple[int, int, int]], list[str], list[str]]:
        if self._store.has_row(row):
            views = self._store.display(row, target)
            return (
                [v.group_id for v in views],
                [v.source for v in views],
                [v.target for v in views],
            )
        sources, targets = self._legacy_groups(row, source, target)
        ids = [(self._store.session_id, row, i) for i in range(len(sources))]
        return ids, sources, targets

    def _legacy_groups(self, row, source, target):
        sources, targets = [], []
        i = j = 0
        for a, b in self.get(row, ()):
            sources.append(source[i:a].strip())
            targets.append(target[j:b].strip())
            i, j = a, b
        sources.append(source[i:].strip())
        targets.append(target[j:].strip())
        return sources, targets

    def groups(self, row, source, target):
        if self._store.has_row(row):
            views = self._store.display(row, target)
            return [v.source for v in views], [v.target for v in views]
        return self._legacy_groups(row, source, target)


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


def keep_interrupted_caption(parts_by_row, cfg, sources, order, preview: Event | None, error: Event) -> None:
    """句块流异常结束前，保留仍属于当前正文的预览。只写显示用的草稿槽。"""
    row = error.seg_id
    if (preview is None or preview.seg_id != row or row not in sources
            or "caption_index" not in preview.meta or not preview.text.strip()
            or not order.validate_error(row, error.meta)[0]
            or not order.validate_translation(row, preview.kind, preview.meta)[0]):
        return
    part = parts_by_row.get(row, {}).get(preview.meta["caption_index"])
    if part and (not part.draft or not is_prefix_version(part.text, preview.text)):
        return
    store_caption(parts_by_row, cfg, sources[row][0], preview)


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
                   part: CaptionPart | None, preview: Event | None, *, aligned_final: bool = False) -> tuple[str, bool]:
    if aligned_final and not target and uses_gemini_zh_audit(cfg) and cfg.mt.target_lang == "en":
        # 极短终译只在尾块展示。保留原文时，不能从暂存草稿补回一份旧译文。
        return "", False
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


def _gemini_zh_targets(
    units: list[str], dst: str, parts: dict[int, CaptionPart],
) -> list[str]:
    """终译适配已经显示的原文句块。切点仅落在英文词间，原文完全不参与重排。"""
    dst = dst.strip()
    if len(units) <= 1:
        return [dst] if units else []
    stops = [
        m.end() for m in re.finditer(r"""(?<![A-Za-z.])[A-Za-z.]*[.?!。！？…]["'”’)]*(?=\s)""", dst)
        if ends_with_sentence(m.group())
    ]
    pauses = sorted(stops + [m.end() for m in re.finditer(r"[,;:，；：](?=\s)|—(?=\S)", dst)])
    conjunctions = [m.start() for m in re.finditer(r"\s+(?=(?:and|or|but|so|yet)\b)", dst, re.I)]
    contrasts = [m.start() for m in re.finditer(r"(?<=[,;.!?])\s+(?=(?:but|however|yet)\b)", dst, re.I)]
    spaces = [m.start() for m in re.finditer(r"\s+", dst)]
    if len(spaces) < len(units) - 1:
        # 整句译成极少数词时不拆词、不重复译文，在最新一块展示完整译文。
        return [""] * (len(units) - 1) + [dst]

    targets = []
    start = 0
    remaining = sum(map(len, units))
    for idx, unit in enumerate(units[:-1]):
        # 每个后续句块至少留一个完整的词。
        limit = spaces[idx - len(units) + 1]
        expected = start + (len(dst) - start) * len(unit) / max(remaining, 1)
        part = parts.get(idx)
        cut = 0
        if (part and not part.draft and part.text and same_phrase(part.source, unit)
                and dst.startswith(part.text, start)):
            end = start + len(part.text)
            if end <= limit and dst[end].isspace():
                cut = end
        if not cut:
            radius = min(48, (expected - start) * 0.65, (len(dst) - expected) * 0.65)
            # 中文短尾句可能对应数个英文词，允许在附近完整句末落位。
            candidates = [stops, pauses] if ends_with_sentence(unit) else [pauses]
            if units[idx + 1].startswith(("但", "然而", "可是", "不过")):
                candidates.insert(0, contrasts)
            for boundaries in candidates + [conjunctions, spaces]:
                j = bisect_left(boundaries, min(expected, limit))
                nearby = [pos for pos in boundaries[max(0, j - 1):j + 1] if start < pos <= limit]
                if nearby:
                    nearest = min(nearby, key=lambda pos: abs(pos - expected))
                    tolerance = max(12, radius) if boundaries is stops else radius
                    if boundaries is spaces or abs(nearest - expected) <= tolerance:
                        cut = nearest
                        break
        targets.append(dst[start:cut].strip())
        start = cut
        while start < len(dst) and dst[start].isspace():
            start += 1
        remaining -= len(unit)
    targets.append(dst[start:])
    return targets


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

    if gemini_zh_en:
        # 迟到的译文只对应旧前缀时，也不能把后续新字并入旧块。
        matched = units if same_phrase(covered, src) else covered_units
        return units, matched, _gemini_zh_targets(matched, dst, parts)

    sent_src, sent_cov = split_sentences(src), split_sentences(covered)
    audited_en = uses_caption_en_audit(cfg)
    short_en = audited_en and len(units) <= 2 and len(src) <= 260
    if sent_cov and len(sent_src) == len(sent_cov):
        sent_dst = exact_caption_targets(cfg, sent_cov, dst)
        if len(sent_dst) == len(sent_src):
            return sent_src, sent_cov, sent_dst
        if uses_google_zh_audit(cfg) or uses_qwen_zh_audit(cfg):
            return [src], [covered], [dst]
    if short_en:
        return [src], [covered], [dst]
    if audited_en:
        return units, covered_units, align_sentences(covered_units, dst)
    return units, covered_units, []
