"""Gemini Transcribe Live 1 适配器：Gemini Live API 双向 WebSocket 流式转写。

协议依据：`https://aistudio.google.com/docs/live-api/live-transcribe`
- 端点：`wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent`
- 鉴权：请求头 `x-goog-api-key`（避免密钥出现在 URL、代理日志与报错堆栈中）
- 配置首帧：`setup.model = "models/gemini-transcribe-live-1"`、
  `setup.generationConfig.responseModalities = ["TEXT"]`、
  `setup.inputAudioTranscription = {languageCodes, mode, [customVocabulary]}`、
  `setup.sessionResumption = {[handle]}`、
  `setup.realtimeInputConfig.automaticActivityDetection = {disabled:false,
  startOfSpeechSensitivity:"START_SENSITIVITY_HIGH",
  endOfSpeechSensitivity:"END_SENSITIVITY_HIGH", silenceDurationMs:380}`
  （服务端以 INVALID_ARGUMENT / 1007 / 1008 拒绝时自动置 `_vad_config_disabled` 并以默认 setup 重连）
- 输入音频：16kHz 16-bit mono PCM，按 40ms（1280 字节 / 640 帧）攒包 base64 发送；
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
from dataclasses import dataclass
from itertools import groupby
from typing import Any
from urllib.parse import parse_qs, urlparse

import numpy as np

from ..config import AsrConfig, GeminiTranscribeConfig
from ..netprobe import ws_proxy_options
from ..subtitle import ABBREV, SENT_END, ends_with_sentence, open_tail
from . import gemini_soft_cut as _sc
from .base import join_text
from .link import Backoff, PendingAudio
from .gemini_soft_cut import (
    BURST_EN_TAIL_MIN,
    BURST_ZH_TAIL_MIN,
    SOFT_EN_MIN_CHARS,
    SOFT_EN_SETTLE_CHARS,
    SOFT_EN_SINGLE_CHARS,
    SOFT_EN_TICK_RELEASE,
    SOFT_EN_TRAIL_CHARS,
    SOFT_EN_UNPUNCT_CHARS,
    SOFT_ZH_MIN_CHARS,
    SOFT_ZH_TICK_RELEASE,
    SOFT_ZH_TRAIL_CHARS,
    SOFT_ZH_TWO_CHARS,
    SOFT_ZH_UNPUNCT_CHARS,
    SOFT_REPLAY_FINAL_EDITS_CAP,
    SOFT_REPLAY_FINAL_EDITS_EN,
    SOFT_REPLAY_FINAL_EDITS_ZH,
    SOFT_REPLAY_PREFIX_EN,
    SOFT_REPLAY_PREFIX_ZH,
    SOFT_REPLAY_RECENT_WINDOW,
    SOFT_REPLAY_SUB_EN,
    SOFT_REPLAY_SUB_ZH,
    _EN_SETTLED_DANGLING_MODIFIERS,
    _EN_SETTLED_DETERMINERS,
    _EN_SETTLED_EXPECTING,
    _EN_SETTLED_OPENERS,
    _EN_WORD_RE,
    _FORMATTED_LIST_RE,
    _LLM_COT_GARBAGE_FINAL_RE,
    _after_history,
    _alnum_skeleton,
    _analyze_soft_final_alignment,
    _anchored_prefix_end,
    _classify_truncation,
    _en_sentence_boundary_ok,
    _en_settled_end_ok,
    _find_en_cut_candidate,
    _find_zh_cut_candidate,
    _fuzzy_align_end,
    _has_unclosed_quantity_tail,
    _is_cjk_dominant,
    _is_meaningful_delta,
    _is_quantity_unit_boundary,
    _is_substantive_revision,
    _long_replay_prefix,
    _looks_like_replay,
    _map_span_in_raw,
    _normalize_text,
    _prefix_replay_skel,
    _realign_consumed,
    _revised_end,
    _smart_delta,
    _smart_new_turn,
    _soft_strip_final,
    _split_burst_final,
    _strip_duplicate_leading_qty_symbol,
    _strip_replayed_final_text,
    _zh_dangling_tail,
)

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

PCM_CHUNK_BYTES = 1280          # 40ms @ 16kHz 16-bit mono（640 frames，严格对齐 20ms 采集帧 × 2）
HOT_TAIL_CHUNKS = max(1, int(round(32000 / PCM_CHUNK_BYTES)))  # 1.0s 热尾窗口（25 帧）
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
VAD_SILENCE_MS = 380
#: 区分“真实新回合重复发言”与“同音频重发”的最小新语音推进字节数（400ms @ 16kHz 16-bit mono）
_NEW_TURN_AUDIO_BYTES = 12800


@dataclass
class _EndRequest:
    """一次 audioStreamEnd 物理发送请求的生命周期账单（跨直发、回队、冲刷、关闭唯一对账）。"""

    end_id: int
    turn_id: int
    had_tail: bool
    attempt: int = 0
    settled: bool = False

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
        self.chunk_bytes = int(round(32000 * self.chunk_s))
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
        if len(pcm) != self.chunk_bytes:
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
    #: 都按 40ms 稳定送给 Gemini，由服务端默认 VAD 自主断句。
    continuous_audio = True
    preferred_max_segment_s = 20.0

    def __init__(
        self,
        asr: AsrConfig,
        cfg: GeminiTranscribeConfig,
        on_error=None,
        *,
        source_lang: str = "",
        target_lang: str = "",
    ) -> None:
        if not cfg.ready():
            raise RuntimeError(
                "Gemini Transcribe Live 1 需要 Gemini API Key。\n"
                "请到 aistudio.google.com/apikey 申请，或设置环境变量 GEMINI_API_KEY。"
            )
        self.asr = asr
        self.cfg = cfg
        self.source = (source_lang or asr.language or "zh").strip().lower()
        self.target = (target_lang or "").strip().lower()
        self.on_error = on_error or (lambda _msg: None)
        self._init_stream_state()

    def _init_stream_state(self) -> None:
        # 严格全局锁顺序（防死锁）：_reconnect_lock -> _state_lock -> _final_lock -> _send_lock
        self._state_lock = threading.RLock()
        self._final_lock = threading.Lock()
        self._send_lock = threading.Lock()

        self._run_id = 1
        self._link_epoch = 0
        self._turn_id = 1
        self._next_delivery_id = 0
        self._packet_id = 0
        self._state_ver = 0
        self._voiced_bytes = 0
        self._turn_voiced_bytes = 0
        self._pending_replay_hold: dict[str, Any] | None = None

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

        self._watchdog = _StallWatchdog(chunk_s=PCM_CHUNK_BYTES / 32000.0)
        self._voice_active: bool | None = None
        self._recent_pcm: deque[bytes] = deque(maxlen=HOT_TAIL_CHUNKS)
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
        self._next_end_id = 0
        self._queued_ends: deque[_EndRequest] = deque()
        self._backoff = Backoff()
        self._pcm_buf = bytearray()
        self._audio_since_end = False

        self._turns: deque[str] = deque()
        self._turn_metas: deque[dict[str, Any]] = deque()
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
        self._meta_sink = None
        self._confirm_sink = None
        self._interim_sink = None
        self._last_partial_t = 0.0
        self._decode_ms = 0.0
        self._vad_config_disabled = False
        # 回合级软切与交付台账（受 `_final_lock` 保护）
        self._soft_consumed = 0      # 当前未结束回合 `_interim` 中已软切消费的字符偏移
        self._soft_anchor = ""       # 最近一次软切交付文本末尾的 alnum 骨架锚点
        self._raw_interim_packet = ""   # 当前 `_interim` 对应的原始未规范化包快照
        self._raw_interim_packet_id = 0  # 当前 `_interim` 对应的单调 packet_id
        self._raw_interim_cursor = 0     # 当前原始 interim 包中已软切消费到的字符偏移
        self._prev_rest = ""         # 上一包 interim 的未消费部分，用于双包稳定确认
        self._shown_open = ""        # 当前未封口段对外暴露的最长文本（无回退显示锁）
        self._turn_held = False      # 是否正锁定在已成型候选切点上等待尾缓冲
        self._held_packets = 0       # 候选切点已连续稳定确认的包数（真实 interim 包 / 空尾或长尾节拍）
        self._tick_held = 0          # 短尾候选仅由音频节拍累计的连续确认次数（不混入 _held_packets）
        self._prev_packet_rest = ""  # 上一个真实 interim 包后的未消费文本（识别服务端原样重发的停稳包）
        self._prev_tick_rest = ""    # 上一个音频节拍看到过的未消费文本（节拍只在文本停稳后才动手）
        self._soft_pending_consumed = 0   # take_final 占位落句时保留的已软切前缀偏移（待迟到 final 对账）
        self._soft_pending_anchor = ""    # 同上，已软切前缀末尾骨架锚点
        self._soft_pending_skel = ""      # 同上，已软切前缀完整骨架（迟到 final 改字时近似对账）
        self._turn_deliveries: list[dict[str, Any]] = []
        self._pending_turn_deliveries: list[dict[str, Any]] = []
        self._pending_turn_id = 0
        self._delivery_by_id: dict[int, dict[str, Any]] = {}
        self._delivery_order: deque[int] = deque()
        self._delivered_skels: deque[str] = deque(maxlen=32)  # 已交付文本的 alnum 骨架，用于识别服务端回放
        self._delivered_entries: deque[dict[str, Any]] = deque(maxlen=32)
        self._hot_replay_skels: deque[str] = deque(maxlen=12)
        self._hot_replay_until_bytes = 0
        self._replay_turn = False    # 当前新回合的 interim 是否在重复已交付文本（暂停展示与软切）

    def _reset_soft_state_locked(self) -> None:
        self._soft_consumed = 0
        self._soft_anchor = ""
        self._raw_interim_packet = ""
        self._raw_interim_packet_id = 0
        self._raw_interim_cursor = 0
        self._prev_rest = ""
        self._shown_open = ""
        self._turn_held = False
        self._held_packets = 0
        self._tick_held = 0
        self._prev_packet_rest = ""
        self._prev_tick_rest = ""
        self._replay_turn = False
        self._turn_voiced_bytes = 0
        self._pending_replay_hold = None
        self._turn_deliveries.clear()

    @property
    def pending_replay_hold(self) -> dict[str, Any] | None:
        """当前疑似跨回合旧包重现的待确认暂扣状态（只读副本）。"""
        with self._final_lock:
            return dict(self._pending_replay_hold) if self._pending_replay_hold is not None else None

    def _next_delivery_meta_locked(
        self,
        *,
        origin: str,
        source_span: tuple[int, int],
        is_true_server_final: bool,
        turn_id: int | None = None,
        parent_delivery_id: int | None = None,
        revision: int = 0,
        is_revision: bool = False,
        previous_text: str = "",
        link_epoch: int | None = None,
        packet_id: int | None = None,
        prev_source_span: tuple[int, int] | None = None,
        new_source_span: tuple[int, int] | None = None,
        truncated: bool = False,
        incomplete_reason: str = "",
    ) -> dict[str, Any]:
        self._next_delivery_id += 1
        tid = self._turn_id if turn_id is None else int(turn_id)
        epoch = self._link_epoch if link_epoch is None else int(link_epoch)
        pid = self._packet_id if packet_id is None else int(packet_id)
        norm_span = (int(source_span[0]), int(source_span[1]))
        norm_new_span = (
            (int(new_source_span[0]), int(new_source_span[1]))
            if new_source_span is not None
            else norm_span
        )
        norm_prev_span = (
            (int(prev_source_span[0]), int(prev_source_span[1]))
            if prev_source_span is not None
            else None
        )
        meta: dict[str, Any] = {
            "run": self._run_id,
            "link_epoch": epoch,
            "turn_id": tid,
            "delivery_id": self._next_delivery_id,
            "parent_delivery_id": parent_delivery_id,
            "origin": origin,
            "packet_id": pid,
            "source_span": norm_span,
            "prev_source_span": norm_prev_span,
            "new_source_span": norm_new_span,
            "revision": int(revision),
            "is_revision": bool(is_revision),
            "is_true_server_final": bool(is_true_server_final),
            "truncated": bool(truncated),
            "t_ns": time.monotonic_ns(),
        }
        if incomplete_reason:
            meta["incomplete_reason"] = str(incomplete_reason)
        if is_revision:
            meta["previous_text"] = previous_text
        return meta

    def _register_delivery_locked(self, text: str, meta: dict[str, Any]) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "delivery_id": meta["delivery_id"],
            "turn_id": meta["turn_id"],
            "seg_id": None,
            "text": text,
            "skel": _alnum_skeleton(text)[0],
            "packet_id": meta.get("packet_id", self._packet_id),
            "source_span": meta["source_span"],
            "revision": meta["revision"],
            "origin": meta["origin"],
        }
        did = rec["delivery_id"]
        self._delivery_by_id[did] = rec
        self._delivery_order.append(did)
        while len(self._delivery_order) > 64:
            old_id = self._delivery_order.popleft()
            self._delivery_by_id.pop(old_id, None)
        return rec

    def _enqueue_turn_locked(self, text: str, meta: dict[str, Any]) -> None:
        # 若外部测试手工修改过 _turns，先对齐队列长度
        while len(self._turn_metas) > len(self._turns):
            self._turn_metas.popleft()
        while len(self._turn_metas) < len(self._turns):
            idx = len(self._turn_metas)
            raw = self._turns[idx]
            self._turn_metas.append(self._next_delivery_meta_locked(
                origin="server_final",
                source_span=(0, len(raw)),
                is_true_server_final=True,
            ))
        self._turns.append(text)
        self._turn_metas.append(meta)

    def _pop_turn_locked(self) -> tuple[str, dict[str, Any]] | None:
        if not self._turns:
            self._turn_metas.clear()
            return None
        text = self._turns.popleft()
        if self._turn_metas:
            meta = self._turn_metas.popleft()
        else:
            meta = self._next_delivery_meta_locked(
                origin="server_final",
                source_span=(0, len(text)),
                is_true_server_final=True,
            )
        return text, meta

    def _update_queued_delivery_locked(self, target_delivery_id: int, new_text: str, rev_meta: dict[str, Any]) -> bool:
        """若被修订的软切交付仍在 _turns 待取队列中，直接原地更新，避免冗余输出。"""
        if len(self._turn_metas) != len(self._turns):
            return False
        for i, m in enumerate(self._turn_metas):
            if m.get("delivery_id") == target_delivery_id:
                turns_list = list(self._turns)
                metas_list = list(self._turn_metas)
                turns_list[i] = new_text
                updated = dict(m)
                updated.update({
                    "origin": rev_meta["origin"],
                    "packet_id": rev_meta.get("packet_id", updated.get("packet_id", 0)),
                    "source_span": rev_meta["source_span"],
                    "prev_source_span": rev_meta.get("prev_source_span", m.get("source_span")),
                    "new_source_span": rev_meta.get("new_source_span", rev_meta["source_span"]),
                    "revision": rev_meta["revision"],
                    "is_revision": True,
                    "revised_in_queue": True,
                    "parent_delivery_id": target_delivery_id,
                    "is_true_server_final": rev_meta["is_true_server_final"],
                    "truncated": bool(rev_meta.get("truncated", False)),
                    "t_ns": rev_meta["t_ns"],
                    "previous_text": rev_meta.get("previous_text", ""),
                })
                if rev_meta.get("incomplete_reason"):
                    updated["incomplete_reason"] = rev_meta["incomplete_reason"]
                else:
                    updated.pop("incomplete_reason", None)
                metas_list[i] = updated
                self._turns = deque(turns_list)
                self._turn_metas = deque(metas_list)
                rec = self._delivery_by_id.get(target_delivery_id)
                if rec is not None:
                    rec["text"] = new_text
                    rec["skel"] = _alnum_skeleton(new_text)[0]
                    rec["source_span"] = rev_meta["source_span"]
                    rec["packet_id"] = rev_meta.get("packet_id", rec.get("packet_id", 0))
                    rec["revision"] = rev_meta["revision"]
                return True
        return False

    def _remove_queued_delivery_locked(self, target_delivery_id: int) -> bool:
        """若被撤回的软切交付仍在 _turns 待取队列中，直接原地剔除。"""
        if len(self._turn_metas) != len(self._turns):
            return False
        for i, m in enumerate(self._turn_metas):
            if m.get("delivery_id") == target_delivery_id:
                turns_list = list(self._turns)
                metas_list = list(self._turn_metas)
                turns_list.pop(i)
                metas_list.pop(i)
                self._turns = deque(turns_list)
                self._turn_metas = deque(metas_list)
                return True
        return False

    def _confirm_queued_delivery_locked(self, target_delivery_id: int, new_span: tuple[int, int] | None) -> bool:
        """若被确认的软切交付仍在 _turns 待取队列中，原地升级为正式确认。"""
        if len(self._turn_metas) != len(self._turns):
            return False
        for i, m in enumerate(self._turn_metas):
            if m.get("delivery_id") == target_delivery_id:
                metas_list = list(self._turn_metas)
                updated = dict(m)
                updated["origin"] = "server_final"
                updated["is_true_server_final"] = True
                if new_span is not None and new_span[1] > new_span[0]:
                    updated["source_span"] = tuple(new_span)
                    updated["new_source_span"] = tuple(new_span)
                metas_list[i] = updated
                self._turn_metas = deque(metas_list)
                return True
        return False

    def _remember_delivered(self, pieces) -> None:
        """记录已交付文本骨架及音频水位（调用方必须已持有 `_final_lock`）。"""
        for piece in pieces:
            sk = _alnum_skeleton(piece or "")[0]
            if len(sk) >= min(SOFT_REPLAY_PREFIX_ZH, SOFT_REPLAY_PREFIX_EN):
                self._delivered_skels.append(sk)
                self._delivered_entries.append({
                    "skel": sk,
                    "text": (piece or "").strip(),
                    "voiced_bytes": self._voiced_bytes,
                    "turn_id": self._turn_id,
                    "link_epoch": self._link_epoch,
                })

    def _record_hot_replay_locked(self, extra_texts=(), *, hot_bytes: int = 0) -> None:
        """重连或热尾重播时，将近期交付骨架登记入热尾回放保护窗口（须持 `_final_lock`）。"""
        for sk in list(self._delivered_skels)[-SOFT_REPLAY_RECENT_WINDOW:]:
            if sk and (not self._hot_replay_skels or self._hot_replay_skels[-1] != sk):
                self._hot_replay_skels.append(sk)
        for text in extra_texts:
            sk = _alnum_skeleton(text or "")[0]
            if len(sk) >= min(SOFT_REPLAY_PREFIX_ZH, SOFT_REPLAY_PREFIX_EN):
                self._hot_replay_skels.append(sk)
        span = max(_NEW_TURN_AUDIO_BYTES, hot_bytes * 2)
        self._hot_replay_until_bytes = max(
            self._hot_replay_until_bytes, self._voiced_bytes + span,
        )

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
        src = (self.source or "").strip().lower()
        dst = (self.target or "").strip().lower()
        if getattr(self.cfg, "auto_language", False):
            # 开启自动多语种时，若已明确同传双语方向（如 zh <-> en），下发双语 BCP-47 提示：
            # 实测保留混说自动识别能力的同时，省去全语种 LID 探测约 235ms 首字延迟。
            codes: list[str] = []
            for lang in (src, dst):
                if lang and lang not in ("auto", "自动", "autodetect"):
                    code = LOCALE.get(lang, "")
                    if code and code not in codes:
                        codes.append(code)
            return codes if len(codes) >= 2 else []
        if not src or src in ("auto", "自动", "autodetect"):
            return []
        return [LOCALE.get(src, src)]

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
                    "startOfSpeechSensitivity": "START_SENSITIVITY_HIGH",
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

    def _new_end_request_locked(self, *, had_tail: bool) -> _EndRequest:
        """分配新的结束请求 ID（须持 `_state_lock`）。"""
        self._next_end_id += 1
        return _EndRequest(
            end_id=self._next_end_id,
            turn_id=self._turn_id,
            had_tail=bool(had_tail),
        )

    def _emit_end_event(
        self,
        req: _EndRequest,
        *,
        stage: str,
        link_epoch: int,
        attempt: int | None = None,
        t_ns: int | None = None,
        error: str = "",
    ) -> None:
        fields: dict[str, Any] = {
            "end_id": req.end_id,
            "turn_id": req.turn_id,
            "link_epoch": int(link_epoch),
            "attempt": req.attempt if attempt is None else int(attempt),
            "stage": stage,
            "had_tail": req.had_tail,
            "t_ns": time.monotonic_ns() if t_ns is None else int(t_ns),
        }
        if error:
            fields["error"] = _sanitize_error(error, self._api_key())
        self._trace("stream_end_event", **fields)

    def _send_stream_end(self, ws, req: _EndRequest) -> None:
        """统一物理发送 audioStreamEnd：仅当本机 `_send_json` 成功返回才记 sent。"""
        with self._state_lock:
            epoch = self._link_epoch
            req.attempt += 1
            attempt = req.attempt
        try:
            self._send_json(ws, self.stream_end_frame())
        except Exception as exc:
            self._emit_end_event(
                req,
                stage="failed",
                link_epoch=epoch,
                attempt=attempt,
                error=f"{type(exc).__name__}: {exc}",
            )
            raise
        req.settled = True
        t_ns = time.monotonic_ns()
        self._emit_end_event(
            req, stage="sent", link_epoch=epoch, attempt=attempt, t_ns=t_ns,
        )
        self._trace(
            "stream_end_sent",
            end_id=req.end_id,
            turn_id=req.turn_id,
            link_epoch=epoch,
            attempt=attempt,
            had_tail=req.had_tail,
            t_ns=t_ns,
        )

    def _pending_end_count_locked(self) -> int:
        with self._pending._lock:
            return sum(1 for item in self._pending._items if not item)

    def _pending_push_locked(self, data: bytes) -> list[_EndRequest]:
        """向 _pending 追加音频并同步检测因有界溢出被裁剪的结束标记（须持 `_state_lock`）。"""
        if not data:
            return []
        self._pending.push(data)
        live_ends = self._pending_end_count_locked()
        dropped: list[_EndRequest] = []
        while len(self._queued_ends) > live_ends:
            req = self._queued_ends.popleft()
            req.settled = True
            dropped.append(req)
        return dropped

    def _pending_mark_end_locked(self, req: _EndRequest) -> str:
        """向 _pending 追加结束标记并返回 'queued' 或 'coalesced'（须持 `_state_lock`）。"""
        before = self._pending_end_count_locked()
        self._pending.mark_end()
        after = self._pending_end_count_locked()
        if after > before:
            self._queued_ends.append(req)
            return "queued"
        req.settled = True
        return "coalesced"

    def _pending_take_locked(self) -> tuple[list[bytes], list[_EndRequest]]:
        chunks = self._pending.take()
        ends = list(self._queued_ends)
        self._queued_ends.clear()
        return chunks, ends

    def _pending_clear_locked(self) -> list[_EndRequest]:
        self._pending.clear()
        dropped = list(self._queued_ends)
        self._queued_ends.clear()
        for req in dropped:
            req.settled = True
        return dropped

    def _requeue_front(
        self, items: list[bytes], end_reqs: list[_EndRequest] | None = None,
    ) -> None:
        """发送中断时把未发出的音频/结束标记保序放回待发队列最前面，并同步结束请求账单。"""
        if not items:
            return
        requeue_events: list[tuple[_EndRequest, str, int, str]] = []
        req_iter = iter(end_reqs or ())
        with self._state_lock:
            epoch = self._link_epoch
            newer_chunks, newer_ends = self._pending_take_locked()
            newer_iter = iter(newer_ends)
            for chunk in items:
                if chunk:
                    for dropped in self._pending_push_locked(chunk):
                        requeue_events.append((dropped, "dropped", epoch, "queue_overflow"))
                else:
                    req = next(req_iter, None)
                    if req is None:
                        req = self._new_end_request_locked(had_tail=False)
                    stage = self._pending_mark_end_locked(req)
                    requeue_events.append((req, stage, epoch, ""))
            for chunk in newer_chunks:
                if chunk:
                    for dropped in self._pending_push_locked(chunk):
                        requeue_events.append((dropped, "dropped", epoch, "queue_overflow"))
                else:
                    req = next(newer_iter, None)
                    if req is None:
                        req = self._new_end_request_locked(had_tail=False)
                    stage = self._pending_mark_end_locked(req)
                    if stage == "coalesced":
                        requeue_events.append((req, "coalesced", epoch, ""))
        for req, stage, ep, err in requeue_events:
            self._emit_end_event(req, stage=stage, link_epoch=ep, error=err)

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
                epoch = self._link_epoch
                chunks, end_reqs = self._pending_take_locked()
                if not chunks:
                    self._connecting = False
                    self._flushing = False
                    self._backoff.ok()
                    return True
            frames: list[bytes] = []
            frame_ends: list[_EndRequest | None] = []
            coalesced: list[_EndRequest] = []
            req_iter = iter(end_reqs)
            for is_audio, group in groupby(chunks, key=bool):
                if not is_audio:
                    group_list = list(group)
                    group_reqs: list[_EndRequest] = []
                    for _ in group_list:
                        r = next(req_iter, None)
                        if r is None:
                            with self._state_lock:
                                r = self._new_end_request_locked(had_tail=False)
                        group_reqs.append(r)
                    frames.append(b"")
                    frame_ends.append(group_reqs[0])
                    for extra in group_reqs[1:]:
                        extra.settled = True
                        coalesced.append(extra)
                    continue
                blob = b"".join(group)
                for i in range(0, len(blob), PCM_CHUNK_BYTES):
                    frames.append(blob[i : i + PCM_CHUNK_BYTES])
                    frame_ends.append(None)
            for extra in coalesced:
                self._emit_end_event(extra, stage="coalesced", link_epoch=epoch)
            for idx, item in enumerate(frames):
                with self._state_lock:
                    if self._closed or not self._alive or self._ws is not ws:
                        rem_ends = [r for r in frame_ends[idx:] if r is not None]
                        self._requeue_front(frames[idx:], rem_ends)
                        return False
                try:
                    if item:
                        self._send_pcm(ws, item)
                        self._soft_cut_on_audio_tick(ws, item)
                    else:
                        req = frame_ends[idx]
                        if req is None:
                            with self._state_lock:
                                req = self._new_end_request_locked(had_tail=False)
                        self._send_stream_end(ws, req)
                except Exception as exc:
                    if item and idx + 1 < len(frame_ends) and frame_ends[idx + 1] is not None:
                        tail_req = frame_ends[idx + 1]
                        assert tail_req is not None
                        with self._state_lock:
                            tail_req.attempt += 1
                            ep = self._link_epoch
                        self._emit_end_event(
                            tail_req,
                            stage="failed",
                            link_epoch=ep,
                            error=f"tail_send_failed: {type(exc).__name__}: {exc}",
                        )
                    rem_ends = [r for r in frame_ends[idx:] if r is not None]
                    self._requeue_front(frames[idx:], rem_ends)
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
            dropped_ends: list[_EndRequest] = []
            drop_epoch = 0
            try:
                with self._final_lock:
                    # 1) 未定稿的 interim 先提交收口，不丢已识别出的字（只取未软切过的尾巴）。
                    committed = ""
                    if self._interim:
                        committed = self._interim[self._soft_consumed:].strip()
                        self._interim = ""
                        if committed:
                            meta = self._next_delivery_meta_locked(
                                origin="stop_placeholder",
                                source_span=(self._soft_consumed, self._soft_consumed + len(committed)),
                                is_true_server_final=False,
                            )
                            self._register_delivery_locked(committed, meta)
                            self._enqueue_turn_locked(committed, meta)
                            self._remember_delivered((committed,))
                    self._soft_pending_consumed = 0
                    self._soft_pending_anchor = ""
                    self._soft_pending_skel = ""
                    self._pending_turn_deliveries.clear()
                    self._pending_turn_id = 0
                    self._reset_soft_state_locked()
                    self._turn_id += 1
                    self._state_ver += 1
                with self._state_lock:
                    # 3) 只保留最近 <=1.0s 热尾音频。
                    hot = list(self._recent_pcm)[-HOT_TAIL_CHUNKS:]
                    self._hot_tail = deque(hot)
                    # 2) 立即关闭卡死旧连接并清空续接句柄，开全新连接。
                    old_ws = self._ws
                    self._ws = None
                    self._link_epoch += 1
                    drop_epoch = self._link_epoch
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
                        self._record_hot_replay_locked(
                            hot_bytes=sum(len(c) for c in hot),
                        )
                        self._state_ver += 1
                    if self._pcm_buf:
                        dropped_ends.extend(self._pending_push_locked(bytes(self._pcm_buf)))
                        self._pcm_buf.clear()
                    self._watchdog.reset()
                    self.recovery_count += 1
                    self.stall_reconnects += 1
                for req in dropped_ends:
                    self._emit_end_event(
                        req, stage="dropped", link_epoch=drop_epoch, error="queue_overflow",
                    )
                if old_ws is not None:
                    try:
                        old_ws.close()
                    except Exception:
                        pass
                self._trace(
                    "stall_reconnect",
                    recovery_count=self.recovery_count,
                    stall_ms=round(self._watchdog.stall_s * 1000),
                    hot_ms=round(len(hot) * PCM_CHUNK_BYTES / 32.0),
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
                self._link_epoch += 1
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
                    self._record_hot_replay_locked(
                        (self._last_emitted_final,) if self._last_emitted_final else (),
                    )
                else:
                    # 全新会话会重新开始 SMART 累计串，清空旧前缀以免误判
                    self._smart_prev = ""
                    self._just_resumed = False
                    self._resume_dedup_text = ""
                self._state_ver += 1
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
        dropped_ends: list[_EndRequest] = []
        drop_epoch = 0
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
                dropped_ends = self._pending_push_locked(bytes(self._pcm_buf))
                self._pcm_buf.clear()
            old_ws = self._ws
            self._ws = None
            self._link_epoch += 1
            drop_epoch = self._link_epoch
            self._alive = False
            self._opened = False
            self._rotate_needed = False
            self._goaway_deadline = 0.0
            self._backoff.ok()
        for req in dropped_ends:
            self._emit_end_event(
                req, stage="dropped", link_epoch=drop_epoch, error="queue_overflow",
            )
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

    def _build_replay_history_snap(self, snap: dict[str, Any], *, for_mid_turn_tail: bool = False) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """基于不可变快照构造 (普通最近回放候选骨架, 热尾显式重播骨架)，完全无锁。"""
        hot_skels: tuple[str, ...] = ()
        if snap["hot_replay_skels"] and snap["voiced_bytes"] <= snap["hot_replay_until_bytes"]:
            hot_skels = snap["hot_replay_skels"]
        entries = list(snap["delivered_entries"])
        # 兼容外部测试直接向 _delivered_skels 追加骨架而未走 _remember_delivered 的情况
        if len(snap["delivered_skels"]) > len(entries):
            known = {e["skel"] for e in entries}
            for sk in snap["delivered_skels"]:
                if sk not in known:
                    entries.append({"skel": sk, "voiced_bytes": 0, "turn_id": 0, "link_epoch": 0})
                    known.add(sk)
        recent = entries[-SOFT_REPLAY_RECENT_WINDOW:]
        if for_mid_turn_tail or hot_skels:
            return tuple(e["skel"] for e in recent if e.get("skel")), hot_skels
        cur_voiced = snap["voiced_bytes"]
        filtered: list[str] = []
        for entry in recent:
            sk = entry.get("skel") or ""
            if not sk:
                continue
            # 若自上次交付后录入了 >= 400ms 全新有声语音且不处于热尾重播窗口，
            # 说明说话人在新回合对着麦克风真又说了一遍，不把新回合重复误杀成回放。
            audio_delta = cur_voiced - int(entry.get("voiced_bytes", 0))
            if audio_delta >= _NEW_TURN_AUDIO_BYTES:
                continue
            filtered.append(sk)
        return tuple(filtered), hot_skels

    def _compute_handle_work(
        self,
        snap: dict[str, Any],
        raw_final: str,
        interim_text: str,
        turn_done: bool,
        chinese: bool,
        raw_final_orig: str = "",
    ) -> dict[str, Any]:
        """完全锁外执行 `_handle` 的全部文本对齐、DP 回放剥离与修订判定。"""
        verbatim = snap["mode"] == "VERBATIM"
        final_text = ""
        soft_turn_end = False
        new_smart_prev = snap["smart_prev"]
        update_smart_prev = False
        revision_info: dict[str, Any] | None = None
        reconcile_actions: list[dict[str, Any]] = []
        tail_offset = 0
        final_origin = "server_final"
        traces: list[tuple[str, dict[str, Any]]] = []
        used_pending_deliveries = False

        active_deliveries = snap["turn_deliveries"]
        consumed = snap["soft_consumed"]
        anchor = snap["soft_anchor"]
        prefix_skel = ""
        if raw_final:
            if not verbatim:
                final_text = _sc._smart_delta(
                    snap["smart_prev"], raw_final, resumed=snap["just_resumed"],
                )
                if (
                    chinese
                    and not final_text
                    and not snap["just_resumed"]
                    and _sc._smart_new_turn(
                        snap["smart_prev"], raw_final, deque(snap["zh_drafts"]),
                    )
                ):
                    final_text = raw_final
                if final_text or (
                    not snap["smart_prev"].startswith(raw_final)
                    and not _sc._alnum_skeleton(snap["smart_prev"])[0].startswith(
                        _sc._alnum_skeleton(raw_final)[0]
                    )
                ):
                    new_smart_prev = raw_final
                    update_smart_prev = True
            elif not (snap["just_resumed"] and raw_final == snap["resume_dedup_text"]):
                if consumed > 0:
                    src = snap["interim"]
                    if src:
                        prefix_skel = _sc._alnum_skeleton(
                            src[:min(consumed, len(src))]
                        )[0]
                    else:
                        prefix_skel = snap["soft_pending_skel"]
                if consumed <= 0 and not anchor and snap["soft_pending_anchor"]:
                    consumed = snap["soft_pending_consumed"]
                    anchor = snap["soft_pending_anchor"]
                    prefix_skel = snap["soft_pending_skel"]
                    if snap["pending_turn_deliveries"]:
                        active_deliveries = snap["pending_turn_deliveries"]
                        used_pending_deliveries = True
                if consumed > 0 or anchor or active_deliveries:
                    if active_deliveries:
                        reconciled = _sc.reconcile_turn_deliveries(
                            raw_final,
                            active_deliveries,
                            raw_final_orig=raw_final_orig,
                        )
                        final_text = str(reconciled["tail"])
                        tail_offset = int(reconciled["tail_offset"])
                        reconcile_actions = list(reconciled["actions"])  # type: ignore[arg-type]
                        for act in reconcile_actions:
                            if act.get("kind") == "revise":
                                d_rec = act["delivery"]
                                rev_txt = str(act["text"])
                                new_rev_span = tuple(act["new_span"])
                                revision_info = {
                                    "target_delivery_id": d_rec["delivery_id"],
                                    "turn_id": d_rec["turn_id"],
                                    "previous_text": d_rec["text"],
                                    "revised_text": rev_txt,
                                    "source_span": d_rec["source_span"],
                                    "prev_source_span": d_rec["source_span"],
                                    "new_source_span": new_rev_span,
                                    "used_pending": used_pending_deliveries,
                                }
                    else:
                        aligned = _sc._analyze_soft_final_alignment(
                            raw_final,
                            consumed,
                            anchor,
                            prefix_skel=prefix_skel,
                            last_piece="",
                            prior_prefix_skel="",
                        )
                        final_text = str(aligned["tail"])
                        tail_offset = int(aligned["tail_offset"])
                else:
                    final_text = raw_final
                soft_turn_end = True

            # 跨包重复孤立 %/‰ 保护（问题 07）：前缀已含 %/‰ 时，后包开头孤立重复同一符号不单独成行
            if final_text:
                prev_qty_ref = (
                    revision_info["revised_text"]
                    if revision_info is not None
                    else str(snap.get("last_emitted_final") or "")
                )
                cleaned_qty_tail = _sc._strip_duplicate_leading_qty_symbol(final_text, prev_qty_ref)
                if cleaned_qty_tail != final_text:
                    final_text = cleaned_qty_tail

            # 服务端回放守卫（锁外执行 DP，受最近 6 条窗口与音频推进/热尾凭据约束）
            if final_text:
                normal_hist, hot_hist = self._build_replay_history_snap(snap)
                replay_hit = False
                kept = final_text
                hit_source = ""
                if hot_hist:
                    kept_hot, hit_hot = _sc._strip_replayed_final_text(
                        kept, hot_hist, allow_remote=True,
                    )
                    if hit_hot:
                        kept = kept_hot
                        replay_hit = True
                        hit_source = "hot_tail"
                if kept and normal_hist:
                    kept_norm, hit_norm = _sc._strip_replayed_final_text(
                        kept, normal_hist, recent_window=SOFT_REPLAY_RECENT_WINDOW,
                    )
                    if hit_norm:
                        kept = kept_norm
                        replay_hit = True
                        if not hit_source:
                            hit_source = "recent"
                if replay_hit:
                    traces.append((
                        "replay_final",
                        {
                            "raw_chars": len(raw_final),
                            "kept_chars": len(kept),
                            "source": hit_source,
                        },
                    ))
                    final_text = kept
                    if kept and (
                        (hot_hist and _sc._long_replay_prefix(kept, hot_hist, allow_remote=True))
                        or (normal_hist and _sc._long_replay_prefix(kept, normal_hist))
                    ):
                        traces.append(("replay_final_long_prefix", {"chars": len(kept)}))
                        kept = ""
                        final_text = ""
                    if not kept:
                        rest = snap["interim"][snap["soft_consumed"]:].strip()
                        rest_skel = _sc._alnum_skeleton(rest)[0]
                        rest_min = (
                            SOFT_REPLAY_SUB_ZH
                            if _sc._is_cjk_dominant(rest) else SOFT_REPLAY_SUB_EN
                        )
                        check_hist = hot_hist + normal_hist
                        if (
                            rest
                            and len(rest_skel) >= rest_min
                            and not _sc._prefix_replay_skel(
                                rest_skel, check_hist, rest, allow_remote=bool(hot_hist),
                            )
                        ):
                            final_text = rest
                            traces.append(("replay_final_fallback", {"chars": len(rest)}))
                        else:
                            soft_turn_end = True

        # interim 回放守卫与偏移重对齐（同样完全锁外执行）
        next_interim = interim_text
        replay_turn_override: bool | None = None
        suspicious_hold_override: dict[str, Any] | None = None
        clear_suspicious_hold = False
        realigned_consumed: int | None = None
        invalidate_pending_anchor = False

        if next_interim and not raw_final.endswith(next_interim):
            eff_consumed = 0 if (raw_final and soft_turn_end) else snap["soft_consumed"]
            eff_anchor = "" if (raw_final and soft_turn_end) else snap["soft_anchor"]
            if verbatim and not raw_final:
                replay_interim = False
                if not snap["has_turns"] and eff_consumed == 0 and not eff_anchor:
                    normal_hist, hot_hist = self._build_replay_history_snap(snap)
                    skel = _sc._alnum_skeleton(next_interim)[0]
                    if hot_hist and _sc._looks_like_replay(
                        skel, hot_hist, next_interim, allow_remote=True,
                    ):
                        replay_interim = True
                    elif normal_hist and _sc._looks_like_replay(
                        skel, normal_hist, next_interim,
                    ):
                        replay_interim = True
                elif eff_consumed > 0 or eff_anchor:
                    normal_hist, hot_hist = self._build_replay_history_snap(
                        snap, for_mid_turn_tail=True,
                    )
                    off = _sc._realign_consumed(
                        next_interim, eff_consumed, eff_anchor,
                        cjk=_sc._is_cjk_dominant(next_interim),
                    )
                    rest = next_interim[off:] if 0 < off <= len(next_interim) else ""
                    rest_skel = _sc._alnum_skeleton(rest)[0]
                    if hot_hist and _sc._prefix_replay_skel(
                        rest_skel, hot_hist, rest, allow_remote=True,
                    ):
                        replay_interim = True
                    elif normal_hist and _sc._prefix_replay_skel(
                        rest_skel, normal_hist, rest,
                    ):
                        replay_interim = True
                if replay_interim:
                    replay_turn_override = True
                    next_interim = ""
                else:
                    replay_turn_override = False
                    # R7: 区分「是否有新声音」与「本回合新语音是否足以支持突然出现的长历史文本」
                    if eff_consumed == 0 and not eff_anchor and snap["delivered_entries"]:
                        prev_rest_snap = snap["interim"][eff_consumed:] if snap["interim"] else ""
                        hold_hit, hold_reason, reliable_tail = _sc._match_suspicious_history_reappearance(
                            next_interim,
                            snap["delivered_entries"],
                            int(snap.get("turn_voiced_bytes", 0)),
                            prev_rest=prev_rest_snap,
                        )
                        if hold_hit:
                            traces.append((
                                "suspicious_replay_hold",
                                {
                                    "reason": hold_reason,
                                    "raw_chars": len(next_interim),
                                    "reliable_tail_chars": len(reliable_tail),
                                    "turn_voiced_bytes": int(snap.get("turn_voiced_bytes", 0)),
                                },
                            ))
                            if reliable_tail:
                                # 只暂扣不确定旧前缀，可靠的新尾词继续交付
                                next_interim = reliable_tail
                                clear_suspicious_hold = True
                            else:
                                suspicious_hold_override = {
                                    "reason": hold_reason,
                                    "text": next_interim,
                                    "skel": _sc._alnum_skeleton(next_interim)[0],
                                    "turn_voiced_bytes": int(snap.get("turn_voiced_bytes", 0)),
                                }
                        else:
                            clear_suspicious_hold = True

        if next_interim and not raw_final.endswith(next_interim) and verbatim:
            eff_consumed = 0 if (raw_final and soft_turn_end) else snap["soft_consumed"]
            eff_anchor = "" if (raw_final and soft_turn_end) else snap["soft_anchor"]
            eff_pending_anchor = "" if raw_final else snap["soft_pending_anchor"]
            if (
                eff_pending_anchor
                and eff_consumed == 0
                and eff_pending_anchor[-6:] not in _sc._alnum_skeleton(next_interim)[0]
            ):
                invalidate_pending_anchor = True
            if eff_consumed > 0:
                realigned_consumed = _sc._realign_consumed(
                    next_interim, eff_consumed, eff_anchor,
                    cjk=_sc._is_cjk_dominant(next_interim),
                )

        return {
            "final_text": final_text,
            "soft_turn_end": soft_turn_end,
            "new_smart_prev": new_smart_prev,
            "update_smart_prev": update_smart_prev,
            "revision_info": revision_info,
            "reconcile_actions": reconcile_actions,
            "tail_offset": tail_offset,
            "final_origin": final_origin,
            "next_interim": next_interim,
            "replay_turn_override": replay_turn_override,
            "suspicious_hold_override": suspicious_hold_override,
            "clear_suspicious_hold": clear_suspicious_hold,
            "realigned_consumed": realigned_consumed,
            "invalidate_pending_anchor": invalidate_pending_anchor,
            "traces": traces,
        }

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
                    self._soft_pending_consumed = 0
                    self._soft_pending_anchor = ""
                    self._soft_pending_skel = ""
                    self._pending_turn_deliveries.clear()
                    self._pending_turn_id = 0
                    self._reset_soft_state_locked()
                    self._state_ver += 1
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
        raw_interim_orig = (
            str(interim_obj.get("text") or "")
            if isinstance(interim_obj, dict)
            else ""
        )
        interim_text = (
            _normalize_text(raw_interim_orig, chinese=chinese)
            if raw_interim_orig
            else ""
        )
        # Occasionally a formatted generation (bullet plus bold heading)
        # appears in place of a transcript interim. Ignore such interim text in
        # any source language; ordinary speech never starts with a bullet.
        # 既有契约：final 不按此过滤（formatted final 仍交付，不能藏掉真句）。
        if interim_text and _FORMATTED_LIST_RE.match(interim_text):
            self._trace("discarded_interim", reason="formatted_list", chars=len(interim_text))
            interim_text = ""
            raw_interim_orig = ""

        now = time.perf_counter()
        raw_final_orig = (
            str(final_obj.get("text") or "")
            if isinstance(final_obj, dict) else ""
        )
        raw_final = (
            _normalize_text(raw_final_orig, chinese=chinese)
            if raw_final_orig else ""
        )
        if raw_final and _LLM_COT_GARBAGE_FINAL_RE.search(raw_final):
            self._trace("discarded_final", reason="llm_cot_garbage", chars=len(raw_final))
            raw_final = ""
            raw_final_orig = ""

        sink_calls: list[tuple[Any, int, str]] = []
        meta_sink_calls: list[tuple[Any, int, str, dict[str, Any]]] = []
        interim_cb = None
        live_text = ""
        traces_to_emit: list[tuple[str, dict[str, Any]]] = []
        stale_drop = False
        stale_meta: dict[str, Any] = {}
        pkt_id = 0
        pkt_assigned = False

        # A1：短锁取不可变快照 → 释放所有锁后计算 DP → 回锁复核 link_epoch 与 _state_ver，
        # 旧连接丢弃并审计，同回合快照失效则有界重算（最多 8 次），不静默丢包。
        max_attempts = 8
        for attempt in range(max_attempts):
            with self._final_lock:
                if ws is not None and (ws is not self._ws or not self._alive):
                    stale_drop = True
                    stale_meta = {
                        "reason": "stale_ws",
                        "link_epoch": self._link_epoch,
                        "attempt": attempt,
                    }
                    break
                if not pkt_assigned and (raw_final or interim_text):
                    self._packet_id += 1
                    pkt_id = self._packet_id
                    pkt_assigned = True
                snap: dict[str, Any] = {
                    "state_ver": self._state_ver,
                    "link_epoch": self._link_epoch,
                    "ws_ref": self._ws,
                    "turn_id": self._turn_id,
                    "voiced_bytes": self._voiced_bytes,
                    "turn_voiced_bytes": self._turn_voiced_bytes,
                    "mode": self._mode(),
                    "interim": self._interim,
                    "last_emitted_final": self._last_emitted_final,
                    "soft_consumed": self._soft_consumed,
                    "soft_anchor": self._soft_anchor,
                    "soft_pending_consumed": self._soft_pending_consumed,
                    "soft_pending_anchor": self._soft_pending_anchor,
                    "soft_pending_skel": self._soft_pending_skel,
                    "smart_prev": self._smart_prev,
                    "just_resumed": self._just_resumed,
                    "resume_dedup_text": self._resume_dedup_text,
                    "zh_drafts": tuple(self._zh_drafts),
                    "delivered_skels": tuple(self._delivered_skels),
                    "delivered_entries": tuple(dict(e) for e in self._delivered_entries),
                    "hot_replay_skels": tuple(self._hot_replay_skels),
                    "hot_replay_until_bytes": self._hot_replay_until_bytes,
                    "turn_deliveries": tuple(dict(d) for d in self._turn_deliveries),
                    "pending_turn_deliveries": tuple(
                        dict(d) for d in self._pending_turn_deliveries
                    ),
                    "pending_turn_id": self._pending_turn_id,
                    "has_turns": bool(self._turns),
                }

            computed = self._compute_handle_work(
                snap, raw_final, interim_text, turn_done, chinese,
                raw_final_orig=raw_final_orig,
            )

            with self._final_lock:
                # 复核连接代号与连接对象：旧连接一律丢弃并审计
                ws_mismatch = (
                    (ws is not None and (ws is not self._ws or not self._alive))
                    or (ws is None and snap["ws_ref"] is not self._ws)
                )
                if self._link_epoch != snap["link_epoch"] or ws_mismatch:
                    stale_drop = True
                    stale_meta = {
                        "reason": "epoch_changed" if self._link_epoch != snap["link_epoch"] else "ws_changed",
                        "snap_epoch": snap["link_epoch"],
                        "cur_epoch": self._link_epoch,
                        "attempt": attempt,
                    }
                    break
                # 复核同回合状态版本：被其他线程（如 take_final / audio_tick）推进则重算
                if self._state_ver != snap["state_ver"] and attempt + 1 < max_attempts:
                    continue

                self._sync_awaiting_locked(now)
                verbatim = self._mode() == "VERBATIM"
                final_text = str(computed["final_text"])
                soft_turn_end = bool(computed["soft_turn_end"])
                revision_info = computed["revision_info"]
                reconcile_actions = list(computed.get("reconcile_actions") or ())
                tail_offset = int(computed["tail_offset"])
                traces_to_emit.extend(computed["traces"])

                if raw_final:
                    self._replay_turn = False
                    if computed["update_smart_prev"]:
                        self._smart_prev = str(computed["new_smart_prev"])
                    self._just_resumed = False
                    self._resume_dedup_text = ""
                    self._soft_pending_consumed = 0
                    self._soft_pending_anchor = ""
                    self._soft_pending_skel = ""
                    self._pending_turn_deliveries.clear()
                    self._pending_turn_id = 0
                    self._raw_finals += 1
                    traces_to_emit.append((
                        "final",
                        {
                            "raw_chars": len(raw_final),
                            "delivered_chars": len(final_text) + (
                                len(revision_info["revised_text"]) if revision_info else 0
                            ),
                        },
                    ))
                    # 新语音超过热尾重播保护水位并产生了有效新定稿时，清空热尾保护
                    if (
                        final_text
                        and self._hot_replay_skels
                        and self._voiced_bytes > self._hot_replay_until_bytes
                    ):
                        self._hot_replay_skels.clear()

                next_interim = str(computed["next_interim"])
                if final_text or revision_info or reconcile_actions or (next_interim and next_interim != self._interim):
                    self._last_text_at = time.monotonic()
                    self._raw_updates += 1
                    self._watchdog.progress()
                if raw_final or turn_done:
                    self._zh_drafts.clear()

                # 1) 按本回合全量对账结果逐条处理撤回 / 修订 / 确认（先对账，再清理台账）
                for act in reconcile_actions:
                    kind = str(act.get("kind") or "")
                    d_rec = act["delivery"]
                    target_did = int(d_rec["delivery_id"])
                    rec = self._delivery_by_id.get(target_did)
                    owner_seg = rec["seg_id"] if rec is not None else d_rec.get("seg_id")
                    prev_span = rec["source_span"] if rec is not None else tuple(d_rec["source_span"])
                    rev_turn_id = rec["turn_id"] if rec is not None else int(d_rec["turn_id"])
                    if kind == "retract":
                        if self._remove_queued_delivery_locked(target_did):
                            if rec is not None:
                                rec["retracted"] = True
                            continue
                        if owner_seg is not None and self._meta_sink is not None:
                            retract_meta = self._next_delivery_meta_locked(
                                origin="server_final",
                                packet_id=pkt_id,
                                source_span=(0, 0),
                                prev_source_span=prev_span,
                                new_source_span=(0, 0),
                                is_true_server_final=True,
                                turn_id=rev_turn_id,
                                parent_delivery_id=target_did,
                                revision=(rec["revision"] + 1) if rec is not None else 1,
                                is_revision=False,
                                previous_text=rec["text"] if rec is not None else str(d_rec["text"]),
                            )
                            retract_meta["is_retract"] = True
                            if rec is not None:
                                rec["retracted"] = True
                            meta_sink_calls.append((self._meta_sink, owner_seg, "", retract_meta))
                        continue
                    if kind == "confirm":
                        new_span = tuple(act.get("new_span") or prev_span)
                        if self._confirm_queued_delivery_locked(target_did, new_span):
                            continue
                        if owner_seg is not None and self._confirm_sink is not None:
                            confirm_meta = self._next_delivery_meta_locked(
                                origin="server_final",
                                packet_id=pkt_id,
                                source_span=new_span,
                                prev_source_span=prev_span,
                                new_source_span=new_span,
                                is_true_server_final=True,
                                turn_id=rev_turn_id,
                                parent_delivery_id=target_did,
                                revision=rec["revision"] if rec is not None else 0,
                                is_revision=False,
                            )
                            confirm_meta["is_confirm"] = True
                            if rec is not None:
                                rec["source_span"] = new_span
                                rec["packet_id"] = pkt_id
                            meta_sink_calls.append((self._confirm_sink, owner_seg, str(act["text"]), confirm_meta))
                        continue
                    if kind == "revise":
                        revised_text = str(act["text"])
                        prev_text = rec["text"] if rec is not None else str(d_rec["text"])
                        next_rev = (rec["revision"] + 1) if rec is not None else 1
                        new_span = tuple(act.get("new_span") or prev_span)
                        rev_trunc, rev_inc_reason = _sc._classify_truncation(revised_text)
                        rev_meta = self._next_delivery_meta_locked(
                            origin="server_final",
                            packet_id=pkt_id,
                            source_span=new_span,
                            prev_source_span=prev_span,
                            new_source_span=new_span,
                            is_true_server_final=True,
                            turn_id=rev_turn_id,
                            parent_delivery_id=target_did,
                            revision=next_rev,
                            is_revision=True,
                            previous_text=prev_text,
                            truncated=rev_trunc,
                            incomplete_reason=rev_inc_reason,
                        )
                        # 归并只认本回合最后一次软切之后的未消费区间。新尾另有
                        # 交付、下一回合已开始或正式稿未覆盖整段时，保留预览。
                        if (
                            owner_seg is not None and raw_final and not final_text
                            and not next_interim and not self._turns
                            and revision_info and revision_info["target_delivery_id"] == target_did
                        ):
                            if revision_info["used_pending"]:
                                tail_id, tail = snap["pending_turn_deliveries"][-1].get(
                                    "pending_preview", (0, "")
                                )
                                tail_turn = snap["pending_turn_id"]
                            else:
                                tail_id = self._cur_seg
                                tail = snap["interim"][snap["soft_consumed"]:].strip()
                                tail_turn = snap["turn_id"]
                            tail_key = _alnum_skeleton(tail)[0]
                            revised_key = _alnum_skeleton(revised_text)[0]
                            if (
                                tail_turn == rev_turn_id and tail_id > owner_seg and tail_key
                                and revised_key.endswith(tail_key)
                                and len(revised_key) > len(_alnum_skeleton(prev_text)[0])
                            ):
                                rev_meta["covered_preview"] = (tail_id, tail)
                                if revision_info["used_pending"]:
                                    self._awaiting = deque(x for x in self._awaiting if x[0] != tail_id)
                                    self._sync_awaiting_locked()
                        if rec is not None:
                            rec["text"] = revised_text
                            rec["skel"] = _alnum_skeleton(revised_text)[0]
                            rec["source_span"] = new_span
                            rec["packet_id"] = pkt_id
                            rec["revision"] = next_rev
                        self._remember_delivered((revised_text,))
                        self._last_emitted_final = revised_text
                        updated_in_queue = self._update_queued_delivery_locked(
                            target_did, revised_text, rev_meta,
                        )
                        if not updated_in_queue:
                            if owner_seg is not None and (self._meta_sink is not None or self._sink is not None):
                                if self._meta_sink is not None:
                                    meta_sink_calls.append(
                                        (self._meta_sink, owner_seg, revised_text, rev_meta)
                                    )
                                if self._sink is not None:
                                    sink_calls.append((self._sink, owner_seg, revised_text))
                            elif act.get("substantive", True):
                                self._enqueue_turn_locked(revised_text, rev_meta)

                # 2) 真正新尾 / 独立定稿交付
                soft_keep_live = False
                if final_text:
                    owner = self._awaiting.popleft()[0] if self._awaiting else None
                    self._sync_awaiting_locked()
                    pieces = _split_burst_final(final_text)
                    self._last_emitted_final = final_text
                    self._remember_delivered(pieces)
                    piece_metas: list[dict[str, Any]] = []
                    raw_pkt_for_span = raw_final_orig or raw_final
                    raw_cursor = (
                        int(revision_info["new_source_span"][1])
                        if revision_info is not None and revision_info.get("new_source_span")
                        else 0
                    )
                    for piece in pieces:
                        p_start, p_end = _sc._map_span_in_raw(
                            raw_pkt_for_span, piece, search_from=raw_cursor,
                        )
                        p_trunc, p_inc_reason = _sc._classify_truncation(piece)
                        meta = self._next_delivery_meta_locked(
                            origin="server_final",
                            packet_id=pkt_id,
                            source_span=(p_start, p_end),
                            prev_source_span=None,
                            new_source_span=(p_start, p_end),
                            is_true_server_final=True,
                            truncated=p_trunc,
                            incomplete_reason=p_inc_reason,
                        )
                        rec = self._register_delivery_locked(piece, meta)
                        if owner is not None and not piece_metas:
                            rec["seg_id"] = owner
                        piece_metas.append(meta)
                        raw_cursor = p_end
                    if owner is not None and (self._meta_sink is not None or self._sink is not None):
                        if self._meta_sink is not None:
                            meta_sink_calls.append(
                                (self._meta_sink, owner, pieces[0], piece_metas[0])
                            )
                        if self._sink is not None:
                            sink_calls.append((self._sink, owner, pieces[0]))
                        for p_text, p_meta in zip(pieces[1:], piece_metas[1:]):
                            self._enqueue_turn_locked(p_text, p_meta)
                        if owner >= self._cur_seg or final_text.endswith(self._interim):
                            self._interim = ""
                        else:
                            soft_keep_live = True
                    else:
                        self._interim = ""
                        for p_text, p_meta in zip(pieces, piece_metas):
                            self._enqueue_turn_locked(p_text, p_meta)
                elif raw_final and soft_turn_end:
                    # 剥离后为空：整个回合都已由软切交付（或已作为修订送达），不占 awaiting。
                    self._interim = ""

                if soft_turn_end and not soft_keep_live:
                    self._reset_soft_state_locked()
                    self._turn_id += 1
                elif verbatim and turn_done and (self._soft_consumed > 0 or self._soft_anchor):
                    # 回合结束但没有 final：把未消费的尾巴收成一个回合，避免被重放。
                    tail = self._interim[self._soft_consumed:].strip()
                    if tail:
                        raw_src = self._raw_interim_packet or self._interim
                        t_start, t_end = _sc._map_span_in_raw(
                            raw_src, tail, search_from=self._raw_interim_cursor,
                        )
                        t_trunc, t_inc_reason = _sc._classify_truncation(tail)
                        meta = self._next_delivery_meta_locked(
                            origin="soft_cut",
                            packet_id=self._raw_interim_packet_id or pkt_id,
                            source_span=(t_start, t_end),
                            prev_source_span=None,
                            new_source_span=(t_start, t_end),
                            is_true_server_final=False,
                            truncated=t_trunc,
                            incomplete_reason=t_inc_reason,
                        )
                        self._register_delivery_locked(tail, meta)
                        self._remember_delivered((tail,))
                        self._enqueue_turn_locked(tail, meta)
                    self._interim = ""
                    self._pending_turn_deliveries.clear()
                    self._pending_turn_id = 0
                    self._reset_soft_state_locked()
                    self._turn_id += 1
                elif turn_done and not raw_final:
                    self._pending_turn_deliveries.clear()
                    self._pending_turn_id = 0
                    self._turn_id += 1

                if computed["replay_turn_override"] is not None:
                    self._replay_turn = bool(computed["replay_turn_override"])
                if computed.get("suspicious_hold_override") is not None:
                    self._pending_replay_hold = dict(computed["suspicious_hold_override"])
                elif computed.get("clear_suspicious_hold"):
                    self._pending_replay_hold = None

                interim_changed = False
                if next_interim and not raw_final.endswith(next_interim):
                    if chinese and (not self._zh_drafts or self._zh_drafts[-1] != next_interim):
                        self._zh_drafts.append(next_interim)
                    interim_changed = next_interim != self._interim
                    self._interim = next_interim
                    self._raw_interim_packet = raw_interim_orig or next_interim
                    self._raw_interim_packet_id = pkt_id
                    if self._soft_consumed <= 0:
                        self._raw_interim_cursor = 0
                    if verbatim:
                        if computed["invalidate_pending_anchor"]:
                            self._soft_pending_consumed = 0
                            self._soft_pending_anchor = ""
                            self._soft_pending_skel = ""
                        if computed["realigned_consumed"] is not None and self._soft_consumed > 0:
                            self._soft_consumed = int(computed["realigned_consumed"])
                        if self._soft_consumed > 0:
                            consumed_prefix = self._interim[:min(self._soft_consumed, len(self._interim))].strip()
                            if consumed_prefix:
                                _, self._raw_interim_cursor = _sc._map_span_in_raw(
                                    self._raw_interim_packet, consumed_prefix, search_from=0,
                                )
                            else:
                                self._raw_interim_cursor = 0
                        self._soft_cut_interim_locked()
                    if self._last_partial_t:
                        self._decode_ms = (now - self._last_partial_t) * 1000.0
                    self._last_partial_t = now

                if interim_changed and self._interim_sink is not None:
                    interim_cb = self._interim_sink
                    live_text = self._visible_text_locked()
                if final_text or revision_info or reconcile_actions or turn_done:
                    self._turn_done_ev.set()
                self._state_ver += 1
                break

        if stale_drop:
            self._trace("stale_epoch_drop", **stale_meta)
            return

        for kind, fields in traces_to_emit:
            self._trace(kind, **fields)
        for meta_sink, owner, text, meta in meta_sink_calls:
            try:
                meta_sink(owner, text, "", meta)
            except Exception:
                pass
        for sink, owner, text in sink_calls:
            try:
                sink(owner, text, "")
            except Exception:
                pass
        if interim_cb is not None and live_text:
            try:
                interim_cb(live_text)
            except Exception:
                pass
        if turn_done or got_goaway:
            self._maybe_rotate()

    # ------------------------------------------------------------------ 音频与接口
    def set_run(self, run: int) -> None:
        with self._final_lock:
            self._run_id = int(run)

    def bind_final_sink(self, cb) -> None:
        with self._final_lock:
            self._sink = cb

    def set_final_callback(self, cb) -> None:
        """与 `bind_final_sink` 兼容的旧签名回调设置入口 `cb(seg_id, text, lang)`。"""
        self.bind_final_sink(cb)

    def set_final_meta_callback(self, cb) -> None:
        """带回合/交付元数据的回调入口 `cb(seg_id, text, lang, meta)`。"""
        with self._final_lock:
            self._meta_sink = cb

    def set_final_confirm_callback(self, cb) -> None:
        """同回合未改写软切的权威确认回调 `cb(seg_id, text, lang, meta)`。"""
        with self._final_lock:
            self._confirm_sink = cb

    def bind_final_meta_sink(self, cb) -> None:
        self.set_final_meta_callback(cb)

    def bind_interim_sink(self, cb) -> None:
        with self._final_lock:
            self._interim_sink = cb

    def set_segment(self, seg_id: int) -> None:
        with self._final_lock:
            self._cur_seg = int(seg_id)

    def reset(self) -> None:
        """本地换句时保留跨回合文本与进行中的草稿。"""

    def _current_text(self) -> str:
        with self._final_lock:
            return self._visible_text_locked()

    def _visible_text_locked(self) -> str:
        """锁内构造当前可见文本快照；调用方必须已持有 `_final_lock`。"""
        if self._turns:
            self._turn_held = False
            return self._turns[0]
        if self._replay_turn:
            # 回放嫌疑回合：不把服务端复读的旧句推到屏幕上，等偏离回放或权威 final。
            self._turn_held = False
            return ""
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

    def _soft_cut_on_audio_tick(self, ws, pcm: bytes) -> None:
        """音频发包节拍兜底：不依赖新 interim 到达也评估软切。

        只在 40ms 整包发送完成后、锁外调用；切完的候选进入 `_turns`，引擎在每个
        音频帧的 `take_sentence_flag()/take_final()` 里即时收口。严禁在此发 audioStreamEnd。
        """
        if len(pcm) != PCM_CHUNK_BYTES or self._closed:
            return
        with self._final_lock:
            if self._closed or ws is not self._ws:
                return
            self._soft_cut_interim_locked(tick=True)

    def _soft_cut_interim_locked(self, *, tick: bool = False) -> None:
        """VERBATIM 下把已稳定的 1–2 句软切成回合，不等服务端 final。

        `tick=True` 表示由 40ms 音频发包节拍触发（期间没有新 interim 到达）。真实包头与
        音频节拍共享同一候选切点与骨架稳定校验（候选骨架必须是上一版 rest 骨架的前缀）：
        - 句末候选由真实包首次带出、且候选骨架与上一包不同：确认一次即可切（原双包语义）；
        - 候选骨架与上一包相同（只是补了标点/尾巴，或 server 停发 interim）：真实包与节拍
          都至少累计 2 次确认才切，让主循环先把带标点的可见文本作为 partial 展示出来，
          也避免刚蹦出的临时标点被单个节拍抢切；
        - 停稳兜底（仅拉丁文本）：服务端连续两次下发**完全相同**、停在完整句尾但缺句末标点
          的 interim（= 双包确认已说停），且尾部不是悬空半句时，整段收口；
        - 短尾（0 < 尾长 < TRAIL_CHARS）：真实包按 2 包放行；服务端停发 interim 时改由音频
          节拍累计（`_tick_held` 连续达到 TICK_RELEASE≈280ms）强制放行，绝不无限等 final。
        每次切出后重置 `_prev_rest` 与计数，避免同一尾巴被重复切出。
        """
        if self._mode() != "VERBATIM" or self._replay_turn or self._pending_replay_hold is not None:
            return
        while True:
            rest = self._interim[self._soft_consumed:]
            if not rest:
                break
            if tick and rest != self._prev_tick_rest:
                # 上一拍之后有新 interim 改写了未消费文本：本拍只记录新文本、不动手，
                # 留一帧让主循环把新的可见文本作为 partial 展示出来。
                break
            cjk = _is_cjk_dominant(rest)
            min_pos = max(0, len(self._shown_open) - (2 if cjk else 4))
            cut_pos, reason = (
                _find_zh_cut_candidate(rest, min_pos=min_pos)
                if cjk else _find_en_cut_candidate(rest, min_pos=min_pos)
            )
            if not cut_pos:
                # 批次 4：无标点临时包重复两次只做预览与实时预译，不再单独强切行把未完句劈成两半
                self._held_packets = 0
                self._tick_held = 0
                break
            tail = rest[cut_pos:].strip()
            need_tail = SOFT_ZH_TRAIL_CHARS if cjk else SOFT_EN_TRAIL_CHARS
            release_ticks = SOFT_ZH_TICK_RELEASE if cjk else SOFT_EN_TICK_RELEASE
            # 骨架稳定确认：候选切点的文本必须仍是上一版 rest 骨架的前缀
            cand_skel = _alnum_skeleton(rest[:cut_pos])[0]
            prev_skel = _alnum_skeleton(self._prev_rest)[0]
            if not cand_skel or not prev_skel.startswith(cand_skel):
                self._tick_held = 0
                break
            if tick:
                if len(tail) >= need_tail or not tail:
                    # 尾缓冲够 / 尾为空：节拍也须累计到 2 次确认才切（首个节拍只记数）。
                    self._held_packets += 1
                    if self._held_packets < 2:
                        break
                else:
                    # 短尾：节拍不计入 `_held_packets`，连续累计约 280ms 才强制放行。
                    self._tick_held += 1
                    if self._tick_held < release_ticks:
                        break
            elif prev_skel == cand_skel and len(tail) >= need_tail:
                # 候选句文本上一包就已经完整可见（只是补标点/续了尾巴）：再确认一次，
                # 让引擎先把带标点的可见文本展示出来，避免切得比显示快。
                self._tick_held = 0
                self._held_packets += 1
                if self._held_packets < 2:
                    break
            else:
                # 真实 interim 包带出新候选：尾缓冲够了立即切；尾巴短则等连续 2 包稳定放行。
                self._tick_held = 0
                self._held_packets += 1
                if len(tail) < need_tail and self._held_packets < 2:
                    break
            piece = rest[:cut_pos].strip()
            if not piece:
                break
            # 数量/符号/单位边界保护：禁止在数字内、数字与符号/紧邻单位词之间切分，
            # 未闭合数量片段暂存直到后续包闭合或回合结束。
            if _is_quantity_unit_boundary(rest, cut_pos):
                break
            if not ends_with_sentence(piece) and _has_unclosed_quantity_tail(piece):
                break
            raw_src = self._raw_interim_packet or self._interim
            span_start, span_end = _sc._map_span_in_raw(
                raw_src, piece, search_from=self._raw_interim_cursor,
            )
            p_trunc, p_inc_reason = _sc._classify_truncation(piece)
            self._held_packets = 0
            self._tick_held = 0
            meta = self._next_delivery_meta_locked(
                origin="soft_cut",
                packet_id=self._raw_interim_packet_id or self._packet_id,
                source_span=(span_start, span_end),
                prev_source_span=None,
                new_source_span=(span_start, span_end),
                is_true_server_final=False,
                truncated=p_trunc,
                incomplete_reason=p_inc_reason,
            )
            rec = self._register_delivery_locked(piece, meta)
            self._turn_deliveries.append(rec)
            self._enqueue_turn_locked(piece, meta)
            self._remember_delivered((piece,))
            self._raw_interim_cursor = span_end
            self._soft_consumed += cut_pos
            while (self._soft_consumed < len(self._interim)
                   and self._interim[self._soft_consumed].isspace()):
                self._soft_consumed += 1
            anchor_len = 10 if cjk else 16
            self._soft_anchor = cand_skel[-anchor_len:]
            self._shown_open = ""
            self._turn_held = False
            self._prev_rest = ""
            self._turn_voiced_bytes = 0
            self._pending_replay_hold = None
            self._prev_packet_rest = ""
            self._prev_tick_rest = ""
            self._state_ver += 1
            self._trace(
                "soft_cut",
                reason=reason,
                chars=len(piece),
                turn_id=meta["turn_id"],
                delivery_id=meta["delivery_id"],
            )
        rest_now = self._interim[self._soft_consumed:]
        if rest_now != self._prev_rest:
            self._tick_held = 0
        self._prev_rest = rest_now
        if tick:
            self._prev_tick_rest = rest_now
        else:
            self._prev_packet_rest = rest_now

    def has_open_interim(self) -> bool:
        """当前回合是否存在尚未定稿的未消费草稿（供旁路 Hybrid VAD 防误发）。"""
        return bool(self.open_interim_text())

    def open_interim_text(self) -> str:
        """只读当前回合余下的正文，不继承上一段缓存的预览。"""
        with self._final_lock:
            return "" if self._turns else self._interim[self._soft_consumed:].strip()

    def _send_live(
        self, ws, frames: list[bytes], end_reqs: list[_EndRequest] | None = None,
    ) -> None:
        """管线线程直发，空帧是结束标记。整批发送或回队后才允许接收线程轮换。"""
        req_iter = iter(end_reqs or ())
        frame_ends: list[_EndRequest | None] = []
        for item in frames:
            if item:
                frame_ends.append(None)
            else:
                req = next(req_iter, None)
                if req is None:
                    with self._state_lock:
                        req = self._new_end_request_locked(had_tail=False)
                frame_ends.append(req)
        try:
            for idx, item in enumerate(frames):
                if item:
                    self._send_pcm(ws, item)
                    self._soft_cut_on_audio_tick(ws, item)
                else:
                    req = frame_ends[idx]
                    assert req is not None
                    self._send_stream_end(ws, req)
        except Exception as exc:
            if item and idx + 1 < len(frame_ends) and frame_ends[idx + 1] is not None:
                tail_req = frame_ends[idx + 1]
                assert tail_req is not None
                with self._state_lock:
                    tail_req.attempt += 1
                    ep = self._link_epoch
                self._emit_end_event(
                    tail_req,
                    stage="failed",
                    link_epoch=ep,
                    error=f"tail_send_failed: {type(exc).__name__}: {exc}",
                )
            with self._state_lock:
                if self._ws is ws:
                    self._alive = False
                if self._pcm_buf:
                    frames.append(bytes(self._pcm_buf))
                    frame_ends.append(None)
                    self._pcm_buf.clear()
                rem_ends = [r for r in frame_ends[idx:] if r is not None]
                self._sending = False
            self._requeue_front(frames[idx:], rem_ends)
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
        """登记结束请求并刷出尾包；仅当底层 `_send_json` 实际成功返回才记 sent。"""
        dropped_ends: list[_EndRequest] = []
        queued_stage = ""
        with self._state_lock:
            if self._closed or not self._audio_since_end:
                return
            epoch = self._link_epoch
            had_tail = bool(self._pcm_buf)
            req = self._new_end_request_locked(had_tail=had_tail)
            ws = self._ws if self._alive and not self._flushing else None
            if ws is None:
                if self._pcm_buf:
                    dropped_ends = self._pending_push_locked(bytes(self._pcm_buf))
                    self._pcm_buf.clear()
                queued_stage = self._pending_mark_end_locked(req)
                self._audio_since_end = False
            else:
                tail = bytes(self._pcm_buf)
                self._pcm_buf.clear()
                self._audio_since_end = False
                self._sending = True
        self._emit_end_event(req, stage="requested", link_epoch=epoch)
        for dropped in dropped_ends:
            self._emit_end_event(
                dropped, stage="dropped", link_epoch=epoch, error="queue_overflow",
            )
        if ws is None:
            self._emit_end_event(req, stage=queued_stage, link_epoch=epoch)
            return
        self._send_live(ws, [tail, b""] if tail else [b""], end_reqs=[req])

    def accept(self, samples: np.ndarray) -> str:
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        payload = _to_pcm16(arr)
        has_voice = _has_voice_signal(arr)
        chunks_to_send: list[bytes] = []
        dropped_ends: list[_EndRequest] = []
        drop_epoch = 0
        ws = None
        need_connect = False

        with self._state_lock:
            if self._closed:
                return self._current_text()
            if has_voice:
                self._audio_since_end = True
                if payload:
                    with self._final_lock:
                        self._voiced_bytes += len(payload)
                        self._turn_voiced_bytes += len(payload)
            ws = self._ws if self._alive and not self._flushing else None
            drop_epoch = self._link_epoch
            if ws is None:
                if payload:
                    if self._pcm_buf:
                        dropped_ends.extend(self._pending_push_locked(bytes(self._pcm_buf)))
                        self._pcm_buf.clear()
                    dropped_ends.extend(self._pending_push_locked(payload))
                need_connect = not self._hard_failed
            elif payload:
                self._pcm_buf.extend(payload)
                while len(self._pcm_buf) >= PCM_CHUNK_BYTES:
                    chunks_to_send.append(bytes(self._pcm_buf[:PCM_CHUNK_BYTES]))
                    del self._pcm_buf[:PCM_CHUNK_BYTES]
                if chunks_to_send:
                    self._sending = True

        for dropped in dropped_ends:
            self._emit_end_event(
                dropped, stage="dropped", link_epoch=drop_epoch, error="queue_overflow",
            )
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

    def _take_final_core(
        self, seg_id: int, *, with_audio: bool = False,
    ) -> tuple[tuple | None, dict[str, Any] | None]:
        t0 = time.perf_counter()
        text = ""
        meta: dict[str, Any] | None = None
        unresolved_hold: dict[str, Any] | None = None
        with self._final_lock:
            self._sync_awaiting_locked(t0)
            popped = self._pop_turn_locked()
            if popped is not None:
                text, meta = popped
                did = meta.get("delivery_id")
                if did is not None and did in self._delivery_by_id:
                    rec = self._delivery_by_id[did]
                    if rec["seg_id"] is None:
                        rec["seg_id"] = int(seg_id)
                self._state_ver += 1
            else:
                if self._interim or self._audio_since_end:
                    if self._pending_replay_hold is not None:
                        unresolved_hold = dict(self._pending_replay_hold)
                    sid = int(seg_id)
                    if all(existing != sid for existing, _ in self._awaiting):
                        self._awaiting.append((sid, t0))
                    self._sync_awaiting_locked()
                    # 旧段已收口等待迟到定稿，清空其残余草稿，避免下一段起段立刻继承旧句。
                    # 同时保留已软切交付前缀与本回合交付台账，供迟到权威 final 对账与修订。
                    if self._soft_consumed > 0 or self._soft_anchor:
                        self._soft_pending_consumed = self._soft_consumed
                        self._soft_pending_anchor = self._soft_anchor
                        self._soft_pending_skel = (
                            _alnum_skeleton(self._interim[:min(
                                self._soft_consumed, len(self._interim)
                            )])[0]
                            if self._interim and self._soft_consumed > 0 else ""
                        )
                        self._pending_turn_deliveries = [
                            dict(d) for d in self._turn_deliveries
                        ]
                        if self._pending_turn_deliveries:
                            self._pending_turn_deliveries[-1]["pending_preview"] = (
                                sid, self._interim[self._soft_consumed:].strip()
                            )
                        self._pending_turn_id = self._turn_id
                    self._interim = ""
                    self._reset_soft_state_locked()
                    self._state_ver += 1
        if unresolved_hold is not None:
            self._trace(
                "asr_replay_hold_unresolved",
                reason=unresolved_hold.get("reason", ""),
                chars=len(str(unresolved_hold.get("text") or "")),
                turn_voiced_bytes=unresolved_hold.get("turn_voiced_bytes", 0),
            )
        self._decode_ms = (time.perf_counter() - t0) * 1000.0
        if not text:
            return None, None
        result = (text, "", None) if with_audio else (text, "")
        return result, dict(meta) if meta is not None else None

    def take_final(self, seg_id: int, *, with_audio: bool = False):
        result, _ = self._take_final_core(seg_id, with_audio=with_audio)
        return result

    def take_final_with_meta(
        self, seg_id: int, *, with_audio: bool = False,
    ) -> tuple[tuple | None, dict[str, Any] | None]:
        """原子出队定稿文本与固定回合/交付元数据字典。"""
        return self._take_final_core(seg_id, with_audio=with_audio)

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
            self._turn_metas.clear()
            tail = self._interim[self._soft_consumed:].strip()
            if tail:
                parts.append(tail)
            self._interim = ""
            self._soft_pending_consumed = 0
            self._soft_pending_anchor = ""
            self._soft_pending_skel = ""
            self._pending_turn_deliveries.clear()
            self._pending_turn_id = 0
            self._reset_soft_state_locked()
            self._awaiting.clear()
            self._sync_awaiting_locked()
            self._state_ver += 1
        self._decode_ms = (time.perf_counter() - t0) * 1000.0
        return join_text(parts).strip()

    @property
    def last_decode_ms(self) -> float:
        return self._decode_ms

    @property
    def dropped_ms(self) -> float:
        return self._pending.dropped_ms

    def close(self) -> None:
        dropped_ends: list[_EndRequest] = []
        close_req: _EndRequest | None = None
        close_epoch = 0
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            self._hot_tail.clear()
            self._hard_failed = True
            ws = self._ws
            close_epoch = self._link_epoch
            tail = bytes(self._pcm_buf)
            self._pcm_buf.clear()
            had_voice = self._audio_since_end
            self._audio_since_end = False
            alive = self._alive and not self._flushing and ws is not None
            with self._final_lock:
                unresolved_hold = dict(self._pending_replay_hold) if self._pending_replay_hold is not None else None
                waiting_tail = bool(had_voice or tail or self._interim or self._awaiting_seg is not None)
                if waiting_tail:
                    self._turn_done_ev.clear()
            dropped_ends = self._pending_clear_locked()
            if alive and waiting_tail and had_voice:
                close_req = self._new_end_request_locked(had_tail=bool(tail))
        if unresolved_hold is not None:
            self._trace(
                "asr_replay_hold_unresolved",
                reason=unresolved_hold.get("reason", ""),
                chars=len(str(unresolved_hold.get("text") or "")),
                turn_voiced_bytes=unresolved_hold.get("turn_voiced_bytes", 0),
            )
        for dropped in dropped_ends:
            self._emit_end_event(
                dropped, stage="dropped", link_epoch=close_epoch, error="closed",
            )
        if close_req is not None:
            self._emit_end_event(close_req, stage="requested", link_epoch=close_epoch)
        try:
            if alive and waiting_tail:
                if close_req is not None:
                    if tail:
                        try:
                            self._send_pcm(ws, tail)
                        except Exception as exc:
                            with self._state_lock:
                                close_req.attempt += 1
                            self._emit_end_event(
                                close_req,
                                stage="failed",
                                link_epoch=close_epoch,
                                error=f"tail_send_failed: {type(exc).__name__}: {exc}",
                            )
                            raise
                    self._send_stream_end(ws, close_req)
                self._turn_done_ev.wait(1.0)
        except Exception:
            pass
        finally:
            with self._state_lock:
                self._alive = False
                self._ws = None
                self._link_epoch += 1
                with self._final_lock:
                    self._state_ver += 1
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
    return GeminiTranscribeAsr(
        cfg.asr, cfg.gemini_transcribe, on_error,
        source_lang=src,
        target_lang=(cfg.mt.target_lang or "").strip().lower(),
    )
