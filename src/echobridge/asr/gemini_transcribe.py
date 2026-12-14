"""Gemini Transcribe Live 1 适配器：Gemini Live API 双向 WebSocket 流式转写。

协议依据：`https://aistudio.google.com/docs/live-api/live-transcribe`
- 端点：`wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent`
- 鉴权：请求头 `x-goog-api-key`（避免密钥出现在 URL、代理日志与报错堆栈中）
- 配置首帧：`setup.model = "models/gemini-transcribe-live-1"`、
  `setup.generationConfig.responseModalities = ["TEXT"]`、
  `setup.inputAudioTranscription = {languageCodes, mode, [customVocabulary]}`、
  `setup.sessionResumption = {[handle]}`（沿用模型默认端点检测，不覆写 VAD 参数）
- 输入音频：16kHz 16-bit mono PCM，按 100ms（3200 字节 / 1600 帧）攒包 base64 发送；
  本地停顿与停机时发送 `{"realtimeInput": {"audioStreamEnd": true}}` 通知本段音频结束。
- 服务端输出：
  - `serverContent.interimInputTranscription.text`：低延迟实时中间假设
  - `serverContent.inputTranscription.text`：定稿文本（VERBATIM 为单段定稿；SMART 为累计全文）
  - `sessionResumptionUpdate` / `goAway`：长会话句柄更新与连接到期续接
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
from ..subtitle import SENT_END, ends_with_sentence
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


def _stable_prefix(drafts: deque[str], final: str, history: str) -> str:
    """仅找被定稿整体跳过的完整前句，后半句继续用模型原文。"""
    if len(drafts) < 3:
        return ""
    target = _alnum_skeleton(final)[0]
    if len(target) < 12:
        return ""
    latest = drafts[-1]
    body, positions = _alnum_skeleton(latest)
    # 只在原生句界处查找唯一接续点。允许较长锚点里有一个字被定稿纠正。
    matches = []
    for i in range(len(body) - 11):
        if i and not latest[positions[i - 1] + 1:positions[i]].rstrip().endswith(tuple("。？！?!")):
            continue
        window = body[i:i + 20]
        if window.startswith(target[:12]) or (
            len(window) == 20 and len(target) >= 20
            and sum(a == b for a, b in zip(window, target)) >= 19
        ):
            matches.append(i)
    if len(matches) != 1 or matches[0] < 14:
        return ""
    at = matches[0]
    prefix = latest[:positions[at]].rstrip()
    if not re.search(r"[\u3400-\u9fff]", prefix):
        return ""
    # 句首、句尾只要与交付过的内容或定稿重合，就保留模型的改写。
    old = _alnum_skeleton(history)[0]
    if any(edge in old or edge in target for edge in (body[:8], body[at - 8:at])):
        return ""
    # 要求连续三次正文确实在变化，且都包含前句和紧随其后的定稿锚点。
    # 多语种自动识别时，不能把错误语种或只有末版才出现断句的草稿插入定稿。
    if not re.search(r"[\u3400-\u9fff]", target[:12]):
        return ""
    variants = set()
    for draft in drafts:
        text, marks = _alnum_skeleton(draft)
        if not text.startswith(body[:at + 12]):
            return ""
        if not draft[:marks[at]].rstrip().endswith(tuple("。？！?!")):
            return ""
        variants.add(text)
    return prefix if len(variants) == 3 else ""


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


class _SpeechProgress:
    """只按成功发出的有声包计时。网络积压后的快速补发、静音均不能单独触发换线。"""

    def __init__(self) -> None:
        self.levels: deque[float] = deque(maxlen=33)
        self.gaps: deque[float] = deque(maxlen=3)
        self.started = 0.0
        self.voiced = 0
        self.quiet_run = 0
        self.seen_text = False
        self.suspect = False
        self.last_slow = 0.0

    def progress(self) -> None:
        self.seen_text = True
        self.suspect = False
        self.started = 0.0
        self.voiced = 0
        self.quiet_run = 0

    def sent(self, pcm: bytes, now: float) -> bool:
        if len(pcm) != PCM_CHUNK_BYTES:
            return False
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
        level = float(np.sqrt(np.mean(samples * samples)))
        return self.observe_level(level, now)

    def observe_level(self, level: float, now: float) -> bool:
        self.levels.append(level)
        if level < 250:
            self.quiet_run += 1
            # 短气口（0.5s）不重计停滞时长，持续 ≥1.0s 真正静音才清零
            if self.quiet_run >= 10:
                self.voiced = 0
                self.suspect = False
                self.started = 0.0
            return False
        self.quiet_run = 0
        if not self.voiced:
            self.started = now
        self.voiced += 1
        gap = now - self.started
        # 一次停顿不应触发换线。只记有明显音量起伏的窗口，排除恒定底噪。
        if len(self.levels) < 18 or max(self.levels) < 1.8 * min(self.levels):
            return False
        self.suspect = self.voiced >= 30 and gap >= 2.9
        if self.voiced == 18 and gap >= 1.5:
            self.gaps.append(now)
        repeated = (len(self.gaps) == 3 and now - self.gaps[0] <= 20
                    and now - self.gaps[-1] <= 0.5)
        if self.seen_text and (repeated or (self.suspect and gap >= 5.9 and self.voiced >= 60)):
            self.last_slow = now
            return True
        return False

    def still_slow(self, now: float) -> bool:
        # 预连接期间若已恢复正常出字，别在之后的第一个停顿再打断健康会话。
        return bool(self.last_slow and now - self.last_slow <= 4.0)

    def hard_stalled(self, now: float) -> bool:
        """连续 ≥8.5s 有声无任何识别输出且停滞未恢复：不再无限苦等音量低谷，直接允许切线。"""
        return bool(
            self.seen_text and self.still_slow(now)
            and self.voiced >= 85 and (now - self.started) >= 8.5
        )

    def at_pause(self) -> bool:
        # 持续底噪下取近三秒相对音量低谷。仅用于选换线点，不做日常断句。
        if len(self.levels) < 33:
            return False
        levels = list(self.levels)
        return max(levels[-3:]) < max(250, 0.55 * sum(levels[:-3]) / 30)


class GeminiTranscribeAsr:
    """Gemini Transcribe Live 1 双向 WebSocket 流式识别适配器。"""

    name = "gemini_transcribe"
    uses_server_turns = True
    keep_server_turn_open = True
    server_turn_grace_s = 2.5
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

        self._progress = _SpeechProgress()
        self._voice_active: bool | None = None
        self._recovering = False
        self._recovery_after = 0.0
        self._standby_for = None
        self._cut = threading.Event()
        self._drain_done = threading.Event()
        self.recovery_count = 0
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

    def _sync_awaiting_locked(self, now: float | None = None) -> None:
        if now is not None:
            ttl = self.server_turn_grace_s + 1.5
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
        return {
            "setup": {
                "model": self._resolved_model(),
                "generationConfig": {"responseModalities": ["TEXT"]},
                "inputAudioTranscription": transcription,
                "sessionResumption": resumption,
            }
        }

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

    def _send_pcm(self, ws, pcm: bytes) -> None:
        self._send_json(ws, self.audio_frame(pcm))
        self._sent_bytes += len(pcm)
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

    def _watch_sent(self, ws, pcm: bytes) -> None:
        # 仅对中文长会话启用，且不干预已有 goAway / 重连流程。
        if not (self.source == "zh" or self.source.startswith("zh-")):
            return
        now = time.monotonic()
        with self._state_lock:
            if (self._closed or self._ws is not ws or not self._alive or self._rotate_needed
                    or not self._opened or now < self._recovery_after):
                return
            with self._final_lock:
                slow = self._progress.sent(pcm, now)
                if (self._standby_for is ws and self._audio_since_end and not self._awaiting
                        and self._progress.still_slow(now)
                        and (self._progress.at_pause() or self._progress.hard_stalled(now))):
                    self._flushing = True
                    self._connecting = True
                    self._drain_done.clear()
                    self._cut.set()
                    return
            if self._recovering or not slow:
                return
            self._recovering = True
            self._cut.clear()
        threading.Thread(target=self._recover, args=(ws,), name="gemini-asr-recover", daemon=True).start()

    def _recover(self, old) -> None:
        """先确认备用会话可用，低谷处收尾。收尾未获确认则将缓存交回原连接。"""
        standby = None
        retired = None
        active = old
        failed = None
        draining = False
        try:
            standby = self._dial()
            standby.send(json.dumps(self.setup_frame(resume_handle=""), ensure_ascii=False))
            if "setupComplete" not in json.loads(standby.recv()):
                return
            standby.settimeout(60)
            with self._state_lock:
                if self._closed or self._ws is not old or not self._alive or self._rotate_needed:
                    return
                self._standby_for = old
            self._cut.wait(5.0)
            with self._state_lock:
                self._standby_for = None
                if not self._cut.is_set() or self._closed or self._ws is not old:
                    return
                draining = True
                if not self._alive:
                    return
                # 发送到低谷的最后一整包已成功。余下的半包由 accept 保序送入 pending。
                self._audio_since_end = bool(self._pcm_buf)
                # 活动已经结束且没有待定原文时，服务端可能不再回 turnComplete。
                # 只给确认留一个短窗口，超时照常回原连接，不能阻塞后续音频数秒。
                with self._final_lock:
                    idle = self._voice_active is False and not self._interim and not self._awaiting
            timeout = 0.65 if idle else 3.5
            self._trace("drain_start", timeout_ms=round(timeout * 1000))
            self._send_json(old, self.stream_end_frame())
            confirmed = self._drain_done.wait(timeout)
            with self._state_lock:
                if self._closed or self._ws is not old or not self._alive:
                    return
                with self._final_lock:
                    idle_dead = idle and self._progress.hard_stalled(time.monotonic())
                    if ((confirmed or idle_dead) and not self._interim and not self._awaiting
                            and not self._rotate_needed):
                        retired = old
                        self._ws, standby = standby, None
                        self._voice_active = None
                        self._opened_at = time.monotonic()
                        self._resume_handle = ""
                        self._connect_used_handle = False
                        self._smart_prev = ""
                        self._zh_drafts.clear()
                        self._just_resumed = False
                        self._resume_dedup_text = ""
                        self._progress = _SpeechProgress()
                        self.recovery_count += 1
                active = self._ws
            self._trace("drain_end", confirmed=confirmed, switched=retired is not None)
            if retired is not None:
                threading.Thread(target=self._receive, args=(active,), name="gemini-asr-rx", daemon=True).start()
            if self._flush_pending(active):
                draining = False
        except Exception as exc:
            if draining:
                with self._state_lock:
                    if not self._closed and self._ws is active:
                        self._alive = False
                        failed = active
                self._report_error(f"Gemini Live 转写换线失败（{type(exc).__name__}）：{exc}")
        finally:
            with self._state_lock:
                self._standby_for = None
                self._recovering = False
                # 成功换线冷却 25s；未发生切换仅短冷却 6s，避免一次超时后 45s 失去停滞保护
                self._recovery_after = time.monotonic() + (25.0 if retired is not None else 6.0)
                if draining:
                    self._connecting = False
                    self._flushing = False
            for sock in (standby, retired, failed):
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass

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
                busy = bool(self._interim) or self._awaiting_seg is not None
            if (busy or self._audio_since_end) and not urgent:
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
                            with self._state_lock:
                                if ws is not self._ws or not self._alive:
                                    break
                                resume_rejected = (
                                    not self._opened
                                    and self._connect_used_handle
                                    and not is_auth
                                )
                                if resume_rejected:
                                    self._resume_handle = ""
                                elif is_hard:
                                    self._hard_failed = True
                            if not resume_rejected:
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
                self._drain_done.set()
                self._turn_done_ev.set()

    def _handle(self, obj: dict[str, Any], *, ws=None) -> None:
        if "error" in obj:
            err = obj.get("error") or {}
            if isinstance(err, dict):
                code = err.get("code") or err.get("status") or ""
                msg = err.get("message") or ""
            else:
                code, msg = "", str(err)
            text = f"Gemini Live 服务端错误（{code}）：{msg}" if code else f"Gemini Live 服务端错误：{msg}"
            low = f"{code} {msg}".lower()
            is_auth = any(w in low for w in _AUTH_ERR_WORDS)
            is_hard = any(w in low for w in _HARD_ERR_WORDS)
            with self._state_lock:
                if ws is not None and (ws is not self._ws or not self._alive):
                    return
                resume_rejected = (
                    not self._opened and self._connect_used_handle and not is_auth
                )
                if resume_rejected:
                    self._resume_handle = ""
                elif is_hard:
                    self._hard_failed = True
                self._alive = False
                self._ready.set()
                self._drain_done.set()
                self._turn_done_ev.set()
            if not resume_rejected:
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
                    self._progress = _SpeechProgress()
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
            if raw_final:
                history = self._smart_prev
                if self._mode() == "SMART":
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
                    final_text = raw_final
                if chinese and final_text and not self._just_resumed and not self._awaiting:
                    # 上一条补回的前句不在 SMART 原始累计串里，也不能重复送译。
                    known = history + self._last_emitted_final
                    final_text = _stable_prefix(self._zh_drafts, final_text, known) + final_text
                self._just_resumed = False
                self._resume_dedup_text = ""

            if raw_final:
                self._raw_finals += 1
                self._trace("final", raw_chars=len(raw_final), delivered_chars=len(final_text))
            if final_text or (interim_text and interim_text != self._interim):
                self._last_text_at = time.monotonic()
                self._raw_updates += 1
                self._progress.progress()
            if raw_final or turn_done:
                self._zh_drafts.clear()
            # 空包、回退和续接重放均未产生新定稿，不能占用等待回填的段号或抹掉下一句。
            if final_text:
                owner = self._awaiting.popleft()[0] if self._awaiting else None
                self._sync_awaiting_locked()
                self._last_emitted_final = final_text
                if owner is not None and self._sink is not None:
                    sink_call = (self._sink, owner, final_text)
                    if owner >= self._cur_seg or final_text.endswith(self._interim):
                        self._interim = ""
                else:
                    self._interim = ""
                    self._turns.append(final_text)
            if interim_text and not raw_final.endswith(interim_text):
                if chinese and (not self._zh_drafts or self._zh_drafts[-1] != interim_text):
                    self._zh_drafts.append(interim_text)
                self._interim = interim_text
                if self._last_partial_t:
                    self._decode_ms = (now - self._last_partial_t) * 1000.0
                self._last_partial_t = now
            if turn_done:
                self._drain_done.set()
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
                return self._turns[0]
            return self._interim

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
            if frames and frames[-1]:
                self._watch_sent(ws, frames[-1])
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
            if self._interim:
                parts.append(self._interim)
                self._interim = ""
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
            self._cut.set()
            self._drain_done.set()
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
                self._drain_done.set()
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
