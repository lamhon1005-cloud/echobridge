"""火山引擎（豆包）流式语音识别适配器。

原版有两个类 `DouBaoAsrService` 与 `DouBaoAsrService2`，字段都是
`appId / token / url / uuid / phraseList / contextList`，说明它同时接过
v2（`/api/v2/asr`，appId+token+cluster）和 v3（`/api/v3/sauc/bigmodel`，
请求头鉴权）。这里实现 **v3 双向流式**，因为官方明确推荐、且延迟更低。

## 二进制帧

和阿里那种纯 JSON 不一样，火山用自定义二进制帧：

    byte0: (version=0x01 << 4) | header_size=0x01   → 0x11（header 共 4 字节）
    byte1: (message_type << 4) | flags
    byte2: (serialization << 4) | compression
    byte3: 保留 0x00
    后 4 字节：payload 长度（大端 uint32）
    再跟 payload

    message_type: 0x01 = full client request（带参数）
                  0x02 = audio only（纯音频）
                  0x09 = full server response
                  0x0F = 服务端错误
    flags:        0x00 普通；0x02 最后一包
    serialization: 0x01 = JSON
    compression:   0x00 = 不压缩（本项目不压缩，省得处理 gzip）

## 鉴权

新版控制台只要 `X-Api-Key`；旧版要 `X-Api-App-Key` + `X-Api-Access-Key`。
两种都支持，填哪种走哪种。
"""

from __future__ import annotations

import gzip
import json
import threading
import time
import uuid

import numpy as np

from .base import merge_overlap
from ..config import AsrConfig, VolcConfig
from .link import Backoff, PendingAudio, owner_of

URL = "wss://openspeech.bytedance.com/api/v3/sauc/bigmodel_async"

# 帧常量
MSG_FULL_REQUEST = 0x01
MSG_AUDIO_ONLY = 0x02
MSG_FULL_RESPONSE = 0x09
MSG_ERROR = 0x0F
FLAG_NONE = 0x00
FLAG_LAST = 0x02
SER_JSON = 0x01
COMP_NONE = 0x00
COMP_GZIP = 0x01


def _to_pcm16(chunk: np.ndarray) -> bytes:
    pcm = np.clip(np.asarray(chunk, dtype=np.float32).reshape(-1), -1.0, 1.0)
    return (pcm * 32767.0).astype("<i2").tobytes()


def build_frame(
    msg_type: int, payload: bytes, flags: int = FLAG_NONE, serialization: int = SER_JSON
) -> bytes:
    """按火山协议拼一帧。整数一律大端。"""
    header = bytes(
        [
            (0x01 << 4) | 0x01,          # version 1 + header size 1
            (msg_type << 4) | flags,
            (serialization << 4) | COMP_NONE,
            0x00,
        ]
    )
    return header + len(payload).to_bytes(4, "big") + payload


def parse_frame(data: bytes) -> tuple[int, int, int, bytes]:
    """返回 (message_type, flags, serialization, payload)。

    火山服务端的帧有两种排布，由 flags 的 bit0（0x01）决定：

        flags=0x00  [header 4B][size 4B][payload]
        flags=0x01  [header 4B][sequence 4B][size 4B][payload]

    注意 sequence 是插在 **size 之前**，不是插在 payload 前面。
    按"剥掉 payload 前 4 字节"去处理会得到 1、2、3… 字节的碎片，
    因为这时读到的是 sequence 自己——之前火山一直"收不到任何结果"就是这个原因。
    """
    if len(data) < 8:
        return 0, 0, 0, b""
    b1 = data[1]
    msg_type = b1 >> 4
    flags = b1 & 0x0F
    b2 = data[2]
    serialization = b2 >> 4
    compression = b2 & 0x0F

    offset = 12 if flags & 0x01 else 8
    if len(data) < offset:
        return msg_type, flags, serialization, b""
    size = int.from_bytes(data[offset - 4 : offset], "big")
    end = offset + size if size else len(data)
    payload = data[offset:end]

    if compression == COMP_GZIP and payload:
        try:
            payload = gzip.decompress(payload)
        except Exception:
            pass
    return msg_type, flags, serialization, payload


def _utt_key(u: dict) -> int:
    """分句的时间键（毫秒）。

    文档写的是 `start_time`，但**实测 v3 的 utterances 只给 `end_time`**，
    `start_time` 是 None。原来直接 `int(u.get("start_time") or 0)`，
    于是每条分句的 key 都是 0——`_taken` 去重一开，除第一条以外的定稿全被挡掉，
    `_fixed` 永远是空的，文本只能靠 `_partial` 撑，迟到改写也不会触发。

    有 `start_time` 就用它；没有就退到 `end_time`：同一条分句重发时 end_time 不变，
    去重照样有效；归属也说得通——一句话的结尾落在哪一段，它的尾巴就属于哪一段。
    """
    st = u.get("start_time")
    if st is not None:
        try:
            return int(st)
        except (TypeError, ValueError):
            pass
    try:
        return int(u.get("end_time") or 0)
    except (TypeError, ValueError):
        return 0


class VolcAsr:
    """火山 v3 流式识别。"""

    name = "volc"
    preferred_max_segment_s = 30.0
    #: 服务端 VAD 判停阈值（`end_window_size`，官方默认 800、推荐 800–1000）。
    #:
    #: **必须先想清楚谁先判停**：服务端先判停 → 我们拿到的是一条带标点的
    #: `definite` 分句，`_punct_end()` 照它落句，干净；本地先切 → 服务端这一句
    #: 还没判完，切出去的是半句，等它后判停时那一句的定稿已经归到下一段头上，
    #: 屏幕上就是"每块最后一个词跑到下一块"、或者同一句出现两遍。
    #:
    #: 所以这个值必须**小于本地静音阈值**，本地的值由 `preferred_min_silence_ms`
    #: 抬到它 +100ms。原来这里写死 1200，而中文本地是 650——服务端永远慢 550ms，
    #: 正好踩在上面那条上。
    VAD_END_WINDOW_MS = 800
    #: 本地静音阈值只当兜底（没有标点可依时才用它切）。`Engine.prepare()` 取
    #: `max(语种默认, 这个值)`：中文 650 → 900，英文 1050 保持不动。
    preferred_min_silence_ms = VAD_END_WINDOW_MS + 100

    def __init__(self, asr: AsrConfig, cfg: VolcConfig, on_error=None) -> None:
        if not cfg.ready():
            raise RuntimeError(
                "火山引擎识别需要：AppID + Access Token（旧版控制台），"
                "或单个 API Key（新版控制台）。\n"
                "控制台：console.volcengine.com → 智能语音技术 → 流式语音识别。"
            )
        self.asr = asr
        self.cfg = cfg
        self.on_error = on_error or (lambda m: None)
        self._ws = None
        self._alive = False
        self._closed = False
        self._send_lock = threading.Lock()
        # 定稿按 start_time 去重：服务端可能回全量也可能只回当前分句，
        # 用 dict 按起始时间归并，两种情形都正确。
        self._fixed: dict[int, str] = {}
        self._taken: set[int] = set()  # 已取走的 start_time，过滤服务端重复下发
        # 按「音频偏移」把定稿归到所属的句子：服务端的 start_time 是会话内毫秒数，
        # 我们每送一帧就累加 _sent_ms，所以能算出这句话是在哪一段里说的。
        # 不这么做的话，晚到的定稿会被算进下一段——新一句的字幕以旧句开头。
        self._sent_ms = 0.0
        self._seg_marks: dict[int, float] = {}
        self._cur_seg = 0
        self._closed_segs: set[int] = set()
        self._late: dict[int, str] = {}   # seg_id -> 该段累计文本（含迟到定稿）
        self._sink = None
        #: 服务端刚标了一条 definite 分句（= 一句话说完了）。引擎每帧来取一次，
        #: 取完复位。这是火山**唯一可信**的句界信号：`enable_punc` 连增量结果都补句号，
        #: 拿那个句号落句，32 秒能切出 32 段半句。
        self._sentence_ready = False
        self._partial = ""    # 当前未定稿的后缀
        self._pend: list[tuple[int, str]] = []  # 未定稿分句：(start_time, 文本)
        self._legacy_text = ""  # 服务端没给 utterances 时的兜底
        self._consumed = 0
        self._decode_ms = 0.0
        self._last_send = 0.0
        self._reqid = str(uuid.uuid4())
        # 建连不能发生在音频回调线程上：那条线程一停，整条管线就开始堆队列。
        # 这里改成「回调入缓存 + 后台线程建连」，状态由 _state_lock 保护。
        self._state_lock = threading.Lock()
        self._connecting = False
        self._flushing = False
        # 3 秒：实测火山建连 1–2 秒，原来 1 秒的缓冲总是不够——开头那句丢一半
        # （"我们将要进行的是最后的结辩环节" → "是最后的结辫环节"，英中同样
        # 丢 "But let me"）。补发是连上后一次性倒进去，识别只会晚 1–2 秒，
        # 换来的是首字完整。3 秒 PCM 也只有 96 KB，不用心疼。
        self._pending = PendingAudio(32000 * 3)
        self._backoff = Backoff()

    # ------------------------------------------------------------------ 请求
    def headers(self) -> dict:
        h = {
            "X-Api-Resource-Id": self.cfg.resource_id or "volc.bigasr.sauc.duration",
            "X-Api-Request-Id": self._reqid,
            # -1 表示这是整个会话的第一包
            "X-Api-Sequence": "-1",
        }
        if self.cfg.api_key:
            h["X-Api-Key"] = self.cfg.api_key
        else:
            h["X-Api-App-Key"] = self.cfg.app_id
            h["X-Api-Access-Key"] = self.cfg.access_token
        return h

    def first_payload(self) -> dict:
        audio: dict = {
            "format": "pcm",
            "rate": 16000,
            "bits": 16,
            "channel": 1,
        }
        lang = (self.cfg.language or "").strip()
        if lang:
            audio["language"] = lang
        req: dict = {
            "model_name": self.cfg.model or "bigmodel",
            "enable_itn": True,
            # 云端标点：这是火山自带的能力（官方默认就是 true）。
            # 我们**不再自己补标点**（`capabilities.VOLC_SENTENCE.cloud_punct=True`，
            # 不会被 `RulePunctuatedAsr` 包一层），两边都补会得到"。。"和莫名其妙的逗号。
            "enable_punc": True,
            "enable_ddc": True,
            "show_utterances": True,
            # 只回当前分句，避免每包都带全部历史
            "result_type": "single",
            # 判停必须早于本地 VAD，见 VAD_END_WINDOW_MS 的说明
            "end_window_size": self.VAD_END_WINDOW_MS,
        }
        # 热词只能引用自学习平台的词表名，不能内联传字符串
        if self.cfg.boosting_table_name:
            req["boosting_table_name"] = self.cfg.boosting_table_name
        if self.cfg.correct_table_name:
            req["correct_table_name"] = self.cfg.correct_table_name
        return {"user": {"uid": "echobridge"}, "audio": audio, "request": req}

    # ------------------------------------------------------------------ 连接
    def _open(self) -> bool:
        try:
            import websocket
        except ImportError as e:  # pragma: no cover
            self.on_error(f"缺少依赖：{e}")
            return False
        try:
            self._ws = websocket.create_connection(
                self.cfg.url or URL,
                header=[f"{k}: {v}" for k, v in self.headers().items()],
                timeout=10,
                enable_multithread=True,
            )
            self._ws.send_binary(
                build_frame(MSG_FULL_REQUEST, json.dumps(self.first_payload()).encode("utf-8"))
            )
            # 握手超时 10s 够用，但接收要等说话间隙，放长避免被误判断线
            self._ws.settimeout(60)
            self._alive = True
            # 新会话的服务端时间轴从 0 开始，旧的偏移标记必须作废
            self._sent_ms = 0.0
            self._seg_marks = {}
            self._closed_segs = set()
            self._late = {}
            self._last_send = time.perf_counter()
            threading.Thread(target=self._recv_loop, name="volc-rx", daemon=True).start()
            threading.Thread(target=self._heartbeat_loop, name="volc-hb", daemon=True).start()
            return True
        except Exception as e:
            self._alive = False
            hint = ""
            msg = str(e)
            if "401" in msg or "403" in msg:
                hint = "｜鉴权失败：检查 AppID/Access Token 是否同一应用，或 Resource-Id 是否已开通"
            elif "404" in msg:
                hint = "｜端点或 Resource-Id 不对"
            self.on_error(f"火山识别连接失败：{type(e).__name__}: {e}{hint}")
            return False

    # ------------------------------------------------------------------ 收
    def _recv_loop(self) -> None:
        while self._alive and self._ws is not None:
            try:
                raw = self._ws.recv()
            except Exception as e:
                # 超时只是这一会儿没数据（说话间隙），不是断线
                if type(e).__name__ in ("WebSocketTimeoutException", "TimeoutError", "timeout"):
                    continue
                self._alive = False
                break
            if not raw:
                continue
            if isinstance(raw, str):
                raw = raw.encode("utf-8")
            msg_type, _flags, _ser, payload = parse_frame(raw)
            if msg_type == MSG_ERROR or not payload:
                if payload:
                    try:
                        obj = json.loads(payload)
                    except Exception:
                        obj = {"raw": payload[:200].decode("utf-8", "ignore")}
                    code = obj.get("code")
                    self.on_error(
                        f"火山识别错误 {code}: {obj.get('message') or obj.get('raw')} "
                        f"(logid={obj.get('reqid') or self._reqid})"
                    )
                    if str(code) in ("45000001", "45000002", "401", "403"):
                        self._alive = False
                continue
            try:
                obj = json.loads(payload)
            except Exception:
                continue
            self._handle(obj)

    def _handle(self, obj: dict) -> None:
        code = obj.get("code")
        if code not in (0, 1000, None):
            self.on_error(f"火山识别返回 {code}: {obj.get('message')}")
            return
        result = obj.get("result") or {}
        # result 可能是 list（v2 风格）或 dict（v3）
        if isinstance(result, list):
            result = result[0] if result else {}

        utterances = result.get("utterances") or []
        if utterances:
            for u in utterances:
                key = _utt_key(u)
                txt = str(u.get("text") or "")
                # 定稿只收没取过的：服务端常把历史句一起重发，
                # 不按 start_time 过滤就会重复吐字（实测踩到）
                if u.get("definite") and txt and key not in self._taken:
                    self._route_definite(key, txt)
            pend = [u for u in utterances if not u.get("definite")]
            self._pend = [
                (_utt_key(u), str(u.get("text") or "")) for u in pend
            ]
            self._partial = "".join(t for _, t in self._pend)
            return

        # 没开 utterances 或服务端没返回时，退回累积全文 + 增量切片
        text = str(result.get("text") or "")
        if text:
            self._legacy_text = text
        self._partial = ""

    def _heartbeat_loop(self) -> None:
        while self._alive:
            time.sleep(1.0)
            if not self._alive or self._ws is None:
                return
            if time.perf_counter() - self._last_send < 3.0:
                continue
            try:
                with self._send_lock:
                    # 静音期间送空音频帧保活
                    self._ws.send_binary(build_frame(MSG_AUDIO_ONLY, b""))
                self._last_send = time.perf_counter()
            except Exception:
                self._alive = False
                return

    def _kick_connect(self) -> None:
        """后台建连。回调线程调用它必须立刻返回。

        `_flushing` 从建连开始就置真：这段时间所有音频先入缓存，
        保证「缓存里的旧音频」一定排在「新音频」前面发出去，不会颠倒。
        """
        with self._state_lock:
            if self._alive or self._connecting:
                return
            if not self._backoff.ready():
                return
            self._connecting = True
            self._flushing = True
        threading.Thread(target=self._connect_worker, name="volc-connect", daemon=True).start()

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
        """就绪才直发；未就绪返回 False，由调用方入缓存。"""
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
            self.on_error(f"火山推送音频失败：{type(e).__name__}: {e}")
            return False

    # ------------------------------------------------------------------ 接口
    def bind_final_sink(self, cb) -> None:
        """迟到定稿的回调：引擎据此原地改写已上屏的那一句。"""
        self._sink = cb

    def set_segment(self, seg_id: int) -> None:
        """引擎开新句时告知，记下这一段的音频起点（用于归属判定）。"""
        self._cur_seg = seg_id
        self._seg_marks[seg_id] = self._sent_ms
        self._closed_segs.discard(seg_id)
        if len(self._seg_marks) > 12:
            for k in sorted(self._seg_marks)[:-8]:
                self._seg_marks.pop(k, None)
                self._late.pop(k, None)

    def _owner_of(self, key_ms: int) -> int:
        """这句话的音频落在哪一段里（按段的音频区间判定，见 link.owner_of）。"""
        if not self._seg_marks:
            return self._cur_seg
        return owner_of(dict(self._seg_marks), float(key_ms))

    def _route_definite(self, key: int, txt: str) -> None:
        owner = self._owner_of(key)
        if owner == self._cur_seg and owner not in self._closed_segs:
            self._fixed[key] = txt
            with self._state_lock:
                self._sentence_ready = True
            return
        # 迟到定稿属于已经收口的那一段：绝不能并进当前句，
        # 否则新一句的字幕会以旧句的文字开头（"第一句补全"那种串句）。
        self._taken.add(key)
        merged = merge_overlap(self._late.get(owner, ""), txt)
        self._late[owner] = merged
        if self._sink is not None:
            try:
                self._sink(owner, merged, "")
            except Exception:
                pass

    def take_sentence_flag(self) -> bool:
        """服务端刚说完一句（definite 分句到货）。取一次就复位。

        为什么不用标点判句界：火山的 `enable_punc` 对**增量结果**也补标点，
        `It is a privilege.` 后面还有 "to cover this White House"。
        拿那个句号落句，32 秒能切出 32 段、每段只有半句。
        `definite=true` 才是服务端真正认定的一句话。
        """
        with self._state_lock:
            got = self._sentence_ready
            self._sentence_ready = False
        return got

    def _drain_current(self) -> None:
        for k in self._fixed:
            self._taken.add(k)
        self._fixed = {}
        self._partial = ""
        self._pend = []

    def take_final(self, seg_id: int) -> tuple[str, str] | None:
        """非阻塞取件：本段到目前为止的完整文本。

        取不到就返回 None，由引擎先发占位字幕；真定稿到了走 `_sink` 原地改写。
        这样落句不再在音频主循环里等 1.3 秒。
        """
        self._closed_segs.add(seg_id)
        text = self._late.get(seg_id, "")
        if seg_id == self._cur_seg:
            text = merge_overlap(text, self._current_text())
            self._drain_current()
        if not text:
            return None
        self._late[seg_id] = text   # 后续迟到定稿以此为基准累加，避免"只剩最后一片"
        return (text, "")

    def reset(self) -> None:
        # 连接跨句复用，已定稿的不能清，否则会重复吐同一段文字
        self._partial = ""
        self._pend = []


    def _current_text(self) -> str:
        """当前这一句到目前为止的完整文本（定稿 + 未定稿）。

        这里原来只返回 `_partial`，而 `_partial` 是**未定稿的那一截**：
        服务端一旦把前半句标成 definite 挪进 `_fixed`，`_partial` 就只剩后半句，
        字幕会突然缩回去；包不带 utterances 时 `_partial` 干脆被清空，
        字幕整块消失，一直要等到落句才重新出现——「说着说着字幕没了」就是这么来的。
        """
        if self._fixed:
            head = "".join(self._fixed[k] for k in sorted(self._fixed))
            return merge_overlap(head, self._partial)
        if self._partial:
            return self._partial
        # 没开 utterances / 服务端只给全文时，用增量切片兜住当前句
        if len(self._legacy_text) > self._consumed:
            return self._legacy_text[self._consumed :]
        return ""

    def accept(self, samples: np.ndarray) -> str:
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        payload = build_frame(MSG_AUDIO_ONLY, _to_pcm16(arr))
        # 16 kHz × 1 声道 = 每毫秒 16 个样本；服务端的 start_time 也是毫秒
        self._sent_ms += arr.size / 16.0
        if not self._send(payload):
            # 没就绪就进有界缓存（上限 1 秒），连上后按序补发；
            # 超出上限的部分丢最旧的，并计入 dropped_ms——不再静默消失。
            self._pending.push(payload)
            self._kick_connect()
        return self._current_text()

    def result(self) -> str:
        t0 = time.perf_counter()
        # 火山最后一包的定稿会比音频结束晚一点（服务端要收尾），0.8s 偶尔不够
        deadline = t0 + 1.3
        while time.perf_counter() < deadline:
            if self._fixed or self._partial:
                break
            time.sleep(0.02)

        if self._fixed:
            # 按起始时间排序拼接，跨句顺序才对
            keys = sorted(self._fixed)
            out = "".join(self._fixed[k] for k in keys)
            self._taken.update(keys)
            fixed = dict(self._fixed)
            self._fixed = {}
            # 未定稿的那一截也要交出去：原来这里只给 _fixed，
            # 结果 VAD 在句子中间落句时，整句的后半段被吞掉，
            # 字幕从 115 字缩回 58 字——"说完这句字幕就没了"。
            if self._partial:
                # 与已定稿部分重名的 pending 分句跳过，否则整句会吐两遍
                extra = "".join(t for k, t in self._pend if k not in fixed)
                out = merge_overlap(out, extra or self._partial)
                self._taken.update(
                    k for k, _ in self._pend if k not in fixed
                )
        elif len(self._legacy_text) > self._consumed:
            out = self._legacy_text[self._consumed :]
            self._consumed = len(self._legacy_text)
        else:
            out = self._partial
        self._partial = ""
        self._pend = []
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
        """点「开始」时就把连接建起来，别等第一句话到了才握手。

        非阻塞：真正的建连在后台线程里，UI 不会被 10 秒超时拖住；
        这段时间进来的音频进缓存，连上后补发，开头不会缺字。
        """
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
                    self._ws.send_binary(build_frame(MSG_AUDIO_ONLY, b"", flags=FLAG_LAST))
                time.sleep(0.1)
        except Exception:
            pass
        self._alive = False
        try:
            if self._ws is not None:
                self._ws.close()
        except Exception:
            pass


def build(cfg, on_error=None) -> VolcAsr:
    return VolcAsr(cfg.asr, cfg.volc, on_error)
