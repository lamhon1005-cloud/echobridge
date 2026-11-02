"""Azure MAI-Transcribe-2-Streaming 适配器（预览版）。

协议是仿 OpenAI Realtime 的 WebSocket，不是老的 Speech SDK：

    wss://{resource}.services.ai.azure.com/mai/v1/realtime?intent=transcription

流程：连上 → 收 session.created → 发 session.update 配置 → 收 session.updated
      → 循环 input_audio_buffer.append(base64 PCM16) → 需要定稿时 input_audio_buffer.commit
      → 收 conversation.item.input_audio_transcription.completed

三个和我们的架构直接相关的约束：
  1. **服务端没有 VAD**（turn_detection 只支持 null），必须由我们发 commit ——正好我们的 VAD 管着断句；
  2. **首次 append 之后配置不可再改**，所以会话要跨句复用，不能每句重连；
  3. 单会话上限 1 小时，超时需重建（这里做了 55 分钟自动重建）。
"""

from __future__ import annotations

import base64
import json
import threading
import time
import uuid

import numpy as np

CONNECT_TIMEOUT = 10.0
COMMIT_TIMEOUT = 3.0
MAX_SESSION_S = 55 * 60


class AzureMaiAsr:
    name = "azure_mai"
    # 服务端无 VAD，段落切分完全由我们控制；保持和全局默认一致
    preferred_max_segment_s = 12.0

    def __init__(self, cfg, on_error=None) -> None:
        az = cfg.azure
        if not (az.endpoint and az.api_key and az.deployment):
            raise RuntimeError(
                "Azure MAI 需要三项：端点（https://xxx.services.ai.azure.com）、API Key、部署名"
            )
        self.cfg = cfg
        self.az = az
        self.on_error = on_error or (lambda m: None)

        self._ws = None
        self._alive = False
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._opened_at = 0.0

        self._deltas = ""
        self._intermediate = ""
        self._completed_text = ""
        self._seg_done = threading.Event()
        self._decode_ms = 0.0
        self._retries = 0
        self._next_attempt = 0.0

    # ------------------------------------------------------------------ 连接
    def _url(self) -> str:
        ep = self.az.endpoint.strip().rstrip("/")
        for prefix in ("https://", "wss://", "http://", "ws://"):
            if ep.startswith(prefix):
                ep = ep[len(prefix) :]
                break
        return f"wss://{ep}/mai/v1/realtime?intent=transcription"

    def _open(self) -> bool:
        import websocket

        try:
            ws = websocket.create_connection(
                self._url(),
                header=[f"api-key: {self.az.api_key}"],
                timeout=CONNECT_TIMEOUT,
                enable_multithread=True,
            )
            ws.settimeout(1.0)
            self._ws = ws
            self._alive = True
            self._opened_at = time.perf_counter()
            threading.Thread(target=self._recv_loop, name="azure-mai-rx", daemon=True).start()
            self._configure()
            return True
        except Exception as e:
            self._alive = False
            self.on_error(f"Azure 识别连接失败：{type(e).__name__}: {e}")
            return False

    def _configure(self) -> None:
        lang = (self.az.language or "").strip()
        trans: dict = {"model": self.az.deployment}
        # 自动检测语言时必须整个字段省略。传 "language": null 会被网关判成
        # 类型错误（实测「language type error」），而不是"用默认值"。
        if lang:
            trans["language"] = lang
        payload = {
            "type": "session.update",
            "event_id": f"cfg-{uuid.uuid4().hex[:8]}",
            "session": {
                "type": "transcription",
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcm", "rate": 16000},
                        "transcription": trans,
                        # 服务端 VAD / 降噪只支持 null；断句由我们自己的 VAD 负责
                        "turn_detection": None,
                        "noise_reduction": None,
                    }
                },
            },
        }
        self._send(payload)

    def _send(self, obj: dict) -> None:
        ws = self._ws
        if ws is None:
            return
        with self._send_lock:
            ws.send(json.dumps(obj))

    def _ensure_open(self) -> bool:
        if self._alive and self._ws is not None:
            if time.perf_counter() - self._opened_at < MAX_SESSION_S:
                return True
            # 会话上限 1 小时，到点主动换一条，别等它自己断
            self._close()
        if time.perf_counter() < self._next_attempt:
            return False
        self._retries += 1
        self._next_attempt = time.perf_counter() + min(30.0, 2.0 ** min(self._retries, 4))
        ok = self._open()
        if ok:
            self._retries = 0
        return ok

    def _close(self) -> None:
        self._alive = False
        ws, self._ws = self._ws, None
        if ws is None:
            return
        try:
            ws.close()
        except Exception:
            pass

    # ------------------------------------------------------------------ 收包
    def _recv_loop(self) -> None:
        ws = self._ws
        while self._alive and ws is not None:
            try:
                raw = ws.recv()
            except Exception:
                continue
            if not raw:
                break
            try:
                ev = json.loads(raw)
            except Exception:
                continue
            kind = ev.get("type", "")
            if kind.endswith(".delta"):
                with self._lock:
                    self._deltas += ev.get("delta", "")
            elif kind.endswith(".intermediate"):
                with self._lock:
                    self._intermediate = ev.get("intermediate", "")
            elif kind.endswith(".completed"):
                with self._lock:
                    self._completed_text = ev.get("transcript", "")
                self._seg_done.set()
            elif kind == "error" or kind.endswith(".failed"):
                self.on_error(f"Azure 识别错误：{ev.get('error') or ev.get('message') or raw[:200]}")
        if self._alive:
            self._alive = False

    # ------------------------------------------------------------------ 接口
    def reset(self) -> None:
        with self._lock:
            self._deltas = ""
            self._intermediate = ""
            self._completed_text = ""
        self._seg_done.clear()
        if not self._alive:
            self._ensure_open()

    def _hypothesis(self) -> str:
        """当前假设：已确定的 delta + 还在变的中间片段。

        注意这里**不能**顺手 commit：accept() 是每 20ms 调一次的推送接口，
        在里面调 result() 会演变成每帧提交一次，服务端被切成一地碎片，
        而且 `_seg_done.wait()` 会把主循环卡住——这正是长文本"到结束才一起出现"的另一种成因。
        """
        with self._lock:
            return (self._deltas + self._intermediate).strip()

    def accept(self, samples: np.ndarray) -> str:
        if not self._ensure_open():
            return self._hypothesis()
        pcm = np.clip(np.asarray(samples, dtype=np.float32).reshape(-1), -1.0, 1.0)
        raw = (pcm * 32767.0).astype("<i2").tobytes()
        t0 = time.perf_counter()
        try:
            self._send({"type": "input_audio_buffer.append", "audio": base64.b64encode(raw).decode("ascii")})
        except Exception as e:
            self._alive = False
            self.on_error(f"Azure 识别发送失败：{type(e).__name__}: {e}")
        self._decode_ms = (time.perf_counter() - t0) * 1000
        return self._hypothesis()

    def result(self) -> str:
        hypothesis = self._hypothesis()
        if not self._alive:
            return hypothesis

        # 让服务端把当前缓冲定稿；我们自己的 VAD 已经判定"这句说完了"
        self._seg_done.clear()
        with self._lock:
            self._completed_text = ""
        try:
            self._send({"type": "input_audio_buffer.commit"})
        except Exception:
            return hypothesis

        self._seg_done.wait(COMMIT_TIMEOUT)
        with self._lock:
            final = self._completed_text.strip()
            self._deltas = ""
            self._intermediate = ""
        return final or hypothesis

    @property
    def last_decode_ms(self) -> float:
        return self._decode_ms

    def warmup(self, seconds: float = 0.0) -> float:
        t0 = time.perf_counter()
        self._ensure_open()
        return (time.perf_counter() - t0) * 1000

    def close(self) -> None:
        self._close()


def build(cfg, on_error=None) -> AzureMaiAsr:
    return AzureMaiAsr(cfg, on_error)
