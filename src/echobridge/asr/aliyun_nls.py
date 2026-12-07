"""阿里云智能语音交互（NLS）实时语音识别适配器。

原版 `AliAsrService` 的字段是 `appKey / token / area / sampleRate / taskId /
needFunAsr / _taskStartedReceived / _taskFinishedReceived`，正是这套 NLS 协议：
网关地址按 area 拼、用 token 鉴权、发 `StartTranscription`、等 `TranscriptionStarted`。

协议（官方 WebSocket 文档）：
    wss://nls-gateway-{area}.aliyuncs.com/ws/v1?token={token}

    客户端 → {"header":{appkey,message_id,task_id,namespace:"SpeechTranscriber",
                        name:"StartTranscription"},
              "payload":{format,sample_rate,enable_intermediate_result,...}}
    服务端 → TranscriptionStarted / SentenceBegin / TranscriptionResultChanged
             / SentenceEnd / TranscriptionCompleted / TaskFailed

凭证三件套：AccessKeyId + AccessKeySecret（换 token）+ AppKey（项目级）。
也可以直接填 token（控制台能生成，但 24 小时过期，之后要手动换）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass

import numpy as np

from .link import Backoff, PendingAudio, owner_of

from .base import merge_overlap
from ..config import AliyunConfig, AsrConfig

TOKEN_HOST = "https://nls-meta.cn-shanghai.aliyuncs.com/"


@dataclass(frozen=True)
class _SentenceBoundary:
    index: int
    begin_ms: int
    processed_ms: int
    end_char: int


@dataclass(frozen=True)
class FinalAudio:
    """同一条连接内，完整 SentenceEnd 在这版文本中的边界。"""

    stream: object
    boundaries: tuple[_SentenceBoundary, ...]


def _to_pcm16(chunk: np.ndarray) -> bytes:
    pcm = np.clip(np.asarray(chunk, dtype=np.float32).reshape(-1), -1.0, 1.0)
    return (pcm * 32767.0).astype("<i2").tobytes()


def _pe(value: str) -> str:
    """阿里 RPC 签名要求的 percent-encode（空格→%20，*→%2A，~ 不转义）。"""
    return urllib.parse.quote(str(value), safe="~")


class AliyunToken:
    """用 AccessKey 换 NLS Token，进程内缓存到过期前 5 分钟。"""

    def __init__(self, cfg: AliyunConfig) -> None:
        self.cfg = cfg
        self._value = ""
        self._exp = 0.0
        self._lock = threading.Lock()

    def signature(self, params: dict, secret: str, method: str = "POST") -> str:
        """RPC 风格签名：Base64(HMAC-SHA1(secret + "&", "POST&%2F&" + 规范化查询串))。"""
        items = sorted(params.items())
        canonical = "&".join(f"{_pe(k)}={_pe(v)}" for k, v in items)
        string_to_sign = f"{method}&%2F&{_pe(canonical)}"
        digest = hmac.new(
            f"{secret}&".encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha1
        ).digest()
        return base64.b64encode(digest).decode("utf-8")

    def token_params(self, nonce: str | None = None) -> dict:
        return {
            "AccessKeyId": self.cfg.access_key_id,
            "Action": "CreateToken",
            "Version": "2019-02-28",
            "Format": "JSON",
            "RegionId": self.cfg.area or "cn-shanghai",
            "SignatureMethod": "HMAC-SHA1",
            "SignatureVersion": "1.0",
            "SignatureNonce": nonce or uuid.uuid4().hex,
            "Timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

    def get(self, client, force: bool = False) -> str:
        """优先用手填的 token；否则用 AK/SK 换。"""
        if self.cfg.token and not force:
            return self.cfg.token.strip()
        with self._lock:
            if not force and self._value and time.time() < self._exp - 300:
                return self._value
            params = self.token_params()
            params["Signature"] = self.signature(params, self.cfg.access_key_secret)
            r = client.post(TOKEN_HOST, data=params, timeout=15)
            obj = r.json()
            tok = (obj.get("Token") or {}).get("Id") or ""
            if not tok:
                raise RuntimeError(f"取阿里 Token 失败：{json.dumps(obj, ensure_ascii=False)[:200]}")
            self._value = tok
            self._exp = float((obj.get("Token") or {}).get("ExpireTime") or 0)
            return tok


class AliyunNlsAsr:
    name = "aliyun"
    preferred_max_segment_s = 30.0  # 服务端自己按 max_sentence_silence 断句

    def __init__(
        self, asr: AsrConfig, cfg: AliyunConfig, on_error=None, phrases=None
    ) -> None:
        if not cfg.ready():
            if not cfg.resolved_app_key():
                raise RuntimeError(
                    f"缺{cfg.project_label()}项目的 AppKey。\n\n"
                    "阿里的识别语种绑在项目上，请在「智能语音交互 → 项目管理」中复制对应项目的 AppKey。"
                )
            raise RuntimeError(
                "阿里云语音还需要 AccessKeyId + AccessKeySecret（RAM 控制台创建），\n"
                "或者直接填一个控制台生成的 Token。"
            )
        self.asr = asr
        self.cfg = cfg
        # 阿里按项目区分语种，这里解析出该用哪个 Appkey
        self.app_key = cfg.resolved_app_key()
        self.on_error = on_error or (lambda m: None)
        self.phrases = [p for p in (phrases or []) if p]
        self._auth = AliyunToken(cfg)
        self._init_stream_state()

    def _init_stream_state(self) -> None:
        self._ws = None
        self._alive = False
        self._ready = threading.Event()
        self._closed = False
        self._send_lock = threading.Lock()
        self._text = ""
        self._partial = ""
        self._decode_ms = 0.0
        self._task_id = uuid.uuid4().hex
        self._last_send = 0.0
        self._client = None
        # 建连不上音频回调线程：回调只记账入缓存，建连走后台
        self._state_lock = threading.Lock()
        self._connecting = False
        self._flushing = False
        self._pending = PendingAudio(32000)
        self._backoff = Backoff()
        # 按音频偏移把定稿归到所属句子（和火山同一套思路）：
        # 阿里的 SentenceEnd 带 begin_time(ms)，我们每送一帧累加 _sent_ms。
        self._sent_ms = 0.0
        self._seg_marks: dict[int, float] = {}
        self._cur_seg = 0
        self._closed_segs: set[int] = set()
        self._late: dict[int, str] = {}
        self._sink = None
        self._sink_with_audio = False
        self._final_lock = threading.Lock()
        self._final_audio: dict[int, tuple[str, FinalAudio]] = {}

    # ------------------------------------------------------------------ 连接
    def url(self, token: str) -> str:
        area = (self.cfg.area or "cn-shanghai").strip()
        return f"wss://nls-gateway-{area}.aliyuncs.com/ws/v1?token={token}"

    def start_frame(self) -> dict:
        """StartTranscription 指令。参数都在 payload 里。"""
        payload: dict = {
            "format": "pcm",
            "sample_rate": 16000,
            # 中间结果必须开，否则屏幕上要等到整句结束才有字
            "enable_intermediate_result": True,
            "enable_punctuation_prediction": True,
            "enable_inverse_text_normalization": True,
            # 服务端断句阈值：跟随 VAD（中文 600 / 英文 1100）。
            # 调太大会导致我们收句时服务端还没定稿，只能退而取 partial，句尾缺字。
            "max_sentence_silence": self.cfg.sentence_silence_ms(),
        }
        if self.cfg.vocabulary_id:
            # 阿里热词只能通过「热词表」ID 引用，不能内联传字符串
            payload["vocabulary_id"] = self.cfg.vocabulary_id
        if self.cfg.customization_id:
            payload["customization_id"] = self.cfg.customization_id
        return {
            "header": {
                "appkey": self.app_key,
                "message_id": uuid.uuid4().hex,
                "task_id": self._task_id,
                "namespace": "SpeechTranscriber",
                "name": "StartTranscription",
            },
            "payload": payload,
        }

    def stop_frame(self) -> dict:
        return {
            "header": {
                "appkey": self.app_key,
                "message_id": uuid.uuid4().hex,
                "task_id": self._task_id,
                "namespace": "SpeechTranscriber",
                "name": "StopTranscription",
            },
        }

    def _open(self) -> bool:
        try:
            import httpx
            import websocket
        except ImportError as e:  # pragma: no cover
            self.on_error(f"缺少依赖：{e}")
            return False
        try:
            if self._client is None:
                self._client = httpx.Client(timeout=15.0)
            token = self._auth.get(self._client)
            self._ws = websocket.create_connection(
                self.url(token), timeout=10, enable_multithread=True
            )
            self._ws.send(json.dumps(self.start_frame(), ensure_ascii=False))
            self._ws.settimeout(60)   # 同上：接收超时不能太短
            self._alive = True
            self._last_send = time.perf_counter()
            threading.Thread(target=self._recv_loop, name="ali-rx", daemon=True).start()
            threading.Thread(target=self._heartbeat_loop, name="ali-hb", daemon=True).start()
            # 等 TranscriptionStarted，最多 4 秒；超时不阻塞音频推送
            self._ready.wait(timeout=4.0)
            # 新会话的时间轴从 0 开始，旧偏移标记作废
            with self._final_lock:
                self._sent_ms = 0.0
                self._seg_marks = {}
                self._closed_segs = set()
                self._late = {}
                self._final_audio.clear()
            return True
        except Exception as e:
            self._alive = False
            self.on_error(f"阿里识别连接失败：{type(e).__name__}: {e}")
            return False

    # ------------------------------------------------------------------ 收
    def _recv_loop(self) -> None:
        while self._alive and self._ws is not None:
            ws = self._ws
            try:
                raw = ws.recv()
            except Exception as e:
                # 超时只是这一会儿没数据（说话间隙），不是断线
                if type(e).__name__ in ("WebSocketTimeoutException", "TimeoutError", "timeout"):
                    continue
                self._alive = False
                break
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            self._handle(obj, ws=ws)

    def _handle(self, obj: dict, *, ws=None) -> None:
        head = obj.get("header") or {}
        name = head.get("name") or ""
        payload = obj.get("payload") or {}
        if name == "TranscriptionStarted":
            self._ready.set()
            return
        if name == "TranscriptionResultChanged":
            self._partial = str(payload.get("result") or "")
            return
        if name == "SentenceEnd":
            text = str(payload.get("result") or "").strip()
            if text:
                begin_ms = payload.get("begin_time")
                audio_key = None
                if self._sink_with_audio and head.get("task_id") == self._task_id:
                    index, processed_ms = payload.get("index"), payload.get("time")
                    if (
                        type(index) is int and type(begin_ms) is int and type(processed_ms) is int
                        and index > 0 and 0 <= begin_ms < processed_ms
                    ):
                        audio_key = (index, begin_ms, processed_ms)
                self._route_sentence(begin_ms, text, audio_key, self._ws if ws is None else ws)
            self._partial = ""
            return
        if name == "TranscriptionCompleted":
            self._ready.set()
            return
        if name == "TaskFailed":
            status = head.get("status") or ""
            msg = head.get("status_text") or ""
            hint = ""
            if str(status) == "40000001":
                hint = "｜Token 无效或已过期（阿里 Token 有效期 24 小时）"
            elif str(status) == "40000004":
                hint = "｜并发超限或 AppKey 与项目不匹配"
            self.on_error(f"阿里识别失败 {status}: {msg}{hint}")
            self._alive = False
            self._ready.set()

    def _heartbeat_loop(self) -> None:
        """服务端约 10s 无数据会断；静音期间保活。"""
        while self._alive:
            time.sleep(1.0)
            if not self._alive or self._ws is None:
                return
            if time.perf_counter() - self._last_send < 3.0:
                continue
            try:
                with self._send_lock:
                    # 阿里没有显式心跳指令，重发空音频帧最稳
                    self._ws.send_binary(b"")
                self._last_send = time.perf_counter()
            except Exception:
                self._alive = False
                return

    def _kick_connect(self) -> None:
        """后台建连；回调线程调用必须立刻返回。

        `_flushing` 从建连开始就置真，让「缓存里的旧音频」一定排在
        「连上之后的新音频」前面，不会出现先发后半句、再补前半句。
        """
        with self._state_lock:
            if self._alive or self._connecting:
                return
            if not self._backoff.ready():
                return
            self._connecting = True
            self._flushing = True
        threading.Thread(target=self._connect_worker, name="ali-connect", daemon=True).start()

    def _connect_worker(self) -> None:
        ok = self._open()
        if ok:
            for payload in self._pending.take():
                try:
                    with self._send_lock:
                        self._ws.send_binary(payload)
                except Exception:
                    ok = False
                    break
        with self._state_lock:
            self._connecting = False
            self._flushing = False
            if not ok:
                self._alive = False
        if ok:
            self._backoff.ok()
        else:
            self._backoff.fail()

    def _send(self, payload: bytes) -> bool:
        with self._state_lock:
            ready = self._alive and not self._flushing and self._ws is not None
        if not ready:
            return False
        try:
            with self._send_lock:
                self._ws.send_binary(payload)
            self._last_send = time.perf_counter()
            return True
        except Exception as e:
            self._alive = False
            self.on_error(f"阿里推送音频失败：{type(e).__name__}: {e}")
            return False

    # ------------------------------------------------------------------ 接口
    def bind_final_sink(self, cb, *, with_audio: bool = False) -> None:
        with self._final_lock:
            self._sink = cb
            self._sink_with_audio = with_audio

    def set_segment(self, seg_id: int) -> None:
        with self._final_lock:
            self._cur_seg = seg_id
            self._seg_marks[seg_id] = self._sent_ms
            self._closed_segs.discard(seg_id)
            if len(self._seg_marks) > 12:
                for k in sorted(self._seg_marks)[:-8]:
                    self._seg_marks.pop(k, None)
                    self._late.pop(k, None)
                    self._final_audio.pop(k, None)

    def _owner_of(self, begin_ms) -> int:
        if begin_ms is None or not self._seg_marks:
            return self._cur_seg
        try:
            key = float(begin_ms)
        except (TypeError, ValueError):
            return self._cur_seg
        return owner_of(dict(self._seg_marks), key)

    def _append_final(self, head: str, tail: str, current: bool) -> str:
        return head + tail if current else merge_overlap(head, tail)

    def _route_sentence(
        self, begin_ms, text: str, audio_key: tuple[int, int, int] | None, stream: object | None,
    ) -> None:
        with self._final_lock:
            owner = self._owner_of(begin_ms)
            current = owner == self._cur_seg and owner not in self._closed_segs
            prior = self._text if current else self._late.get(owner, "")
            merged = self._append_final(prior, text, current)
            audio = None
            if self._sink_with_audio:
                merged, audio = self._merge_final_audio(owner, prior, text, merged, audio_key, stream)
            if current:
                self._text = merged
                return
            # 迟到句尾属于已收口的那一段，不能并进当前句
            self._late[owner] = merged
            sink, with_audio = self._sink, self._sink_with_audio
        if sink is not None:
            try:
                if with_audio:
                    sink(owner, merged, "", audio)
                else:
                    sink(owner, merged, "")
            except Exception:
                pass

    def _merge_final_audio(
        self, owner: int, prior: str, text: str, merged: str,
        key: tuple[int, int, int] | None, stream: object | None,
    ) -> tuple[str, FinalAudio | None]:
        """只有完整回包才有可用于剥离的字符边界。"""
        previous = self._final_audio.pop(owner, None)
        if (
            key is None or stream is None or stream is not self._ws
            or owner not in self._seg_marks or key[1] < self._seg_marks[owner]
        ):
            return merged, None
        index, begin_ms, processed_ms = key
        earlier = ()
        if previous is not None and previous[0] == prior and previous[1].stream is stream:
            known = previous[1].boundaries
            last = known[-1]
            if index > last.index and begin_ms >= last.processed_ms:
                # 这是另一段音频，即使说了同样的话，也必须保留这次的全文。
                merged = prior + text
                earlier = known
        if (not earlier and merged != text) or len(earlier) >= 40:
            return merged, None
        boundaries = (*earlier, _SentenceBoundary(index, begin_ms, processed_ms, len(merged)))
        audio = FinalAudio(stream, boundaries)
        self._final_audio[owner] = (merged, audio)
        return merged, audio

    def take_final(
        self, seg_id: int, *, with_audio: bool = False,
    ) -> tuple[str, str] | tuple[str, str, FinalAudio | None] | None:
        """非阻塞取件。显式请求时，第三项为随文本一起取出的回包证据。"""
        with self._final_lock:
            self._closed_segs.add(seg_id)
            text = self._late.get(seg_id, "")
            if seg_id == self._cur_seg:
                text = merge_overlap(text, merge_overlap(self._text, self._partial))
                self._text = ""
                self._partial = ""
            if not text:
                return None
            self._late[seg_id] = text
            if with_audio:
                record = self._final_audio.get(seg_id)
                if record is not None and record[0] == text and record[1].stream is self._ws:
                    return text, "", record[1]
                self._final_audio.pop(seg_id, None)
                return text, "", None
            return text, ""

    def reset(self) -> None:
        self._text = ""
        self._partial = ""


    def _current_text(self) -> str:
        """当前这一句到目前为止的完整文本。

        阿里自己的 `SentenceEnd` 会把已经说完的分句挪进 `_text`，
        `TranscriptionResultChanged` 只给**正在说的那一句**。
        原来 accept 只返回 `_partial`，一旦阿里先断了一次句，
        字幕就只剩最后半句——和火山那个坑是同一个形状。
        """
        return merge_overlap(self._text, self._partial)

    def accept(self, samples: np.ndarray) -> str:
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        payload = _to_pcm16(arr)
        self._sent_ms += arr.size / 16.0
        if not self._send(payload):
            # 未就绪：进 1 秒有界缓存，连上后补发；超限丢最旧并计数
            self._pending.push(payload)
            self._kick_connect()
        return self._current_text()

    def result(self) -> str:
        """返回自上次 reset 以来的累积文本。"""
        t0 = time.perf_counter()
        deadline = t0 + 0.8
        while time.perf_counter() < deadline:
            if self._text:
                break
            time.sleep(0.02)
        # 两句都要：原来 `_text or _partial` 在有定稿时把未定稿整段丢掉，
        # 落句从 159 字缩到 23 字
        out = merge_overlap(self._text, self._partial)
        self._text = ""
        self._partial = ""
        self._decode_ms = (time.perf_counter() - t0) * 1000
        return out.strip()

    @property
    def last_decode_ms(self) -> float:
        return self._decode_ms

    @property
    def dropped_ms(self) -> float:
        """未就绪期间被丢掉、且没能补发的音频时长。"""
        return self._pending.dropped_ms

    def warmup(self, seconds: float = 0.0) -> float:
        """点「开始」时后台建连，别等第一句话到了才握手（非阻塞）。"""
        self._kick_connect()
        return 0.0

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._pending.clear()
        try:
            if self._ws is not None and self._alive:
                with self._send_lock:
                    self._ws.send(json.dumps(self.stop_frame(), ensure_ascii=False))
                time.sleep(0.1)
        except Exception:
            pass
        self._alive = False
        try:
            if self._ws is not None:
                self._ws.close()
        except Exception:
            pass
        try:
            if self._client is not None:
                self._client.close()
        except Exception:
            pass


def build(cfg, on_error=None) -> AliyunNlsAsr:
    return AliyunNlsAsr(cfg.asr, cfg.aliyun, on_error, phrases=cfg.aliyun.phrases)
