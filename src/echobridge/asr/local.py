"""本地识别：所有本地引擎都走 llama.cpp（GGUF），一个模型一个 `llama-server`。

- `LlamaServerAsr`：Rumble-2-Flash 与 Qwen3-ASR 共用这一套。进程由
  `llama_runtime` 按 spec 复用，在内存中编码 WAV → `POST /v1/audio/transcriptions`。
- 两家对引擎的契约完全一致：`accept()` 攒帧、`end_segment()` 提交、解码在线程池里跑、
  迟到的定稿由 `bind_final_sink` 回写——所以引擎、字幕、翻译三层不用知道后面是谁。

**没有 fp32 回退**。Qwen3-ASR 原来的自带 venv（transformers fp32，4.4 GB）已经删掉：
同一个模型 GGUF Q8_0 只有 2.0 GB，解码是访存瓶颈，量化后实测更快；留一条静默降级，
只会让人以为"今天怎么这么慢"。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import re
import threading
import time
import urllib.request
import wave

import numpy as np

from .. import llama_runtime
from ..llama_runtime import ServerSpec
from ..local_inference import inference_slot
from ..subtitle import is_prefix_version

#: llama-server 的转写端点只认 ISO 码：传 `Chinese` 会被忽略，输出变成
#: `language Chinese<asr_text>正文`。传 `zh` 才是纯文本（实测 b12811）。
_ISO_CODES = ("zh", "en", "yue", "ja", "ko", "fr", "de", "es", "ru")
#: 兜底：万一服务端还是带了语种前缀，落句前剥掉。
_PREFIX = re.compile(r"^\s*language\s+[^<]*<asr_text>\s*")
#: 本机回环绕开系统代理（公司网关把 HTTP_PROXY 指到远端时，健康检查/转写都会 502）。
_LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _pcm(frames) -> bytes:
    return (np.clip(np.concatenate(frames), -1, 1) * 32767).astype("<i2").tobytes()


def _wav_bytes(frames, rate: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", ""))
        wav.writeframes(_pcm(frames))
    return buffer.getvalue()


class _SegmentAsr:
    """分段识别的公共骨架：攒帧 → 段末提交 → 线程池解码 → 迟到定稿回写。"""

    independent_segments = True

    def __init__(self, cfg, on_error=None):
        self.name = cfg.asr.provider
        self.rate = cfg.audio.samplerate
        self.options = cfg.local_inference
        self.on_error = on_error
        self.last_decode_ms = 0.0
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="local-asr")
        self._pending = set()
        self._lock = threading.Lock()
        self._sink = None
        self._frames = []
        self._claimed = None

    # ---- 子类实现 ----
    def warmup(self) -> None:
        raise NotImplementedError

    def _decode(self, frames) -> str:
        raise NotImplementedError

    # ---- 与引擎的契约 ----
    def reset(self) -> None:
        self._frames = []

    def accept(self, samples):
        self._frames.append(np.asarray(samples, dtype=np.float32).copy())
        return ""

    def result(self):
        return self._pool.submit(self._decode, self._frames.copy()).result()

    def bind_final_sink(self, cb):
        self._sink = cb

    def pending_final_ids(self):
        with self._lock:
            return self._pending.copy()

    def take_final(self, seg_id):
        # The engine registers the segment for late finals, then calls end_segment.
        self._claimed = self._frames
        return None

    def end_segment(self, seg_id):
        frames, self._claimed = self._claimed, None
        if not frames:
            return
        with self._lock:
            full = len(self._pending) >= 12
            if not full:
                self._pending.add(seg_id)
        if full:
            if self.on_error:
                self.on_error(f"{self.name} 识别积压，无法接收第 {seg_id} 段")
            return
        self._pool.submit(self._deliver, seg_id, frames)

    def _deliver(self, seg_id, frames):
        try:
            text = self._decode(frames)
            if self._sink and (text or getattr(self, "rolling_audio_preview", False)):
                self._sink(seg_id, text, "")
        except Exception as exc:
            if self.on_error:
                self.on_error(str(exc))
        finally:
            with self._lock:
                self._pending.discard(seg_id)

    def close(self):
        self._pool.shutdown(wait=True)


class LlamaServerAsr(_SegmentAsr):
    """llama.cpp 识别：`llama-server` 常驻，每段 POST 转写。

    为什么值得（同一批 VAD 分段实测）：
    Rumble 权重 1.0 GB fp32 → 0.28 GB（Q5_K_M），中文段 2.56 → 0.99 s、
    英文段 2.08 → 0.95 s；Qwen3-ASR-1.7B 从 4.4 GB fp32 换成 2.0 GB Q8_0，
    冷启动也从 23–60 秒降到 1–2 秒。两家的 GGUF 都带 mmproj（音频编码器），
    只是文件名不同——`_GGUF` 里一个模型一行。
    """

    #: 模型加载实测 1–2 秒；给足余量，冷盘也够。
    READY_TIMEOUT_S = 120.0

    #: provider → (配置里的模型字段, mmproj 字段, 默认模型文件, 默认 mmproj, 旧文件名)
    _GGUF = {
        "rumble2_flash": ("llama_model", "llama_mmproj",
                          "Rumble-2-Flash-AD-Q5_K_M.gguf", "mmproj-Rumble-2-Flash-Q8_0.gguf",
                          ("AD-Q5_K_M.gguf", "mmproj-Q8_0.gguf")),
        "qwen3_asr": ("llama_qwen_model", "llama_qwen_mmproj",
                      "Qwen3-ASR-1.7B-Q8_0.gguf", "mmproj-Qwen3-ASR-1.7B-Q8_0.gguf", None),
    }

    def __init__(self, cfg, on_error=None):
        super().__init__(cfg, on_error)
        if self.name not in self._GGUF:
            raise RuntimeError(f"未知的本地识别引擎：{self.name}")
        model_field, mmproj_field, model_name, mmproj_name, legacy = self._GGUF[self.name]
        self.model_path = self._resolve(cfg, getattr(self.options, model_field, ""), model_name,
                                        legacy[0] if legacy else "")
        self.mmproj_path = self._resolve(cfg, getattr(self.options, mmproj_field, ""), mmproj_name,
                                         legacy[1] if legacy else "")
        threads = self.options.qwen_threads if self.name == "qwen3_asr" else self.options.rumble_threads
        self.threads = self.options.asr_threads if threads is None else threads
        self.spec = ServerSpec(
            bin=llama_runtime.server_bin(cfg), model=self.model_path, mmproj=self.mmproj_path,
            ctx=int(getattr(self.options, "llama_ctx", 4096) or 4096),
            threads=int(self.threads or 0),
            port=int(getattr(self.options, "llama_port", 0) or 0),
        )
        # 缺文件当场报：点"开始"才发现在加载阶段失败，排查成本高一层。
        missing = self.spec.missing()
        if missing:
            raise RuntimeError(f"找不到 {self.name} 的 llama.cpp 运行文件：" + "、".join(missing))
        self._iso = cfg.mt.source_lang if cfg.mt.source_lang in _ISO_CODES else ""
        self._server = None

    @staticmethod
    def _resolve(cfg, configured: str, default_name: str, legacy_name: str) -> Path:
        """显式配置优先；否则用新文件名，实在没有就认第一版部署的旧文件名。"""
        text = str(configured or "").strip()
        if text:
            return Path(text)
        root = llama_runtime.model_root(cfg)
        path, legacy = root / default_name, root / legacy_name if legacy_name else None
        return legacy if (legacy and not path.is_file() and legacy.is_file()) else path

    def warmup(self):
        if self._server is not None and self._server.alive():
            return
        self._server = llama_runtime.acquire(self.spec)

    @property
    def _base(self) -> str:
        return self._server.base if self._server is not None else ""

    def _request(self, frames, *, stream: bool = False) -> urllib.request.Request:
        boundary = f"----echobridge{int(time.time() * 1000)}"
        body = bytearray()
        fields = [("temperature", "0")]
        if stream:
            fields.append(("stream", "true"))
        if self._iso:
            fields.insert(0, ("language", self._iso))
        for key, value in fields:
            body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n"
                     f"{value}\r\n").encode()
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                 f"filename=\"segment.wav\"\r\nContent-Type: audio/wav\r\n\r\n").encode()
        body += _wav_bytes(frames, self.rate)
        body += f"\r\n--{boundary}--\r\n".encode()
        return urllib.request.Request(
            f"{self._base}/v1/audio/transcriptions", data=bytes(body),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )

    def _decode(self, frames):
        if not frames:
            return ""
        if self._server is None or not self._server.alive():
            raise RuntimeError(f"{self.name} 的 llama-server 尚未就绪")
        start = time.monotonic()
        request = self._request(frames)
        with inference_slot(self.options.parallel), _LOCAL.open(request, timeout=180) as resp:
            payload = json.loads(resp.read())
        text = _PREFIX.sub("", str(payload.get("text", ""))).strip()
        self.last_decode_ms = (time.monotonic() - start) * 1000
        return text

    def close(self):
        super().close()
        server, self._server = self._server, None
        llama_runtime.release(server)


class _Preview:
    """One segment's mailbox. Reset swaps it before accepting any more audio."""

    def __init__(self):
        self.cancel = threading.Event()
        self.text = ""


class RumbleStreamingAsr(LlamaServerAsr):
    # The transcription endpoint accepts a complete WAV per request. Re-decode
    # the growing prefix while keeping the original audio for the final pass.
    rolling_audio_preview = True
    first_preview_s = 1.6
    preview_interval_s = 1.8

    def __init__(self, cfg, on_error=None):
        super().__init__(cfg, on_error)
        self._preview = _Preview()
        self._preview_job = None
        self._preview_enabled = True
        self._samples = 0
        self._next_preview = round(self.first_preview_s * self.rate)

    def reset(self):
        super().reset()
        self._preview.cancel.set()
        self._preview = _Preview()
        self._samples = 0
        self._next_preview = round(self.first_preview_s * self.rate)

    def accept(self, samples):
        super().accept(samples)
        self._samples += len(samples)
        if (self._preview_enabled and self._samples >= self._next_preview
                and (self._preview_job is None or self._preview_job.done())
                and not self.pending_final_ids()):
            self._next_preview = self._samples + round(self.preview_interval_s * self.rate)
            self._preview_job = self._pool.submit(self._read_preview, self._frames.copy(), self._preview)
        return self._preview.text

    def _read_preview(self, frames, preview):
        try:
            request = self._request(frames, stream=True)
            with inference_slot(self.options.parallel):
                if preview.cancel.is_set():
                    return
                with _LOCAL.open(request, timeout=4) as response:
                    if response.headers.get_content_type() != "text/event-stream":
                        raise ValueError("转写接口未返回 SSE")
                    raw = ""
                    for line in response:
                        if preview.cancel.is_set():
                            return
                        if not line.startswith(b"data:"):
                            continue
                        data = line[5:].strip()
                        if data == b"[DONE]":
                            break
                        packet = json.loads(data)
                        if "error" in packet:
                            raise ValueError(str(packet["error"]))
                        kind = packet.get("type")
                        if kind == "transcript.text.delta":
                            raw += packet["delta"]
                        elif kind == "transcript.text.done":
                            raw = packet.get("text") or raw
                        else:
                            continue
                        # Don't display a language tag broken across packets.
                        prefix = raw.lstrip()
                        if not self._iso and ("language ".startswith(prefix) or prefix.startswith("language ")):
                            if "<asr_text>" not in prefix:
                                continue
                        text = _PREFIX.sub("", raw).rstrip(" 。.!！?？").strip()
                        # A fresh decode starts from token one. Permit a revised
                        # beginning only when the longer snapshot has completed.
                        if text and (text.startswith(preview.text) or is_prefix_version(preview.text, text)
                                     or (kind == "transcript.text.done" and len(text) > len(preview.text))):
                            preview.text = text
        except Exception as exc:
            if not preview.cancel.is_set():
                self._preview_enabled = False
                if self.on_error:
                    self.on_error(f"Rumble 实时预览暂不可用，本场继续整段识别：{exc}")

    def close(self):
        self._preview.cancel.set()
        super().close()


def build(cfg, on_error=None):
    """本地引擎只有 llama.cpp 一条路：GGUF + mmproj 缺一个就在构造时报错。"""
    if cfg.asr.provider == "rumble2_flash":
        return RumbleStreamingAsr(cfg, on_error)
    return LlamaServerAsr(cfg, on_error)
