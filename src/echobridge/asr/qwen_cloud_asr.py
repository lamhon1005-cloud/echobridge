"""百炼 Qwen Audio 3.1 实时识别：双向 WebSocket、PCM 输入、只输出原文。

服务端**自己断句**（`sentence_id` + `sentence_end`），每条 `result-generated`
的 `text` 都是**该句当前的整句全量**（不是增量，下一包会整句重给并纠正上一版）。

适配器把「服务端的一句」当作一个**回合（turn）**，走引擎现成的 `uses_server_turns`
那条分支：一段一行、落句即封口，**不碰 `RowAssembler` 的拼行与前缀剥离**。

## 为什么不能用 `begin_time` 判归属（这是「丢句」的根因）

本地 VAD 要等 1050ms（英文）/ 900ms（中文）静音才收口，而服务端按自己的
`max_sentence_silence`（默认 800ms）断句——**服务端总是先断**。于是下一句的
`begin_time` 必然落在这段「服务端已经收口、本地还没开新段」的静音里，比本地
段标记早 480–1610ms（实测 75 秒英文：段标记 14820ms / 句起点 13210ms、
36000 / 35520、66000 / 65390）。旧实现按 `owner_of(begin_time) == _cur_seg`
过滤中间结果，**第 2 段起每一句的 partial 都被整条丢掉**，定稿也被判给上一段
（已收口）当迟到改写。实测 75 秒英文只落 2 句、36 秒之后一个字都没有。

`begin_time` 本身也不可靠：同一句里它会变（27930 → 28090 → 28130）。

## 为什么不在适配器里按真句末再切细

服务端一句 8–27 秒，里面包着 1–4 个真句子，看着该按 `。`/`. ` 再切。**实测不行**：
按句切出去的那一片，有 **15.9% 的字**在服务端随后的定稿里被改写过
（`the cardiologist` → `a cardiologist`、`CADAD.` → `CAD.`、
`develop.` → `develop,`）。切出去的字已经封口，改不回来——观众看到的是永久错字。
所以断句只认 `sentence_end`，一行就是服务端的一句；行内靠草稿译文边说边译。

## 为什么不走 `RowAssembler`

试过让一句「跟着当前本地段走」，交给引擎按前缀剥离（`ALIYUN_SENTENCE` 那条路）：
服务端一句跨 20 秒、本地切了三四段，句子被搬到新段后 `take_final` 会把**整句**
再交一遍，引擎按上一段的水位剥前缀——服务端一旦改写了句中措辞（千问几乎每句
都改），就剥不动、整段重发。实测中文 75 秒里同一批内容出了两轮行。
改成回合制后一段一行，根本没有「剥前缀」这件事，重复与串行都不可能发生。

## 服务端中间结果会「粘连」，这是模型行为，不是我们的 bug

同一句里会出现 `Kapetsky` → `Kapetskycardiologist` →
`Kapetskycardiologistf Mayo Clinic` → `Dr. Steven Kopecky, the cardiologist
at Mayo Clinic`：服务端把新解出的尾巴直接接在旧假设后面，约 1 秒后才整句
重解码纠正。适配器只负责**把纠正后的版本如实交出去**，不去猜哪个版本对。
"""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from collections import deque

import numpy as np

from .aliyun_nls import AliyunNlsAsr, _to_pcm16
from .link import PendingAudio

MODEL = "qwen-audio-3.1-asr-flash-streaming"
LANGUAGE_HINTS = frozenset(("zh", "en", "ja", "ko", "fr", "de", "es", "ru"))
REGIONS = {
    "beijing": ("cn-beijing", "dashscope.aliyuncs.com"),
    "singapore": ("ap-southeast-1", "dashscope-intl.aliyuncs.com"),
}
#: 服务端 VAD 模型。留空 = 不传，走服务端默认 `far_field_meeting_16k`。
#: 实测（75 秒素材，各跑一次）：英文 `near_meeting_16k` 的改写跳变 30→24、
#: 中文反而 22→25 且句数 6→8。两种语种方向相反、差异在噪声内，所以默认不传。
VAD_MODELS = ("near_meeting_16k", "far_field_meeting_16k")
#: 一行（=服务端一句）到这么长还没有 `sentence_end`，就按空白/标点硬切一刀。
#: 正常一句 8–27 秒、300–600 字，够不到；这是「服务端一直不断句」的兜底。
HARD_CAP_CHARS = 900


class QwenCloudAsr(AliyunNlsAsr):
    """复用 NLS 的音频缓存与建连治理，但**不**复用它的协议与文本拼接。"""

    name = "qwen_cloud_asr"
    #: 一段一行、落句即封口，不走 `RowAssembler` 的拼行与前缀剥离。
    uses_server_turns = True
    #: 回合一交出去就立刻开下一段（服务端可能已经在说下一句了）。
    keep_server_turn_open = True
    #: 本地 VAD 已经判停、但服务端还没给 `sentence_end` 时最多再等这么久。
    #: 服务端要 800ms 静音才断句，留 2.5 秒足够它把最后几个词吐完。
    server_turn_grace_s = 2.5
    preferred_max_segment_s = 20.0

    def __init__(self, cfg, on_error=None):
        self.asr = cfg.asr
        self.cfg = cfg.dashscope
        if not self.cfg.api_key.strip():
            raise RuntimeError("千问流式识别需要百炼 API Key。")
        self.source = (cfg.mt.source_lang or "zh").strip().lower()
        self.on_error = on_error or (lambda _message: None)
        self._init_stream_state()
        self._pending = PendingAudio(96000)
        self._finished = threading.Event()
        self._opened = False
        self._base_ms = 0.0
        self._last_final = 0
        #: 已经定稿、还没被 `take_final` 取走的回合（一段一行）。
        self._turns: deque[str] = deque()
        #: 正在说的那一句：`sentence_id` / 当前整句全量 / 已交付出去的字数。
        self._open_sid = 0
        self._open_text = ""
        self._consumed = 0

    # ------------------------------------------------------------------ 端点
    def url(self):
        region = (self.cfg.region or "beijing").strip().lower()
        if region not in REGIONS:
            raise RuntimeError("千问流式识别只配置了北京和新加坡地域。")
        zone, host = REGIONS[region]
        workspace = self.cfg.workspace_id.strip()
        if workspace:
            if not re.fullmatch(r"[A-Za-z0-9-]+", workspace):
                raise RuntimeError("百炼业务空间 ID 格式不正确。")
            host = f"{workspace}.{zone}.maas.aliyuncs.com"
        return f"wss://{host}/api-ws/v1/inference"

    def _frame(self, action, payload):
        return {"header": {"action": action, "task_id": self._task_id, "streaming": "duplex"},
                "payload": payload}

    def start_frame(self):
        params = {"format": "pcm", "sample_rate": 16000, "heartbeat": True}
        if self.source in LANGUAGE_HINTS:
            params["language_hints"] = [self.source]
        elif self.source == "yue":
            params["keep_dialect"] = True
        vad = (getattr(self.cfg, "asr_vad_model", "") or "").strip()
        if vad in VAD_MODELS:
            params["vad_model"] = vad
        try:
            silence = int(getattr(self.cfg, "asr_sentence_silence_ms", 0) or 0)
        except (TypeError, ValueError):
            silence = 0
        if silence:
            params["max_sentence_silence"] = max(200, min(6000, silence))
        return self._frame("run-task", {
            "task_group": "audio", "task": "asr", "function": "recognition",
            "model": MODEL, "parameters": params, "input": {},
        })

    def stop_frame(self):
        return self._frame("finish-task", {"input": {}})

    # ------------------------------------------------------------------ 连接
    def _kick_connect(self):
        with self._state_lock:
            if self._alive or self._connecting or self._closed or not self._backoff.ready():
                return
            self._connecting = self._flushing = True
        threading.Thread(target=self._connect_worker, name="qwen-asr-connect", daemon=True).start()

    def _connect_worker(self):
        ws = None
        ok = False
        try:
            import websocket
            url = self.url()
            ws = websocket.create_connection(
                url, header=[f"Authorization: Bearer {self.cfg.api_key.strip()}"],
                timeout=5, enable_multithread=True, redirect_limit=0,
            )
            with self._state_lock:
                if self._closed:
                    return
                self._ws = ws
                self._task_id = uuid.uuid4().hex
                self._opened = False
                with self._final_lock:
                    # 新连接的服务端句号从 1 重新算，旧账必须作废
                    self._last_final = 0
                    self._turns.clear()
                    self._open_sid = 0
                    self._open_text = ""
                    self._consumed = 0
                self._ready.clear()
                self._finished.clear()
                self._alive = True
            ws.send(json.dumps(self.start_frame()))
            threading.Thread(target=self._receive, args=(ws,), name="qwen-asr-rx", daemon=True).start()
            if not self._ready.wait(5) or not self._opened or not self._alive:
                if self._alive and not self._closed:
                    self.on_error("千问流式识别未收到任务启动确认。")
                return
            first = True
            while True:
                with self._state_lock:
                    if self._closed or not self._alive:
                        return
                    if first:
                        self._base_ms = self._sent_ms - self._pending.queued_ms
                        first = False
                    chunks = self._pending.take()
                    if not chunks:
                        self._connecting = self._flushing = False
                        ok = True
                        self._backoff.ok()
                        return
                for chunk in chunks:
                    with self._send_lock:
                        if self._closed:
                            return
                        ws.send_binary(chunk)
        except Exception as exc:
            if not self._closed:
                status = getattr(exc, "status_code", None)
                if status in (401, 403):
                    self.on_error(f"千问流式识别鉴权失败（HTTP {status}）：检查百炼 Key、地域和模型权限。")
                else:
                    self.on_error(f"千问流式识别建连失败（{type(exc).__name__}）。")
        finally:
            if not ok:
                with self._state_lock:
                    self._alive = self._connecting = self._flushing = False
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:
                        pass
                self._backoff.fail()

    def _receive(self, ws):
        while self._alive and self._ws is ws:
            try:
                raw = ws.recv()
                if not raw:
                    break
                msg = json.loads(raw)
                if isinstance(msg, dict):
                    self._handle(msg, ws=ws)
            except (ValueError, TypeError):
                continue
            except Exception as exc:
                if type(exc).__name__ in ("WebSocketTimeoutException", "TimeoutError"):
                    continue
                break
        if self._ws is ws:
            self._alive = False
            self._ready.set()
            self._finished.set()

    # ------------------------------------------------------------------ 事件
    def _handle(self, obj, *, ws=None):
        head = obj.get("header") or {}
        if head.get("task_id") != self._task_id or (ws is not None and ws is not self._ws):
            return
        event = head.get("event")
        if event == "task-started":
            self._opened = True
            self._ready.set()
        elif event == "task-finished":
            self._finished.set()
        elif event == "task-failed":
            code = re.sub(r"[^A-Za-z0-9_.-]", "", str(head.get("error_code") or ""))[:64]
            self.on_error(f"千问流式识别任务失败（{code or '未知错误'}）。")
            self._alive = False
            self._ready.set()
            self._finished.set()
        elif event == "result-generated":
            self._on_result(obj)

    def _on_result(self, obj):
        sentence = (((obj.get("payload") or {}).get("output") or {}).get("sentence")) or {}
        if sentence.get("heartbeat"):
            return
        sid = sentence.get("sentence_id")
        # 心跳的 sentence_id 固定为 0；非 int 一律当噪声丢掉
        if type(sid) is not int or sid <= 0:
            return
        text = str(sentence.get("text") or "").strip()
        final = bool(sentence.get("sentence_end"))
        with self._final_lock:
            if sid != self._open_sid:
                if sid <= self._last_final:
                    return                      # 迟到重发的旧句，已经交付过
                # 换句了：上一句没等到 sentence_end 就被服务端丢了，先把尾巴交出去
                self._flush_open_locked()
                self._open_sid, self._open_text, self._consumed = sid, "", 0
            if text:
                self._open_text = text          # 整句全量覆盖，顺带纠正上一版
            if final:
                self._flush_open_locked()
                self._last_final = max(self._last_final, sid)
                self._open_sid = 0
            elif len(self._open_text) - self._consumed >= HARD_CAP_CHARS:
                self._cut_at_gap_locked()

    def _flush_open_locked(self) -> None:
        """把这一句还没交付的部分整段交出去（调用方持 `_final_lock`）。"""
        tail = self._open_text[self._consumed :].strip()
        if tail:
            self._turns.append(tail)
        self._consumed = len(self._open_text)

    def _cut_at_gap_locked(self) -> None:
        """兜底：一句长到离谱还没有句末，按最近的空白/标点切一刀。"""
        rest = self._open_text[self._consumed :]
        cut = max(rest.rfind(" "), rest.rfind("，"), rest.rfind("、"), rest.rfind("；"))
        if cut < HARD_CAP_CHARS // 2:
            cut = len(rest)
        piece = rest[:cut].strip()
        if piece:
            self._turns.append(piece)
        self._consumed += cut

    # ------------------------------------------------------------------ 接口
    def set_segment(self, seg_id: int) -> None:
        """引擎开新段。回合制下文本不按段归属，这里只记账，不清任何文本。"""
        with self._final_lock:
            self._cur_seg = int(seg_id)
            self._seg_marks[int(seg_id)] = self._sent_ms
            if len(self._seg_marks) > 12:
                for k in sorted(self._seg_marks)[:-8]:
                    self._seg_marks.pop(k, None)

    def reset(self) -> None:
        """换句时调用。**不能清回合**：下一句的文本已经在路上了。"""

    def _current_text(self) -> str:
        with self._final_lock:
            if self._turns:
                return self._turns[0]
            # 交出去的截点落在词间时这里会带一个前导空格，去掉再给引擎
            return self._open_text[self._consumed :].strip()

    def accept(self, samples):
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        payload = _to_pcm16(arr)
        with self._state_lock:
            if self._closed:
                return self._current_text()
            self._sent_ms += arr.size / 16.0
            ws = self._ws if self._alive and not self._flushing else None
            if ws is None:
                self._pending.push(payload)
        if ws is None:
            self._kick_connect()
        elif payload:
            try:
                with self._send_lock:
                    if not self._closed:
                        ws.send_binary(payload)
            except Exception as exc:
                if self._ws is ws:
                    self._alive = False
                self.on_error(f"千问流式识别发送中断（{type(exc).__name__}）。")
                try:
                    ws.close()
                except Exception:
                    pass
        return self._current_text()

    def take_sentence_flag(self) -> bool:
        """有已经定稿、还没取走的回合 → 引擎该落句了。"""
        with self._final_lock:
            return bool(self._turns)

    def take_final(self, seg_id: int, *, with_audio: bool = False):
        """非阻塞取件：一次交一个回合。

        没有待取回合时，把「正在说的这一句」当前这一截交出去（并记下已交付到哪），
        免得引擎发一条空占位。服务端随后把这一句说完整时，剩下的部分会作为下一个
        回合交出去——不丢字、不重复。
        """
        t0 = time.perf_counter()
        with self._final_lock:
            if self._turns:
                text = self._turns.popleft()
            else:
                text = self._open_text[self._consumed :].strip()
                self._consumed = len(self._open_text)
        self._decode_ms = (time.perf_counter() - t0) * 1000
        if not text:
            return None
        return (text, "", None) if with_audio else (text, "")

    def result(self) -> str:
        got = self.take_final(self._cur_seg)
        return got[0] if got else ""

    @property
    def last_decode_ms(self) -> float:
        return self._decode_ms

    @property
    def dropped_ms(self) -> float:
        return self._pending.dropped_ms

    def close(self):
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            ws = self._ws
            finish = self._opened and self._alive and not self._flushing
            self._pending.clear()
        try:
            if ws is not None and finish:
                with self._send_lock:
                    ws.send(json.dumps(self.stop_frame()))
                self._finished.wait(2.0)
        except Exception:
            pass
        finally:
            self._alive = False
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass


def build(cfg, on_error=None):
    return QwenCloudAsr(cfg, on_error)
