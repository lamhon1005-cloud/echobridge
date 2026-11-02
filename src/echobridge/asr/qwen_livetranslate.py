"""阿里云百炼 Qwen3.8-LiveTranslate 适配器：一条 WebSocket 同时给原文和译文。

和 `azure_translate.py` 属于同一类——识别器自带译文（`provides_translation`），
引擎落句后直接用它给的译文，不再走 mt 线程。但内部结构比 Azure 麻烦，差别有三：

## 一、两套断句并存

Azure 的本地 VAD 只负责「切段」，云端 utterance 与本地段靠 offset 对齐，基本一一对应。
LiveTranslate 不行：3.8 **不接受客户端手动提交**（`turn_detection: null` + commit
那套 manual 模式只对 3.5 开放），断句权完全在服务端的 VAD 手里。
于是本地段与服务端句是「一对多」：一个本地段里可能包着服务端的两三句，
也可能本地段收口时服务端那一句还没 `response.done`。

归属靠 `input_audio_buffer.speech_started` 的 `audio_start_ms`：
它是本连接音频流里的毫秒偏移，加上连接起点就是全局时间轴，
再交给 `link.owner_of()` 判段——和火山按 `start_time` 归属是同一个思路。

## 二、原文和译文是两条独立事件流

    conversation.item.input_audio_transcription.delta / .completed   ← 原文（免费，恒开）
    response.text.delta                                             ← 译文（纯文本模式）

各自带自己的 `item_id`：原文是 user item，译文是 assistant item，
两者靠 assistant item 的 `previous_item_id` 串起来。不能假设「先来 final 原文再来译文」，
实测译文经常在 `speech_stopped` 之前就开始吐了。

## 三、都是纯增量

`accept()` 的契约是「本段到目前为止的完整文本」，这些 delta 得自己累加；
`completed` / `response.done` 给的是全量，到货时直接覆盖，顺带纠正增量的偏差。

## 停止必须排空

`session.finish` → 等 `session.finished` 再断线。直接关 socket 会丢最后一句译文，
和项目里「stop 要先排空队列再退线程」是同一类坑。
"""

from __future__ import annotations

import base64
import json
import threading
import time

import numpy as np

from ..config import DashScopeConfig
from .base import join_text
from .link import Backoff, PendingAudio, owner_of

MODEL = "qwen3.8-livetranslate-flash-realtime"

# 业务空间专属域名（官方推荐，调度更稳）。没填 WorkspaceId 时退回通用域名，
# 两者功能一致，只是少一跳专属路由。
HOST_WORKSPACE = {
    "beijing": "wss://{ws}.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime",
    "singapore": "wss://{ws}.ap-southeast-1.maas.aliyuncs.com/api-ws/v1/realtime",
}
HOST_PLAIN = {
    "beijing": "wss://dashscope.aliyuncs.com/api-ws/v1/realtime",
    "singapore": "wss://dashscope-intl.aliyuncs.com/api-ws/v1/realtime",
}

# 服务端已经不给手动提交的模型。列在这里是为了给 3.5 留扩展位：
# 换成 3.5 时把 turn_mode 设成 manual，适配器会改发 input_audio_buffer.commit。
MANUAL_CAPABLE = ("qwen3.5-livetranslate-flash-realtime",)


def _to_pcm16(chunk: np.ndarray) -> bytes:
    pcm = np.clip(np.asarray(chunk, dtype=np.float32).reshape(-1), -1.0, 1.0)
    return (pcm * 32767.0).astype("<i2").tobytes()


class _Item:
    """服务端识别出来的一个语音片段（= 一次 speech_started 到 speech_stopped）。"""

    __slots__ = ("id", "seg", "start_ms", "src", "dst", "src_done", "dst_done")

    def __init__(self, item_id: str, seg: int, start_ms: float) -> None:
        self.id = item_id
        self.seg = seg
        self.start_ms = start_ms
        self.src = ""
        self.dst = ""
        self.src_done = False
        self.dst_done = False


class QwenTranslateAsr:
    """识别 + 翻译一体。原文走 accept/take_final，译文一并从 take_final 返回。"""

    name = "qwen_translate"
    provides_translation = True
    preferred_max_segment_s = 20.0
    # 服务端按约 1s 静音断句。本地若还按 650ms 切，一句话会被本地先切成两段，
    # 每段都要等下一轮 response 才出译文，字幕碎成一截一截、译文还总慢半拍。
    # 抬到 900ms：本地段基本包住服务端句，多出的 250ms 换字幕不闪。
    preferred_min_silence_ms = 900

    def __init__(
        self,
        dsc: DashScopeConfig,
        source: str = "zh",
        target: str = "en",
        on_error=None,
        phrases: dict[str, str] | None = None,
        samplerate: int = 16000,
    ) -> None:
        if not dsc.api_key:
            raise RuntimeError(
                "Qwen 实时翻译需要百炼 API Key（百炼控制台 → API-KEY 管理）。"
            )
        self.cfg = dsc
        self.source = (source or "zh").strip().lower()
        self.target = (target or "en").strip().lower()
        self.on_error = on_error or (lambda m: None)
        self._sr = max(1, int(samplerate))
        self._phrases = dict(phrases or {})
        self.model = (dsc.model or MODEL).strip() or MODEL
        self.turn_mode = (dsc.turn_mode or "server").strip().lower()

        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._state_lock = threading.Lock()

        # —— 连接状态 ——
        self._ws = None
        self._alive = False
        self._connecting = False
        self._flushing = True          # 建连期间音频先进缓存，保证顺序
        self._closed = False
        self._backoff = Backoff()
        self._pending = PendingAudio(max_bytes=32000)   # 1 秒，16k×16bit
        self._last_send = 0.0
        self._finish_evt = threading.Event()
        self._ready_evt = threading.Event()   # 收到 session.updated 才放行补发

        # —— 音频时间轴（毫秒，均为「已送出」口径）——
        self._sent_ms = 0.0
        self._conn_base_ms = 0.0       # 本连接第一帧对应的全局毫秒
        self._seg_marks: dict[int, float] = {}
        self._cur_seg = 0
        self._claimed: set[int] = set()

        # —— 结果桶 ——
        self._items: dict[str, _Item] = {}          # item_id → 片段
        self._alias: dict[str, str] = {}            # assistant item → user item
        self._last_item = ""
        self._last_src = ""                          # 还没归属的原文尾巴
        self._sink = None

        self._decode_ms = 0.0

    # ------------------------------------------------------------ 端点
    def url(self) -> str:
        custom = (self.cfg.url or "").strip()
        if custom:
            return custom
        region = (self.cfg.region or "beijing").strip().lower()
        if region not in HOST_PLAIN:
            region = "beijing"
        ws = (self.cfg.workspace_id or "").strip()
        if ws:
            return HOST_WORKSPACE[region].format(ws=ws) + f"?model={self.model}"
        return HOST_PLAIN[region] + f"?model={self.model}"

    def session_payload(self) -> dict:
        """一上来就把目标语言、模态、断句方式定死。

        模态只要 text：EchoBridge 没有播报链路，音频输出按 12.5 token/s 计费，
        纯属花钱买用不上的东西。
        """
        sess: dict = {
            "output_modalities": ["text"],
            # 音色必须显式给：服务端默认发下来的是 Chelsie，而模型不认它，
            # 每次出响应都 400「Voice 'Chelsie' is not supported」，
            # 表现为整条链路一声不响地失败。文本模式下这个字段不影响输出。
            "voice": (self.cfg.voice or "Tina").strip(),
            "translation": {"language": self.target},
        }
        if self._phrases:
            sess["translation"]["corpus"] = {"phrases": self._phrases}

        td: dict = {"threshold": 0.2}
        if self.turn_mode == "manual":
            sess["turn_detection"] = None       # 3.5 才支持，3.8 会被服务端拒绝
        elif (self.cfg.turn_detection or "server_vad") == "server_vad":
            td["type"] = "server_vad"
            td["silence_duration_ms"] = int(self.cfg.silence_ms or 500)
            sess["audio"] = {"input": {"turn_detection": td}}
        else:
            # speaker_detection 只在检测到换人时才断句：实测一段 12 秒独白
            # 要到整段结束才 speech_stopped，首条出字比 server_vad 慢一倍。
            td["type"] = "speaker_detection"
            sess["audio"] = {"input": {"turn_detection": td}}
        return {"type": "session.update", "session": sess}

    # ------------------------------------------------------------------ 连接
    def warmup(self, seconds: float = 0.0) -> float:
        """后台建连，立刻返回。建连期间音频进 PendingAudio，不阻塞采集回调。"""
        self._kick_connect()
        return 0.0

    def _kick_connect(self) -> None:
        with self._state_lock:
            if self._alive or self._connecting or self._closed:
                return
            if not self._backoff.ready():
                return
            self._connecting = True
            self._flushing = True
        threading.Thread(target=self._connect_worker, name="qwen-connect", daemon=True).start()

    def _connect_worker(self) -> None:
        ok = self._open()
        with self._state_lock:
            self._connecting = False
            if not ok:
                self._alive = False
                self._flushing = False
        if ok:
            self._backoff.ok()
        else:
            self._backoff.fail()

    def _open(self) -> bool:
        try:
            import websocket
        except ImportError as e:  # pragma: no cover
            self.on_error(f"缺少依赖：{e}（pip install websocket-client）")
            return False
        url = self.url()
        try:
            self._ws = websocket.create_connection(
                url,
                header=[f"Authorization: Bearer {self.cfg.api_key.strip()}"],
                timeout=10,
                enable_multithread=True,
            )
            self._ws.settimeout(60)
            self._alive = True
            self._ready_evt.clear()
            # 新连接的服务端时间轴从 0 重新算，旧的段标记必须作废，
            # 否则第二句之后所有 audio_start_ms 都会被判到第一段去
            with self._lock:
                self._conn_base_ms = self._sent_ms
                self._seg_marks = {}
                self._alias.clear()
            self._send_json(self.session_payload())
            threading.Thread(target=self._recv_loop, name="qwen-rx", daemon=True).start()
            threading.Thread(target=self._heartbeat_loop, name="qwen-hb", daemon=True).start()
            return True
        except Exception as e:
            self._alive = False
            msg = f"{type(e).__name__}: {e}"
            hint = ""
            low = msg.lower()
            if "401" in msg or "unauthorized" in low or "invalid api" in low:
                hint = "｜Key 不对，或与地域不匹配（北京/新加坡的 Key 不通用）"
            elif "404" in msg or "workspace" in low:
                hint = "｜端点不对：检查业务空间 ID 与地域；不确定就把空间 ID 留空走通用域名"
            elif "403" in msg:
                hint = "｜没有该模型权限，去百炼控制台确认已开通 qwen3.8-livetranslate"
            self.on_error(f"Qwen 实时翻译连接失败：{msg}{hint}")
            return False

    def _recv_loop(self) -> None:
        while self._alive and self._ws is not None:
            try:
                raw = self._ws.recv()
            except Exception as e:
                if type(e).__name__ in ("WebSocketTimeoutException", "TimeoutError", "timeout"):
                    continue          # 说话间隙没数据，不是断线
                self._alive = False
                break
            if not raw:
                continue
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", "ignore")
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            try:
                self._on_event(obj)
            except Exception as e:      # 单个事件解析失败不能带崩接收线程
                self.on_error(f"Qwen 事件处理异常：{type(e).__name__}: {e}")
        self._alive = False

    def _heartbeat_loop(self) -> None:
        """静音期间保活。百炼默认 60s 没有上行就会断，会议里停顿一分钟很正常。"""
        while self._alive and not self._closed:
            time.sleep(5.0)
            if not self._alive or self._ws is None:
                return
            if time.perf_counter() - self._last_send < 15.0:
                continue
            try:
                with self._send_lock:
                    self._ws.ping()
                self._last_send = time.perf_counter()
            except Exception:
                self._alive = False
                return

    def _send_json(self, obj: dict) -> bool:
        with self._state_lock:
            ready = self._alive and self._ws is not None
        if not ready:
            return False
        try:
            with self._send_lock:
                self._ws.send(json.dumps(obj, ensure_ascii=False))
            self._last_send = time.perf_counter()
            return True
        except Exception as e:
            self._alive = False
            self.on_error(f"Qwen 发送失败：{type(e).__name__}: {e}")
            return False

    def _flush_pending(self) -> None:
        """会话配置确认后，把建连期间攒下的音频按序补发。"""
        for pcm in self._pending.take():
            if not self._send_audio_now(pcm):
                return
        with self._state_lock:
            self._flushing = False

    def _send_audio_now(self, pcm: bytes) -> bool:
        if not pcm:
            return True
        msg = {"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm).decode()}
        ok = self._send_json(msg)
        if ok:
            with self._lock:
                self._sent_ms += len(pcm) / 32.0    # 16 kHz × 16 bit 单声道
        return ok

    # ------------------------------------------------------------------ 事件
    def _on_event(self, ev: dict) -> None:
        t = str(ev.get("type") or "")
        if t == "error":
            err = ev.get("error") or {}
            self.on_error(
                f"Qwen 报错 {err.get('code') or err.get('type')}: {err.get('message')}"
                + (f"（参数 {err.get('param')}）" if err.get("param") else "")
            )
            return
        if t == "session.updated":
            self._ready_evt.set()
            self._flush_pending()
            return
        if t == "session.finished":
            self._finish_evt.set()
            return
        if t == "input_audio_buffer.speech_started":
            self._on_speech_started(ev)
            return
        if t == "conversation.item.created":
            self._on_item_created(ev)
            return
        if t == "conversation.item.input_audio_transcription.delta":
            self._on_src_delta(ev)
            return
        if t == "conversation.item.input_audio_transcription.completed":
            self._on_src_done(ev)
            return
        if t in ("response.text.delta", "response.audio_transcript.delta"):
            self._on_dst_delta(ev)
            return
        if t == "response.done":
            self._on_response_done(ev)
            return

    def _on_speech_started(self, ev: dict) -> None:
        item_id = str(ev.get("item_id") or "")
        if not item_id:
            return
        try:
            start_ms = float(ev.get("audio_start_ms") or 0.0)
        except Exception:
            start_ms = 0.0
        seg = self._owner_of(self._conn_base_ms + start_ms)
        with self._lock:
            if item_id not in self._items:
                self._items[item_id] = _Item(item_id, seg, start_ms)
            self._last_item = item_id
            if len(self._items) > 240:
                for k in list(self._items)[:80]:
                    old = self._items.pop(k, None)
                    if old is not None:
                        self._claimed.discard(old.seg)

    def _on_item_created(self, ev: dict) -> None:
        """记下 assistant item → user item 的映射，译文才找得到自己属于哪一句。"""
        item = ev.get("item") or {}
        item_id = str(item.get("id") or "")
        prev = str(item.get("previous_item_id") or "")
        if not item_id:
            return
        if item.get("role") == "assistant" and prev:
            with self._lock:
                self._alias[item_id] = prev
        elif item.get("role") == "user" and item_id not in self._items:
            with self._lock:
                self._items[item_id] = _Item(item_id, self._cur_seg, 0.0)
                self._last_item = item_id

    def _resolve_item(self, item_id: str) -> _Item | None:
        """把事件里的 item_id 落到一个真实片段上（译文要沿 alias 找回去）。"""
        with self._lock:
            it = self._items.get(item_id)
            if it is not None:
                return it
            real = self._alias.get(item_id)
            if real:
                return self._items.get(real)
            # 没建立映射（item.created 丢包/顺序颠倒）：挂到眼下这一句上，
            # 总比让译文无处可去、整句译文丢掉强
            return self._items.get(self._last_item)

    def _on_src_delta(self, ev: dict) -> None:
        item_id = str(ev.get("item_id") or "")
        delta = str(ev.get("delta") or "")
        it = self._resolve_item(item_id) if item_id else None
        if it is None or not delta:
            return
        with self._lock:
            it.src += delta
        self._note_touched(it)

    def _on_src_done(self, ev: dict) -> None:
        item_id = str(ev.get("item_id") or "")
        text = str(ev.get("transcript") or "").strip()
        it = self._resolve_item(item_id) if item_id else None
        if it is None:
            return
        with self._lock:
            if text:
                it.src = text       # 全量覆盖，顺带纠正增量拼接的偏差
            it.src_done = True
        self._emit_late(it)

    def _on_dst_delta(self, ev: dict) -> None:
        item_id = str(ev.get("item_id") or "")
        delta = str(ev.get("delta") or "")
        it = self._resolve_item(item_id) if item_id else None
        if it is None or not delta:
            return
        with self._lock:
            it.dst += delta
        # 译文增量不逐个回写：一句话能来几十条 delta，每条形一次字幕会疯狂重排。
        # 未上屏的靠 accept() 顺带刷新，已上屏的等 response.done 一次改写。

    def _on_response_done(self, ev: dict) -> None:
        resp = ev.get("response") or {}
        # response.output 里给的是全量文本，比 delta 累加可靠。
        # 注意 response.id 是 resp_ 前缀，**不是** item id —— 必须取 output[0].id
        # 才落到 assistant item 上，再用 previous_item_id 找回原文那一句。
        outs = resp.get("output") or []
        full = ""
        for out in outs:
            for c in out.get("content") or []:
                full += str(c.get("text") or c.get("transcript") or "")
        target = str((outs[0].get("id") if outs else "") or resp.get("id") or "")
        it = self._resolve_item(target) if target else None
        if it is None:
            return
        with self._lock:
            if full.strip():
                it.dst = full.strip()
            if not it.dst_done:
                it.dst_done = True
        self._emit_late(it)

    def _emit_late(self, it: _Item) -> None:
        """已经上屏的那一句来了更完整的版本 → 交给引擎原地改写。"""
        with self._lock:
            late = it.seg in self._claimed
            src, dst = self._join_seg(it.seg)
        if late and self._sink is not None and (src or dst):
            try:
                self._sink(it.seg, src, dst)
            except Exception:
                pass

    def _note_touched(self, it: _Item) -> None:
        """原文增量到货时的轻量刷新点（只在上屏后才回写）。"""
        with self._lock:
            if it.seg not in self._claimed:
                return
            src, dst = self._join_seg(it.seg)
        if self._sink is not None and src:
            try:
                self._sink(it.seg, src, dst)
            except Exception:
                pass

    # ------------------------------------------------------------------ 归属
    def _owner_of(self, key_ms: float) -> int:
        with self._lock:
            marks = dict(self._seg_marks)
            cur = self._cur_seg
        if not marks:
            return cur
        # 服务端给的句起点比本地段标记**早约 0.5 秒**，两头各让一步凑出来的：
        #   - 服务端按 prefix_padding_ms(300) 把起点往前回退；
        #   - 本地要等 min_speech_ms(180) 才确认开口，段标记记的是"确认时"。
        # 不补这个差值，每个服务端句都会落到上一段：实测 3 段音频里
        # 段 1 吃满全文、段 2/3 落句时全是 None（真机上表现为后几句字幕空白）。
        # 550 是实测偏差（5400 vs 5900、10280 vs 10780）留的余量，
        # 两端都是固定常量，不随语种变化。
        return int(owner_of(marks, key_ms + 550.0))

    def _join_seg(self, seg_id: int) -> tuple[str, str]:
        """某一段里所有服务端句的原文、译文（调用方持锁）。"""
        picked = sorted(
            (it for it in self._items.values() if it.seg == seg_id),
            key=lambda x: x.start_ms,
        )
        return (
            join_text([it.src for it in picked if it.src]),
            join_text([it.dst for it in picked if it.dst]),
        )

    def _effective_seg(self, seg_id: int) -> int:
        """这一段还没有服务端句时，退到最近有内容的那个 item 所在的段。

        **调用方持锁。** 服务端按自己的 VAD 建 item，常常比本地段落后好几段
        （实测 32 秒音频本地 3 段、服务端 1 个 item，全归在 seg 1）。
        少了这一步，本地一切段：
        * 原文 `_display(cur)` 返回空 → 界面停在上一次的字上（"出两个字就没了"）；
        * 译文 `take_partial_translation()` 返回空 → 整段只有开头两个字的译文。

        退到的 item 可能是跨段的累积全文，但 `RowAssembler` 按文本判行
        （`extends` → 同一行续写），不会另起一行。
        """
        for it in self._items.values():
            if it.seg == seg_id:
                return seg_id
        if not self._items:
            return seg_id
        last = max(self._items.values(), key=lambda x: x.start_ms)
        return last.seg

    def _display(self, seg_id: int) -> str:
        """这一段到目前为止的原文（本段没有内容时退到最近有内容的段）。"""
        with self._lock:
            return self._join_seg(self._effective_seg(seg_id))[0]

    # ------------------------------------------------------------------ 接口
    def set_segment(self, seg_id: int) -> None:
        """引擎开新句：记下这一段的音频起点，之后服务端句按它归属。"""
        with self._lock:
            self._cur_seg = int(seg_id)
            self._seg_marks[int(seg_id)] = self._sent_ms
            self._claimed.discard(int(seg_id))
            if len(self._seg_marks) > 16:
                for k in sorted(self._seg_marks)[:-10]:
                    self._seg_marks.pop(k, None)
                    self._claimed.discard(k)

    def bind_final_sink(self, cb) -> None:
        self._sink = cb

    def reset(self) -> None:
        """换句时调用。**不能清结果桶**：上一句的迟到译文还要靠它改写。"""
        with self._lock:
            self._last_src = ""

    def accept(self, samples: np.ndarray) -> str:
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        if arr.size:
            pcm = _to_pcm16(arr)
            with self._state_lock:
                ready = self._alive and not self._flushing and self._ws is not None
            if not ready:
                self._pending.push(pcm)
                # 没连上也要推进时间轴，否则段的起止全挤在 0 上，归属会全错
                with self._lock:
                    self._sent_ms += len(pcm) / 32.0
                self._kick_connect()
            else:
                if not self._send_audio_now(pcm):
                    self._pending.push(pcm)
                    with self._lock:
                        self._sent_ms += len(pcm) / 32.0
        return self._display(self._cur_seg)

    def take_final(self, seg_id: int) -> tuple[str, str] | None:
        """非阻塞取件：这一段到目前为止的原文与译文。

        取不到就返回 None，引擎先发占位字幕；真结果到了走 `_sink` 原地改写。
        """
        t0 = time.perf_counter()
        with self._lock:
            # 认领的必须是**真正有内容的那个段**：服务端 item 常归在比本地段更早的
            # 段里（一个 item 跨段），只记传进来的 seg_id，`_emit_late` 里
            # `it.seg in self._claimed` 就永远不成立，迟到改写全被丢掉——
            # 表现是落句只有第一条，后面再不刷新。
            real = self._effective_seg(seg_id)
            self._claimed.add(real)
            self._claimed.add(int(seg_id))
            src, dst = self._join_seg(real)
        self._decode_ms = (time.perf_counter() - t0) * 1000
        if not src and not dst:
            return None
        return src, dst

    def result(self) -> str:
        got = self.take_final(self._cur_seg)
        return got[0] if got else ""

    def take_translation(self) -> str:
        got = self.take_final(self._cur_seg)
        return got[1] if got else ""

    def take_partial_translation(self) -> str:
        """当前这一段的中间译文，用于边说边显示。"""
        with self._lock:
            _, dst = self._join_seg(self._cur_seg)
        return dst

    @property
    def last_decode_ms(self) -> float:
        return self._decode_ms

    @property
    def dropped_ms(self) -> float:
        return self._pending.dropped_ms if hasattr(self._pending, "dropped_ms") else 0.0

    def close(self) -> None:
        """先请服务端把剩下的译文吐完，再断线。

        直接 close socket 会丢掉最后一句的译文——服务端还有未完成的 response。
        `session.finish` 之后它会给 `session.finished`，那才是安全的断点。
        整个过程放后台线程：SDK/网络关闭在主线程上实测能卡好几秒。
        """
        if self._closed:
            return
        self._closed = True
        ws = self._ws

        def _shutdown() -> None:
            try:
                if ws is not None:
                    self._send_json({"type": "session.finish"})
            except Exception:
                pass
            self._finish_evt.wait(1.0)
            self._alive = False
            try:
                if ws is not None:
                    ws.close()
            except Exception:
                pass

        t = threading.Thread(target=_shutdown, name="qwen-stop", daemon=True)
        t.start()
        t.join(timeout=1.6)


def build(cfg, on_error=None) -> QwenTranslateAsr:
    """工厂入口。方向和 Azure 一体那台一样：源取 azure.language，目标取 mt.target_lang。"""
    source = (getattr(cfg.azure, "language", "") or cfg.mt.source_lang or "zh").strip()
    target = (cfg.mt.target_lang or "en").strip()
    if getattr(cfg, "mode", "interp") == "asr" and target == source:
        # 识别模式不要译文，但 translation.language 必须给个和源不同的值，
        # 否则服务端会当成同语种直通；译文反正不会被使用。
        target = "zh" if not source.lower().startswith("zh") else "en"
    return QwenTranslateAsr(
        cfg.dashscope,
        source=source,
        target=target,
        on_error=on_error,
        phrases=dict(getattr(cfg.dashscope, "phrases", {}) or {}),
        samplerate=cfg.audio.samplerate,
    )
