"""Google Cloud Speech-to-Text **v2** gRPC 流式适配器。

为什么直接上 v2：
  - v1 的 WebSocket 端点（wss://.../Speech.StreamingRecognize）2026-10-30 实测已被
    Google 关闭——有效服务账号 token、v1/v1beta1、全球/区域端点全部返回 400。
  - v2 是当前唯一的正式流式通道，也只有 v2 提供 chirp_3 这类新模型。

实测差别（同一段中文会议音频，12.2s）：
    v2 + chirp_3        → "第二，隐患整改的完成率"   首条 partial 4.1s，partial 2 条
    v2 + long           → "第二，引患整改的完成率"   首条 partial 0.8s，partial 57 条
    v1 + latest_long    → "第二，引患整改的完成率"   （v1 已不可用）
  准确率和实时性在这里是硬取舍。默认取 chirp_3：会议字幕宁可慢几秒，也别把
  "隐患"写成"引患"；要更快就把 model 改 long。

v2 与 v1 的结构差异（记在这里省得翻文档）：
  - 请求必须带 recognizer 资源路径：projects/{project}/locations/{loc}/recognizers/_
    下划线 = 匿名默认识别器，不需要预先创建资源。
  - 语言是复数 language_codes。
  - 解码要显式给 explicit_decoding_config，或交给 auto_decoding_config 自动探测。
  - 首帧带 recognizer + streaming_config，后续帧只带 audio（不是 audio_content）。
  - v2 按区域提供模型，设置页列出本项目验证过的组合。

区域端点：location 不是 global 时走 {location}-speech.googleapis.com。
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from difflib import SequenceMatcher

import numpy as np

from ..audio.util import _ffmpeg_exe
from ..config import AsrConfig, GoogleConfig
from ..netprobe import grpc_proxy_options, host_of
from ..subtitle import ABBREV, ends_with_sentence, open_tail, punct_end_index
from .base import join_text

# 语种映射。普通话必须写 cmn-Hans-CN——zh-CN 在 Google 上不是合法语言代码。
LOCALE = {
    "zh": "cmn-Hans-CN",
    "yue": "yue-Hant-HK",
    "en": "en-US",
    "ja": "ja-JP",
    "ko": "ko-KR",
    "fr": "fr-FR",
    "de": "de-DE",
    "es": "es-ES",
    "ru": "ru-RU",
}

# 单条 gRPC 流上限约 305s，提前重建，别等服务端硬断
STREAM_ROTATE_S = 280.0
SRV_ROTATE_SOFT_S = 260.0
SRV_IDLE_CLOSE_S = 4.0
SRV_HOLD_IDLE_S = 1.6
SRV_HOLD_SPEAKING_S = 5.8
SRV_EN_HOLD_IDLE_S = 1.4
SRV_EN_HOLD_SPEAKING_S = 8.0
SRV_BURST_PACE_S = 0.35
SILENCE_POLL_S = 0.3
_STRONG_SENT_END = "。！？!?"
_SOFT_EDGE = " \t\r\n.,!?;:，。！？；：、"
_CJK_PARTICLES = set("了着过的地得吗呢吧呀啊")
_ZH_LOCALES = frozenset(("cmn-Hans-CN", "yue-Hant-HK"))
_EN_LOCALES = frozenset(("en-US", "en-GB", "en-AU", "en-CA", "en-IN"))
_EN_SENT_END_RE = re.compile(r"[.?!]+[\"”’')\]]*(?=\s|$)")
#: 英文绝不可能自然收句的真悬空词（区分于口语常见合法句尾词 that/this/it/on/by/up/out/in/here/there）。
_EN_HARD_DANGLING = frozenset((
    "the", "a", "an", "of", "to", "for", "with", "from", "into", "about",
    "in", "at", "because", "although", "whereas", "whether", "if", "when", "while",
    "and", "or", "but", "nor", "than", "as", "my", "our", "your", "their",
    "his", "her", "its", "whose", "which", "who", "whom", "very", "just",
    "only", "also", "even", "still", "already", "almost", "quite",
))
_EN_FAKE_Q_TAILS = frozenset((
    "just", "are", "is", "was", "were", "do", "does", "did", "can", "could",
    "will", "would", "have", "has", "had", "the", "a", "an", "of", "to",
    "and", "or", "but", "if", "when", "which", "that", "really", "very",
))
_EN_LOWER_CONT_STARTS = frozenset((
    "decreasing", "increasing", "making", "causing", "leading", "giving", "using",
    "getting", "going", "taking", "seeing", "saying", "trying", "working",
    "ways", "which", "that", "because", "and", "but", "or", "so", "in", "on",
    "at", "for", "to", "with", "of", "from", "by", "as", "than", "perception",
))
_EN_CLAUSE_HEADS = frozenset(("whether", "if", "when", "while", "although", "though", "because", "since", "unless"))
_EN_NEW_SENT_STARTS = re.compile(
    r"^(?:This|That|These|Those|It|It's|They|They're|There|There's|We|We're|We've|"
    r"You|You're|I|I'm|He|He's|She|She's|Anyone|Everyone|Nobody|Someone|Now|But|So|"
    r"However|Therefore|What|How|Why|When|Where|Is|Are|Do|Does|Did|Can|Could|Would|Should)\b"
)
_EN_JOIN_DANGLING_VERBS = frozenset((
    "is", "are", "was", "were", "be", "been", "being", "have", "has", "had",
    "do", "does", "did", "can", "could", "will", "would", "should", "may", "might", "must",
    "think", "believe", "know", "say", "said", "mean", "see", "like", "want", "need",
))
_EN_SHORT_PREP_STARTS = frozenset(("in", "on", "at", "for", "to", "with", "from", "by", "of", "about", "into"))
_LONG_EN_SOFT_MIN_CHARS = 55
_LONG_EN_SINGLE_MIN_CHARS = 105
_LONG_EN_TRAIL_BUF = 30
_LONG_EN_UNPUNCT_TRIGGER_LEN = 240
_ZH_DANGLING_TAILS = (
    "可是", "但是", "因为", "所以", "如果", "虽然", "而且", "并且",
    "或者", "还是", "不过", "然后", "就是", "只是", "不是", "而是",
    "其实", "另外", "以及", "因此", "于是", "那么", "如果说", "就是说",
    "是因为", "也就是说", "甚至", "比如", "譬如", "对方说", "我问",
    "他说", "我说", "再来", "接着", "但是呢", "可是呢", "所以说", "就说",
)
_ZH_DANGLING_SINGLE = set("和与及或而但因把被从对之于在给向跟让使将用为连且并若虽既却")
_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_ZH_COMMA_AFTER_CJK = re.compile(r"(?<=[\u3400-\u9fff。！？；：、）)】》」』”’])\s*,\s*")
_ZH_COMMA_BEFORE_CJK = re.compile(r"(?<=[A-Za-z0-9%])\s*,\s*(?=[\u3400-\u9fff])")
_ZH_SEMI_ADJ_CJK = re.compile(r"(?<=[\u3400-\u9fff])\s*;\s*|\s*;\s*(?=[\u3400-\u9fff])")
_ZH_COLON_AFTER_CJK = re.compile(r"(?<=[\u3400-\u9fff])\s*:\s*")
_ZH_QMARK_AFTER_CJK = re.compile(r"(?<=[\u3400-\u9fff0-9%A-Za-z）)】》」』”’])\s*\?(?=\s*$|[\s\u3400-\u9fff”’」』）)])")
_ZH_EXCL_AFTER_CJK = re.compile(r"(?<=[\u3400-\u9fff0-9%A-Za-z）)】》」』”’])\s*!(?=\s*$|[\s\u3400-\u9fff”’」』）)])")
_ZH_SPACE_AFTER_FULL_PUNCT = re.compile(r"(?<=[，。！？；：、])\s+(?=[\u3400-\u9fff])")
_ZH_SENT_SPLIT_RE = re.compile(r"[^。！？!?]+[。！？!?]+[”’」』）)]*|[^。！？!?]+$")


def _is_cjk(ch: str) -> bool:
    return "\u3400" <= ch <= "\u9fff"


class _SpeechConditioner:
    """慢释放语音 AGC + 停顿期软向下扩展（仅作用于送往 chirp_3 的副本）。

    Windows WASAPI 环回受系统音量衰减影响，常见输入比满幅低 15–26 dB；
    chirp_3 的服务端 SUPERSHORT 断句器对电平敏感，低音量或带底噪时会漏掉气口、
    憋满 12–17 秒才一次吐出 3–4 句。这里把语音电平平稳拉回约 -13 dBFS，
    同时只对低于语音包络 >=12 dB 的深停顿帧做柔和向下扩展，保住气口对比度。
    """

    def __init__(self, target_rms: float = 0.22, max_gain: float = 20.0, floor_rms: float = 0.0012) -> None:
        self.target_rms = target_rms
        self.max_gain = max_gain
        self.floor_rms = floor_rms
        self.env_rms = 0.0
        self.gain = 1.0
        self.gate = 1.0

    def process(self, samples: np.ndarray) -> np.ndarray:
        if not samples.size:
            return samples
        rms = float(np.sqrt(np.mean(samples * samples)))
        if rms <= 1e-6:
            return samples
        if rms > self.floor_rms:
            if self.env_rms <= 0.0:
                self.env_rms = rms
            elif rms > self.env_rms:
                self.env_rms = 0.78 * self.env_rms + 0.22 * rms
            elif rms > self.env_rms * 0.40:
                self.env_rms = 0.96 * self.env_rms + 0.04 * rms
            else:
                self.env_rms = 0.998 * self.env_rms + 0.002 * rms
            desired = min(self.max_gain, max(1.0, self.target_rms / max(self.env_rms, self.floor_rms)))
            alpha = 0.30 if desired < self.gain else 0.16
            self.gain = (1.0 - alpha) * self.gain + alpha * desired

        if self.env_rms > self.floor_rms:
            ratio = rms / self.env_rms
            target_gate = max(0.20, (ratio / 0.25) ** 1.5) if ratio < 0.25 else 1.0
        else:
            target_gate = 1.0
        g_alpha = 0.65 if target_gate > self.gate else 0.35
        self.gate = (1.0 - g_alpha) * self.gate + g_alpha * target_gate

        out = samples * (self.gain * self.gate)
        if float(np.max(np.abs(out))) > 0.90:
            out = np.tanh(out)
        return out


def _split_zh_burst(text: str) -> list[str]:
    """当 chirp_3 单次 is_final 突发吐出 2+ 句较长文本时按强句界拆分，避免整段一次砸屏。"""
    s = (text or "").strip()
    if len(s) < 26:
        return [s] if s else []
    raw_parts = [m.group(0).strip() for m in _ZH_SENT_SPLIT_RE.finditer(s) if m.group(0).strip()]
    if len(raw_parts) < 2:
        return [s]
    merged: list[str] = []
    pending = ""
    for part in raw_parts:
        cur = _join_final(pending, part) if pending else part
        pending = ""
        clean = cur.rstrip(_SOFT_EDGE)
        core_len = sum(1 for ch in clean if _is_cjk(ch) or ch.isalnum())
        is_q = cur[-1] in "？?！!"
        if (not is_q and core_len < 6) or (is_q and core_len < 3) or cur[-1] not in _STRONG_SENT_END:
            pending = cur
        else:
            merged.append(cur)
    if pending:
        if merged:
            merged[-1] = _join_final(merged[-1], pending)
        else:
            merged.append(pending)
    return merged if len(merged) >= 2 else [s]


def _normalize_zh_punct(text: str) -> str:
    """将 chirp_3 中文输出中混杂的半角标点规范为中文标点，保留数字/小数/纯英文。"""
    s = (text or "").strip()
    if not s or not _CJK_RE.search(s):
        return s
    s = _ZH_COMMA_AFTER_CJK.sub("，", s)
    s = _ZH_COMMA_BEFORE_CJK.sub("，", s)
    s = _ZH_SEMI_ADJ_CJK.sub("；", s)
    s = _ZH_COLON_AFTER_CJK.sub("：", s)
    s = _ZH_QMARK_AFTER_CJK.sub("？", s)
    s = _ZH_EXCL_AFTER_CJK.sub("！", s)
    s = _ZH_SPACE_AFTER_FULL_PUNCT.sub("", s)
    return s.strip()


def _should_commit_zh_final(text: str, *, speech_ended: bool = False) -> bool:
    """判断 chirp_3 中文连续流的 is_final 缓冲是否应立即收口为独立一行。"""
    s = (text or "").strip()
    if not s:
        return False
    if speech_ended or len(s) >= 44:
        return True
    if s[-1] not in _STRONG_SENT_END:
        return False
    clean = s.rstrip(_SOFT_EDGE)
    if not clean:
        return False
    if clean.endswith(_ZH_DANGLING_TAILS) or clean[-1] in _ZH_DANGLING_SINGLE:
        return False
    core_len = sum(1 for ch in clean if _is_cjk(ch) or ch.isalnum())
    if s[-1] in "？?！!":
        return core_len >= 3
    return core_len >= 6


def _en_word_before_dot(text: str, dot: int) -> str:
    j = dot - 1
    while j >= 0 and (text[j].isalpha() or text[j] == "."):
        j -= 1
    return text[j + 1 : dot].lower()


def _en_skeleton(text: str) -> str:
    return "".join(ch.lower() for ch in (text or "") if ch.isalnum())


def _en_is_hard_dangling(text: str) -> bool:
    clean = (text or "").rstrip(" \t\r\n.?!,;:\"'”’)]")
    if not clean:
        return True
    m = re.search(r"([A-Za-z']+)$", clean)
    if not m:
        return False
    return m.group(1).lower() in _EN_HARD_DANGLING


def _en_ends_sentence_real(text: str) -> bool:
    s = (text or "").strip()
    if not s or not ends_with_sentence(s):
        return False
    return not _en_is_hard_dangling(s)


def _split_en_sentences(text: str) -> list[str]:
    """按真实英文句界切分（区分口语合法句尾词 that/on/by 与真悬空词/假句号/假问号）。"""
    s = (text or "").strip()
    if not s:
        return []
    out: list[str] = []
    start = 0
    for mark in _EN_SENT_END_RE.finditer(s):
        clause = s[start : mark.end()].strip()
        if not clause:
            continue
        punct = mark.group(0)
        word = _en_word_before_dot(s, mark.start())
        rest = s[mark.end() :].lstrip()
        first_next_word = re.match(r"([A-Za-z]+)", rest)
        nxt_ch = rest[0] if rest else ""
        if punct.startswith("."):
            if (
                word in ABBREV
                or (mark.start() > 0 and s[mark.start() - 1].isupper() and len(word) == 1)
                or word in _EN_HARD_DANGLING
            ):
                continue
            if nxt_ch.islower():
                nxt_w = first_next_word.group(1).lower() if first_next_word else ""
                if nxt_w in _EN_LOWER_CONT_STARTS or len(rest) < 28 or open_tail(clause):
                    continue
        elif punct[0] in "?!":
            if rest and word in _EN_FAKE_Q_TAILS:
                continue
        out.append(clause)
        start = mark.end()
    tail = s[start:].strip()
    if tail:
        out.append(tail)
    return out


def _should_commit_en_final(text: str, *, speech_ended: bool = False) -> bool:
    """判断 Google 英文连续流的 is_final 缓冲是否应立即收口为独立一行。

    对齐 caption_unit_sentences("en") == 2：攒足 2 句完整英文，或单句 >=85 字符且强句末收口，
    或在说话结束 / 极端无标点超长兜底时收口，避免跨段硬劈短语与 250+ 字符巨行。
    """
    s = (text or "").strip()
    if not s:
        return False
    if speech_ended:
        return True
    if not _en_ends_sentence_real(s):
        return len(s) >= 190
    sents = _split_en_sentences(s)
    closed = sum(1 for sent in sents if _en_ends_sentence_real(sent))
    if closed >= 2:
        return True
    return closed >= 1 and len(s) >= 85


def _split_en_burst(text: str) -> list[str]:
    """当 Google 英文单次突发多句或超长双句时按 1–2 句拆组，供 350ms 平滑递进。"""
    s = (text or "").strip()
    if not s:
        return []
    sents = _split_en_sentences(s)
    closed = sum(1 for sent in sents if _en_ends_sentence_real(sent))
    if len(sents) == 2 and closed == 2 and len(s) > 200 and all(len(x) >= 60 for x in sents):
        return sents
    if closed < 3 or len(sents) < 3:
        return [s]
    groups: list[str] = []
    buf: list[str] = []
    buf_closed = 0
    for sent in sents:
        if buf and len(" ".join(buf)) + 1 + len(sent) > 195 and len(" ".join(buf)) >= 55 and len(sent) >= 55:
            groups.append(" ".join(buf))
            buf = [sent]
            buf_closed = 1 if _en_ends_sentence_real(sent) else 0
            continue
        buf.append(sent)
        if _en_ends_sentence_real(sent):
            buf_closed += 1
        if buf_closed >= 2:
            groups.append(" ".join(buf))
            buf = []
            buf_closed = 0
    if buf:
        rem = " ".join(buf)
        if groups and len(rem) < 20 and not _en_ends_sentence_real(rem):
            groups[-1] = f"{groups[-1]} {rem}"
        else:
            groups.append(rem)
    return groups if len(groups) >= 2 else [s]


def _join_en_final(head: str, tail: str) -> str:
    """拼接英文 chirp_3 连续 is_final 片段：在去重的同时补齐前片末尾漏掉的句界标点。"""
    h = (head or "").rstrip()
    t = (tail or "").strip()
    if not h or not t:
        return _join_final(head, tail)
    if (
        h[-1].isalnum()
        and len(h) >= 24
        and _EN_NEW_SENT_STARTS.match(t)
        and not _en_is_hard_dangling(h)
    ):
        last_m = re.search(r"([A-Za-z']+)$", h)
        first_m = re.match(r"([A-Za-z]+)", h)
        last_w = last_m.group(1).lower() if last_m else ""
        first_w = first_m.group(1).lower() if first_m else ""
        if last_w and last_w not in _EN_JOIN_DANGLING_VERBS:
            if first_w in _EN_CLAUSE_HEADS and len(h) < 85 and not any(p in h for p in ".?!"):
                h = h + ","
            else:
                h = h + "."
    return _join_final(h, t)


def _find_long_en_cut_candidate(rest: str, *, min_pos: int = 0) -> tuple[int, int]:
    """为 Google long 英文连续流寻找安全软切点（2 句或单长句 + 30 字符尾缓冲，避开假句号与介词碎片）。"""
    sents = _split_en_sentences(rest)
    if not sents:
        return 0, 0
    closed = 0
    cursor = 0
    for idx, sent in enumerate(sents):
        pos_in = rest.find(sent, cursor)
        if pos_in < 0:
            break
        end_pos = pos_in + len(sent)
        cursor = end_pos
        if not _en_ends_sentence_real(sent):
            continue
        closed += 1
        piece = rest[:end_pos].strip()
        if end_pos < min_pos or piece.count('"') % 2 == 1:
            continue
        # 跳过孤立短介词片段（如 long 临时吐出的 "In Hong Kong."）作为切点结尾
        sent_words = sent.rstrip(".?!\"'”’)]").split()
        if sent_words and sent_words[0].lower() in _EN_SHORT_PREP_STARTS and len(sent_words) <= 4:
            continue
        if (closed >= 2 and len(piece) >= _LONG_EN_SOFT_MIN_CHARS) or (
            closed >= 1 and len(piece) >= _LONG_EN_SINGLE_MIN_CHARS
        ):
            return end_pos, _LONG_EN_TRAIL_BUF
    if len(rest) >= _LONG_EN_UNPUNCT_TRIGGER_LEN:
        lo = max(100, min_pos)
        hi = min(max(185, lo + 40), len(rest) - _LONG_EN_TRAIL_BUF)
        if hi > lo:
            for sep in (", ", "; ", " "):
                cut = rest.rfind(sep, lo, hi)
                if cut > 0:
                    return cut + len(sep.rstrip()), _LONG_EN_TRAIL_BUF
    return 0, 0


def _realign_en_consumed(text: str, consumed: int, anchor: str) -> int:
    """在英文连续流已软切偏移附近按小写骨架重定位，防止 long 修订早期标点/拼写导致偏移错位。"""
    if consumed <= 0 or not anchor:
        return min(max(0, consumed), len(text))
    lo = max(0, consumed - 48)
    hi = min(len(text), consumed + 32)
    win = text[lo:hi]
    sk_chars: list[str] = []
    ends: list[int] = []
    for idx, ch in enumerate(win):
        if ch.isalnum():
            sk_chars.append(ch.lower())
            ends.append(lo + idx + 1)
    sk = "".join(sk_chars)
    best_end = -1
    best_dist = 10**9
    start = 0
    while True:
        pos = sk.find(anchor, start)
        if pos < 0:
            break
        end_pos = ends[pos + len(anchor) - 1]
        while end_pos < len(text) and text[end_pos] in ".?!,;:\"'”’)] ":
            end_pos += 1
        dist = abs(end_pos - consumed)
        if dist < best_dist:
            best_dist = dist
            best_end = end_pos
        start = pos + 1
    if best_end >= 0:
        return best_end
    return min(consumed, len(text))


@dataclass
class _Turn:
    seg: int
    audio: queue.Queue = field(default_factory=queue.Queue)
    started: bool = False
    closed: bool = False
    claimed: bool = False
    finished: bool = False
    last_preview_at: float = 0.0
    delivered: bool = False
    confirmed: str = ""
    partial: str = ""
    preview_prefix: str = ""
    short_mandarin: bool = False
    last_offset: float = 0.0
    fed_samples: int = 0
    incomplete: bool = False
    pcm: bytearray | None = field(default=None, repr=False)

    def text(self) -> str:
        return _join(_join(self.confirmed, self.preview_prefix), self.partial)


def _join(head: str, tail: str) -> str:
    # Google V2 results describe consecutive audio. Repeated spoken words count.
    if not head or not tail or tail[0] in ".,!?;:，。！？；：、":
        return head + tail
    return join_text([head, tail])


def _join_final(head: str, tail: str) -> str:
    """拼接 chirp_3 连续 is_final 片段，保守消除跨片边界叠字/叠词。"""
    h = (head or "").rstrip()
    t = (tail or "").strip()
    if not h:
        return t
    if not t:
        return head
    if h[-1] in _STRONG_SENT_END:
        return _join(h, t)
    h_core = h.rstrip(_SOFT_EDGE)
    t_core = t.lstrip(_SOFT_EDGE)
    if not h_core or not t_core:
        return _join(h, t)

    if _is_cjk(h_core[-1]) and _is_cjk(t_core[0]):
        max_k = min(len(h_core), len(t_core), 8)
        for k in range(max_k, 0, -1):
            if not h_core.endswith(t_core[:k]):
                continue
            ov = t_core[:k]
            if not any(_is_cjk(c) for c in ov) or k == len(t_core):
                continue
            if k >= 2:
                return h_core + t_core[k:]
            if len(t_core) >= 2 and _is_cjk(t_core[1]):
                from .zh_boundary import word_boundaries

                bh = word_boundaries(h_core)
                bt = word_boundaries(t_core)
                bm = word_boundaries(h_core + t_core[1:])
                if bh is not None and bt is not None and bm is not None:
                    len_h = len(h_core)
                    keep_head_word = len_h in bm
                    if keep_head_word and (1 in bt or t_core[1] in _CJK_PARTICLES):
                        return h_core + t_core[1:]
                    if (len_h - 1) in bh and not keep_head_word:
                        return h_core + t_core[1:]
                elif t_core[1] in _CJK_PARTICLES:
                    return h_core + t_core[1:]
            break

    if h_core[-1].isascii() and t_core[0].isascii():
        h_words = h_core.split()
        t_words = t_core.split()
        for w in range(min(len(h_words), len(t_words), 6), 1, -1):
            if [x.lower() for x in h_words[-w:]] == [x.lower() for x in t_words[:w]]:
                rest = " ".join(t_words[w:])
                return f"{h_core} {rest}" if rest else h_core

    return _join(h, t)


def _fills_short_gap(prior: str, candidate: str) -> bool:
    words = "".join(ch for ch in candidate if ch.isalnum())
    if len(words) < len(prior) + max(4, len(prior) // 5):
        return False
    if not prior:
        return True
    matches = SequenceMatcher(None, prior, words, autojunk=False).get_matching_blocks()
    return max(m.size for m in matches) >= min(3, len(prior)) and sum(m.size for m in matches) >= 0.68 * len(prior)


class GoogleGrpcAsr:
    name = "google"
    preferred_max_segment_s = 30.0
    server_turn_grace_s = 2.5

    def _is_zh_chirp3(self) -> bool:
        cfg = getattr(self, "cfg", None)
        if cfg is None or getattr(cfg, "model", "") != "chirp_3":
            return False
        lang = (getattr(cfg, "language", "") or "zh").strip()
        return LOCALE.get(lang, lang) in _ZH_LOCALES

    def _is_en_chirp3(self) -> bool:
        cfg = getattr(self, "cfg", None)
        if cfg is None or getattr(cfg, "model", "") != "chirp_3":
            return False
        lang = (getattr(cfg, "language", "") or "").strip()
        loc = LOCALE.get(lang, lang)
        return loc in _EN_LOCALES or loc.lower().startswith("en-")

    def _is_en_long(self) -> bool:
        cfg = getattr(self, "cfg", None)
        if cfg is None or getattr(cfg, "model", "") != "long":
            return False
        lang = (getattr(cfg, "language", "") or "").strip()
        loc = LOCALE.get(lang, lang)
        return loc in _EN_LOCALES or loc.lower().startswith("en-")

    def _is_continuous_chirp3(self) -> bool:
        return self._is_zh_chirp3() or self._is_en_chirp3()

    def _is_continuous_stream(self) -> bool:
        return self._is_zh_chirp3() or self._is_en_chirp3() or self._is_en_long()

    @property
    def uses_server_turns(self) -> bool:
        return self._is_continuous_stream()

    @property
    def keep_server_turn_open(self) -> bool:
        return self._is_continuous_stream()

    @property
    def independent_segments(self) -> bool:
        return not self._is_continuous_stream()

    def __init__(self, asr: AsrConfig, cfg: GoogleConfig, on_error=None) -> None:
        if not (cfg.service_account_file or cfg.access_token):
            raise RuntimeError(
                "Google v2 流式需要凭证：服务账号 JSON 路径，或一个 access token。\n"
                "服务账号：GCP → IAM 与管理 → 服务账号 → 密钥 → 添加密钥（JSON）。"
            )
        try:
            from google.cloud import speech_v2
        except ImportError as e:  # pragma: no cover
            raise RuntimeError(
                "缺少依赖：pip install google-cloud-speech\n"
                f"（{type(e).__name__}: {e}）"
            ) from e

        self.asr = asr
        self.cfg = cfg
        self.on_error = on_error or (lambda m: None)
        self._s2 = speech_v2
        self._project = self._resolve_project()
        self._location = (cfg.area or "us").strip()
        self._recognizer = (
            f"projects/{self._project}/locations/{self._location}/recognizers/_"
        )
        self._creds = None
        self._client = self._make_client()

        self._init_turns()
        # chirp_3 中/英与 long 英文走单流连续回合制；其余模型（中文 long / short / 其他语种）按独立音频段跑并发池。
        if self._is_continuous_stream():
            self._threads = []
        else:
            self._threads = [threading.Thread(target=self._run, name=f"g-v2-{i}", daemon=True)
                             for i in range(4)]
            for worker in self._threads:
                worker.start()

    def _new_turn(self, seg: int) -> _Turn:
        lang = LOCALE.get(self.cfg.language, self.cfg.language)
        short_mandarin = self.cfg.model == "short" and lang == "cmn-Hans-CN"
        return _Turn(seg, short_mandarin=short_mandarin, pcm=bytearray() if short_mandarin else None)

    def _init_turns(self) -> None:
        self._turn = self._new_turn(0)
        self._jobs = queue.Queue()
        self._slots = threading.BoundedSemaphore(600)
        self._dropped = 0
        self._lock = threading.Lock()
        self._sink = None
        self._pending_sink = None
        self._pending_finals: set[int] = set()
        self._extra_audio_s = 0.0
        self._recheck_slot = threading.Lock()
        self._alive = True
        self._decode_ms = 0.0
        self._last_partial_t = 0.0
        self._warmup_lock = threading.Lock()
        self._warm_started = False
        # chirp_3 中文单流连续回合制状态
        self._srv_audio: queue.Queue | None = None
        self._srv_workers: list[threading.Thread] = []
        self._srv_confirmed: str = ""
        self._srv_partial: str = ""
        self._srv_ready: deque[str] = deque()
        self._srv_burst_pace_until: float = 0.0
        self._srv_awaiting: deque[tuple[int, float]] = deque(maxlen=16)
        self._srv_speech_ended: bool = False
        self._srv_last_voice_t: float = 0.0
        self._srv_last_final_t: float = 0.0
        self._srv_stream_started_t: float = 0.0
        self._srv_active_seg: int = 0
        self._srv_fed_samples: int = 0
        self._srv_last_offset: float = 0.0
        self._srv_unfinalized_voice: bool = False
        self._srv_in_flight: bool = False
        # long 英文单流安全软切状态（复用无回退显示锁）
        self._srv_long_consumed: int = 0
        self._srv_long_anchor: str = ""
        self._srv_long_prev_rest: str = ""
        self._srv_long_shown: str = ""
        self._srv_turn_held: bool = False
        if not hasattr(self, "_creds"):
            self._creds = None

    # ------------------------------------------------------------------ 装配
    def _resolve_project(self) -> str:
        """项目 ID 决定 recognizer 路径，三个来源依次尝试。"""
        if (self.cfg.project or "").strip():
            return self.cfg.project.strip()
        path = (self.cfg.service_account_file or "").strip()
        if path and os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    pid = json.load(f).get("project_id")
                if pid:
                    return str(pid)
            except Exception:
                pass
        raise RuntimeError(
            "拼不出 recognizer 路径，缺项目 ID。\n"
            "服务账号 JSON 里没有 project_id 时，请在设置里填「Google 项目 ID」。"
        )

    def _make_client(self):
        s2 = self._s2
        opts = None
        if self._location and self._location != "global":
            from google.api_core.client_options import ClientOptions

            opts = ClientOptions(api_endpoint=f"{self._location}-speech.googleapis.com")

        creds = None
        if self.cfg.service_account_file:
            from google.auth import load_credentials_from_file

            creds, _ = load_credentials_from_file(
                self.cfg.service_account_file.strip(),
                scopes=["https://www.googleapis.com/auth/cloud-platform"],
            )
        if creds is None:
            from google.oauth2.credentials import Credentials

            creds = Credentials(self.cfg.access_token.strip())
        self._creds = creds
        host = host_of(self._location)
        proxy_options = grpc_proxy_options(host)
        if proxy_options:
            from google.cloud.speech_v2.services.speech.transports import SpeechGrpcTransport

            def create_channel(*args, options, **kwargs):
                return SpeechGrpcTransport.create_channel(
                    *args, options=[*options, *proxy_options], **kwargs
                )

            transport = SpeechGrpcTransport(host=host, credentials=creds, channel=create_channel)
            return s2.SpeechClient(transport=transport)
        return s2.SpeechClient(credentials=creds, client_options=opts)

    def _streaming_config(self):
        s2 = self._s2
        lang = (self.cfg.language or "zh").strip()
        conf = s2.RecognitionConfig(
            explicit_decoding_config=s2.ExplicitDecodingConfig(
                encoding=s2.ExplicitDecodingConfig.AudioEncoding.LINEAR16,
                sample_rate_hertz=16000,
                audio_channel_count=1,
            ),
            language_codes=[LOCALE.get(lang, lang)],
            model=self.cfg.model or "chirp_3",
            features=s2.RecognitionFeatures(enable_automatic_punctuation=True),
        )
        s2 = self._s2
        features = s2.StreamingRecognitionFeatures(interim_results=True)
        if not self._turn.short_mandarin:
            try:
                sensitivity = (
                    s2.StreamingRecognitionFeatures.EndpointingSensitivity.ENDPOINTING_SENSITIVITY_SUPERSHORT
                    if self.cfg.model == "chirp_3"
                    else s2.StreamingRecognitionFeatures.EndpointingSensitivity.ENDPOINTING_SENSITIVITY_SHORT
                )
                features.endpointing_sensitivity = sensitivity
            except AttributeError:
                pass  # 较早的 SDK 没有这个选项。
        return s2.StreamingRecognitionConfig(config=conf, streaming_features=features)

    def _requests(self, turn: _Turn, deadline: float):
        s2 = self._s2
        yield s2.StreamingRecognizeRequest(
            recognizer=self._recognizer, streaming_config=self._streaming_config(),
        )
        while self._alive and time.perf_counter() < deadline:
            try:
                chunk = turn.audio.get(timeout=SILENCE_POLL_S)
            except queue.Empty:
                if turn.closed:
                    return
                continue
            if chunk is None:
                return
            self._slots.release()
            pieces = [chunk]
            ended = False
            while len(pieces) < 5:
                try:
                    extra = turn.audio.get_nowait()
                except queue.Empty:
                    break
                if extra is None:
                    ended = True
                    break
                self._slots.release()
                pieces.append(extra)
            samples = np.concatenate(pieces) if len(pieces) > 1 else chunk
            pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
            # Keep individual requests below the Speech V2 audio message limit.
            for i in range(0, len(pcm), 16000):
                yield s2.StreamingRecognizeRequest(audio=pcm[i:i + 16000])
            if ended:
                return

    def _run(self) -> None:
        while (turn := self._jobs.get()) is not None:
            try:
                from google.api_core.exceptions import (
                    Aborted, Cancelled, DeadlineExceeded, ServiceUnavailable,
                )

                retries = 0
                while self._alive:
                    deadline = time.perf_counter() + STREAM_ROTATE_S
                    try:
                        responses = self._client.streaming_recognize(requests=self._requests(turn, deadline))
                        for resp in responses:
                            self._consume(resp, turn)
                            if resp.results:
                                retries = 0
                    except (Aborted, Cancelled, DeadlineExceeded, ServiceUnavailable):
                        if not self._alive or retries >= 1:
                            raise
                        retries += 1
                        self.on_error(f"Google 第 {turn.seg} 段连接中断，继续识别剩余音频")
                    if turn.closed and turn.audio.empty():
                        break
                    with self._lock:
                        turn.confirmed = turn.text()
                        turn.partial = turn.preview_prefix = ""
                        turn.last_offset = 0.0
                        turn.fed_samples = 0
                    # The provider can end a short utterance before the local pause.
                    # Subsequent frames from this turn continue on a new stream.
                if (self._alive and turn.incomplete and turn.pcm and turn.closed
                        and self._recheck_slot.acquire(blocking=False)):
                    try:
                        self._recover_short_turn(turn)
                    finally:
                        self._recheck_slot.release()
            except Exception as exc:
                if self._alive:
                    self.on_error(f"Google v2 流式中断：{type(exc).__name__}: {str(exc)[:180]}")
            finally:
                with self._lock:
                    turn.closed = turn.finished = True
                    while True:
                        try:
                            unused = turn.audio.get_nowait()
                        except queue.Empty:
                            break
                        if unused is not None:
                            self._slots.release()
                    turn.pcm = None
                self._deliver(turn)

    def _recover_short_turn(self, turn: _Turn) -> None:
        """Recover a sparse Mandarin Short turn on its original row, off the audio thread."""
        duration = len(turn.pcm) / 32000
        before = turn.text()
        prior = "".join(ch for ch in before if ch.isalnum())
        if duration < 4 or len(prior) > 4.5 * duration:
            return
        ffmpeg = _ffmpeg_exe()
        if not ffmpeg:
            return
        pcm = np.frombuffer(turn.pcm, dtype="<i2")
        clips = [pcm]
        if duration > 14:
            # At most two requests, divided at the quietest 120 ms near the midpoint.
            middle = len(pcm) // 2
            split = min(range(middle - 24000, middle + 24000, 320),
                        key=lambda i: np.mean(np.abs(pcm[i:i+1920].astype(np.int32)))) + 960
            clips = [pcm[:split], pcm[split:]]
        config = self._streaming_config().config

        def recognize_clip(clip):
            cmd = [ffmpeg, "-nostdin", "-loglevel", "error", "-f", "s16le", "-ar", "16000",
                   "-ac", "1", "-i", "pipe:0", "-af", "atempo=0.64", "-f", "s16le", "pipe:1"]
            slowed = subprocess.run(cmd, input=clip.tobytes(), capture_output=True, check=True,
                                    timeout=3, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            content = bytes(4800) + slowed.stdout + bytes(19200)
            with self._lock:
                if not self._alive:
                    return ""
                self._extra_audio_s += len(content) / 32000
            response = self._client.recognize(recognizer=self._recognizer, config=config,
                                              content=content, timeout=9, retry=None)
            return join_text([r.alternatives[0].transcript.strip() for r in response.results if r.alternatives])

        try:
            if len(clips) == 1:
                pieces = [recognize_clip(pcm)]
            else:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    pieces = list(pool.map(recognize_clip, clips))
            if not all(pieces):
                return
        except Exception as exc:
            self.on_error(f"Google Short 慢速复核未完成，保留实时识别：{type(exc).__name__}")
            return
        candidate = join_text(pieces)
        if _fills_short_gap(prior, candidate):
            with self._lock:
                turn.confirmed = candidate
                turn.partial = turn.preview_prefix = ""

    def _deliver(self, turn: _Turn) -> None:
        with self._lock:
            if not (turn.finished and turn.claimed and turn.closed) or turn.delivered:
                return
            turn.delivered = True
            text = turn.text()
        try:
            if self._sink and text:
                self._sink(turn.seg, text, "")
        except Exception as exc:
            self.on_error(f"Google 定稿交付失败：{type(exc).__name__}")
        finally:
            with self._lock:
                self._pending_finals.discard(turn.seg)

    def pending_final_ids(self) -> set[int]:
        with self._lock:
            if self._is_continuous_stream():
                self._srv_sync_awaiting_locked()
                return {sid for sid, _ in self._srv_awaiting}
            return self._pending_finals.copy()

    def take_extra_audio_seconds(self) -> float:
        with self._lock:
            seconds = self._extra_audio_s
            self._extra_audio_s = 0.0
            return seconds

    def bind_pending_sink(self, cb) -> None:
        self._pending_sink = cb

    def _consume(self, resp, turn: _Turn | None = None) -> None:
        if not resp.results:
            return
        with self._lock:
            if turn is None:
                turn = self._turn
            partial = ""
            offset = turn.last_offset
            for result in resp.results:
                end = getattr(result, "result_end_offset", None)
                if end is not None:
                    offset = end.total_seconds()
                text = result.alternatives[0].transcript.strip() if result.alternatives else ""
                if not text:
                    if result.is_final and turn.short_mandarin:
                        turn.incomplete = True
                    continue
                if result.is_final:
                    turn.confirmed = (
                        _join_final(turn.confirmed, text)
                        if self.cfg.model == "chirp_3"
                        else _join(turn.confirmed, text)
                    )
                    turn.partial = turn.preview_prefix = ""
                else:
                    partial = _join(partial, text)
            # Short sometimes starts a new hypothesis after an untranscribed audio gap.
            # Keep the older words provisional so a full final can still replace them once.
            if (turn.short_mandarin and partial and turn.partial and offset - turn.last_offset >= 0.7
                    and len(partial) <= 3 and not turn.partial.startswith(partial.rstrip("。！？,.!?"))
                    and len(turn.partial) >= 3):
                turn.preview_prefix = _join(turn.preview_prefix, turn.partial)
                turn.incomplete = True
            turn.last_offset = offset
            if not (turn.partial and turn.partial.startswith(partial)):
                turn.partial = partial
            now = time.perf_counter()
            if self._last_partial_t:
                self._decode_ms = (now - self._last_partial_t) * 1000
            self._last_partial_t = now
            pending = (
                turn.claimed
                and self._pending_sink
                and (not turn.closed or bool(turn.partial))
                and now - turn.last_preview_at >= 0.15
            )
            if pending:
                turn.last_preview_at = now
                preview = turn.text()
        if pending and preview:
            self._pending_sink(turn.seg, preview)

    # ------------------------------------------------- chirp_3 / long 英文单流连续回合制
    def is_turn_held(self) -> bool:
        """当前行正停在安全软切候选点等待尾缓冲（供引擎跳过 stable_prefix 截尾提前完成整句译文）。"""
        with self._lock:
            return self._srv_turn_held

    def _srv_long_open_rest_locked(self) -> str:
        full = (
            _join(self._srv_confirmed, self._srv_partial)
            if self._srv_confirmed and self._srv_partial
            else (self._srv_confirmed or self._srv_partial)
        )
        if not full:
            return ""
        if self._srv_long_consumed > 0:
            self._srv_long_consumed = _realign_en_consumed(
                full, self._srv_long_consumed, self._srv_long_anchor
            )
        return full[self._srv_long_consumed :].lstrip()

    def _srv_soft_cut_long_en_locked(self, deliveries: list[tuple[int, str]] | None = None) -> bool:
        """Google long 英文连续流安全软切：满 2 句且双包稳定 + 30 字符尾缓冲后提前成行。"""
        cut_any = False
        full = (
            _join(self._srv_confirmed, self._srv_partial)
            if self._srv_confirmed and self._srv_partial
            else (self._srv_confirmed or self._srv_partial)
        )
        if not full:
            return False
        if self._srv_long_consumed > 0:
            self._srv_long_consumed = _realign_en_consumed(
                full, self._srv_long_consumed, self._srv_long_anchor
            )
        rest = full[self._srv_long_consumed :].lstrip()
        self._srv_long_consumed = len(full) - len(rest)
        prev_rest = self._srv_long_prev_rest
        while rest:
            min_pos = (
                0
                if len(rest) >= _LONG_EN_UNPUNCT_TRIGGER_LEN
                else max(0, len(self._srv_long_shown) - 4)
            )
            cut_pos, buf_need = _find_long_en_cut_candidate(rest, min_pos=min_pos)
            if not cut_pos or len(rest) - cut_pos < buf_need:
                break
            piece = rest[:cut_pos].strip()
            if not piece:
                break
            piece_sk = _en_skeleton(piece)
            prev_sk = _en_skeleton(prev_rest)
            if not piece_sk or not prev_sk.startswith(piece_sk):
                break
            # 非超长兜底时，要求前包在同一边界同样已带句末标点（拦截 1 秒后自纠的临时假句号）
            if len(rest) < _LONG_EN_UNPUNCT_TRIGGER_LEN:
                prev_head = prev_rest[: min(len(prev_rest), cut_pos + 3)].strip()
                if not any(ch in prev_head[-4:] for ch in ".?!"):
                    break
            self._srv_commit_locked(piece, deliveries)
            self._srv_long_anchor = piece_sk[-16:]
            cut_any = True
            self._srv_long_consumed += cut_pos
            rest = full[self._srv_long_consumed :].lstrip()
            self._srv_long_consumed = len(full) - len(rest)
            prev_rest = prev_rest[cut_pos:].lstrip() if len(prev_rest) >= cut_pos else ""
            self._srv_long_shown = ""
            self._srv_turn_held = False
        self._srv_long_prev_rest = rest
        return cut_any

    def _srv_current_text_locked(self) -> str:
        if self._srv_ready:
            self._srv_turn_held = False
            if not self._srv_speech_ended and time.perf_counter() < self._srv_burst_pace_until:
                return ""
            return self._srv_ready[0]
        if self._is_en_long():
            rest = self._srv_long_open_rest_locked()
            if not rest:
                self._srv_turn_held = False
                return ""
            min_pos = max(0, len(self._srv_long_shown) - 4)
            cand_pos, _ = _find_long_en_cut_candidate(rest, min_pos=min_pos)
            if cand_pos and cand_pos < len(rest):
                held = rest[:cand_pos].strip()
                if not self._srv_long_shown or len(held) >= len(self._srv_long_shown):
                    self._srv_long_shown = held
                    self._srv_turn_held = True
                    return held
            self._srv_long_shown = rest
            self._srv_turn_held = False
            return rest
        if self._srv_confirmed and self._srv_partial:
            return _join_final(self._srv_confirmed, self._srv_partial)
        return self._srv_confirmed or self._srv_partial

    def _srv_sync_awaiting_locked(self, now: float | None = None) -> None:
        if not self._srv_awaiting:
            return
        cur = time.perf_counter() if now is None else now
        ttl = self.server_turn_grace_s + 2.0
        while self._srv_awaiting and (cur - self._srv_awaiting[0][1]) > ttl:
            self._srv_awaiting.popleft()

    def _srv_normalize(self, raw: str) -> str:
        return _normalize_zh_punct(raw) if self._is_zh_chirp3() else (raw or "").strip()

    def _srv_should_commit(self, text: str, *, speech_ended: bool = False) -> bool:
        if self._is_zh_chirp3():
            return _should_commit_zh_final(text, speech_ended=speech_ended)
        return _should_commit_en_final(text, speech_ended=speech_ended)

    def _srv_split_burst(self, text: str) -> list[str]:
        if self._is_zh_chirp3():
            return _split_zh_burst(text)
        return _split_en_burst(text)

    def _srv_commit_locked(self, text: str, deliveries: list[tuple[int, str]] | None = None) -> None:
        t = self._srv_normalize(text)
        if not t:
            return
        self._srv_sync_awaiting_locked()
        pieces = self._srv_split_burst(t)
        if len(pieces) == 1:
            if self._srv_awaiting and deliveries is not None:
                sid, _ = self._srv_awaiting.popleft()
                deliveries.append((sid, pieces[0]))
            else:
                self._srv_ready.append(pieces[0])
            return
        for idx, piece in enumerate(pieces):
            if idx == 0 and self._srv_awaiting and deliveries is not None:
                sid, _ = self._srv_awaiting.popleft()
                deliveries.append((sid, piece))
            else:
                self._srv_ready.append(piece)

    def _srv_deliver(self, deliveries: list[tuple[int, str]]) -> None:
        sink = self._sink
        if not sink:
            return
        for sid, text in deliveries:
            try:
                sink(sid, text, "")
            except Exception as exc:
                self.on_error(f"Google 定稿交付失败：{type(exc).__name__}")

    def _srv_requests(self, q: queue.Queue, deadline: float):
        s2 = self._s2
        yield s2.StreamingRecognizeRequest(
            recognizer=self._recognizer, streaming_config=self._streaming_config(),
        )
        sent_audio = False
        cond = _SpeechConditioner() if self._is_continuous_chirp3() else None
        while self._alive and time.perf_counter() < deadline:
            try:
                chunk = q.get(timeout=SILENCE_POLL_S)
            except queue.Empty:
                should_close = False
                with self._lock:
                    if (
                        sent_audio
                        and self._srv_last_voice_t
                        and time.perf_counter() - self._srv_last_voice_t >= SRV_IDLE_CLOSE_S
                        and not self._srv_partial
                    ):
                        if self._srv_audio is q:
                            self._srv_audio = None
                        should_close = True
                if should_close:
                    yield s2.StreamingRecognizeRequest(audio=bytes(9600))
                    return
                continue
            if chunk is None:
                if sent_audio:
                    yield s2.StreamingRecognizeRequest(audio=bytes(6400))
                return
            self._slots.release()
            pieces = [cond.process(chunk) if cond is not None else chunk]
            ended = False
            while len(pieces) < 5:
                try:
                    extra = q.get_nowait()
                except queue.Empty:
                    break
                if extra is None:
                    ended = True
                    break
                self._slots.release()
                pieces.append(cond.process(extra) if cond is not None else extra)
            samples = np.concatenate(pieces) if len(pieces) > 1 else pieces[0]
            pcm = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
            sent_audio = True
            for i in range(0, len(pcm), 16000):
                yield s2.StreamingRecognizeRequest(audio=pcm[i:i + 16000])
            if ended:
                yield s2.StreamingRecognizeRequest(audio=bytes(6400))
                return

    def _consume_continuous(self, resp) -> None:
        if not resp.results:
            return
        deliveries: list[tuple[int, str]] = []
        with self._lock:
            partial = ""
            offset = self._srv_last_offset
            got_final = False
            for result in resp.results:
                end = getattr(result, "result_end_offset", None)
                if end is not None:
                    offset = end.total_seconds()
                raw = result.alternatives[0].transcript.strip() if result.alternatives else ""
                if not raw:
                    continue
                text = self._srv_normalize(raw)
                if result.is_final:
                    got_final = True
                    if self._is_en_long():
                        combined = _join(self._srv_confirmed, text)
                        if self._srv_long_consumed > 0:
                            self._srv_long_consumed = _realign_en_consumed(
                                combined, self._srv_long_consumed, self._srv_long_anchor
                            )
                        tail = combined[self._srv_long_consumed :].strip()
                        self._srv_long_consumed = 0
                        self._srv_long_anchor = ""
                        self._srv_long_prev_rest = ""
                        self._srv_long_shown = ""
                        self._srv_turn_held = False
                        self._srv_confirmed = tail
                        self._srv_partial = ""
                        self._srv_last_final_t = time.perf_counter()
                        if self._srv_confirmed and self._srv_should_commit(
                            self._srv_confirmed, speech_ended=self._srv_speech_ended
                        ):
                            committed, self._srv_confirmed = self._srv_confirmed, ""
                            self._srv_commit_locked(committed, deliveries)
                    else:
                        joiner = _join_en_final if self._is_en_chirp3() else _join_final
                        self._srv_confirmed = joiner(self._srv_confirmed, text)
                        self._srv_partial = ""
                        self._srv_last_final_t = time.perf_counter()
                        if self._srv_should_commit(self._srv_confirmed, speech_ended=self._srv_speech_ended):
                            committed, self._srv_confirmed = self._srv_confirmed, ""
                            self._srv_commit_locked(committed, deliveries)
                else:
                    partial = _join(partial, text)
            self._srv_last_offset = offset
            if partial:
                self._srv_partial = partial
                if self._is_en_long():
                    self._srv_soft_cut_long_en_locked(deliveries)
            if got_final:
                tail_s = (self._srv_fed_samples / 16000.0) - self._srv_last_offset
                if tail_s <= 0.45 and not self._srv_partial:
                    self._srv_unfinalized_voice = False
            now = time.perf_counter()
            if self._last_partial_t:
                self._decode_ms = (now - self._last_partial_t) * 1000
            self._last_partial_t = now
        if deliveries:
            self._srv_deliver(deliveries)

    def _run_continuous(self, q: queue.Queue) -> None:
        deliveries: list[tuple[int, str]] = []
        try:
            from google.api_core.exceptions import (
                Aborted, Cancelled, DeadlineExceeded, ServiceUnavailable,
            )

            deadline = time.perf_counter() + STREAM_ROTATE_S
            try:
                responses = self._client.streaming_recognize(requests=self._srv_requests(q, deadline))
                for resp in responses:
                    self._consume_continuous(resp)
            except (Aborted, Cancelled, DeadlineExceeded, ServiceUnavailable):
                if self._alive:
                    self.on_error("Google 连续识别连接中断，正在自动重连")
        except Exception as exc:
            if self._alive:
                self.on_error(f"Google v2 流式中断：{type(exc).__name__}: {str(exc)[:180]}")
        finally:
            while True:
                try:
                    unused = q.get_nowait()
                except queue.Empty:
                    break
                if unused is not None:
                    self._slots.release()
            with self._lock:
                if self._srv_audio is q:
                    self._srv_audio = None
                if self._is_en_long():
                    leftover = self._srv_long_open_rest_locked().strip()
                    self._srv_long_consumed = 0
                    self._srv_long_anchor = ""
                    self._srv_long_prev_rest = ""
                    self._srv_long_shown = ""
                    self._srv_turn_held = False
                else:
                    leftover = (
                        _join_final(self._srv_confirmed, self._srv_partial)
                        if self._srv_confirmed and self._srv_partial
                        else (self._srv_confirmed or self._srv_partial)
                    )
                self._srv_confirmed = ""
                self._srv_partial = ""
                if leftover:
                    self._srv_commit_locked(leftover, deliveries)
                while self._srv_ready and self._srv_awaiting:
                    self._srv_sync_awaiting_locked()
                    if not self._srv_awaiting:
                        break
                    sid, _ = self._srv_awaiting.popleft()
                    deliveries.append((sid, self._srv_ready.popleft()))
                self._srv_unfinalized_voice = False
                if self._srv_audio is None:
                    self._srv_in_flight = False
            if deliveries:
                self._srv_deliver(deliveries)

    def take_sentence_flag(self) -> bool:
        if not self._is_continuous_stream():
            return False
        with self._lock:
            now = time.perf_counter()
            if self._srv_confirmed and not self._srv_partial:
                tail_s = (self._srv_fed_samples / 16000.0) - self._srv_last_offset
                quiet_for = (now - self._srv_last_voice_t) if self._srv_last_voice_t else 0.0
                held_for = (now - self._srv_last_final_t) if self._srv_last_final_t else 0.0
                idle_s = SRV_HOLD_IDLE_S if self._is_zh_chirp3() else SRV_EN_HOLD_IDLE_S
                speaking_s = SRV_HOLD_SPEAKING_S if self._is_zh_chirp3() else SRV_EN_HOLD_SPEAKING_S
                if (
                    (self._srv_speech_ended and (tail_s <= 0.95 or held_for >= 0.9))
                    or (quiet_for >= idle_s and held_for >= idle_s)
                    or held_for >= speaking_s
                ):
                    if not self._is_zh_chirp3() and not self._srv_speech_ended and not _en_ends_sentence_real(self._srv_confirmed):
                        # 活跃讲话超时兜底时若有已闭合前句 + 尾部半句，只收口已闭合部分，避免硬劈英文短语。
                        cut = punct_end_index(self._srv_confirmed)
                        head = self._srv_confirmed[:cut].strip() if cut > 0 else ""
                        rest = self._srv_confirmed[cut:].strip() if cut > 0 else ""
                        if head and rest and _en_ends_sentence_real(head):
                            self._srv_confirmed = rest
                            self._srv_last_final_t = now
                            self._srv_commit_locked(head)
                        else:
                            committed, self._srv_confirmed = self._srv_confirmed, ""
                            self._srv_commit_locked(committed)
                    else:
                        committed, self._srv_confirmed = self._srv_confirmed, ""
                        self._srv_commit_locked(committed)
            if not self._srv_ready:
                return False
            # 多句突发拆分后的后续句按 350ms 平滑递进，避免同帧连续砸出 3–4 句；
            # 停顿/停机期间不节流，立刻排空。
            if not self._srv_speech_ended and now < self._srv_burst_pace_until:
                return False
            return True

    def notify_speech_end(self) -> None:
        if not self._is_continuous_stream():
            return
        with self._lock:
            self._srv_speech_ended = True
            self._srv_burst_pace_until = 0.0
            if self._srv_confirmed and not self._srv_partial:
                tail_s = (self._srv_fed_samples / 16000.0) - self._srv_last_offset
                if tail_s <= 0.95:
                    committed, self._srv_confirmed = self._srv_confirmed, ""
                    self._srv_commit_locked(committed)

    def bind_final_sink(self, cb) -> None:
        self._sink = cb

    def _end_locked(self) -> None:
        if not self._turn.closed:
            self._turn.closed = True
            if self._turn.started:
                self._turn.audio.put_nowait(None)

    def set_segment(self, seg_id: int) -> None:
        with self._lock:
            if self._is_continuous_stream():
                self._srv_active_seg = int(seg_id)
                self._srv_sync_awaiting_locked()
                return
            self._end_locked()
            self._turn = self._new_turn(seg_id)

    def is_turn_confirmed(self, seg_id: int) -> bool:
        """当前段的可见文本是否已全部由云端 is_final 确认（无未定稿 partial）。"""
        with self._lock:
            if self._is_continuous_stream():
                return bool(self._srv_ready) or (bool(self._srv_confirmed) and not self._srv_partial)
            return (
                self.cfg.model == "chirp_3"
                and self._turn.seg == seg_id
                and not self._turn.partial
                and bool(self._turn.confirmed)
            )

    def take_final(self, seg_id: int) -> tuple[str, str] | None:
        with self._lock:
            if self._is_continuous_stream():
                now = time.perf_counter()
                self._srv_sync_awaiting_locked(now)
                if self._srv_ready:
                    text = self._srv_ready.popleft()
                    if self._srv_ready and not self._srv_speech_ended:
                        self._srv_burst_pace_until = now + SRV_BURST_PACE_S
                    else:
                        self._srv_burst_pace_until = 0.0
                    return (text, "")
                if self._srv_confirmed and not self._srv_partial:
                    text, self._srv_confirmed = self._srv_confirmed, ""
                    return (text, "")
                if self._is_en_long() and self._srv_speech_ended:
                    tail = self._srv_long_open_rest_locked().strip()
                    if tail:
                        full = (
                            _join(self._srv_confirmed, self._srv_partial)
                            if self._srv_confirmed and self._srv_partial
                            else (self._srv_confirmed or self._srv_partial)
                        )
                        self._srv_long_consumed = len(full)
                        self._srv_long_anchor = _en_skeleton(tail)[-16:]
                        self._srv_long_prev_rest = ""
                        self._srv_long_shown = ""
                        self._srv_turn_held = False
                        return (tail, "")
                if self._srv_partial or (self._srv_unfinalized_voice and (self._srv_in_flight or self._srv_audio is not None)):
                    sid = int(seg_id)
                    if all(existing != sid for existing, _ in self._srv_awaiting):
                        self._srv_awaiting.append((sid, now))
                return None
            if self._turn.seg != seg_id:
                return None
            self._turn.claimed = True
            if self._turn.started and not self._turn.finished:
                self._pending_finals.add(seg_id)
            if (self._turn.partial or self._turn.incomplete) and not self._turn.closed:
                return None  # 仍是草稿，由引擎占位，云端确认后才交给整句翻译。
            if self.cfg.model == "chirp_3" and self._turn.started and not self._turn.finished and not self._turn.closed:
                tail_pending_s = (self._turn.fed_samples / 16000.0) - self._turn.last_offset
                confirmed = self._turn.confirmed.rstrip()
                ended_punct = bool(confirmed) and confirmed[-1] in "。！？!?."
                if not ended_punct or tail_pending_s > 0.85:
                    return None
            text = self._turn.text()
            return (text, "") if text else None

    def end_segment(self, seg_id: int) -> None:
        if self._is_continuous_stream():
            return  # 连续流保持长连，切行时不关 gRPC 流。
        # Engine has registered its late-final sink entry before closing the upload.
        with self._lock:
            if self._turn.seg != seg_id:
                return
            turn = self._turn
            self._end_locked()
        self._deliver(turn)

    def reset(self) -> None:
        with self._lock:
            if self._is_continuous_stream():
                return  # 下一句音频与文本可能已在连续流上，不能重置。
            if not self._turn.claimed and (self._turn.started or self._turn.text()):
                self._end_locked()
                self._turn = self._new_turn(self._turn.seg)

    def accept(self, samples: np.ndarray) -> str:
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        with self._lock:
            if self._is_continuous_stream():
                if not self._alive:
                    return self._srv_current_text_locked()
                now = time.perf_counter()
                has_signal = bool(arr.size and np.any(np.abs(arr) > 1e-6))
                has_speech = bool(arr.size and float(np.sqrt(np.mean(arr * arr))) > 0.0012)
                if self._srv_audio is None:
                    if not has_signal:
                        return self._srv_current_text_locked()
                    q = queue.Queue()
                    self._srv_audio = q
                    self._srv_stream_started_t = now
                    self._srv_last_voice_t = now
                    self._srv_fed_samples = 0
                    self._srv_last_offset = 0.0
                    self._srv_in_flight = True
                    self._srv_workers = [w for w in self._srv_workers if w.is_alive()]
                    worker = threading.Thread(target=self._run_continuous, args=(q,), name="g-v2-srv", daemon=True)
                    self._srv_workers.append(worker)
                    worker.start()
                if arr.size:
                    if has_speech:
                        self._srv_last_voice_t = now
                        self._srv_speech_ended = False
                        self._srv_unfinalized_voice = True
                    if self._slots.acquire(blocking=False):
                        self._srv_audio.put_nowait(arr)
                        self._srv_fed_samples += arr.size
                    else:
                        self._dropped += 1
                        if self._dropped == 1 or self._dropped % 200 == 0:
                            self.on_error(f"Google v2 发送缓冲已满，累计丢弃 {self._dropped} 帧音频")
                    if (
                        self._srv_audio is not None
                        and now - self._srv_stream_started_t >= SRV_ROTATE_SOFT_S
                        and (
                            (not self._srv_partial and not self._srv_confirmed)
                            or (self._is_en_long() and not self._srv_long_open_rest_locked())
                        )
                    ):
                        old_q, self._srv_audio = self._srv_audio, None
                        old_q.put_nowait(None)
                return self._srv_current_text_locked()
            turn = self._turn
            if turn.closed or turn.claimed or not self._alive:
                return ""
            if arr.size and self._slots.acquire(blocking=False):
                turn.audio.put_nowait(arr)
                turn.fed_samples += arr.size
                if turn.pcm is not None:
                    if len(turn.pcm) + 2 * arr.size <= 25 * 32000:
                        turn.pcm.extend((np.clip(arr, -1, 1) * 32767).astype("<i2").tobytes())
                    else:
                        turn.pcm = None
                if not turn.started:
                    turn.started = True
                    self._jobs.put_nowait(turn)
            elif arr.size:
                self._dropped += 1
                if self._dropped == 1 or self._dropped % 200 == 0:
                    self.on_error(f"Google v2 发送缓冲已满，累计丢弃 {self._dropped} 帧音频")
            return turn.text()

    def result(self) -> str:
        with self._lock:
            if self._is_continuous_stream():
                if self._srv_ready:
                    return self._srv_ready.popleft()
                if self._is_en_long():
                    text = self._srv_long_open_rest_locked().strip()
                    self._srv_long_consumed = 0
                    self._srv_long_anchor = ""
                    self._srv_long_prev_rest = ""
                    self._srv_long_shown = ""
                    self._srv_turn_held = False
                else:
                    text = (
                        _join_final(self._srv_confirmed, self._srv_partial)
                        if self._srv_confirmed and self._srv_partial
                        else (self._srv_confirmed or self._srv_partial)
                    )
                self._srv_confirmed = ""
                self._srv_partial = ""
                return text
            text = self._turn.text()
            self._end_locked()
            self._turn = self._new_turn(self._turn.seg)
            return text

    @property
    def last_decode_ms(self) -> float:
        return self._decode_ms

    def _refresh_creds(self) -> None:
        try:
            creds = getattr(self, "_creds", None)
            if creds is not None and not getattr(creds, "valid", False) and hasattr(creds, "refresh"):
                from google.auth.transport.requests import Request

                creds.refresh(Request())
        except Exception:
            pass

    def _ready_channel(self) -> None:
        try:
            if not self._alive:
                return
            transport = getattr(getattr(self, "_client", None), "transport", None)
            channel = getattr(transport, "grpc_channel", None)
            if channel is not None:
                import grpc

                grpc.channel_ready_future(channel).result(timeout=3.5)
        except Exception:
            pass

    def warmup(self, seconds: float = 0.0) -> float:
        """并行预热 OAuth2 Token 与 gRPC 通道，避免首次开口时阻塞首包推流。"""
        lock = getattr(self, "_warmup_lock", None)
        if lock is None:
            return 0.0
        with lock:
            if getattr(self, "_warm_started", False) or not self._alive:
                return 0.0
            self._warm_started = True
        t0 = time.perf_counter()
        t_creds = threading.Thread(target=self._refresh_creds, name="g-v2-auth", daemon=True)
        t_chan = threading.Thread(target=self._ready_channel, name="g-v2-chan", daemon=True)
        t_creds.start()
        t_chan.start()
        t_creds.join(timeout=3.5)
        t_chan.join(timeout=3.5)
        return (time.perf_counter() - t0) * 1000.0

    def close(self) -> None:
        with self._lock:
            if self._srv_audio is not None:
                old_q, self._srv_audio = self._srv_audio, None
                old_q.put_nowait(None)
            srv_workers = [w for w in self._srv_workers if w.is_alive()]
            self._end_locked()
            for _ in self._threads:
                self._jobs.put_nowait(None)
        deadline = time.monotonic() + (
            12.0 if self._turn.short_mandarin
            else 8.0 if self.cfg.model == "short"
            else 5.0 if self.cfg.model == "chirp_3"
            else 3.0
        )
        for worker in srv_workers:
            worker.join(max(0.0, deadline - time.monotonic()))
        for worker in self._threads:
            worker.join(max(0.0, deadline - time.monotonic()))
        self._alive = False
        self._client.transport.close()
        for worker in srv_workers:
            worker.join(timeout=0.5)
        for worker in self._threads:
            worker.join(timeout=0.5)


def build(cfg, on_error=None) -> GoogleGrpcAsr:
    return GoogleGrpcAsr(cfg.asr, cfg.google, on_error)
