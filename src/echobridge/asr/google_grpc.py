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
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from difflib import SequenceMatcher

import numpy as np

from ..audio.util import _ffmpeg_exe
from ..config import AsrConfig, GoogleConfig
from ..netprobe import grpc_proxy_options, host_of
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
SILENCE_POLL_S = 0.3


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
    incomplete: bool = False
    pcm: bytearray | None = field(default=None, repr=False)

    def text(self) -> str:
        return _join(_join(self.confirmed, self.preview_prefix), self.partial)


def _join(head: str, tail: str) -> str:
    # Google V2 results describe consecutive audio. Repeated spoken words count.
    if not head or not tail or tail[0] in ".,!?;:，。！？；：、":
        return head + tail
    return join_text([head, tail])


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
    independent_segments = True
    preferred_max_segment_s = 30.0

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
        self._client = self._make_client()

        self._init_turns()
        # 新句可以立即开始识别，上一句的尾包仍可在另一条 RPC 上返回。
        self._threads = [threading.Thread(target=self._run, name=f"g-v2-{i}", daemon=True)
                         for i in range(2)]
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
                features.endpointing_sensitivity = (
                    s2.StreamingRecognitionFeatures.EndpointingSensitivity.ENDPOINTING_SENSITIVITY_SHORT
                )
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
                from google.api_core.exceptions import Aborted, Cancelled, ServiceUnavailable

                retries = 0
                while self._alive:
                    deadline = time.perf_counter() + STREAM_ROTATE_S
                    try:
                        responses = self._client.streaming_recognize(requests=self._requests(turn, deadline))
                        for resp in responses:
                            self._consume(resp, turn)
                            if resp.results:
                                retries = 0
                    except (Aborted, Cancelled, ServiceUnavailable):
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
                    turn.confirmed = _join(turn.confirmed, text)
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
            pending = turn.claimed and self._pending_sink and now - turn.last_preview_at >= 0.15
            if pending:
                turn.last_preview_at = now
                preview = turn.text()
        if pending and preview:
            self._pending_sink(turn.seg, preview)

    def bind_final_sink(self, cb) -> None:
        self._sink = cb

    def _end_locked(self) -> None:
        if not self._turn.closed:
            self._turn.closed = True
            if self._turn.started:
                self._turn.audio.put_nowait(None)

    def set_segment(self, seg_id: int) -> None:
        with self._lock:
            self._end_locked()
            self._turn = self._new_turn(seg_id)

    def take_final(self, seg_id: int) -> tuple[str, str] | None:
        with self._lock:
            if self._turn.seg != seg_id:
                return None
            self._turn.claimed = True
            if self._turn.started and not self._turn.finished:
                self._pending_finals.add(seg_id)
            if (self._turn.partial or self._turn.incomplete) and not self._turn.closed:
                return None  # 仍是草稿，由引擎占位，云端确认后才交给整句翻译。
            text = self._turn.text()
            return (text, "") if text else None

    def end_segment(self, seg_id: int) -> None:
        # Engine has registered its late-final sink entry before closing the upload.
        with self._lock:
            if self._turn.seg != seg_id:
                return
            turn = self._turn
            self._end_locked()
        self._deliver(turn)

    def reset(self) -> None:
        with self._lock:
            if not self._turn.claimed and (self._turn.started or self._turn.text()):
                self._end_locked()
                self._turn = self._new_turn(self._turn.seg)

    def accept(self, samples: np.ndarray) -> str:
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        with self._lock:
            turn = self._turn
            if turn.closed or turn.claimed or not self._alive:
                return ""
            if arr.size and self._slots.acquire(blocking=False):
                turn.audio.put_nowait(arr)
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
            text = self._turn.text()
            self._end_locked()
            self._turn = self._new_turn(self._turn.seg)
            return text

    @property
    def last_decode_ms(self) -> float:
        return self._decode_ms

    def warmup(self, seconds: float = 0.0) -> float:
        return 0.0

    def close(self) -> None:
        with self._lock:
            self._end_locked()
            for _ in self._threads:
                self._jobs.put_nowait(None)
        deadline = time.monotonic() + (12.0 if self._turn.short_mandarin else 8.0 if self.cfg.model == "short" else 3.0)
        for worker in self._threads:
            worker.join(max(0.0, deadline - time.monotonic()))
        self._alive = False
        self._client.transport.close()
        for worker in self._threads:
            worker.join(timeout=0.5)


def build(cfg, on_error=None) -> GoogleGrpcAsr:
    return GoogleGrpcAsr(cfg.asr, cfg.google, on_error)
