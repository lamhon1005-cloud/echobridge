"""百度智能云「实时语音识别」WebSocket 适配器。

协议要点（官方文档 vop.baidu.com/realtime_asr）：
  - 连接 wss://vop.baidu.com/realtime_asr?sn=<随机串>
  - 首帧 Text：{"type":"START","data":{appid,appkey,dev_pid,cuid,format:"pcm",sample:16000}}
  - 音频帧 Binary：PCM 16k / 16bit / 单声道，每帧 20–200ms（官方建议 160ms = 5120 字节）
  - 结果 JSON：MID_TEXT（本句临时结果）、FIN_TEXT（本句最终结果 + 标点）
  - 收尾 Text：{"type":"FINISH"}；服务端每 5s 下发 HEARTBEAT，忽略即可

与原版的关键差异：百度自己做句级切分，我们不再每句重连——重连要 200ms 以上，
放在开口那一瞬间会直接吃掉首字。这里保持一条长连接，本地 VAD 只负责"什么时候取走文字"。
"""

from __future__ import annotations

import json
import threading
import time
import uuid

import numpy as np

from .base import append_piece, merge_overlap
from ..config import AsrConfig, BaiduConfig
from ..subtitle import strip_head

FRAME_MS = 160
WS_URL = "wss://vop.baidu.com/realtime_asr?sn={sn}"


class BaiduRealtimeAsr:
    name = "baidu"
    # 百度在服务端自己分句（FIN_TEXT 才带标点）。默认 12 秒硬切会切在句子中间，
    # 那一刻只有 MID_TEXT——没有标点的裸文本，而且等不到 FIN。放到 20 秒让它自己说完。
    preferred_max_segment_s = 20.0

    def __init__(self, asr: AsrConfig, baidu: BaiduConfig, on_error=None) -> None:
        if not baidu.ready():
            raise RuntimeError("百度语音账号未配置：请在「设置 → 语音识别」中选择「百度实时」，填写 AppID 和 API Key")
        self.asr = asr
        self.baidu = baidu
        self.on_error = on_error or (lambda msg: None)

        self._ws = None
        self._send_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._rx_thread: threading.Thread | None = None
        self._alive = False
        self._broken = False
        self._retries = 0
        self._next_attempt = 0.0
        self.permission_denied = False
        self._auth_fails = 0   # 连续鉴权失败次数：QPS 超限也会报 -3004，别一次就判死
        self._soft_errs = 0    # 连续重连类错误：前两次静默，避免刷屏
        self._hb_thread: threading.Thread | None = None

        self._committed = ""   # FIN_TEXT 累积（百度已定稿的句子）
        self._current = ""     # MID_TEXT 当前句
        # 对外可见的单调全文 + 已交付的部分。
        # 百度自己分句、我们按 VAD 取字，两套边界对不上：只用 _committed+_current
        # 直接返回，VAD 落句后百度若再补一个 FIN，下一段就会把上一段尾巴再说一遍。
        self._all = ""
        # **已交付的文本本身**，而不是"交付了几个有效字符"。
        # 原来按字符数记水位：百度的 FIN 是同一句的带标点版本（MID 49 字 → FIN 56 字），
        # 数字一变水位就落在词中间——于是每一块的最后半个词、甚至整个词，
        # 都被切到下一块开头（用户看到的"每块少最后一个词"）。
        # 按文本剥（`subtitle.strip_head`，忽略标点/大小写）就与标点数量无关。
        self._delivered = ""
        #: 本段开始时的全文。迟到定稿要交给引擎的是「这一段的全文」，
        #: 不是"最后那点增量"——`RowAssembler` 拿它当这一段的新版本去改写那一行。
        self._head = ""
        self._buf = np.zeros(0, dtype=np.float32)
        # 非阻塞落句：take_final 交出水位数，此后到达的定稿（带标点）走 sink 改写。
        # 归属只认「还没开新段」这段时间——新段一开始就不再接收旧段的尾巴。
        self._seg = 0
        self._pending_seg: int | None = None
        self._sunk_text = ""
        self._sink = None
        self._notify: tuple[int, str] | None = None
        self._frame_samples = int(16000 * FRAME_MS / 1000)
        self._last_send_t = 0.0
        self._decode_ms = 0.0

    # ------------------------------------------------------------------ 协议帧
    def start_frame(self) -> dict:
        """START 帧。appid 必须是 int，否则服务端返回鉴权失败。"""
        appid = self.baidu.app_id.strip()
        data = {
            "appid": int(appid) if appid.isdigit() else appid,
            "appkey": self.baidu.api_key,
            "dev_pid": int(self.asr.dev_pid),
            "cuid": f"echobridge-{uuid.uuid4().hex[:12]}",
            "format": "pcm",
            "sample": 16000,
        }
        # 自训练平台模型 id：百度实时识别没有内联热词，领域词只能通过训练模型实现
        if int(getattr(self.asr, "lm_id", 0) or 0) > 0:
            data["lm_id"] = int(self.asr.lm_id)
        # 文档：使用中文多方言模型（15376）时 user 必填，否则服务端返回 -3008
        if int(self.asr.dev_pid) == 15376:
            data["user"] = "echobridge"
        return {"type": "START", "data": data}

    @staticmethod
    def to_pcm16(chunk: np.ndarray) -> bytes:
        """float32 [-1,1] → 16bit 小端单声道 PCM。"""
        pcm = np.clip(np.asarray(chunk, dtype=np.float32).reshape(-1), -1.0, 1.0)
        return (pcm * 32767.0).astype("<i2").tobytes()

    # ------------------------------------------------------------------ 连接
    def _drop_ws(self) -> None:
        """丢掉旧连接。

        重连时如果不关旧 socket，旧 rx 线程会继续读它——`_alive` 是共享标志，
        重连成功把它设回 True 之后，旧线程会一直活着，两路结果往同一份状态里写。
        """
        ws = self._ws
        self._ws = None
        self._alive = False
        if ws is None:
            return
        try:
            ws.close()
        except Exception:
            pass

    def _open(self) -> bool:
        import websocket

        self._drop_ws()
        try:
            sn = str(uuid.uuid4())
            self._ws = websocket.create_connection(
                WS_URL.format(sn=sn), timeout=5.0, enable_multithread=True
            )
            self._ws.send(json.dumps(self.start_frame(), ensure_ascii=False))
            self._alive = True
            self._broken = False
            self._retries = 0
            self._rx_thread = threading.Thread(target=self._recv_loop, name="baidu-rx", daemon=True)
            self._rx_thread.start()
            self._last_send_t = time.perf_counter()
            self._hb_thread = threading.Thread(target=self._heartbeat_loop, name="baidu-hb", daemon=True)
            self._hb_thread.start()
            return True
        except Exception as e:
            self._alive = False
            self.on_error(f"百度识别连接失败：{type(e).__name__}: {e}")
            return False

    def _heartbeat_loop(self) -> None:
        """静音期间续命。

        文档里只有「服务端每 5s 下发 HEARTBEAT」这一条，**没有客户端心跳指令**。
        原来发 `{"type":"HEARTBEAT"}` 文本帧属于自创协议：轻则被忽略、照样 -3101 超时，
        重则触发 -3008（开始参数帧之后收到非法帧）。
        正确做法是空音频帧——对服务端来说这就是"还在说话，只是没声音"。
        """
        silence = b"\x00" * (self._frame_samples * 2)  # 16bit 单声道
        while self._alive:
            time.sleep(0.5)
            if not self._alive or self._ws is None:
                return
            if time.perf_counter() - self._last_send_t < 2.0:
                continue
            try:
                with self._send_lock:
                    self._ws.send_binary(silence)
                self._last_send_t = time.perf_counter()
            except Exception:
                self._alive = False
                self._broken = True
                return

    def _close(self) -> None:
        self._alive = False
        ws = self._ws
        self._ws = None
        if ws is None:
            return
        try:
            ws.send(json.dumps({"type": "FINISH"}))
        except Exception:
            pass
        try:
            ws.close()
        except Exception:
            pass

    def _ensure_open(self) -> bool:
        if self._alive and self._ws is not None:
            return True
        if self.permission_denied:
            return False
        # 退避重连：网络抖动时不要每帧都去握一次手
        if time.perf_counter() < self._next_attempt:
            return False
        self._retries += 1
        self._next_attempt = time.perf_counter() + min(30.0, 2.0 ** min(self._retries, 4))
        return self._open()

    # ------------------------------------------------------------------ 收包
    def _recv_loop(self) -> None:
        ws = self._ws
        while self._alive and ws is not None:
            try:
                msg = ws.recv()
            except Exception:
                break
            if not msg:
                break
            try:
                obj = json.loads(msg)
            except Exception:
                continue
            self._handle(obj)

        if self._alive:
            # 服务端主动断开：标记，下一次 accept 自动重连
            self._alive = False
            self._broken = True

    def _handle(self, obj: dict) -> None:
        """处理一条服务端消息。拆出来是为了能脱离网络单测。"""
        kind = obj.get("type")
        if kind == "HEARTBEAT":
            return
        if obj.get("err_no") not in (0, None):
            self._on_err(obj)
            return
        text = (obj.get("result") or "").strip()
        self._auth_fails = 0  # 收到正常结果说明鉴权没问题
        self._soft_errs = 0
        with self._state_lock:
            if kind == "MID_TEXT":
                self._current = text
                if self._last_send_t:
                    self._decode_ms = (time.perf_counter() - self._last_send_t) * 1000
            elif kind == "FIN_TEXT":
                if text:
                    self._committed = merge_overlap(self._committed, text)
                self._current = ""
            else:
                return
            self._publish()
        note, self._notify = self._notify, None
        if note is not None and self._sink is not None:
            try:
                self._sink(note[0], note[1], "")
            except Exception:
                pass

    # 文档「实时语音识别错误码」的分类。搞错这两类的代价很大：
    # 把服务端临时故障当鉴权失败，会永久停止重连，表现为"用着用着就不出字了"。
    FATAL = {-3004, -3008}                     # 鉴权失败 / 开始参数帧错误，重试无用
    PER_SENTENCE = {-3003, -3005, -3006, -3013}  # 单句报错，不影响后续识别

    def _on_err(self, obj: dict) -> None:
        code = obj.get("err_no")
        msg = obj.get("err_msg") or ""
        hint = ""
        try:
            code_i = int(code)
        except (TypeError, ValueError):
            code_i = 0
        if code_i == -3004:
            if "permission" in msg.lower():
                # 服务端 err_msg 是 "6: No permission to access data"，
                # 6 属于短语音错误码体系：这个 AppID 没勾选实时语音识别接口
                hint = (
                    "｜这个 AppID 没有开通「实时语音识别」接口。"
                    "去 百度智能云 → 语音技术 → 应用列表 → 编辑该应用，"
                    "勾选「实时语音识别」并保存（几分钟后生效）"
                )
            else:
                hint = (
                    "｜鉴权失败：核对 AppID、API Key（不是 Secret Key）、dev_pid 三项；"
                    "也可能是并发或调用量超限"
                )
        elif code_i == -3008:
            hint = "｜开始参数帧有误：检查 dev_pid / 格式 / 采样率，或中间发了非法帧"
        elif code_i == -3101:
            hint = "｜一段时间没发音频被服务端断开，正在重连"
        elif code_i in (-3011, -3012):
            hint = "｜上行/下行流建立失败，网络问题，正在重连"
        elif code_i == -3005:
            hint = "｜这一段被判为无效音频（噪音/静音），已跳过，不影响后续"
        elif code_i in (-3003, -3013):
            hint = "｜服务端异常，这一句丢了，不影响后续"
        elif code_i == -3001:
            hint = "｜服务端读数据失败（临时故障），正在重连"
        elif code_i == -3014:
            hint = "｜已取消"
        text = f"百度识别 {code_i}: {msg}{hint} (log_id={obj.get('log_id')})"

        if code_i in self.FATAL or code_i == -3004:
            loud = True
        elif code_i in self.PER_SENTENCE:
            loud = False           # 单句问题，连接照常，不值得打断用户
        else:
            # 重连类：偶发一次很正常（切网络、服务端 5 秒空闲上限），
            # 前两次只记日志，连续三次才提示——否则面板会被红字刷屏
            self._soft_errs += 1
            loud = self._soft_errs >= 3
            if loud:
                self._soft_errs = 0
        self._note(text, loud)

        if code_i == -3008:
            self.permission_denied = True   # 开始参数帧错误，重连多少次都一样
            self._alive = False
        elif code_i == -3004:
            # -3004 既可能是 key 填错，也可能是并发/调用量超限（临时）。
            # 只失败一次就判死，会让"过一会儿自己好了"的场景永远起不来。
            self._auth_fails += 1
            if self._auth_fails >= 3:
                self.permission_denied = True
            self._alive = False
            self._broken = True
        elif code_i in self.PER_SENTENCE:
            return  # 只丢这一句，连接照常用
        else:
            # -3001 / -3011 / -3012 / -3101 等：断开让 accept 走退避重连
            self._alive = False
            self._broken = True

    def _note(self, msg: str, loud: bool) -> None:
        """记日志永远记；要不要摆到界面上，看严重程度。"""
        try:
            print(f"[baidu] {msg}", flush=True)
        except Exception:
            pass
        if loud:
            self.on_error(msg)

    @staticmethod
    def _is_word(ch: str) -> bool:
        return ch.isalnum() or "\u4e00" <= ch <= "\u9fff"

    @classmethod
    def _norm_len(cls, s: str) -> int:
        """有效字符数（去掉标点空白）。"""
        return sum(1 for ch in s if cls._is_word(ch))

    @classmethod
    def _skip_norm(cls, s: str, n: int) -> str:
        """跳过前 n 个有效字符（连同其后的标点），返回剩余部分。"""
        if n <= 0:
            return s
        cnt = 0
        for i, ch in enumerate(s):
            if not cls._is_word(ch):
                continue
            cnt += 1
            if cnt >= n:
                j = i + 1
                while j < len(s) and not cls._is_word(s[j]):
                    j += 1
                return s[j:]
        return ""


    def _publish(self) -> None:
        """把「定稿 + 当前句」合成单调全文。调用方需持有 _state_lock。"""
        # 用 append_piece 而不是 merge_overlap：百度的 FIN 带句号，
        # 下一句 MID 又是裸文本，直接相加会得到 "…taken.the president"
        # （句号后没空格），界面按标点切块时认不出句末，整段变成一块。
        raw = append_piece(self._committed, self._current)
        if not raw:
            return
        # 只增不减：服务端偶尔会重建当前句（文本变短），字幕缩回去比多等难看得多。
        # 除非内容前后完全对不上（重连后重新开始），才接受替换。
        if len(raw) >= len(self._all) or not self._all.startswith(raw):
            self._all = raw
        # 这一段已经交出去了，之后的定稿属于它：攒够新文本就回调改写
        if self._pending_seg is not None and self._sink is not None:
            text = self._segment_text_locked()
            if text and text != self._sunk_text:
                self._sunk_text = text
                self._delivered = self._all
                self._notify = (self._pending_seg, text)

    # ------------------------------------------------------------------ 接口
    def bind_final_sink(self, cb) -> None:
        self._sink = cb

    def set_segment(self, seg_id: int) -> None:
        with self._state_lock:
            self._seg = seg_id
            # 新段已开始：旧段不再接收迟到定稿，水位推到当前，避免串到这一段
            self._pending_seg = None
            self._sunk_text = ""
            self._delivered = self._all
            self._head = self._all

    def take_final(self, seg_id: int) -> tuple[str, str] | None:
        """非阻塞落句：立刻交出现在能看到的文本。

        原来这里等 0.5 秒直到 FIN_TEXT 带标点回来，等待期间音频主循环完全停摆。
        现在先交（中文没标点的半成品），FIN 到了由 sink 原地补上标点。

        「最后一个词跑到下一块」就是这里交付/推进水位时切在词中间造成的：
        现在改成按**文本**剥（`_delivered` 存的是上一次交出去的那段字），
        云端补几个标点不影响分界，也不会把半个词留给下一段。
        """
        with self._state_lock:
            out = self._window_locked()
            if not out:
                self._pending_seg = None
                return None
            self._delivered = self._all
            self._pending_seg = seg_id
            self._sunk_text = out
        return (out, "")

    def reset(self) -> None:
        """进入新的 VAD 段：只把交付水位推到当前位置，**不清全文**。

        原来这里把 `_committed` / `_current` 全清零。百度的句子边界和我们本地 VAD
        本来就不同步，清空之后服务端还会继续吐这句话剩下的部分——下一段开头
        就会把上一段的尾巴再说一遍。
        """
        with self._state_lock:
            self._delivered = self._all
        self._buf = np.zeros(0, dtype=np.float32)
        # 非阻塞落句：take_final 交出水位数，此后到达的定稿（带标点）走 sink 改写。
        # 归属只认「还没开新段」这段时间——新段一开始就不再接收旧段的尾巴。
        self._seg = 0
        self._pending_seg: int | None = None
        self._sunk_text = ""
        # **故意把 sink 摘掉**：`reset()` 每段都会调（`_begin` 和 `_finalize` 各一次），
        # 而 sink 是引擎在识别器线程上回调、直接改行装配的状态。
        # 百度这一段已经由 `RulePunctuatedAsr` 补了句号，迟到 FIN 能带来的只有逗号，
        # 不值得为它让主循环之外再动一次行状态（会和 `_rows.commit` 抢）。
        self._sink = None
        self._notify: tuple[int, str] | None = None
        if not self._alive:
            self._broken = False
            self._open()

    def _window_locked(self) -> str:
        """还没交付出去的那部分（调用方持 `_state_lock`）。

        主路径按**文本**剥：`strip_head` 忽略标点与大小写，所以云端把
        `the record` 补成 `the record.` 不会影响分界，也不会切在词中间。

        兜底：云端把前面某个词整个改写了（前缀彻底对不上），
        退回按有效字符数切——那是旧行为，宁可少一个字，也不要把整段重发一遍。
        """
        if not self._all:
            return ""
        if not self._delivered:
            return self._all.strip()
        rest = strip_head(self._delivered, self._all)
        if rest != self._all:
            return rest.strip()
        return self._skip_norm(self._all, self._norm_len(self._delivered)).strip()

    def _segment_text_locked(self) -> str:
        """这一段从头到现在的全文（给迟到定稿改写用，调用方持锁）。

        引擎的 `_on_asr_final` 把这个文本当成"这一段的新版本"交给行装配，
        所以必须是段首到现在的全部，而不是最后那点增量。
        """
        if not self._all:
            return ""
        if not self._head:
            return self._all.strip()
        return strip_head(self._head, self._all).strip()

    def _window(self) -> str:
        """当前 VAD 段可见的文本（不推水位）。"""
        with self._state_lock:
            return self._window_locked().strip()

    def accept(self, samples: np.ndarray) -> str:
        if not self._ensure_open():
            return self._window()
        self._buf = np.concatenate([self._buf, np.asarray(samples, dtype=np.float32).reshape(-1)])
        while self._buf.size >= self._frame_samples:
            chunk = self._buf[: self._frame_samples]
            self._buf = self._buf[self._frame_samples :]
            payload = self.to_pcm16(chunk)
            try:
                with self._send_lock:
                    self._ws.send_binary(payload)
                self._last_send_t = time.perf_counter()
            except Exception as e:
                self._alive = False
                self._broken = True
                self.on_error(f"百度识别发送失败：{type(e).__name__}: {e}")
                break
        return self._window()

    def result(self) -> str:
        """VAD 落句：等一小下 FIN，再取走当前段。

        本地 VAD 判句尾比百度早 200–500ms。不等的话拿到的是 MID_TEXT——
        没有标点的裸文本；等到的 FIN_TEXT 才带标点。只在还有未定稿内容时等，
        已经 FIN 过的句子不浪费时间。
        """
        with self._state_lock:
            need_wait = bool(self._current)
        if need_wait:
            base = self._committed
            deadline = time.perf_counter() + 0.5
            while time.perf_counter() < deadline:
                with self._state_lock:
                    if self._committed != base:
                        break
                time.sleep(0.02)
        with self._state_lock:
            out = self._window_locked()
            self._delivered = self._all
        return out.strip()

    @property
    def last_decode_ms(self) -> float:
        return self._decode_ms

    def close(self) -> None:
        self._close()

    def warmup(self, seconds: float = 0.0) -> float:
        """建立连接即可，不需要灌静音。返回握手耗时。"""
        t0 = time.perf_counter()
        self._open()
        return (time.perf_counter() - t0) * 1000


def build(cfg, on_error=None) -> BaiduRealtimeAsr:
    return BaiduRealtimeAsr(cfg.asr, cfg.baidu, on_error)
