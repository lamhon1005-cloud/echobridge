"""Gemini Transcribe Live 1 适配器：Gemini Live API 双向 WebSocket 流式转写。

协议依据：`https://aistudio.google.com/docs/live-api/live-transcribe`
- 端点：`wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent`
- 鉴权：请求头 `x-goog-api-key`（避免密钥出现在 URL、代理日志与报错堆栈中）
- 配置首帧：`setup.model = "models/gemini-transcribe-live-1"`、
  `setup.generationConfig.responseModalities = ["TEXT"]`、
  `setup.inputAudioTranscription = {languageCodes, mode, [customVocabulary]}`、
  `setup.sessionResumption = {[handle]}`、
  `setup.realtimeInputConfig.automaticActivityDetection = {disabled:false,
  endOfSpeechSensitivity:"END_SENSITIVITY_HIGH", silenceDurationMs:500}`
  （服务端以 INVALID_ARGUMENT / 1007 / 1008 拒绝时自动置 `_vad_config_disabled` 并以默认 setup 重连）
- 输入音频：16kHz 16-bit mono PCM，按 100ms（3200 字节 / 1600 帧）攒包 base64 发送；
  连续直通推流（`continuous_audio = True`），服务端自动 VAD 断句；旁路本地静音检测
  可在讲者停顿时补发一次官方 Hybrid VAD 收口信号 `{"realtimeInput": {"audioStreamEnd": true}}`。
- 服务端输出：
  - `serverContent.interimInputTranscription.text`：低延迟实时中间假设
  - `serverContent.inputTranscription.text`：定稿文本（VERBATIM 为单段定稿；SMART 为累计全文）
  - `sessionResumptionUpdate` / `goAway`：长会话句柄更新与连接到期续接
- VERBATIM 分段（2026-12-15 直通分段修复）：不等服务端 final，在 `interim` 上对已稳定的
  1–2 句做无回退展示锁 + 双包骨架确认的软切，写入 `_turns` 交给引擎；服务端 final 到达时
  按骨架锚点剥离已软切前缀，突发多句 final 再按 1–2 句拆段（SMART 同样生效）。
"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
from collections import deque
from itertools import groupby
from typing import Any
from urllib.parse import parse_qs, urlparse

import numpy as np

from ..config import AsrConfig, GeminiTranscribeConfig
from ..netprobe import ws_proxy_options
from ..subtitle import ABBREV, SENT_END, ends_with_sentence, open_tail
from .base import join_text
from .link import Backoff, PendingAudio

MODEL = "gemini-transcribe-live-1"
LEGACY_MODELS = frozenset((
    "gemini-3.5-transcribe-live",
    "models/gemini-3.5-transcribe-live",
))
DEFAULT_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

#: 内部短码 → Gemini Transcribe Live 1 支持的 BCP-47 代码。
LOCALE: dict[str, str] = {
    "zh": "cmn-Hans-CN",
    "en": "en-US",
    "yue": "yue-Hant-HK",
    "ja": "ja-JP",
    "ko": "ko-KR",
    "fr": "fr-FR",
    "de": "de-DE",
    "es": "es-419",
    "ru": "ru-RU",
}

PCM_CHUNK_BYTES = 3200          # 100ms @ 16kHz 16-bit mono（1,600 frames）
PENDING_MAX_BYTES = 32000 * 10  # 10 秒有界缓冲，覆盖代理握手与长会话续接窗口
SESSION_ROTATE_S = 540.0        # Live 单连接约 10 分钟上限，9 分钟在句界主动续接
SESSION_HARD_ROTATE_S = 585.0   # 持续无停顿讲话时，距 10 分钟上限 15 秒前强制续接
_CLOSE_OPCODES = frozenset((8,))
_CTRL_SKIP_OPCODES = frozenset((9, 10))
_KEY_QS_RE = re.compile(r"((?:[?&]|\b)(?:key|access_token)=)[^&\s]+", re.IGNORECASE)
_HDR_KEY_RE = re.compile(r"(x-goog-api-key\s*:\s*)\S+", re.IGNORECASE)
_AUTH_CLOSE_CODES = frozenset((4001, 4003, 4401, 4403))
_HARD_CLOSE_CODES = frozenset((1002, 1003, 1007, 1008)) | _AUTH_CLOSE_CODES
_AUTH_ERR_WORDS = (
    "api key",
    "api_key",
    "permission_denied",
    "unauthenticated",
    "unauthorized",
    "forbidden",
    "401",
    "403",
)
_HARD_ERR_WORDS = _AUTH_ERR_WORDS + (
    "invalid_argument",
    "not found",
)

# ---------------------------------------------------------------- 分段参数总表
#: 服务端自动 VAD 判停时长（ms）
VAD_SILENCE_MS = 500
#: 旁路 Hybrid VAD 两次 audioStreamEnd 最小间隔（s）
HYBRID_VAD_COOLDOWN_S = 1.5
#: 超过该时长遇句末 + 短气口即发 audioStreamEnd（s）
HYBRID_VAD_LONG_AGE_S = 6.0

SOFT_EN_MIN_CHARS = 55        # 英文 2 句软切最小字符数
SOFT_EN_SINGLE_CHARS = 120    # 英文单长句软切最小字符数
SOFT_EN_TRAIL_CHARS = 20      # 英文软切尾缓冲字符数
SOFT_EN_UNPUNCT_CHARS = 220   # 英文无句号逗号/词界兜底阈值

SOFT_ZH_MIN_CHARS = 18        # 中文单句软切最小字数
SOFT_ZH_TWO_CHARS = 25        # 中文双短句软切最小字数
SOFT_ZH_TRAIL_CHARS = 6       # 中文软切尾缓冲字数
SOFT_ZH_UNPUNCT_CHARS = 52    # 中文无句号安全逗号兜底阈值

BURST_EN_TAIL_MIN = 35        # 突发多句 final 拆分后，英文尾巴低于此值并入前段
BURST_ZH_TAIL_MIN = 12        # 突发多句 final 拆分后，中文尾巴低于此值并入前段

_CJK_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_LATIN_RE = re.compile(r"[A-Za-z]")
_EN_SENT_END = re.compile(r"[.?!]+[\"”’')\]]*(?=\s|$)")
_ZH_SENT_END = re.compile(r"[。！？!?…]+[\"”’」』）)]*")
_SOFT_SKIP_TAIL = ",.;:!?，。；：！？、…”’」』）)]】》 \t"

_ZH_DANGLING_WORDS = (
    "但是", "可是", "因为", "所以", "如果", "虽然", "而且", "并且", "或者", "还是",
    "不过", "然后", "就是", "只是", "不是", "而是", "其实", "另外", "以及", "因此",
    "于是", "那么", "比如", "对方说", "我问", "他说", "我说",
)
_ZH_DANGLING_CHARS = set("的和与及或而但因把被从对之于在给向跟让使将用为连且并若虽既却")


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
                return i + 1, "clause_cap"
        for i in range(min(hi, len(rest) - 1), lo - 1, -1):
            if rest[i].isspace() and i > 0 and not rest[i - 1].isspace():
                return i, "clause_cap"
    return 0, ""


def _zh_dangling_tail(piece: str) -> bool:
    t = piece.rstrip().rstrip("，；,;、：: \t").rstrip()
    if not t:
        return True
    if any(t.endswith(w) for w in _ZH_DANGLING_WORDS):
        return True
    return t[-1] in _ZH_DANGLING_CHARS


def _find_zh_cut_candidate(rest: str, *, min_pos: int = 0) -> tuple[int, str]:
    """中文/CJK 文本的强句末候选；超长无句号时退到安全逗号。"""
    ends = [m.end() for m in _ZH_SENT_END.finditer(rest)]
    strong_floor = max(min_pos, SOFT_ZH_MIN_CHARS)
    for end in ends:
        if end >= strong_floor:
            return end, "sent"
    if len(ends) >= 2 and ends[1] >= max(min_pos, SOFT_ZH_TWO_CHARS):
        return ends[1], "sent"
    if len(rest) >= SOFT_ZH_UNPUNCT_CHARS:
        lo = max(min_pos, 24)
        hi = min(len(rest) - 6, 46)
        for i in range(hi - 1, lo - 1, -1):
            if rest[i] in "，；,;":
                piece = rest[: i + 1]
                if not _zh_dangling_tail(piece):
                    return i + 1, "comma_cap"
    return 0, ""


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
        # 锚点被大幅改写：退回尝试更短尾锚点（>=6 CJK / >=10 Latin），仍找不到则保持有界偏移。
        min_sub = 6 if cjk else 10
        if len(anchor) > min_sub:
            sub = anchor[-min_sub:]
            return _realign_consumed(full, approx, sub, cjk=cjk)
        return min(approx, len(full))
    # 越过紧贴旧句末尾的标点与空白，返回新句起点。
    while best_pos < len(full) and full[best_pos] in _SOFT_SKIP_TAIL:
        best_pos += 1
    return best_pos


def _soft_strip_final(raw_final: str, consumed: int, anchor: str) -> str:
    """服务端 final 到达时剥离已软切前缀；若 final 只是本段尾巴（不含前文锚点）则整段保留。"""
    if consumed <= 0 and not anchor:
        return raw_final
    cjk = _is_cjk_dominant(raw_final)
    skel = _alnum_skeleton(raw_final)[0]
    min_sub = 6 if cjk else 10
    probe = anchor
    if probe and probe not in skel and len(probe) > min_sub:
        probe = probe[-min_sub:]
    if anchor and probe not in skel:
        return raw_final
    offset = _realign_consumed(raw_final, consumed, anchor, cjk=cjk)
    return _after_history(raw_final, offset)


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


def _to_pcm16(chunk: np.ndarray) -> bytes:
    arr = np.asarray(chunk, dtype=np.float32).reshape(-1)
    if not arr.size:
        return b""
    pcm = np.clip(arr, -1.0, 1.0)
    return (pcm * 32767.0).astype("<i2").tobytes()


def _has_voice_signal(arr: np.ndarray) -> bool:
    if not arr.size:
        return False
    return bool(np.any(np.abs(arr) > 1e-6))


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


def _parse_duration_s(value: Any) -> float | None:
    """解析 Live API goAway.timeLeft（如 '60s' / '5.5s' / '500ms' / dict）。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    if isinstance(value, dict):
        sec = value.get("seconds")
        nanos = value.get("nanos")
        if sec is not None or nanos is not None:
            try:
                return max(0.0, float(sec or 0) + float(nanos or 0) / 1e9)
            except (TypeError, ValueError):
                return None
        return None
    s = str(value).strip().lower()
    if not s:
        return None
    try:
        if s.endswith("ms"):
            return max(0.0, float(s[:-2].strip()) / 1000.0)
        if s.endswith("s"):
            return max(0.0, float(s[:-1].strip()))
        return max(0.0, float(s))
    except ValueError:
        return None


def _sanitize_error(text: str, secret: str = "") -> str:
    s = str(text or "")
    if secret:
        s = s.replace(secret, "***")
    s = _KEY_QS_RE.sub(r"\1***", s)
    s = _HDR_KEY_RE.sub(r"\1***", s)
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", s)
    return s.strip()[:240]


def _parse_close_payload(data: bytes | bytearray | str | None) -> tuple[int, str]:
    if not data:
        return 0, ""
    if isinstance(data, str):
        return 0, _sanitize_error(data)
    raw = bytes(data)
    if len(raw) >= 2:
        code = int.from_bytes(raw[:2], "big")
        reason = raw[2:].decode("utf-8", "replace")
        return code, _sanitize_error(reason)
    return 0, _sanitize_error(raw.decode("utf-8", "replace"))


class _StallWatchdog:
    """极端假死兜底：只按成功发出的 100ms 有声帧累计，日常健康识别零干预。

    覆盖全语种（不依赖 ``seen_text``），首句即假死同样能自愈：
    * 单帧 RMS >= 220 记为有效人声，否则记静音；
    * 短气口（<= 0.8s）不清零，连续 >= 1.2s 真静音才清零；
    * 连续有效人声累计 >= 10.0s 且期间没有任何文本进展 → 判定假死；
    * 触发后冷却 15s，避免重建连接期间重复触发。
    """

    VOICE_RMS = 220.0
    CHUNK_S = 0.1
    SHORT_GAP_S = 0.8
    QUIET_RESET_S = 1.2
    STALL_VOICED_S = 10.0
    COOLDOWN_S = 15.0

    def __init__(
        self,
        *,
        chunk_s: float = CHUNK_S,
        voiced_rms: float = VOICE_RMS,
        short_gap_s: float = SHORT_GAP_S,
        quiet_reset_s: float = QUIET_RESET_S,
        stall_s: float = STALL_VOICED_S,
        cooldown_s: float = COOLDOWN_S,
    ) -> None:
        self.chunk_s = float(chunk_s)
        self.voiced_rms = float(voiced_rms)
        self.short_gap_s = float(short_gap_s)
        self.quiet_reset_s = float(quiet_reset_s)
        self.stall_s = float(stall_s)
        self.cooldown_s = float(cooldown_s)
        self._lock = threading.Lock()
        self.voiced_s = 0.0
        self.silence_s = 0.0
        self._cooldown_until = 0.0
        self.last_trigger = 0.0
        self.triggers = 0

    def reset(self) -> None:
        with self._lock:
            self.voiced_s = 0.0
            self.silence_s = 0.0

    def progress(self, now: float | None = None) -> None:
        """收到 interim 变化或 final：有效文本进展，清零人声累计。"""
        with self._lock:
            self.voiced_s = 0.0
            self.silence_s = 0.0

    def sent(self, pcm: bytes, now: float) -> bool:
        if len(pcm) != PCM_CHUNK_BYTES:
            return False
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
        level = float(np.sqrt(np.mean(samples * samples)))
        with self._lock:
            if now < self._cooldown_until:
                return False
            if level < self.voiced_rms:
                self.silence_s += self.chunk_s
                if self.silence_s >= self.quiet_reset_s - 1e-6:
                    self.voiced_s = 0.0
                return False
            self.silence_s = 0.0
            self.voiced_s += self.chunk_s
            if self.voiced_s >= self.stall_s - 1e-6:
                self.voiced_s = 0.0
                self.silence_s = 0.0
                self._cooldown_until = now + self.cooldown_s
                self.last_trigger = now
                self.triggers += 1
                return True
            return False


class GeminiTranscribeAsr:
    """Gemini Transcribe Live 1 双向 WebSocket 流式识别适配器。"""

    name = "gemini_transcribe"
    uses_server_turns = True
    keep_server_turn_open = True
    #: 连续音频直通：Engine 不再用本地 EnergyVad 截断送音，每一帧真实音频
    #: 都按 100ms 稳定送给 Gemini，由服务端默认 VAD 自主断句。
    continuous_audio = True
    preferred_max_segment_s = 20.0

    def __init__(
        self,
        asr: AsrConfig,
        cfg: GeminiTranscribeConfig,
        on_error=None,
        *,
        source_lang: str = "",
    ) -> None:
        if not cfg.ready():
            raise RuntimeError(
                "Gemini Transcribe Live 1 需要 Gemini API Key。\n"
                "请到 aistudio.google.com/apikey 申请，或设置环境变量 GEMINI_API_KEY。"
            )
        self.asr = asr
        self.cfg = cfg
        self.source = (source_lang or asr.language or "zh").strip().lower()
        self.on_error = on_error or (lambda _msg: None)
        self._init_stream_state()

    def _init_stream_state(self) -> None:
        self._state_lock = threading.RLock()
        self._final_lock = threading.Lock()
        self._send_lock = threading.Lock()

        self._ws = None
        self._alive = False
        self._opened = False
        self._connecting = False
        self._flushing = False
        self._sending = False
        self._closed = False
        self._hard_failed = False
        self._opened_at = 0.0
        self._rotate_needed = False
        self._goaway_deadline = 0.0
        self._resume_handle = ""
        self._connect_used_handle = False

        self._watchdog = _StallWatchdog()
        self._voice_active: bool | None = None
        self._recent_pcm: deque[bytes] = deque(maxlen=10)
        self._hot_tail: deque[bytes] = deque()
        self._reconnect_lock = threading.Lock()
        self._stall_reconnecting = False
        self.recovery_count = 0
        self.stall_reconnects = 0
        self._audit = None
        self._sent_bytes = 0
        self._next_report = 0.0
        self._raw_updates = 0
        self._raw_finals = 0
        self._last_text_at = 0.0
        self._ready = threading.Event()
        self._turn_done_ev = threading.Event()
        self._pending = PendingAudio(PENDING_MAX_BYTES)
        self._backoff = Backoff()
        self._pcm_buf = bytearray()
        self._audio_since_end = False

        self._turns: deque[str] = deque()
        self._interim = ""
        self._smart_prev = ""
        self._zh_drafts: deque[str] = deque(maxlen=3)
        self._just_resumed = False
        self._resume_dedup_text = ""
        self._last_emitted_final = ""
        self._cur_seg = 0
        self._awaiting: deque[tuple[int, float]] = deque()
        self._awaiting_seg: int | None = None
        self._awaiting_since = 0.0
        self._sink = None
        self._last_partial_t = 0.0
        self._decode_ms = 0.0
        self._vad_config_disabled = False
        # 回合级软切状态（受 `_final_lock` 保护）
        self._soft_consumed = 0      # 当前未结束回合 `_interim` 中已软切消费的字符偏移
        self._soft_anchor = ""       # 最近一次软切交付文本末尾的 alnum 骨架锚点
        self._prev_rest = ""         # 上一包 interim 的未消费部分，用于双包稳定确认
        self._shown_open = ""        # 当前未封口段对外暴露的最长文本（无回退显示锁）
        self._turn_held = False      # 是否正锁定在已成型候选切点上等待尾缓冲

    def _reset_soft_state_locked(self) -> None:
        self._soft_consumed = 0
        self._soft_anchor = ""
        self._prev_rest = ""
        self._shown_open = ""
        self._turn_held = False

    def _sync_awaiting_locked(self, now: float | None = None) -> None:
        if now is not None:
            ttl = 4.0
            while self._awaiting and now - self._awaiting[0][1] > ttl:
                self._awaiting.popleft()
        if self._awaiting:
            self._awaiting_seg, self._awaiting_since = self._awaiting[0]
        else:
            self._awaiting_seg = None
            self._awaiting_since = 0.0

    # ------------------------------------------------------------------ 协议构造
    def _api_key(self) -> str:
        return self.cfg.resolved_key()

    def _resolved_model(self) -> str:
        model = (self.cfg.model or "").strip()
        if not model or model in LEGACY_MODELS:
            model = MODEL
        if not model.startswith("models/"):
            model = f"models/{model}"
        return model

    def url(self) -> str:
        raw = (self.cfg.url or "").strip() or DEFAULT_URL
        parsed = urlparse(raw)
        if parsed.scheme not in ("ws", "wss") or not parsed.netloc:
            raise RuntimeError("Gemini 转写端点格式不正确，应以 wss:// 或 ws:// 开头。")
        return raw

    def headers(self) -> list[str]:
        qs = parse_qs(urlparse(self.url()).query)
        if "key" in qs or "access_token" in qs:
            return []
        key = self._api_key()
        return [f"x-goog-api-key: {key}"] if key else []

    def _mode(self) -> str:
        mode = (self.cfg.mode or "VERBATIM").strip().upper()
        return mode if mode in ("VERBATIM", "SMART") else "VERBATIM"

    def _language_codes(self) -> list[str]:
        if getattr(self.cfg, "auto_language", False):
            return []
        lang = (self.source or "").strip().lower()
        if not lang or lang in ("auto", "自动", "autodetect"):
            return []
        return [LOCALE.get(lang, lang)]

    def setup_frame(self, *, resume_handle: str | None = None) -> dict[str, Any]:
        transcription: dict[str, Any] = {
            "languageCodes": self._language_codes(),
            "mode": self._mode(),
        }
        vocab = [str(p).strip() for p in (self.cfg.phrases or []) if str(p).strip()][:1000]
        if vocab:
            transcription["customVocabulary"] = vocab
        handle = (self._resume_handle if resume_handle is None else resume_handle).strip()
        resumption: dict[str, Any] = {"handle": handle} if handle else {}
        setup: dict[str, Any] = {
            "model": self._resolved_model(),
            "generationConfig": {"responseModalities": ["TEXT"]},
            "inputAudioTranscription": transcription,
            "sessionResumption": resumption,
        }
        if not self._vad_config_disabled:
            setup["realtimeInputConfig"] = {
                "automaticActivityDetection": {
                    "disabled": False,
                    "endOfSpeechSensitivity": "END_SENSITIVITY_HIGH",
                    "silenceDurationMs": VAD_SILENCE_MS,
                }
            }
        return {"setup": setup}

    @staticmethod
    def audio_frame(pcm_bytes: bytes) -> dict[str, Any]:
        return {
            "realtimeInput": {
                "audio": {
                    "data": base64.b64encode(pcm_bytes).decode("ascii"),
                    "mimeType": "audio/pcm;rate=16000",
                }
            }
        }

    @staticmethod
    def stream_end_frame() -> dict[str, Any]:
        return {"realtimeInput": {"audioStreamEnd": True}}

    # ------------------------------------------------------------------ 建连与续接
    def warmup(self, seconds: float = 0.0) -> float:
        self._kick_connect()
        return 0.0

    def _report_error(self, msg: str) -> None:
        cleaned = _sanitize_error(msg, self._api_key())
        if cleaned:
            self.on_error(cleaned)

    def _kick_connect(self) -> None:
        with self._state_lock:
            if (
                self._alive
                or self._connecting
                or self._closed
                or self._hard_failed
                or not self._backoff.ready()
            ):
                return
            self._connecting = True
            self._flushing = True
        threading.Thread(
            target=self._connect_worker, name="gemini-asr-connect", daemon=True
        ).start()

    def bind_stream_audit(self, note) -> None:
        """复用已有翻译审计队列，仅记录计数和事件时间，避免写入音频、正文或句柄。"""
        self._audit = note
        self._trace("settings", mode=self._mode(), auto_language=bool(self.cfg.auto_language))

    def _trace(self, kind: str, **fields) -> None:
        if self._audit is not None:
            try:
                self._audit("asr_" + kind, sent_ms=self._sent_bytes // 32,
                            switches=self.recovery_count, **fields)
            except Exception:
                # 诊断异常不能把已发出的音频当成失败包重发。
                self._audit = None

    def _send_pcm(self, ws, pcm: bytes, *, track: bool = True) -> None:
        self._send_json(ws, self.audio_frame(pcm))
        self._sent_bytes += len(pcm)
        if track and len(pcm) == PCM_CHUNK_BYTES:
            self._recent_pcm.append(bytes(pcm))
        if self._audit is None:
            return
        now = time.monotonic()
        if now >= self._next_report:
            self._next_report = now + 2.0
            self._trace("progress", updates=self._raw_updates, finals=self._raw_finals,
                        since_text_ms=round((now - self._last_text_at) * 1000) if self._last_text_at else None,
                        dropped_ms=self.dropped_ms)

    def _send_json(self, ws, obj: dict[str, Any]) -> None:
        raw = json.dumps(obj, ensure_ascii=False)
        with self._send_lock:
            ws.send(raw)

    def _requeue_front(self, items: list[bytes]) -> None:
        """发送中断时把未发出的音频/结束标记保序放回待发队列最前面。"""
        if not items:
            return
        with self._state_lock:
            newer = self._pending.take()
            for chunk in items:
                if chunk:
                    self._pending.push(chunk)
                else:
                    self._pending.mark_end()
            for chunk in newer:
                if chunk:
                    self._pending.push(chunk)
                else:
                    self._pending.mark_end()

    def _dial(self):
        import websocket

        url = self.url()
        return websocket.create_connection(
            url, header=self.headers(), timeout=10, enable_multithread=True,
            **ws_proxy_options(url),
        )

    def _flush_pending(self, ws) -> bool:
        while True:
            with self._state_lock:
                if self._closed or not self._alive or self._ws is not ws:
                    return False
                chunks = self._pending.take()
                if not chunks:
                    self._connecting = False
                    self._flushing = False
                    self._backoff.ok()
                    return True
            frames: list[bytes] = []
            for is_audio, group in groupby(chunks, key=bool):
                if not is_audio:
                    frames.append(b"")
                    continue
                blob = b"".join(group)
                for i in range(0, len(blob), PCM_CHUNK_BYTES):
                    frames.append(blob[i : i + PCM_CHUNK_BYTES])
            for idx, item in enumerate(frames):
                with self._state_lock:
                    if self._closed or not self._alive or self._ws is not ws:
                        self._requeue_front(frames[idx:])
                        return False
                try:
                    if item:
                        self._send_pcm(ws, item)
                    else:
                        self._send_json(ws, self.stream_end_frame())
                except Exception:
                    self._requeue_front(frames[idx:])
                    raise

    def _watch_stall(self, ws, pcm: bytes) -> None:
        """只做极端假死兜底：全语种统一生效，日常健康识别零干预。"""
        now = time.monotonic()
        with self._state_lock:
            if (self._closed or self._ws is not ws or not self._alive
                    or not self._opened or self._stall_reconnecting):
                return
        with self._final_lock:
            stalled = self._watchdog.sent(pcm, now)
        if stalled:
            threading.Thread(
                target=self._stall_reconnect, args=(ws, now),
                name="gemini-asr-stall", daemon=True,
            ).start()

    def _flush_hot_tail(self, ws) -> bool:
        """按 100ms 柔和节拍把最近 <=1.0s 的热尾音频接到新连接，绝不 0ms 灌爆。"""
        while True:
            with self._state_lock:
                if self._closed or not self._alive or self._ws is not ws:
                    return False
                if not self._hot_tail:
                    return True
                chunk = self._hot_tail.popleft()
            try:
                self._send_pcm(ws, chunk, track=False)
            except Exception:
                with self._state_lock:
                    self._hot_tail.appendleft(chunk)
                raise
            deadline = time.monotonic() + (len(chunk) / 32.0) / 1000.0
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                if self._closed:
                    return False
                time.sleep(min(0.02, left))

    def _stall_reconnect(self, old, now: float) -> None:
        """极端假死自愈：收口已有 interim → 关旧连接 → 清续接句柄 → 热尾柔和衔接。"""
        with self._reconnect_lock:
            with self._state_lock:
                if self._closed or self._ws is not old or not self._alive or self._stall_reconnecting:
                    return
                self._stall_reconnecting = True
            hot: list[bytes] = []
            try:
                with self._final_lock:
                    # 1) 未定稿的 interim 先提交收口，不丢已识别出的字（只取未软切过的尾巴）。
                    if self._interim:
                        committed = self._interim[self._soft_consumed:].strip()
                        self._interim = ""
                        if committed:
                            self._turns.append(committed)
                    self._reset_soft_state_locked()
                with self._state_lock:
                    # 3) 只保留最近 <=1.0s 热尾音频。
                    hot = list(self._recent_pcm)[-10:]
                    self._hot_tail = deque(hot)
                    # 2) 立即关闭卡死旧连接并清空续接句柄，开全新连接。
                    old_ws = self._ws
                    self._ws = None
                    self._alive = False
                    self._opened = False
                    self._flushing = False
                    self._connecting = False
                    self._rotate_needed = False
                    self._goaway_deadline = 0.0
                    self._resume_handle = ""
                    self._connect_used_handle = False
                    self._backoff.ok()
                    with self._final_lock:
                        self._smart_prev = ""
                        self._zh_drafts.clear()
                        self._just_resumed = False
                        self._resume_dedup_text = ""
                        if self._pcm_buf:
                            self._pending.push(bytes(self._pcm_buf))
                            self._pcm_buf.clear()
                    self._watchdog.reset()
                    self.recovery_count += 1
                    self.stall_reconnects += 1
                if old_ws is not None:
                    try:
                        old_ws.close()
                    except Exception:
                        pass
                self._trace(
                    "stall_reconnect",
                    recovery_count=self.recovery_count,
                    stall_ms=round(self._watchdog.stall_s * 1000),
                    hot_ms=round(len(hot) * 100),
                    cooldown_ms=round(self._watchdog.cooldown_s * 1000),
                )
            finally:
                with self._state_lock:
                    self._stall_reconnecting = False
            self._kick_connect()

    def _connect_worker(self) -> None:
        ws = None
        ok = False
        used_handle = False
        retry_fresh = False
        try:
            ws = self._dial()
            with self._state_lock:
                if self._closed:
                    return
                resume_handle = self._resume_handle
                used_handle = bool(resume_handle)
                self._connect_used_handle = used_handle
                self._ws = ws
                self._opened = False
                self._opened_at = time.monotonic()
                self._rotate_needed = False
                self._goaway_deadline = 0.0
                self._ready.clear()
                self._alive = True
            with self._final_lock:
                if used_handle:
                    self._just_resumed = True
                    self._resume_dedup_text = self._last_emitted_final
                else:
                    # 全新会话会重新开始 SMART 累计串，清空旧前缀以免误判
                    self._smart_prev = ""
                    self._just_resumed = False
                    self._resume_dedup_text = ""
            with self._state_lock:
                sent_vad_config = not self._vad_config_disabled
            self._send_json(ws, self.setup_frame(resume_handle=resume_handle))
            threading.Thread(
                target=self._receive, args=(ws,), name="gemini-asr-rx", daemon=True
            ).start()
            if not self._ready.wait(8.0) or not self._opened or not self._alive or self._closed:
                with self._state_lock:
                    if used_handle and not self._opened and not self._hard_failed and not self._closed:
                        # 续接句柄失效时回退为新会话立即重连，避免整条链路卡死
                        self._resume_handle = ""
                        retry_fresh = True
                    elif (sent_vad_config and self._vad_config_disabled
                          and not self._opened and not self._hard_failed and not self._closed):
                        # 服务端不支持自动 Activity Detection 覆写：不置 hard_failed，
                        # 立即以默认 setup（不带 realtimeInputConfig）重连一次。
                        retry_fresh = True
                if retry_fresh:
                    with self._final_lock:
                        self._smart_prev = ""
                        self._just_resumed = False
                        self._resume_dedup_text = ""
                elif self._alive and not self._closed and not self._hard_failed:
                    self._report_error("Gemini Live 转写未收到会话启动确认（setupComplete）。")
                return
            if hasattr(ws, "settimeout"):
                try:
                    ws.settimeout(60)
                except Exception:
                    pass
            if not self._flush_hot_tail(ws):
                ok = False
                return
            ok = self._flush_pending(ws)
        except Exception as exc:
            if not self._closed:
                status = getattr(exc, "status_code", None)
                if status in (401, 403):
                    with self._state_lock:
                        self._hard_failed = True
                    self._report_error(
                        f"Gemini Live 转写鉴权失败（HTTP {status}）：请检查 Gemini API Key 与权限。"
                    )
                else:
                    self._report_error(
                        f"Gemini Live 转写连接失败（{type(exc).__name__}）：{exc}"
                    )
        finally:
            if not ok:
                with self._state_lock:
                    if self._ws is ws or self._ws is None:
                        self._alive = False
                    self._connecting = False
                    self._flushing = False
                    self._connect_used_handle = False
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:
                        pass
                if retry_fresh:
                    self._backoff.ok()
                    self._kick_connect()
                else:
                    self._backoff.fail()

    def _maybe_rotate(self) -> None:
        with self._state_lock:
            if (
                self._closed
                or not self._alive
                or self._connecting
                or self._flushing
                or self._sending
                or self._ws is None
            ):
                return
            now = time.monotonic()
            age = now - self._opened_at if self._opened_at > 0 else 0.0
            due = self._rotate_needed or age >= SESSION_ROTATE_S
            if not due:
                return
            urgent = (
                (self._goaway_deadline > 0 and now >= self._goaway_deadline)
                or age >= SESSION_HARD_ROTATE_S
            )
            with self._final_lock:
                busy = bool(self._interim[self._soft_consumed:].strip()) or self._awaiting_seg is not None
            # 连续直通时 `_audio_since_end` 恒为真（没有本地 VAD 句尾），
            # 轮换只等真正的未定稿 interim，不再被它永久挡住非紧急轮换。
            audio_open = False if self.continuous_audio else self._audio_since_end
            if (busy or audio_open) and not urgent:
                return
            if self._pcm_buf:
                self._pending.push(bytes(self._pcm_buf))
                self._pcm_buf.clear()
            old_ws = self._ws
            self._ws = None
            self._alive = False
            self._opened = False
            self._rotate_needed = False
            self._goaway_deadline = 0.0
            self._backoff.ok()
        try:
            old_ws.close()
        except Exception:
            pass
        self._kick_connect()

    # ------------------------------------------------------------------ 接收与事件
    def _receive(self, ws) -> None:
        use_recv_data = hasattr(ws, "recv_data")
        while self._alive and self._ws is ws:
            try:
                if use_recv_data:
                    opcode, raw = ws.recv_data(control_frame=True)
                    if opcode in _CLOSE_OPCODES:
                        code, reason = _parse_close_payload(raw)
                        if not self._closed and code not in (0, 1000):
                            low = reason.lower()
                            is_auth = code in _AUTH_CLOSE_CODES or any(
                                w in low for w in _AUTH_ERR_WORDS
                            )
                            is_hard = code in _HARD_CLOSE_CODES or any(
                                w in low for w in _HARD_ERR_WORDS
                            )
                            vad_fallback = False
                            with self._state_lock:
                                if ws is not self._ws or not self._alive:
                                    break
                                resume_rejected = (
                                    not self._opened
                                    and self._connect_used_handle
                                    and not is_auth
                                )
                                vad_fallback = (
                                    not self._opened
                                    and not self._vad_config_disabled
                                    and not self._connect_used_handle
                                    and is_hard and not is_auth
                                )
                                if resume_rejected:
                                    self._resume_handle = ""
                                elif vad_fallback:
                                    self._vad_config_disabled = True
                                elif is_hard:
                                    self._hard_failed = True
                            if vad_fallback:
                                self._trace("vad_config_fallback", code=code)
                            if not resume_rejected and not vad_fallback:
                                detail = f"：{reason}" if reason else ""
                                self._report_error(f"Gemini Live 连接关闭（{code}{detail}）。")
                        break
                    if opcode in _CTRL_SKIP_OPCODES:
                        continue
                else:
                    raw = ws.recv()
                    if not raw:
                        break
                if isinstance(raw, (bytes, bytearray)):
                    raw = raw.decode("utf-8", "replace")
                msg = json.loads(raw)
                if isinstance(msg, dict):
                    self._handle(msg, ws=ws)
            except (ValueError, TypeError):
                continue
            except Exception as exc:
                if type(exc).__name__ in ("WebSocketTimeoutException", "TimeoutError", "timeout"):
                    continue
                if not self._closed and self._ws is ws:
                    name = type(exc).__name__
                    if name != "WebSocketConnectionClosedException":
                        self._report_error(f"Gemini Live 接收中断（{name}）：{exc}")
                break
        with self._state_lock:
            if self._ws is ws:
                self._alive = False
                self._ready.set()
                self._turn_done_ev.set()

    def _handle(self, obj: dict[str, Any], *, ws=None) -> None:
        if "error" in obj:
            err = obj.get("error") or {}
            status = ""
            if isinstance(err, dict):
                code = err.get("code") or err.get("status") or ""
                status = str(err.get("status") or "")
                msg = err.get("message") or ""
            else:
                code, msg = "", str(err)
            text = f"Gemini Live 服务端错误（{code}）：{msg}" if code else f"Gemini Live 服务端错误：{msg}"
            low = f"{code} {status} {msg}".lower()
            is_auth = any(w in low for w in _AUTH_ERR_WORDS)
            is_hard = any(w in low for w in _HARD_ERR_WORDS)
            vad_fallback = False
            with self._state_lock:
                if ws is not None and (ws is not self._ws or not self._alive):
                    return
                resume_rejected = (
                    not self._opened and self._connect_used_handle and not is_auth
                )
                vad_fallback = (
                    not self._opened
                    and not self._vad_config_disabled
                    and not self._connect_used_handle
                    and is_hard and not is_auth
                )
                if resume_rejected:
                    self._resume_handle = ""
                elif vad_fallback:
                    self._vad_config_disabled = True
                elif is_hard:
                    self._hard_failed = True
                self._alive = False
                self._ready.set()
                self._turn_done_ev.set()
            if vad_fallback:
                self._trace("vad_config_fallback", code=code)
            if not resume_rejected and not vad_fallback:
                self._report_error(text)
            return

        got_goaway = "goAway" in obj
        with self._state_lock:
            if ws is not None and (ws is not self._ws or not self._alive):
                return
            if "setupComplete" in obj:
                self._voice_active = None
                with self._final_lock:
                    self._zh_drafts.clear()
                    self._reset_soft_state_locked()
                self._watchdog.reset()
                self._opened = True
                self._ready.set()

            voice = obj.get("voiceActivity")
            if isinstance(voice, dict) and voice.get("type") in ("ACTIVITY_START", "ACTIVITY_END"):
                self._voice_active = voice["type"] == "ACTIVITY_START"
                self._trace("voice", state=voice["type"], offset_s=_parse_duration_s(voice.get("audioOffset")))

            sru = obj.get("sessionResumptionUpdate")
            if isinstance(sru, dict) and sru.get("resumable") is True:
                new_handle = str(sru.get("newHandle") or "").strip()
                if new_handle:
                    self._resume_handle = new_handle

            if got_goaway:
                goaway = obj.get("goAway")
                left = _parse_duration_s(goaway.get("timeLeft") if isinstance(goaway, dict) else None)
                deadline = time.monotonic() + (max(0.0, left - 2.0) if left is not None else 5.0)
                self._rotate_needed = True
                self._goaway_deadline = (
                    min(self._goaway_deadline, deadline)
                    if self._goaway_deadline > 0
                    else deadline
                )

        sc = obj.get("serverContent")
        if not isinstance(sc, dict):
            if got_goaway:
                self._maybe_rotate()
            return

        interim_obj = sc.get("interimInputTranscription")
        final_obj = sc.get("inputTranscription")
        turn_done = bool(sc.get("turnComplete") or sc.get("generationComplete"))
        chinese = self.source == "zh" or self.source.startswith("zh-")
        interim_text = (
            _normalize_text(interim_obj.get("text"), chinese=chinese)
            if isinstance(interim_obj, dict)
            else ""
        )
        # Occasionally a formatted generation (bullet plus bold heading)
        # appears in place of a transcript. Ignore only that interim, never
        # a final or ordinary foreign-language speech in automatic mode.
        if chinese and re.match(r"^[-*+]\s+\*\*.+?\*\*", interim_text):
            self._trace("discarded_interim", reason="formatted_list", chars=len(interim_text))
            interim_text = ""

        sink_call: tuple[Any, int, str] | None = None
        now = time.perf_counter()

        raw_final = (
            _normalize_text(final_obj.get("text"), chinese=chinese)
            if isinstance(final_obj, dict) else ""
        )
        with self._final_lock:
            if ws is not None and ws is not self._ws:
                return
            self._sync_awaiting_locked(now)
            final_text = ""
            verbatim = self._mode() == "VERBATIM"
            soft_turn_end = False
            if raw_final:
                history = self._smart_prev
                if not verbatim:
                    final_text = _smart_delta(self._smart_prev, raw_final, resumed=self._just_resumed)
                    if (chinese and not final_text and not self._just_resumed
                            and _smart_new_turn(self._smart_prev, raw_final, self._zh_drafts)):
                        final_text = raw_final
                    # 回退帧不能把已交付边界退回去。纯纠错可作为下轮参考，不另发一行。
                    if final_text or (
                        not self._smart_prev.startswith(raw_final)
                        and not _alnum_skeleton(self._smart_prev)[0].startswith(_alnum_skeleton(raw_final)[0])
                    ):
                        self._smart_prev = raw_final
                elif not (self._just_resumed and raw_final == self._resume_dedup_text):
                    if self._soft_consumed > 0 or self._soft_anchor:
                        # 服务端 final 覆盖了本回合全文：剥掉已软切交付的前缀，只留尾巴。
                        final_text = _soft_strip_final(
                            raw_final, self._soft_consumed, self._soft_anchor,
                        )
                    else:
                        final_text = raw_final
                    soft_turn_end = True
                self._just_resumed = False
                self._resume_dedup_text = ""

            if raw_final:
                self._raw_finals += 1
                self._trace("final", raw_chars=len(raw_final), delivered_chars=len(final_text))
            if final_text or (interim_text and interim_text != self._interim):
                self._last_text_at = time.monotonic()
                self._raw_updates += 1
                self._watchdog.progress()
            if raw_final or turn_done:
                self._zh_drafts.clear()
            # 空包、回退和续接重放均未产生新定稿，不能占用等待回填的段号或抹掉下一句。
            soft_keep_live = False
            if final_text:
                owner = self._awaiting.popleft()[0] if self._awaiting else None
                self._sync_awaiting_locked()
                pieces = _split_burst_final(final_text)
                self._last_emitted_final = final_text
                if owner is not None and self._sink is not None:
                    sink_call = (self._sink, owner, pieces[0])
                    if len(pieces) > 1:
                        self._turns.extend(pieces[1:])
                    if owner >= self._cur_seg or final_text.endswith(self._interim):
                        self._interim = ""
                    else:
                        soft_keep_live = True
                else:
                    self._interim = ""
                    self._turns.extend(pieces)
            elif raw_final and soft_turn_end:
                # 剥离后为空：整个回合都已由软切交付，不占 awaiting、不再入 turns。
                self._interim = ""
            if soft_turn_end and not soft_keep_live:
                self._reset_soft_state_locked()
            elif verbatim and turn_done and (self._soft_consumed > 0 or self._soft_anchor):
                # 回合结束但没有 final：把未消费的尾巴收成一个回合，避免被重放。
                tail = self._interim[self._soft_consumed:].strip()
                if tail:
                    self._turns.append(tail)
                self._interim = ""
                self._reset_soft_state_locked()
            if interim_text and not raw_final.endswith(interim_text):
                if chinese and (not self._zh_drafts or self._zh_drafts[-1] != interim_text):
                    self._zh_drafts.append(interim_text)
                self._interim = interim_text
                if verbatim:
                    if self._soft_consumed > 0:
                        self._soft_consumed = _realign_consumed(
                            interim_text, self._soft_consumed, self._soft_anchor,
                            cjk=_is_cjk_dominant(interim_text),
                        )
                    self._soft_cut_interim_locked()
                if self._last_partial_t:
                    self._decode_ms = (now - self._last_partial_t) * 1000.0
                self._last_partial_t = now
            if final_text or turn_done:
                self._turn_done_ev.set()

        if sink_call is not None:
            sink, owner, text = sink_call
            try:
                sink(owner, text, "")
            except Exception:
                pass
        if turn_done or got_goaway:
            self._maybe_rotate()

    # ------------------------------------------------------------------ 音频与接口
    def bind_final_sink(self, cb) -> None:
        with self._final_lock:
            self._sink = cb

    def set_segment(self, seg_id: int) -> None:
        with self._final_lock:
            self._cur_seg = int(seg_id)

    def reset(self) -> None:
        """本地换句时保留跨回合文本与进行中的草稿。"""

    def _current_text(self) -> str:
        with self._final_lock:
            if self._turns:
                self._turn_held = False
                return self._turns[0]
            rest = self._interim[self._soft_consumed:].strip()
            if not rest or self._mode() != "VERBATIM":
                self._turn_held = False
                return rest
            cjk = _is_cjk_dominant(rest)
            min_pos = max(0, len(self._shown_open) - (2 if cjk else 4))
            cand_pos, _ = (
                _find_zh_cut_candidate(rest, min_pos=min_pos)
                if cjk else _find_en_cut_candidate(rest, min_pos=min_pos)
            )
            if cand_pos:
                shown = rest[:cand_pos].strip()
                if len(shown) >= len(self._shown_open) - (2 if cjk else 4):
                    self._shown_open = shown
                    self._turn_held = True
                    return shown
            self._shown_open = rest
            self._turn_held = False
            return rest

    def _soft_cut_interim_locked(self) -> None:
        """VERBATIM 下把已稳定的 1–2 句软切成回合，不等服务端 final。"""
        if self._mode() != "VERBATIM":
            return
        while True:
            rest = self._interim[self._soft_consumed:]
            if not rest:
                break
            cjk = _is_cjk_dominant(rest)
            min_pos = max(0, len(self._shown_open) - (2 if cjk else 4))
            cut_pos, reason = (
                _find_zh_cut_candidate(rest, min_pos=min_pos)
                if cjk else _find_en_cut_candidate(rest, min_pos=min_pos)
            )
            if not cut_pos:
                break
            tail = rest[cut_pos:].strip()
            need_tail = SOFT_ZH_TRAIL_CHARS if cjk else SOFT_EN_TRAIL_CHARS
            if len(tail) < need_tail:
                break
            # 双包骨架稳定确认：防止刚蹦出的临时标点立刻被切出去
            cand_skel = _alnum_skeleton(rest[:cut_pos])[0]
            prev_skel = _alnum_skeleton(self._prev_rest)[0]
            if not cand_skel or not prev_skel.startswith(cand_skel):
                break
            piece = rest[:cut_pos].strip()
            if not piece:
                break
            self._turns.append(piece)
            self._soft_consumed += cut_pos
            while (self._soft_consumed < len(self._interim)
                   and self._interim[self._soft_consumed].isspace()):
                self._soft_consumed += 1
            anchor_len = 10 if cjk else 16
            self._soft_anchor = cand_skel[-anchor_len:]
            self._shown_open = ""
            self._turn_held = False
            self._prev_rest = ""
            self._trace("soft_cut", reason=reason, chars=len(piece))
        self._prev_rest = self._interim[self._soft_consumed:]

    def has_open_interim(self) -> bool:
        """当前回合是否存在尚未定稿的未消费草稿（供旁路 Hybrid VAD 防误发）。"""
        with self._final_lock:
            return bool(self._interim[self._soft_consumed:].strip()) and not self._turns

    def _send_live(self, ws, frames: list[bytes]) -> None:
        """管线线程直发，空帧是结束标记。整批发送或回队后才允许接收线程轮换。"""
        try:
            for idx, item in enumerate(frames):
                if item:
                    self._send_pcm(ws, item)
                else:
                    self._send_json(ws, self.stream_end_frame())
        except Exception as exc:
            with self._state_lock:
                if self._ws is ws:
                    self._alive = False
                if self._pcm_buf:
                    frames.append(bytes(self._pcm_buf))
                    self._pcm_buf.clear()
                self._requeue_front(frames[idx:])
                self._sending = False
            action = "推送音频" if item else "发送结束信号"
            self._report_error(f"Gemini Live {action}失败（{type(exc).__name__}）：{exc}")
            try:
                ws.close()
            except Exception:
                pass
            self._kick_connect()
        else:
            for item in frames:
                if item:
                    self._watch_stall(ws, item)
            with self._state_lock:
                self._sending = False
            self._maybe_rotate()

    def notify_speech_end(self) -> None:
        """仅在送过有效语音后刷出尾包并发送 audioStreamEnd。"""
        with self._state_lock:
            if self._closed or not self._audio_since_end:
                return
            ws = self._ws if self._alive and not self._flushing else None
            if ws is None:
                if self._pcm_buf:
                    self._pending.push(bytes(self._pcm_buf))
                    self._pcm_buf.clear()
                self._pending.mark_end()
                self._audio_since_end = False
                return
            tail = bytes(self._pcm_buf)
            self._pcm_buf.clear()
            self._audio_since_end = False
            self._sending = True
        self._send_live(ws, [tail, b""] if tail else [b""])

    def accept(self, samples: np.ndarray) -> str:
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        payload = _to_pcm16(arr)
        has_voice = _has_voice_signal(arr)
        chunks_to_send: list[bytes] = []
        ws = None
        need_connect = False

        with self._state_lock:
            if self._closed:
                return self._current_text()
            if has_voice:
                self._audio_since_end = True
            ws = self._ws if self._alive and not self._flushing else None
            if ws is None:
                if payload:
                    if self._pcm_buf:
                        self._pending.push(bytes(self._pcm_buf))
                        self._pcm_buf.clear()
                    self._pending.push(payload)
                need_connect = not self._hard_failed
            elif payload:
                self._pcm_buf.extend(payload)
                while len(self._pcm_buf) >= PCM_CHUNK_BYTES:
                    chunks_to_send.append(bytes(self._pcm_buf[:PCM_CHUNK_BYTES]))
                    del self._pcm_buf[:PCM_CHUNK_BYTES]
                if chunks_to_send:
                    self._sending = True

        if need_connect:
            self._kick_connect()
        elif ws is not None and chunks_to_send:
            self._send_live(ws, chunks_to_send)
        else:
            self._maybe_rotate()
        return self._current_text()

    def take_sentence_flag(self) -> bool:
        with self._final_lock:
            return bool(self._turns)

    def peek_turns(self) -> tuple[str, str, bool | None]:
        """续行前读取队首定稿、紧随其后的文字和服务端语音活动状态。"""
        with self._state_lock, self._final_lock:
            head = self._turns[0] if self._turns else ""
            following = self._turns[1] if len(self._turns) > 1 else self._interim
            return head, following, self._voice_active

    def take_final(self, seg_id: int, *, with_audio: bool = False):
        t0 = time.perf_counter()
        with self._final_lock:
            self._sync_awaiting_locked(t0)
            if self._turns:
                text = self._turns.popleft()
            else:
                if self._interim or self._audio_since_end:
                    sid = int(seg_id)
                    if all(existing != sid for existing, _ in self._awaiting):
                        self._awaiting.append((sid, t0))
                    self._sync_awaiting_locked()
                    # 旧段已收口等待迟到定稿，清空其残余草稿，避免下一段起段立刻继承旧句
                    self._interim = ""
                    self._reset_soft_state_locked()
                text = ""
        self._decode_ms = (time.perf_counter() - t0) * 1000.0
        if not text:
            return None
        return (text, "", None) if with_audio else (text, "")

    def result(self) -> str:
        """供 probe-engine 等单次调用取全部累积结果。"""
        t0 = time.perf_counter()
        with self._state_lock:
            has_pending_audio = bool(self._audio_since_end or self._pcm_buf)
        if has_pending_audio:
            with self._final_lock:
                self._turn_done_ev.clear()
            self.notify_speech_end()
            self._turn_done_ev.wait(1.5)
        with self._final_lock:
            parts = list(self._turns)
            self._turns.clear()
            tail = self._interim[self._soft_consumed:].strip()
            if tail:
                parts.append(tail)
            self._interim = ""
            self._reset_soft_state_locked()
            self._awaiting.clear()
            self._sync_awaiting_locked()
        self._decode_ms = (time.perf_counter() - t0) * 1000.0
        return join_text(parts).strip()

    @property
    def last_decode_ms(self) -> float:
        return self._decode_ms

    @property
    def dropped_ms(self) -> float:
        return self._pending.dropped_ms

    def close(self) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            self._hot_tail.clear()
            self._hard_failed = True
            ws = self._ws
            tail = bytes(self._pcm_buf)
            self._pcm_buf.clear()
            had_voice = self._audio_since_end
            self._audio_since_end = False
            alive = self._alive and not self._flushing and ws is not None
            with self._final_lock:
                waiting_tail = bool(had_voice or tail or self._interim or self._awaiting_seg is not None)
                if waiting_tail:
                    self._turn_done_ev.clear()
            self._pending.clear()
        try:
            if alive and waiting_tail:
                if had_voice:
                    if tail:
                        self._send_pcm(ws, tail)
                    self._send_json(ws, self.stream_end_frame())
                self._turn_done_ev.wait(1.0)
        except Exception:
            pass
        finally:
            with self._state_lock:
                self._alive = False
                self._ws = None
                self._ready.set()
                self._turn_done_ev.set()
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass


def build(cfg, on_error=None) -> GeminiTranscribeAsr:
    src = (cfg.mt.source_lang or "").strip().lower()
    if not src or src in ("auto", "自动", "autodetect"):
        src = (getattr(cfg.azure, "language", "") or cfg.asr.language or "zh").strip().lower()
    return GeminiTranscribeAsr(cfg.asr, cfg.gemini_transcribe, on_error, source_lang=src)
