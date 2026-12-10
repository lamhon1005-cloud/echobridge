"""Gemini 3.5 Transcribe Live 适配器：Gemini Live API 双向 WebSocket 流式转写。

协议依据：`https://aistudio.google.com/docs/live-api/live-transcribe`
- 端点：`wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent`
- 鉴权：请求头 `x-goog-api-key`（避免密钥出现在 URL、代理日志与报错堆栈中）
- 配置首帧：`setup.model = "models/gemini-3.5-transcribe-live"`、
  `setup.generationConfig.responseModalities = ["TEXT"]`、
  `setup.inputAudioTranscription = {languageCodes, mode, [customVocabulary]}`
- 输入音频：16kHz 16-bit mono PCM，按 100ms（3200 字节 / 1600 帧）攒包 base64 发送；
  本地 VAD 句尾触发 Hybrid VAD `{"realtimeInput": {"audioStreamEnd": true}}` 零等待定稿。
- 服务端输出：
  - `serverContent.interimInputTranscription.text`：低延迟实时中间假设
  - `serverContent.inputTranscription.text`：定稿文本（VERBATIM 为单段定稿；SMART 为累计全文）
"""

from __future__ import annotations

import base64
import difflib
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
from .base import join_text
from .link import Backoff, PendingAudio

MODEL = "gemini-3.5-transcribe-live"
DEFAULT_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
)

#: 内部短码 → Gemini 3.5 Transcribe Live 支持的 BCP-47 代码。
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
PENDING_MAX_BYTES = 32000 * 3   # 3 秒有界缓冲
SESSION_ROTATE_S = 540.0        # Live 转写单会话上限 10 分钟，9 分钟主动轮换
SOFT_CAP_CHARS = 650            # 超长连续无定稿时，遇句末标点提前顺势收口，减少硬撞 900 字劈词
HARD_CAP_CHARS = 900            # 连续无定稿时的兜底刷尾阈值
VAD_SILENCE_MS = 500            # 服务端 VAD 停顿阈值，早于本地最小静默阈值以便及时分段
_CJK_GAP_RE = re.compile(
    r"(?<=[\u3400-\u9fff\u3000-\u303f\uff00-\uffef])\s+(?=[\u3400-\u9fff\u3000-\u303f\uff00-\uffef])"
)
_CJK_CHAR_RE = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_LATIN_QM_EM_GLUE_RE = re.compile(r"(?<=[A-Za-z0-9])([?!])(?=[A-Za-z](?![A-Za-z0-9_-]*=))")
_LATIN_DOT_GLUE_RE = re.compile(r"(?<=[a-z]{2})\.(?=[A-Z][a-z])")
_CLOSE_OPCODES = frozenset((8,))
_CTRL_SKIP_OPCODES = frozenset((9, 10))
_KEY_QS_RE = re.compile(r"((?:[?&]|\b)(?:key|access_token)=)[^&\s]+", re.IGNORECASE)
_HDR_KEY_RE = re.compile(r"(x-goog-api-key\s*:\s*)\S+", re.IGNORECASE)
_HARD_CLOSE_CODES = frozenset((1002, 1003, 1007, 1008, 4001, 4003, 4401, 4403))
_HARD_ERR_WORDS = (
    "api key",
    "api_key",
    "permission_denied",
    "unauthenticated",
    "unauthorized",
    "forbidden",
    "invalid_argument",
    "not found",
    "401",
    "403",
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


def _slice_after_alnum(full: str, end_pos: int) -> str:
    while end_pos < len(full) and not full[end_pos].isalnum():
        end_pos += 1
    return full[end_pos:].strip()


def _smart_delta(prev: str, full: str) -> str:
    """在 SMART 模式下从累计全文提取本轮新增文本（不反向导入 subtitle.py）。

    Gemini SMART 模式可能在后续累计全文里回改早期单字，甚至凝练旧段落导致
    `len(full) < len(prev)`。先尝试前缀匹配，失败时再按 `prev` 尾部锚点与
    最后公共块定位边界，避免整轮新话被静默吞掉；纯删减或仅回改旧文仍返回空串。
    """
    p = (prev or "").strip()
    f = (full or "").strip()
    if not f:
        return ""
    if not p:
        return f
    if f == p:
        return ""
    if f.startswith(p):
        return f[len(p):].lstrip(" ,.;:!?，。；：！？、\n\r\t").strip()
    sp, _ = _alnum_skeleton(p)
    sf, pos_f = _alnum_skeleton(f)
    if not sp:
        return f
    if not sf:
        return ""
    if sf.startswith(sp):
        return _slice_after_alnum(f, pos_f[len(sp) - 1] + 1)
    # 纯删减/回退（新累计串是旧串前缀）不能当作新内容重发
    if sp.startswith(sf):
        return ""
    # 尾部锚点定位：兼容早期单字纠错及旧段落凝练变短
    min_anchor = 6 if _CJK_CHAR_RE.search(sp[-12:]) else 10
    min_anchor = min(min_anchor, len(sp))
    for anchor_len in range(min(24, len(sp)), min_anchor - 1, -1):
        tail = sp[-anchor_len:]
        idx = sf.rfind(tail)
        if idx >= 0:
            end_k = idx + anchor_len
            if end_k >= len(sf):
                return ""
            return _slice_after_alnum(f, pos_f[end_k - 1] + 1)
    # 末句被改写同时追加了新话轮：取最后一段足够长的共享块作为边界
    min_block = 4 if _CJK_CHAR_RE.search(sp) else 6
    blocks = difflib.SequenceMatcher(None, sp, sf, autojunk=False).get_matching_blocks()
    for a, b, size in reversed(blocks):
        if size < min_block:
            continue
        end_p = a + size
        end_f = b + size
        if end_f >= len(sf):
            return ""
        rem_f = len(sf) - end_f
        rem_p = len(sp) - end_p
        if rem_f >= 6 and (rem_f > rem_p or rem_p <= 4):
            return _slice_after_alnum(f, pos_f[end_f - 1] + 1)
        break
    return ""


def _strip_prev_tail(prev_final: str, interim: str) -> str:
    """剥掉新话轮 interim 开头偶尔回带的上一话轮定稿尾句（只用于草稿预览）。"""
    pf = (prev_final or "").strip()
    im = (interim or "").strip()
    if not pf or not im:
        return im
    sp, _ = _alnum_skeleton(pf)
    sf, pos_f = _alnum_skeleton(im)
    if not sp or not sf:
        return im
    min_k = 4 if _CJK_CHAR_RE.search(sf[:12]) else 10
    max_k = min(len(sp), len(sf), 24)
    for k in range(max_k, min_k - 1, -1):
        if sp.endswith(sf[:k]):
            if k >= len(sf):
                return ""
            return _slice_after_alnum(im, pos_f[k - 1] + 1)
    return im


def _sanitize_error(text: str, secret: str = "") -> str:
    s = str(text or "")
    if secret:
        s = s.replace(secret, "***")
    s = _KEY_QS_RE.sub(r"\1***", s)
    s = _HDR_KEY_RE.sub(r"\1***", s)
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", " ", s)
    return s.strip()[:240]


def _clean_cjk_spaces(text: str) -> str:
    """清除 CJK 字符及中文标点之间的多余空白，保留英文与中英边界空格。"""
    s = (text or "").strip()
    if not s:
        return ""
    return _CJK_GAP_RE.sub("", s).strip()


def _fix_latin_punct_spacing(text: str) -> str:
    """修复 VERBATIM/实时转写偶发的拉丁句末标点粘连（如 bearish?are / amazing.We），排除 URL、小数与缩写。"""
    s = (text or "").strip()
    if not s:
        return ""
    if "://" in s:
        parts = s.split(" ")
        fixed = [p if "://" in p else _fix_latin_punct_spacing(p) for p in parts]
        return " ".join(fixed)
    s = _LATIN_QM_EM_GLUE_RE.sub(r"\1 ", s)
    s = _LATIN_DOT_GLUE_RE.sub(". ", s)
    return s


def _clean_transcript(text: str) -> str:
    flat = re.sub(r"\s*\r?\n+\s*", " ", str(text or ""))
    return _fix_latin_punct_spacing(_clean_cjk_spaces(flat))


def _recover_smart_swallowed_tail(final_text: str, peak_interim: str) -> str:
    """SMART 模式定稿反吞段守卫：服务端定稿大幅丢弃本话轮已识别尾段时，提取被吞尾段补发。

    支持两种真实吞段形态：
    1. 短前文吞长尾（peak 骨架 >= final 的 1.35x 且多出 >= 40 字符）；
    2. 长前文吞整段尾句（即使相对倍率 < 1.6x，只要在最后共享锚块之后 peak 仍多出 >= 60 字符
       且至少包含 1 个完整句子，同时兼容 final 末尾补回中间问句的情况）。
    """
    ft = (final_text or "").strip()
    pk = (peak_interim or "").strip()
    if not ft or not pk or len(pk) - len(ft) < 40:
        return ""
    sf, _ = _alnum_skeleton(ft)
    sp, pos_p = _alnum_skeleton(pk)
    if len(sf) < 8:
        return ""
    ratio_ok = len(sp) >= int(len(sf) * 1.35)
    abs_ok = len(sp) - len(sf) >= 60
    if not (ratio_ok or abs_ok):
        return ""
    end_k = 0
    if sp.startswith(sf):
        end_k = len(sf)
    else:
        min_anchor = 6 if _CJK_CHAR_RE.search(sf[-12:]) else 10
        min_anchor = min(min_anchor, len(sf))
        search_limit = len(sp) - 25
        for anchor_len in range(min(24, len(sf)), min_anchor - 1, -1):
            tail = sf[-anchor_len:]
            idx = sp.find(tail, 0, max(0, search_limit))
            if idx >= 0 and idx + anchor_len <= search_limit:
                prefix_ratio = difflib.SequenceMatcher(
                    None, sf, sp[: idx + anchor_len], autojunk=False
                ).ratio()
                if prefix_ratio >= 0.65:
                    end_k = idx + anchor_len
                    break
        if end_k <= 0:
            # 兼容 final 末尾补回/润色了一句而把后续多句整段砍掉的形态：
            # 取最后一段足够长的共享锚块，确认锚块之后 peak 显著长于 final 的尾段。
            min_block = 6 if _CJK_CHAR_RE.search(sf) else 12
            blocks = difflib.SequenceMatcher(None, sf, sp, autojunk=False).get_matching_blocks()
            for a, b, size in reversed(blocks):
                if size < min_block:
                    continue
                end_f = a + size
                end_p = b + size
                rem_f = len(sf) - end_f
                rem_p = len(sp) - end_p
                if rem_p >= 60 and rem_p >= rem_f + 45 and (rem_f <= 45 or rem_p >= int(rem_f * 2.2)):
                    prefix_ratio = difflib.SequenceMatcher(
                        None, sf[:end_f], sp[:end_p], autojunk=False
                    ).ratio()
                    if prefix_ratio >= 0.55:
                        end_k = end_p
                        break
    if end_k <= 0 or end_k >= len(sp):
        return ""
    recovered = _slice_after_alnum(pk, pos_p[end_k - 1] + 1)
    if len(recovered) < 25:
        return ""
    # 绝对长度触发（比例 < 1.6x）时要求被吞尾段至少包含一句完整句子，避免普通口水词精简误触发
    if len(sp) < int(len(sf) * 1.6) and not any(p in recovered for p in ".?!。！？"):
        return ""
    # 防止 SMART 对末段去口水词改写时被误判为吞段：若 recovered 实词与 final 尾部明显重叠则不是吞段
    rec_words = {w for w in re.findall(r"[a-z]{3,}", recovered.lower())}
    if rec_words:
        tail_words = {w for w in re.findall(r"[a-z]{3,}", ft[-max(len(recovered) + 80, 200) :].lower())}
        if len(rec_words & tail_words) / len(rec_words) >= 0.35:
            return ""
    return recovered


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


class GeminiTranscribeAsr:
    """Gemini 3.5 Transcribe Live 双向 WebSocket 流式识别适配器。"""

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
                "Gemini 3.5 Transcribe Live 需要 Gemini API Key。\n"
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
        self._closed = False
        self._hard_failed = False
        self._opened_at = 0.0
        self._rotate_needed = False

        self._ready = threading.Event()
        self._turn_done_ev = threading.Event()
        self._pending = PendingAudio(PENDING_MAX_BYTES)
        self._backoff = Backoff()
        self._pcm_buf = bytearray()
        self._audio_since_end = False

        self._turns: deque[str] = deque()
        self._interim = ""
        self._turn_peak_interim = ""
        self._turn_peak_skel = ""
        self._smart_prev = ""
        self._smart_recovered_tail = ""
        self._last_final_text = ""
        self._cur_seg = 0
        self._awaiting: deque[tuple[int, float]] = deque()
        self._awaiting_peaks: dict[int, str] = {}
        self._awaiting_seg: int | None = None
        self._awaiting_since = 0.0
        self._sink = None
        self._last_cap_at = 0.0
        self._last_partial_t = 0.0
        self._decode_ms = 0.0

    def _sync_awaiting_locked(self, now: float | None = None) -> None:
        if now is not None:
            ttl = self.server_turn_grace_s + 1.5
            while self._awaiting and now - self._awaiting[0][1] > ttl:
                expired_seg, _ = self._awaiting.popleft()
                self._awaiting_peaks.pop(expired_seg, None)
        if self._awaiting:
            self._awaiting_seg, self._awaiting_since = self._awaiting[0]
        else:
            self._awaiting_seg = None
            self._awaiting_since = 0.0

    # ------------------------------------------------------------------ 协议构造
    def _api_key(self) -> str:
        return self.cfg.resolved_key()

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

    def setup_frame(self) -> dict[str, Any]:
        model = (self.cfg.model or MODEL).strip() or MODEL
        if not model.startswith("models/"):
            model = f"models/{model}"
        transcription: dict[str, Any] = {
            "languageCodes": self._language_codes(),
            "mode": self._mode(),
        }
        vocab = [str(p).strip() for p in (self.cfg.phrases or []) if str(p).strip()][:1000]
        if vocab:
            transcription["customVocabulary"] = vocab
        return {
            "setup": {
                "model": model,
                "generationConfig": {"responseModalities": ["TEXT"]},
                "inputAudioTranscription": transcription,
                "realtimeInputConfig": {
                    "automaticActivityDetection": {
                        "disabled": False,
                        "endOfSpeechSensitivity": "END_SENSITIVITY_HIGH",
                        "silenceDurationMs": VAD_SILENCE_MS,
                    }
                },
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

    # ------------------------------------------------------------------ 建连与轮换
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

    def _send_json(self, ws, obj: dict[str, Any]) -> None:
        raw = json.dumps(obj, ensure_ascii=False)
        with self._send_lock:
            ws.send(raw)

    def _connect_worker(self) -> None:
        ws = None
        ok = False
        try:
            import websocket

            url = self.url()
            hdrs = self.headers()
            proxy_opts = ws_proxy_options(url)
            ws = websocket.create_connection(
                url,
                header=hdrs,
                timeout=10,
                enable_multithread=True,
                **proxy_opts,
            )
            with self._state_lock:
                if self._closed:
                    return
                self._ws = ws
                self._opened = False
                self._opened_at = time.monotonic()
                self._rotate_needed = False
                self._ready.clear()
                self._alive = True
            with self._final_lock:
                # 新会话会重新开始 SMART 累计串，清空旧前缀以免误判
                self._smart_prev = ""
                self._smart_recovered_tail = ""
                self._turn_peak_interim = ""
                self._turn_peak_skel = ""
                self._awaiting_peaks.clear()
                self._last_final_text = ""
            self._send_json(ws, self.setup_frame())
            threading.Thread(
                target=self._receive, args=(ws,), name="gemini-asr-rx", daemon=True
            ).start()
            if not self._ready.wait(8.0) or not self._opened or not self._alive or self._closed:
                if self._alive and not self._closed and not self._hard_failed:
                    self._report_error("Gemini Live 转写未收到会话启动确认（setupComplete）。")
                return
            if hasattr(ws, "settimeout"):
                try:
                    ws.settimeout(60)
                except Exception:
                    pass
            while True:
                with self._state_lock:
                    if self._closed or not self._alive or self._ws is not ws:
                        return
                    chunks = self._pending.take()
                    if not chunks:
                        self._connecting = False
                        self._flushing = False
                        ok = True
                        self._backoff.ok()
                        return
                for is_audio, group in groupby(chunks, key=bool):
                    if not is_audio:
                        self._send_json(ws, self.stream_end_frame())
                        continue
                    blob = b"".join(group)
                    for i in range(0, len(blob), PCM_CHUNK_BYTES):
                        with self._state_lock:
                            if self._closed or not self._alive or self._ws is not ws:
                                return
                        self._send_json(ws, self.audio_frame(blob[i : i + PCM_CHUNK_BYTES]))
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
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:
                        pass
                self._backoff.fail()

    def _maybe_rotate(self) -> None:
        with self._state_lock:
            if (
                self._closed
                or not self._alive
                or self._connecting
                or self._flushing
                or self._ws is None
            ):
                return
            due = self._rotate_needed or (
                self._opened_at > 0 and time.monotonic() - self._opened_at >= SESSION_ROTATE_S
            )
            if not due:
                return
            with self._final_lock:
                busy = bool(self._interim) or self._awaiting_seg is not None
            if busy or self._audio_since_end:
                return
            old_ws = self._ws
            self._ws = None
            self._alive = False
            self._opened = False
            self._rotate_needed = False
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
                            is_hard = code in _HARD_CLOSE_CODES or any(
                                w in reason.lower() for w in _HARD_ERR_WORDS
                            )
                            if is_hard:
                                with self._state_lock:
                                    self._hard_failed = True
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
        if ws is not None and self._ws is not None and ws is not self._ws:
            return
        if "error" in obj:
            err = obj.get("error") or {}
            if isinstance(err, dict):
                code = err.get("code") or err.get("status") or ""
                msg = err.get("message") or ""
            else:
                code, msg = "", str(err)
            text = f"Gemini Live 服务端错误（{code}）：{msg}" if code else f"Gemini Live 服务端错误：{msg}"
            low = f"{code} {msg}".lower()
            with self._state_lock:
                if any(w in low for w in _HARD_ERR_WORDS):
                    self._hard_failed = True
                self._alive = False
                self._ready.set()
                self._turn_done_ev.set()
            self._report_error(text)
            return

        if "setupComplete" in obj:
            with self._state_lock:
                self._opened = True
                self._ready.set()
            return

        if "goAway" in obj:
            with self._state_lock:
                self._rotate_needed = True
            self._maybe_rotate()
            return

        sc = obj.get("serverContent")
        if not isinstance(sc, dict):
            return

        interim_obj = sc.get("interimInputTranscription")
        final_obj = sc.get("inputTranscription")
        turn_done = bool(sc.get("turnComplete") or sc.get("generationComplete"))
        interim_text = (
            _clean_transcript(str(interim_obj.get("text") or ""))
            if isinstance(interim_obj, dict)
            else ""
        )

        sink_call: tuple[Any, int, str] | None = None
        need_cap_end = False
        now = time.perf_counter()

        if isinstance(final_obj, dict):
            raw_final = _clean_transcript(str(final_obj.get("text") or ""))
            with self._final_lock:
                self._sync_awaiting_locked(now)
                smart_mode = self._mode() == "SMART"
                if smart_mode:
                    final_text = _smart_delta(self._smart_prev, raw_final)
                    self._smart_prev = raw_final
                    if final_text and self._smart_recovered_tail:
                        sr, _ = _alnum_skeleton(self._smart_recovered_tail)
                        sf_now, pos_now = _alnum_skeleton(final_text)
                        if sr and sf_now:
                            if sf_now.startswith(sr):
                                final_text = (
                                    _slice_after_alnum(final_text, pos_now[len(sr) - 1] + 1)
                                    if len(sf_now) > len(sr)
                                    else ""
                                )
                            else:
                                final_text = _strip_prev_tail(self._smart_recovered_tail, final_text)
                        self._smart_recovered_tail = ""
                else:
                    final_text = raw_final
                owner = self._awaiting.popleft()[0] if self._awaiting else None
                self._sync_awaiting_locked()
                peak_interim = (
                    self._awaiting_peaks.pop(owner, "") if owner is not None else ""
                ) or self._turn_peak_interim
                self._turn_peak_interim = ""
                self._turn_peak_skel = ""
                swallowed = (
                    _recover_smart_swallowed_tail(final_text, peak_interim)
                    if (smart_mode and final_text and peak_interim)
                    else ""
                )
                if final_text:
                    self._last_final_text = swallowed or final_text
                    if owner is not None and self._sink is not None:
                        sink_call = (self._sink, owner, final_text)
                        # 新话轮草稿已先到时，上一话轮迟到定稿不能抹掉当前话轮草稿
                        if owner < self._cur_seg and self._interim:
                            prev_skel, _ = _alnum_skeleton(final_text)
                            im_skel, _ = _alnum_skeleton(self._interim)
                            if im_skel and (prev_skel.startswith(im_skel) or prev_skel.endswith(im_skel)):
                                self._interim = ""
                            else:
                                self._interim = _strip_prev_tail(final_text, self._interim)
                        else:
                            self._interim = ""
                    else:
                        self._interim = ""
                        self._turns.append(final_text)
                    if swallowed:
                        self._smart_recovered_tail = swallowed
                        self._turns.append(swallowed)
                else:
                    self._interim = ""
                if interim_text and interim_text != final_text and not final_text.endswith(interim_text):
                    self._interim = _strip_prev_tail(self._last_final_text, interim_text)
                    if self._interim:
                        im_skel, _ = _alnum_skeleton(self._interim)
                        self._turn_peak_interim = self._interim
                        self._turn_peak_skel = im_skel
                self._turn_done_ev.set()
        else:
            with self._final_lock:
                self._sync_awaiting_locked(now)
                if interim_text:
                    cleaned_interim = _strip_prev_tail(self._last_final_text, interim_text)
                    self._interim = cleaned_interim
                    if cleaned_interim:
                        cur_skel, _ = _alnum_skeleton(cleaned_interim)
                        if len(cur_skel) >= len(self._turn_peak_skel):
                            self._turn_peak_interim = cleaned_interim
                            self._turn_peak_skel = cur_skel
                        if self._last_partial_t:
                            self._decode_ms = (now - self._last_partial_t) * 1000.0
                        self._last_partial_t = now
                        cap_hit = (
                            len(cleaned_interim) >= HARD_CAP_CHARS
                            or (len(cleaned_interim) >= SOFT_CAP_CHARS and cleaned_interim[-1] in ".?!。！？")
                        )
                        if cap_hit and now - self._last_cap_at >= 1.5:
                            self._last_cap_at = now
                            need_cap_end = True
                if turn_done:
                    self._turn_done_ev.set()

        if sink_call is not None:
            sink, owner, text = sink_call
            try:
                sink(owner, text, "")
            except Exception:
                pass
        if need_cap_end:
            self.notify_speech_end()
        if turn_done:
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

    def notify_speech_end(self) -> None:
        """Hybrid VAD：仅在送过有效语音后刷出尾包并发送 audioStreamEnd。"""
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
        try:
            if tail:
                self._send_json(ws, self.audio_frame(tail))
            self._send_json(ws, self.stream_end_frame())
        except Exception as exc:
            with self._state_lock:
                if self._ws is ws:
                    self._alive = False
            self._report_error(f"Gemini Live 发送结束信号失败（{type(exc).__name__}）：{exc}")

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

        if need_connect:
            self._kick_connect()
        elif ws is not None and chunks_to_send:
            for chunk in chunks_to_send:
                try:
                    self._send_json(ws, self.audio_frame(chunk))
                except Exception as exc:
                    with self._state_lock:
                        if self._ws is ws:
                            self._alive = False
                    self._report_error(f"Gemini Live 推送音频失败（{type(exc).__name__}）：{exc}")
                    try:
                        ws.close()
                    except Exception:
                        pass
                    break
        self._maybe_rotate()
        return self._current_text()

    def take_sentence_flag(self) -> bool:
        with self._final_lock:
            return bool(self._turns)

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
                    if self._turn_peak_interim:
                        self._awaiting_peaks[sid] = self._turn_peak_interim
                        self._turn_peak_interim = ""
                        self._turn_peak_skel = ""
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
        has_pending_audio = False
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
                        self._send_json(ws, self.audio_frame(tail))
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
