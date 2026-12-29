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

from ..subtitle import ABBREV, open_tail
from .aliyun_nls import AliyunNlsAsr, _to_pcm16
from .gemini_soft_cut import reconcile_turn_deliveries
from .link import PendingAudio
from .zh_boundary import word_boundaries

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

#: 中文同传安全软切参数（仅 `zh -> 非zh` 同传启用，不碰英译中/粤语/纯识别）。
#: 1. 语音电平调理：Windows WASAPI 环回常见 -18~-26 dB 低音量，千问 3.1 会丢失标点并合并成百字长串；
#:    慢释放 AGC 仅作用于送往百炼的音频副本，实测 -24 dB 下标点与词准 100% 恢复至 0 dB 水准。
#: 2. 均匀三级安全软切 + 无回退显示锁：强句末（≥16 字，尾缓冲 8/6 字）、安全逗号（≥38 字，片长 24–42 字，
#:    避开悬空连词/引语词）、极端无标点 ICU 词界兜底（≥52 字），并在候选切点处锁定当前行显示直到切出，
#:    彻底消除「先在旧行露尾字、软切再删掉重建到新行」的视觉回退与闪现。
_ZH_SENT_END = re.compile(r"[。！？][”’\"')）】》]*")
_ZH_CLAUSE_END = re.compile(r"[，；][”’\"')）】》]*")
_ZH_ANCHOR_IGNORE = frozenset(" \t\r\n\u3000，。！？；：、…,.!?;:\"'“”‘’「」『』（）()[]【】《》")
_ZH_SOFT_MIN_CHARS = 16
_ZH_SOFT_TRAIL_BUF = 8
_ZH_SOFT_RELAXED_LEN = 48
_ZH_SOFT_RELAXED_BUF = 6
_ZH_CLAUSE_MIN_CHARS = 26
_ZH_CLAUSE_MAX_CHARS = 42
_ZH_CLAUSE_TRAIL_BUF = 10
_ZH_CLAUSE_RELAXED_BUF = 8
_ZH_UNPUNCT_TRIGGER_LEN = 52
_ZH_DANGLING_TAILS = (
    "可是", "但是", "因为", "所以", "如果", "虽然", "而且", "并且",
    "或者", "还是", "不过", "然后", "就是", "只是", "不是", "而是",
    "其实", "另外", "以及", "因此", "于是", "那么", "如果说", "就是说",
    "是因为", "也就是说", "甚至", "比如", "譬如", "对方说", "我问",
    "他说", "我说", "再来", "接着", "但是呢", "可是呢", "所以说", "那可是",
)
_ZH_DANGLING_SINGLE = frozenset("的和与及或而但因把被从对之于在给向跟让使将用为连且并若虽既却")
_ZH_DISCOURSE_STARTS = (
    "可是", "但是", "所以", "因为", "其实", "然后", "而且", "不过", "另外",
    "如果", "虽然", "我们", "你们", "对方", "不同", "这些", "那些", "没有", "可以",
)

#: 英文同传安全软切参数（仅 `en -> 非en` 同传启用，与 `_zh_soft_cut` 物理隔离）：
#: 按英文完整 2 句（对齐 caption_unit_sentences("en") == 2）+ 20 字符尾缓冲安全软切，
#: 复用 `is_turn_held()` + `min_pos` 无回退显示锁消除 30 秒憋行与视觉回退。
_EN_SENT_END = re.compile(r"[.?!]+[\"”’')\]]*(?=\s|$)")
_EN_SOFT_MIN_CHARS = 55
_EN_SOFT_SINGLE_MIN_CHARS = 130
_EN_SOFT_TRAIL_BUF = 20
_EN_UNPUNCT_TRIGGER_LEN = 260


class _SpeechConditioner:
    """慢释放语音 AGC + 停顿期软向下扩展（仅作用于千问 3.1 中文同传的上行音频副本）。"""

    def __init__(self, target_rms: float = 0.22, max_gain: float = 20.0, floor_rms: float = 0.0012) -> None:
        self.target_rms = target_rms
        self.max_gain = max_gain
        self.floor_rms = floor_rms
        self.env_rms = 0.0
        self.gain = 1.0
        self.gate = 1.0

    def process(self, samples: np.ndarray) -> np.ndarray:
        if not samples.size:
            return samples
        rms = float(np.sqrt(np.mean(samples * samples)))
        if rms <= 1e-6:
            return samples
        if rms > self.floor_rms:
            if self.env_rms <= 0.0:
                self.env_rms = rms
            elif rms > self.env_rms:
                self.env_rms = 0.78 * self.env_rms + 0.22 * rms
            elif rms > self.env_rms * 0.40:
                self.env_rms = 0.96 * self.env_rms + 0.04 * rms
            else:
                self.env_rms = 0.998 * self.env_rms + 0.002 * rms
            desired = min(self.max_gain, max(1.0, self.target_rms / max(self.env_rms, self.floor_rms)))
            alpha = 0.30 if desired < self.gain else 0.16
            self.gain = (1.0 - alpha) * self.gain + alpha * desired
        if self.env_rms > self.floor_rms:
            ratio = rms / self.env_rms
            target_gate = max(0.20, (ratio / 0.25) ** 1.5) if ratio < 0.25 else 1.0
        else:
            target_gate = 1.0
        g_alpha = 0.65 if target_gate > self.gate else 0.35
        self.gate = (1.0 - g_alpha) * self.gate + g_alpha * target_gate
        out = samples * (self.gain * self.gate)
        if float(np.max(np.abs(out))) > 0.90:
            out = np.tanh(out)
        return out


def _zh_skeleton(text: str) -> str:
    return "".join(ch for ch in (text or "") if ch not in _ZH_ANCHOR_IGNORE)


def _has_open_quote(text: str) -> bool:
    return text.count("“") > text.count("”") or text.count("「") > text.count("」")


def _safe_zh_clause(piece: str) -> bool:
    clean = piece.rstrip("，；,;、。！？…\"'”’」』）)] ")
    if not clean:
        return False
    if clean.endswith(_ZH_DANGLING_TAILS) or clean[-1] in _ZH_DANGLING_SINGLE:
        return False
    return not _has_open_quote(piece)


def _find_zh_cut_candidate(rest: str, *, min_pos: int = 0) -> tuple[int, int]:
    """寻找最早的均匀中文切点（不早于 `min_pos` 以保证已上屏文字零回退），返回 `(切点下标, 所需尾缓冲字数)`。"""
    # 1. 强句末标点（≥16 字且不劈未闭合引号）
    for match in _ZH_SENT_END.finditer(rest):
        pos = match.end()
        if pos < min_pos:
            continue
        piece = rest[:pos].strip()
        if len(piece) >= _ZH_SOFT_MIN_CHARS and not _has_open_quote(piece):
            buf = _ZH_SOFT_RELAXED_BUF if len(rest) >= _ZH_SOFT_RELAXED_LEN else _ZH_SOFT_TRAIL_BUF
            return pos, buf
    # 2. 安全逗号/分号（26–42 字且非悬空连词：一出现后续字即锁定显示，彻底杜绝先露出后撤回）
    best = 0
    for match in _ZH_CLAUSE_END.finditer(rest):
        pos = match.end()
        if pos < min_pos:
            continue
        piece = rest[:pos].strip()
        if _ZH_CLAUSE_MIN_CHARS <= len(piece) <= _ZH_CLAUSE_MAX_CHARS and _safe_zh_clause(piece):
            best = pos
        elif len(piece) > _ZH_CLAUSE_MAX_CHARS:
            break
    if best:
        buf = _ZH_CLAUSE_RELAXED_BUF if len(rest) >= _ZH_SOFT_RELAXED_LEN else _ZH_CLAUSE_TRAIL_BUF
        return best, buf
    # 3. 极端无标点长串兜底（≥52 字按 ICU 中文词界切在 24–44 字内，优先切在话语切换词前）
    if len(rest) >= _ZH_UNPUNCT_TRIGGER_LEN:
        bounds = word_boundaries(rest) or set(range(1, len(rest)))
        lo = max(24, min_pos)
        hi = max(40, lo + 12)
        cand = [b for b in sorted(bounds) if lo <= b <= min(hi, len(rest) - 8)]
        if cand:
            preferred = [b for b in cand if rest[b:].startswith(_ZH_DISCOURSE_STARTS)]
            return (preferred[-1] if preferred else cand[-1]), _ZH_CLAUSE_TRAIL_BUF
    return 0, 0


def _realign_consumed(text: str, consumed: int, anchor: str) -> int:
    """在已切出偏移附近按去标点尾部骨架重定位切点，防止服务端早期增删标点引起字符错位。"""
    if consumed <= 0 or not anchor:
        return min(max(0, consumed), len(text))
    lo = max(0, consumed - 28)
    hi = min(len(text), consumed + 20)
    win = text[lo:hi]
    sk_chars: list[str] = []
    ends: list[int] = []
    for idx, ch in enumerate(win):
        if ch not in _ZH_ANCHOR_IGNORE:
            sk_chars.append(ch)
            ends.append(lo + idx + 1)
    pos = "".join(sk_chars).rfind(anchor)
    if pos >= 0:
        end_pos = ends[pos + len(anchor) - 1]
        while end_pos < len(text) and text[end_pos] in "。！？，；…”’\"')）】》 ":
            end_pos += 1
        return end_pos
    return min(consumed, len(text))


def _en_skeleton(text: str) -> str:
    return "".join(ch.lower() for ch in (text or "") if ch.isalnum())


def _en_word_before_dot(text: str, dot: int) -> str:
    j = dot - 1
    while j >= 0 and (text[j].isalpha() or text[j] == "."):
        j -= 1
    return text[j + 1 : dot].lower()


def _has_open_en_quote(text: str) -> bool:
    return text.count('"') % 2 == 1 or text.count("“") > text.count("”")


def _find_en_cut_candidate(rest: str, *, min_pos: int = 0) -> tuple[int, int]:
    """寻找英文完整 2 句（或单长句）安全软切点（不早于 `min_pos` 保证零回退），返回 `(切点下标, 尾缓冲字符数)`。"""
    closed = 0
    for mark in _EN_SENT_END.finditer(rest):
        pos = mark.end()
        piece = rest[:pos].strip()
        if not piece:
            continue
        if mark.group(0).startswith("."):
            word = _en_word_before_dot(rest, mark.start())
            if (
                word in ABBREV
                or (mark.start() > 0 and rest[mark.start() - 1].isupper() and len(word) == 1)
                or open_tail(piece)
            ):
                continue
        closed += 1
        if pos < min_pos or _has_open_en_quote(piece):
            continue
        if (closed >= 2 and len(piece) >= _EN_SOFT_MIN_CHARS) or (
            closed >= 1 and len(piece) >= _EN_SOFT_SINGLE_MIN_CHARS
        ):
            return pos, _EN_SOFT_TRAIL_BUF
    if len(rest) >= _EN_UNPUNCT_TRIGGER_LEN:
        lo = max(120, min_pos)
        hi = min(max(200, lo + 40), len(rest) - _EN_SOFT_TRAIL_BUF)
        if hi > lo:
            for sep in (", ", "; ", " "):
                cut = rest.rfind(sep, lo, hi)
                if cut > 0:
                    return cut + len(sep.rstrip()), _EN_SOFT_TRAIL_BUF
    return 0, 0


def _realign_en_consumed(text: str, consumed: int, anchor: str) -> int:
    """在英文已切出偏移附近按小写字母数字骨架重定位切点，防止服务端修订早期标点/拼写导致偏移漂移。"""
    if consumed <= 0 or not anchor:
        return min(max(0, consumed), len(text))
    lo = max(0, consumed - 48)
    hi = min(len(text), consumed + 32)
    win = text[lo:hi]
    sk_chars: list[str] = []
    ends: list[int] = []
    for idx, ch in enumerate(win):
        if ch.isalnum():
            sk_chars.append(ch.lower())
            ends.append(lo + idx + 1)
    sk = "".join(sk_chars)
    best_end = -1
    best_dist = 10**9
    start = 0
    while True:
        pos = sk.find(anchor, start)
        if pos < 0:
            break
        end_pos = ends[pos + len(anchor) - 1]
        while end_pos < len(text) and text[end_pos] in ".?!,;:\"'”’)] ":
            end_pos += 1
        dist = abs(end_pos - consumed)
        if dist < best_dist:
            best_dist = dist
            best_end = end_pos
        start = pos + 1
    if best_end >= 0:
        return best_end
    return min(consumed, len(text))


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
        target = (getattr(cfg.mt, "target_lang", "") or "").strip().lower()
        self._zh_soft_cut = (
            self.source == "zh"
            and getattr(cfg, "mode", "") == "interp"
            and target not in ("", "zh")
        )
        self._en_soft_cut = (
            self.source == "en"
            and getattr(cfg, "mode", "") == "interp"
            and target not in ("", "en")
        )
        self.on_error = on_error or (lambda _message: None)
        self._init_stream_state()
        self._pending = PendingAudio(96000)
        self._finished = threading.Event()
        self._opened = False
        self._base_ms = 0.0
        self._last_final = 0
        #: 已经定稿、还没被 `take_final` 取走的回合（一段一行）。
        self._turns: deque[str] = deque()
        self._turn_metas: deque[dict] = deque()
        self._delivery_seq: int = 0
        self._open_soft_cuts: list[dict] = []
        self._final_meta_sink = None
        self._final_confirm_sink = None
        #: 正在说的那一句：`sentence_id` / 当前整句全量 / 已交付出去的字数。
        self._open_sid = 0
        self._open_text = ""
        self._consumed = 0
        self._cut_anchor = ""
        self._prev_rest = ""
        self._shown_open = ""
        self._turn_held = False
        self._interim_sink = None
        self._cond = _SpeechConditioner() if self._zh_soft_cut else None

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
                    self._turn_metas.clear()
                    self._open_soft_cuts.clear()
                    self._open_sid = 0
                    self._open_text = ""
                    self._consumed = 0
                    self._cut_anchor = ""
                    self._prev_rest = ""
                    self._shown_open = ""
                    self._turn_held = False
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
        interim_cb = None
        live_text = ""
        rev_callbacks: list[tuple[bool, tuple]] = []
        with self._final_lock:
            prev_open = self._open_text
            prev_consumed = self._consumed
            if sid != self._open_sid:
                if sid <= self._last_final:
                    return                      # 迟到重发的旧句，已经交付过
                # 换句了：上一句没等到 sentence_end 就被服务端丢了，标明未确认尾巴交出
                self._flush_open_locked(server_final=False)
                self._open_sid, self._open_text, self._consumed = sid, "", 0
                self._cut_anchor = ""
                self._prev_rest = ""
                self._shown_open = ""
                self._turn_held = False
                self._open_soft_cuts.clear()
            if text:
                if self._zh_soft_cut and self._consumed > 0:
                    self._consumed = _realign_consumed(text, self._consumed, self._cut_anchor)
                elif self._en_soft_cut and self._consumed > 0:
                    self._consumed = _realign_en_consumed(text, self._consumed, self._cut_anchor)
                self._open_text = text          # 整句全量覆盖，顺带纠正上一版
            if final:
                # 服务端真定稿到达：先对本句全部软切/未确认交付做完整对账（撤回/修订/确认），再清台账
                rev_callbacks = self._reconcile_soft_cuts_on_final_locked(sid, text)
                self._flush_open_locked(
                    split_long=self._zh_soft_cut or self._en_soft_cut, server_final=True
                )
                self._last_final = max(self._last_final, sid)
                self._open_sid = 0
                self._cut_anchor = ""
                self._prev_rest = ""
                self._shown_open = ""
                self._turn_held = False
                self._open_soft_cuts.clear()
            else:
                if self._zh_soft_cut and self._soft_cut_zh_locked():
                    pass
                elif self._en_soft_cut and self._soft_cut_en_locked():
                    pass
                elif len(self._open_text) - self._consumed >= HARD_CAP_CHARS:
                    self._cut_at_gap_locked()
            if not final and (self._zh_soft_cut or self._en_soft_cut):
                self._prev_rest = self._open_text[self._consumed :]
            if (
                not final
                and self._interim_sink is not None
                and not self._turns
                and (self._open_text != prev_open or self._consumed != prev_consumed)
            ):
                interim_cb = self._interim_sink
                live_text = self._visible_text_locked()
        for is_confirm, cb_args in rev_callbacks:
            sink = self._final_confirm_sink if is_confirm else self._final_meta_sink
            if sink is not None:
                try:
                    sink(*cb_args)
                except Exception:
                    pass
        if interim_cb is not None and live_text:
            try:
                interim_cb(live_text)
            except Exception:
                pass

    def _enqueue_turn_locked(self, piece: str, *, origin: str, sid: int, span: tuple[int, int] | None = None, is_server_final: bool = False, truncated: bool = False) -> dict:
        self._delivery_seq += 1
        did = self._delivery_seq
        meta = {
            "turn_id": int(sid),
            "delivery_id": did,
            "parent_delivery_id": None,
            "origin": origin,
            "is_revision": False,
            "is_true_server_final": bool(is_server_final),
            "truncated": bool(truncated),
            "source_span": list(span) if span is not None else [0, len(piece)],
        }
        self._turns.append(piece)
        self._turn_metas.append(meta)
        return meta

    def _reconcile_soft_cuts_on_final_locked(self, sid: int, final_text: str) -> list[tuple[bool, tuple]]:
        """按整句权威 sentence_end 定稿核对本句全部软切/未确认交付（支持等长改数、插入否定、变长、缩短与首段消失撤回）。"""
        callbacks: list[tuple[bool, tuple]] = []
        clean_final = (final_text or "").strip()
        if not self._open_soft_cuts or not clean_final:
            return callbacks
        scoped = [r for r in self._open_soft_cuts if int(r["meta"].get("turn_id", sid)) == int(sid)]
        if not scoped:
            return callbacks
        deliveries = [
            {
                "delivery_id": r["meta"]["delivery_id"],
                "turn_id": int(sid),
                "text": r["text"],
                "source_span": list(r["meta"].get("source_span") or [0, len(r["text"])]),
                "_rec": r,
            }
            for r in scoped
        ]
        reconciled = reconcile_turn_deliveries(clean_final, deliveries, raw_final_orig=final_text)
        actions = list(reconciled["actions"])  # type: ignore[arg-type]

        def _drop_queued(did: int) -> bool:
            if len(self._turn_metas) != len(self._turns):
                return False
            for idx, m in enumerate(self._turn_metas):
                if m.get("delivery_id") == did:
                    t_list, m_list = list(self._turns), list(self._turn_metas)
                    t_list.pop(idx)
                    m_list.pop(idx)
                    self._turns, self._turn_metas = deque(t_list), deque(m_list)
                    return True
            return False

        def _update_queued(did: int, new_text: str, meta_upd: dict) -> bool:
            if len(self._turn_metas) != len(self._turns):
                return False
            for idx, m in enumerate(self._turn_metas):
                if m.get("delivery_id") == did:
                    t_list, m_list = list(self._turns), list(self._turn_metas)
                    t_list[idx] = new_text
                    m_list[idx] = meta_upd
                    self._turns, self._turn_metas = deque(t_list), deque(m_list)
                    return True
            return False

        for act in actions:
            kind = str(act.get("kind") or "")
            rec = act["delivery"]["_rec"]
            did = rec["meta"]["delivery_id"]
            prev_span = list(rec["meta"].get("source_span") or [0, len(rec["text"])])
            if kind == "retract":
                if not rec.get("taken") and _drop_queued(did):
                    continue
                if rec.get("taken") and self._final_meta_sink is not None:
                    self._delivery_seq += 1
                    ret_meta = {
                        "turn_id": int(sid),
                        "delivery_id": self._delivery_seq,
                        "parent_delivery_id": did,
                        "origin": "server_final",
                        "is_revision": False,
                        "is_retract": True,
                        "is_true_server_final": True,
                        "truncated": False,
                        "previous_text": rec["text"],
                        "prev_source_span": prev_span,
                        "new_source_span": [0, 0],
                        "source_span": [0, 0],
                    }
                    callbacks.append((False, (rec["seg_id"], "", "", ret_meta)))
                continue
            new_span = list(act.get("new_span") or [0, len(str(act["text"]))])
            if kind == "confirm":
                if not rec.get("taken"):
                    upd = dict(rec["meta"])
                    upd["origin"] = "server_final"
                    upd["is_true_server_final"] = True
                    upd["truncated"] = False
                    upd["source_span"] = new_span
                    _update_queued(did, str(act["text"]), upd)
                elif self._final_confirm_sink is not None:
                    self._delivery_seq += 1
                    cfm_meta = {
                        "turn_id": int(sid),
                        "delivery_id": self._delivery_seq,
                        "parent_delivery_id": did,
                        "origin": "server_final",
                        "is_revision": False,
                        "is_confirm": True,
                        "is_true_server_final": True,
                        "truncated": False,
                        "prev_source_span": prev_span,
                        "new_source_span": new_span,
                        "source_span": new_span,
                    }
                    callbacks.append((True, (rec["seg_id"], str(act["text"]), "", cfm_meta)))
                continue
            if kind == "revise":
                new_text = str(act["text"])
                self._delivery_seq += 1
                rev_meta = {
                    "turn_id": int(sid),
                    "delivery_id": self._delivery_seq,
                    "parent_delivery_id": did,
                    "origin": "server_final",
                    "is_revision": True,
                    "is_true_server_final": True,
                    "truncated": False,
                    "previous_text": rec["text"],
                    "prev_source_span": prev_span,
                    "new_source_span": new_span,
                    "source_span": new_span,
                }
                if not rec.get("taken"):
                    upd = dict(rev_meta)
                    upd["delivery_id"] = did
                    upd["revised_in_queue"] = True
                    _update_queued(did, new_text, upd)
                elif self._final_meta_sink is not None:
                    callbacks.append((False, (rec["seg_id"], new_text, "", rev_meta)))
                else:
                    # 同步无回调模式下无法向已取走的旧段发送修订，保留原有 _consumed 避免吞尾。
                    return callbacks

        tail_offset = int(reconciled["tail_offset"]) if reconciled["matched"] else 0
        self._consumed = max(0, min(tail_offset, len(final_text)))
        return callbacks

    def _soft_cut_zh_locked(self) -> bool:
        """中文中译英均匀安全软切：仅在已稳定（前包骨架未改写且尾缓冲充足）的边界提前成行。"""
        cut_any = False
        rest = self._open_text[self._consumed :]
        prev_rest = self._prev_rest
        while rest:
            min_pos = 0 if len(rest) >= 54 else max(0, len(self._shown_open) - 2)
            cut_pos, buf_need = _find_zh_cut_candidate(rest, min_pos=min_pos)
            if not cut_pos or len(rest) - cut_pos < buf_need:
                break
            piece = rest[:cut_pos].strip()
            if not piece:
                break
            piece_sk = _zh_skeleton(piece)
            if not piece_sk or not _zh_skeleton(prev_rest).startswith(piece_sk):
                break
            span = (self._consumed, self._consumed + cut_pos)
            meta = self._enqueue_turn_locked(piece, origin="soft_cut", sid=self._open_sid, span=span, is_server_final=False)
            self._open_soft_cuts.append({"text": piece, "meta": meta, "taken": False, "seg_id": 0})
            self._cut_anchor = piece_sk[-10:]
            cut_any = True
            self._consumed += cut_pos
            rest = self._open_text[self._consumed :]
            prev_rest = prev_rest[cut_pos:] if len(prev_rest) >= cut_pos else ""
            self._shown_open = ""
            self._turn_held = False
        self._prev_rest = prev_rest
        return cut_any

    def _soft_cut_en_locked(self) -> bool:
        """英文英译中安全软切：仅在完整 2 句前包骨架稳定且尾缓冲 >=20 字符时提前成行。"""
        cut_any = False
        rest = self._open_text[self._consumed :]
        prev_rest = self._prev_rest
        while rest:
            min_pos = 0 if len(rest) >= _EN_UNPUNCT_TRIGGER_LEN else max(0, len(self._shown_open) - 4)
            cut_pos, buf_need = _find_en_cut_candidate(rest, min_pos=min_pos)
            if not cut_pos or len(rest) - cut_pos < buf_need:
                break
            piece = rest[:cut_pos].strip()
            if not piece:
                break
            piece_sk = _en_skeleton(piece)
            if not piece_sk or not _en_skeleton(prev_rest).startswith(piece_sk):
                break
            span = (self._consumed, self._consumed + cut_pos)
            meta = self._enqueue_turn_locked(piece, origin="soft_cut", sid=self._open_sid, span=span, is_server_final=False)
            self._open_soft_cuts.append({"text": piece, "meta": meta, "taken": False, "seg_id": 0})
            self._cut_anchor = piece_sk[-16:]
            cut_any = True
            self._consumed += cut_pos
            rest = self._open_text[self._consumed :].lstrip()
            self._consumed = len(self._open_text) - len(rest)
            prev_rest = prev_rest[cut_pos:].lstrip() if len(prev_rest) >= cut_pos else ""
            self._shown_open = ""
            self._turn_held = False
        self._prev_rest = prev_rest
        return cut_any

    def _flush_open_locked(self, *, split_long: bool = False, server_final: bool = True) -> None:
        """把这一句还没交付的部分整段交出去（调用方持 `_final_lock`）。"""
        origin = "server_final" if server_final else "open_unconfirmed"
        trunc = not server_final
        tail = self._open_text[self._consumed :].strip()
        if split_long and self._zh_soft_cut:
            while len(tail) >= _ZH_UNPUNCT_TRIGGER_LEN:
                cut_pos, _ = _find_zh_cut_candidate(tail)
                if cut_pos and len(tail) - cut_pos >= 14:
                    head = tail[:cut_pos].strip()
                    if head:
                        self._enqueue_turn_locked(head, origin=origin, sid=self._open_sid, is_server_final=server_final, truncated=trunc)
                    tail = tail[cut_pos:].strip()
                else:
                    break
        elif split_long and self._en_soft_cut:
            while len(tail) >= _EN_SOFT_SINGLE_MIN_CHARS:
                cut_pos, _ = _find_en_cut_candidate(tail)
                if cut_pos and len(tail) - cut_pos >= 35:
                    head = tail[:cut_pos].strip()
                    if head:
                        self._enqueue_turn_locked(head, origin=origin, sid=self._open_sid, is_server_final=server_final, truncated=trunc)
                    tail = tail[cut_pos:].strip()
                else:
                    break
        if tail:
            self._enqueue_turn_locked(tail, origin=origin, sid=self._open_sid, is_server_final=server_final, truncated=trunc)
        self._consumed = len(self._open_text)

    def _cut_at_gap_locked(self) -> None:
        """兜底：一句长到离谱还没有句末，按最近的空白/标点切一刀。"""
        rest = self._open_text[self._consumed :]
        cut = max(rest.rfind(" "), rest.rfind("，"), rest.rfind("、"), rest.rfind("；"))
        if cut < HARD_CAP_CHARS // 2:
            cut = len(rest)
        piece = rest[:cut].strip()
        if piece:
            meta = self._enqueue_turn_locked(piece, origin="soft_cut", sid=self._open_sid, span=(self._consumed, self._consumed + cut), is_server_final=False)
            self._open_soft_cuts.append({"text": piece, "meta": meta, "taken": False, "seg_id": 0})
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

    def is_turn_held(self) -> bool:
        """当前行正停在已成型候选切点等待尾缓冲（供引擎跳过 stable_prefix 截尾以提前完成整句译文）。"""
        with self._final_lock:
            return self._turn_held

    def bind_interim_sink(self, cb) -> None:
        with self._final_lock:
            self._interim_sink = cb

    def _visible_text_locked(self) -> str:
        """锁内构造当前可见文本快照；调用方必须已持有 `_final_lock`。"""
        if self._turns:
            self._turn_held = False
            return self._turns[0]
        # 交出去的截点落在词间时这里会带一个前导空格，去掉再给引擎
        rest = self._open_text[self._consumed :].strip()
        if not (self._zh_soft_cut or self._en_soft_cut) or not rest:
            self._turn_held = False
            return rest
        if self._zh_soft_cut:
            min_pos = max(0, len(self._shown_open) - 2)
            cand_pos, _ = _find_zh_cut_candidate(rest, min_pos=min_pos)
        else:
            min_pos = max(0, len(self._shown_open) - 4)
            cand_pos, _ = _find_en_cut_candidate(rest, min_pos=min_pos)
        if cand_pos and cand_pos < len(rest):
            held = rest[:cand_pos].strip()
            if not self._shown_open or len(held) >= len(self._shown_open):
                self._shown_open = held
                self._turn_held = True
                return held
        self._shown_open = rest
        self._turn_held = False
        return rest

    def _current_text(self) -> str:
        with self._final_lock:
            return self._visible_text_locked()

    def accept(self, samples):
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        if self._cond is not None and arr.size:
            arr = self._cond.process(arr)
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

    def set_final_meta_callback(self, cb) -> None:
        with self._final_lock:
            self._final_meta_sink = cb

    def set_final_confirm_callback(self, cb) -> None:
        with self._final_lock:
            self._final_confirm_sink = cb

    def take_final_with_meta(self, seg_id: int, *, with_audio: bool = False):
        """非阻塞取件并附带真实来源元信息（区分 server_final / soft_cut / 未确认尾巴）。"""
        t0 = time.perf_counter()
        meta: dict | None = None
        with self._final_lock:
            if self._turns:
                text = self._turns.popleft()
                meta = self._turn_metas.popleft() if self._turn_metas else None
                if meta is not None:
                    for rec in self._open_soft_cuts:
                        if rec["meta"]["delivery_id"] == meta["delivery_id"]:
                            rec["taken"] = True
                            rec["seg_id"] = int(seg_id)
                            break
            else:
                text = self._open_text[self._consumed :].strip()
                self._consumed = len(self._open_text)
                if text:
                    self._delivery_seq += 1
                    open_start = max(0, len(self._open_text) - len(text))
                    meta = {
                        "turn_id": int(self._open_sid),
                        "delivery_id": self._delivery_seq,
                        "parent_delivery_id": None,
                        "origin": "open_unconfirmed",
                        "is_revision": False,
                        "is_true_server_final": False,
                        "truncated": True,
                        "source_span": [open_start, len(self._open_text)],
                    }
                    if self._open_sid > 0:
                        self._open_soft_cuts.append({"text": text, "meta": meta, "taken": True, "seg_id": int(seg_id)})
                    if self._zh_soft_cut:
                        self._cut_anchor = _zh_skeleton(text)[-10:]
                        self._prev_rest = ""
                        self._shown_open = ""
                        self._turn_held = False
                    elif self._en_soft_cut:
                        self._cut_anchor = _en_skeleton(text)[-16:]
                        self._prev_rest = ""
                        self._shown_open = ""
                        self._turn_held = False
        self._decode_ms = (time.perf_counter() - t0) * 1000
        if not text:
            return None, None
        got = (text, "", None) if with_audio else (text, "")
        return got, meta

    def take_final(self, seg_id: int, *, with_audio: bool = False):
        """非阻塞取件：一次交一个回合。"""
        got, _meta = self.take_final_with_meta(seg_id, with_audio=with_audio)
        return got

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
