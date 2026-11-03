"""同传引擎：采音 → 断句 → 流式识别 → 断句提交 → 翻译 → 字幕事件。

三条线程，各管一段，互不阻塞：
    capture   只负责把设备音频读成 20ms 帧（不能被任何计算拖住）
    loop      VAD + 增量识别，CPU 密集，单线程串行，保证时序可解释
    mt        网络翻译，慢且不可控，必须隔离；临时译文可被后来的定稿覆盖

一个刻意的设计：字幕先出原文，译文随后覆盖。原文进到眼睛的成本只有 ASR 的延迟，
译文再慢也不会让屏幕空着——这是同传"跟得上"的关键观感。
"""

from __future__ import annotations

import queue
import re
import threading
import time
from collections import deque
from dataclasses import dataclass

import numpy as np

from . import bench
from . import capabilities as caps
from .asr.factory import build_asr
from .audio.capture import AudioCapture
from .audio.frame import Frame
from .audio.vad import build_vad
from .config import AppConfig
from .usage import UsageTracker
from .events import Event, SegmentTiming
from .metrics import LatencyLog
from .mt.base import TranslationError
from .mt.factory import build_translator
from .subtitle import (
    PHRASE_BREAK,
    PUNCT_MIN_CHARS,
    SENT_END,
    STRONG,
    Line,
    LineBook,
    RowAssembler,
    cut_at_sentence as _cut_at_sentence,
    ends_with_sentence,
    phrase_breaks,
    extends,
    is_meaningful as _meaningful,
    punct_end_index,
    sentence_state,
    stable_prefix,
    strip_head,
)

# 句界规则与文本工具统一放在 subtitle.py（纯逻辑、可单测）。
# 这里保留同名符号，历史调用点与测试不受影响。


@dataclass
class _Segment:
    id: int
    t_onset: float
    t_last_audio: float
    text: str = ""
    last_emit_t: float = 0.0
    last_prov_t: float = 0.0
    last_prov_len: int = 0
    last_draft_mt: str = ""   # 上次推送的草稿译文，避免同一句重复刷屏
    #: 逐字上屏游标（`SubtitlePolicy.reveal_cps`）。服务端整句下发时，
    #: `text` 一下子到齐，这里只决定**屏幕**先显示到第几个字。
    shown: int = 0
    shown_t: float = 0.0
    reveal_carry: float = 0.0   # 逐字上屏的小数余额（速度慢于"每帧一个字"时要攒够再放）
    last_shown: str = ""      # 上一次真正发出去的那段文本


class Engine:
    def __init__(self, cfg: AppConfig, on_event) -> None:
        self.cfg = cfg
        self._on_event = on_event
        self._q: queue.Queue[Frame] = queue.Queue(maxsize=600)
        # 队列元素带上入队时刻：接口慢时草稿会过期，过期就别再显示（会误导）
        self._mtq: queue.Queue[tuple[int, str, bool, float, int, int]] = queue.Queue(maxsize=12)
        self._stop = threading.Event()
        # 停止时不再立刻掐断消费者：先排空队列、把最后一句落完再退。
        # 时间是硬上限，设备卡死时也不能让 stop() 无限等。
        self._drain_deadline = 0.0
        self.dropped_frames = 0    # 队列满被丢掉的帧数（= 用户听不到、识别也不知道的那部分）
        self.lag_ms_max = 0.0      # 采集 → 消费的最大滞后，直接反映主循环被占住的程度
        self._push_seq = 0
        self._push_t = 0.0         # 回放用的合成时钟（按块推进，不跟墙钟走）
        # 静音诊断：开了半天一句没听到，多半是选错端点/独占模式，得告诉用户
        self._t_started = 0.0
        self._last_loud_t = 0.0
        self._silent_notified = False
        self._silent_hint_s = 10.0
        self._loop_t: threading.Thread | None = None
        self._mt_t: threading.Thread | None = None
        self._cap: AudioCapture | None = None

        self._seg: _Segment | None = None
        self._seg_id = 0
        #: 硬切宽限的游标：到点了先记下当时的文本长度，等它变长（= 识别器追上了）
        #: 或者宽限到期，再真正切。见 `_ready_to_cut`。
        self._cut_mark = -1
        self._cut_at = 0.0
        self._preroll: deque[Frame] = deque(
            maxlen=max(1, int(cfg.vad.preroll_ms / cfg.audio.block_ms))
        )
        self._last_block_t = 0.0
        # 上一次给云端送保活静音的时刻（见 _keepalive）
        self._last_keepalive = 0.0
        self._timings: dict[int, SegmentTiming] = {}
        self._context: deque[tuple[str, str]] = deque(maxlen=max(1, cfg.mt.context_turns))
        self._lat = LatencyLog()

        self._asr = None
        self._asr_fatal = False
        self._asr_fallback_used = False
        self._vad = None
        self.max_segment_s = cfg.vad.max_segment_s
        self._silence_cn_base = int(cfg.vad.min_silence_ms)
        self._mt_warm_t = 0.0
        self._mt = None
        self._provisional_on = False
        self._translate = cfg.mode != "asr"
        # 本地用量：各家都没有公开的额度查询 API，只能自己记实际送出去的音频时长
        self._usage = UsageTracker()
        # 异步落句：已发过字幕、还在等真 final 的句子（等到了要原地修正）
        self._awaiting: dict[int, tuple[_Segment, float, float]] = {}
        self._fin_lock = threading.Lock()
        # 所有"这一行现在长什么样"的状态都在这里：原文、译文、版本号、封口。
        # 以前是 _pub_src/_pub_dst 两个裸 dict，只防"同文重发"，防不住乱序。
        self._book = LineBook()
        # 段 → 行：VAD 每停顿一次就切一段，但一行字幕要一直长到出现句末标点。
        # 这一层就是 iTour 的 650/651/652（云端断句）在我们这边的替代品。
        self._rows = self._new_rows()
        self._pol = caps.subtitle_policy(cfg.asr.provider)
        # 强制切段后，新段要剥掉「上一段已交付的文本」（云端 utterance 比段长）
        self._strip_from: dict[int, str] = {}
        #: 已经交付出去的全文（跨段累计）。按标点切行时用它剥出**增量**：
        #: 累积型识别器（火山/阿里）的 `take_final` 返回跨句全文，
        #: 不剥增量就把已交付的句子又切了一遍。
        self._delivered = ""
        #: 已交付的**短语列表**（按标点切行后逐条落句的那些）。只给阶段 2 的
        #: 只读水位探针用：整段文本做水位会被云端的一次改写整条打掉，
        #: 而"最后一段说的话结束在哪"这个边界不受前面改写影响。
        #: 默认空，`_diff_text` 的输出与它无关。
        self._delivered_phrases: list[str] = []
        # 阶段 2 只读探针（仅阿里、且仅在显式打开旁路时创建）。None 时零开销。
        self._dedupe_shadow = None
        # 阶段 2 受控剥离（仅阿里、且仅在显式打开时）。默认 False = 走旧水位。
        self._dedupe_strip = False
        if cfg.asr.provider == "aliyun":
            from . import dedupe as _dd

            if _dd.SHADOW:
                self._dedupe_shadow = _dd.Shadow(cfg.asr.provider)
            self._dedupe_strip = bool(_dd.STRIP)
        # 上一段交付的文本。**每次落句都要记**，不只强制切段：静音落句同样会
        # reset 适配器，而云端那个 utterance 可能还没结束，下一个 partial 会
        # 从这句话的开头重新给一遍。只在 _roll 里记，就是 seg 18/21/23/24
        # 全都以同一句开头的原因。
        self._pending_strip = ""
        self.running = False
        self.device_name = ""
        self.error = ""

    # ------------------------------------------------------------------ 生命周期
    def prepare(self) -> None:
        """加载模型与翻译器。耗时操作，放启动阶段，别在热路径里做。"""
        # 先把「识别语种 / 翻译源语种」这几个派生字段对齐到面板选的那个方向。
        # 它们本来由 capabilities.resolve() 一起写，但手改配置、或者某个引擎的
        # 字段被单独改动过，就会出现"Google 拿 en 识别中文、VAD 按 zh 断句"
        # 这种错位——识别出来的原文和译文的语种对不上，字幕自然串。
        if (self.cfg.mt.source_lang or "").strip().lower() not in ("", "auto"):
            # 不要再写 `from . import capabilities as caps`：那会让 caps 变成
            # 这个函数的局部变量，上面几行的模块级 caps 立刻变成 UnboundLocal
            caps.apply_to(
                self.cfg, self.cfg.asr.provider, self.cfg.mt.source_lang, self.cfg.mt.target_lang
            )
        # 断句阈值必须先于识别器定下来：云端的分段参数要跟本地 VAD 对齐，
        # 而本地阈值本身是看语种定的（中文 650 / 英文 1050）。
        self._resolve_silence()
        self._asr = build_asr(self.cfg, on_error=self._on_asr_error)
        if hasattr(self._asr, "warmup"):
            self._asr.warmup()
        # 识别器可以给出自己的建议切分长度（Google 30s、百度/Azure 20s）
        self.max_segment_s = float(
            getattr(self._asr, "preferred_max_segment_s", 0) or self.cfg.vad.max_segment_s
        )
        # 引擎的字幕策略里也有一份（无标点的引擎必须切得勤，否则一段能攒 400 字）。
        # 策略显式给了就按策略**收紧**，不给（0）才沿用引擎自述的 preferred_*。
        # 火山/阿里是 0，行为一点不变；百度写的是 20 秒，正是它 20 秒才落一句的原因。
        pol = caps.subtitle_policy(self.cfg.asr.provider)
        if pol.max_segment_s:
            self.max_segment_s = min(self.max_segment_s, float(pol.max_segment_s))
        # 断句阈值也一样由识别器提建议。服务端自己断句的引擎（Qwen LiveTranslate）
        # 要求本地别切太碎：本地先切一刀，服务端那一句还没 response.done，
        # 字幕就只能先占位、等迟到改写，观感上是一次明显的闪。
        pref_silence = int(getattr(self._asr, "preferred_min_silence_ms", 0) or 0)
        if pref_silence:
            self.cfg.vad.min_silence_ms = max(self.cfg.vad.min_silence_ms, pref_silence)
        if hasattr(self._asr, "bind_final_sink"):
            self._asr.bind_final_sink(self._on_asr_final)
        self._vad = build_vad(self.cfg.vad, self.cfg.audio.block_ms)
        # 识别模式（只要原文）下翻译层整个空转：不建连接、不发草稿。
        # 放在这里而不是每次发事件时判断——省掉一次 TLS 建连和一堆空跑线程。
        self._translate = self.cfg.mode != "asr"
        if not self._translate or getattr(self._asr, "provides_translation", False):
            from .mt.base import PassthroughTranslator

            self._mt = PassthroughTranslator()
            self._provisional_on = False
        else:
            self._build_mt()

    def _source_lang(self) -> str:
        """真实源语言。

        原来这里读 `cfg.mt.source_lang`，那是**翻译**的方向；识别器实际吃
        `cfg.azure.language` / `cfg.asr.language`。把识别改成中文而翻译源没动，
        VAD 就还按英文的 1050ms 断句——中文句子全被拖慢。
        """
        for v in (
            getattr(self.cfg.azure, "language", ""),
            getattr(self.cfg.asr, "language", ""),
            self.cfg.mt.source_lang,
        ):
            s = (v or "").strip().lower()
            if s and s not in ("auto", "自动", "autodetect"):
                return s
        return ""

    def _new_rows(self) -> RowAssembler:
        """按当前引擎的字幕策略造一个行装配器。

        火山/阿里走默认（云端断句、句首大写）；百度把 `cased` 关掉、
        兜底长度收紧——参数全在 `capabilities.SubtitlePolicy` 里，
        改百度不会动到另外两个。
        """
        pol = caps.subtitle_policy(self.cfg.asr.provider)
        lang = self._source_lang()
        return RowAssembler(
            pol.max_chars,
            pol.max_s,
            cased=pol.cased,
            cjk=lang.startswith(("zh", "yue", "ja", "ko")),
        )

    def _resolve_silence(self) -> None:
        """按语种定断句阈值。

        中文约 4 字/秒、词内无停顿，650ms 静音足够；
        英文词间、从句间常停 700–900ms，用 650ms 会把一句话切成好几段，
        而且切在云端识别器 final 之前，导致原文和译文都只剩半句。

        每次都从**原始中文基准**重算，不在上一轮的结果上再放大——
        否则英文跑过一次之后切回中文，阈值会一路棘轮上去再也降不回来。

        引擎自己会声明断句节奏（`capabilities.SubtitlePolicy`），而且**中英分开**：
        百度 280ms 是给英文快语速调的，中文必须回到 500——280 会在"我们讨论三"
        这种词中间切段，落句时最后一两个字还在云端路上，每段都断在词中间。
        """
        lang = self._source_lang()
        base = self._silence_cn_base
        # 粤语、日韩都按中文的节奏：音节短、词内不停、句间停顿 300–600ms。
        cjk = lang.startswith(("zh", "yue", "ja", "ko"))
        if not cjk and lang:
            base = self.cfg.vad.min_silence_ms_en
        self.cfg.vad.min_silence_ms = int(base)
        pol = caps.subtitle_policy(self.cfg.asr.provider)
        if cjk and pol.min_silence_ms_cjk:
            self.cfg.vad.min_silence_ms = int(pol.min_silence_ms_cjk)
        elif pol.min_silence_ms:
            self.cfg.vad.min_silence_ms = int(pol.min_silence_ms)

    def _build_mt(self) -> None:
        """构建翻译器；失败降级为不翻译。"""
        try:
            self._mt = build_translator(self.cfg)
        except Exception as e:
            self._emit(Event("error", text=f"{e}｜已降级为不翻译", meta={"scope": "mt"}))
            from .mt.base import PassthroughTranslator

            self._mt = PassthroughTranslator()
        self._provisional_on = self.cfg.mt.provider != "passthrough" and self._mt.name != "passthrough"
        # 翻译的 warmup 只是预建 TLS 连接（企业网关下要 2 秒），
        # 放后台跑——不然点"开始"要干等两秒才响应。
        if hasattr(self._mt, "warmup"):
            threading.Thread(target=self._safe_mt_warmup, name="mt-warm", daemon=True).start()

    def _safe_mt_warmup(self) -> None:
        try:
            self._mt.warmup()
        except Exception:
            pass

    def start(self, capture: bool = True) -> None:
        if self.running:
            return
        if self._asr is None:
            self.prepare()
        self._stop.clear()
        self.running = True
        # 重开时清掉上一轮的残留状态，否则会接着上一句继续断句
        self._seg = None
        # 行装配也要重置：上一场最后一句没标点时行还开着，
        # 不重置会把这一场的第一句接到上一场那行后面。
        self._rows = self._new_rows()
        self._delivered = ""
        self._delivered_phrases = []
        self._pol = caps.subtitle_policy(self.cfg.asr.provider)
        self._drain_deadline = 0.0
        self.dropped_frames = 0
        self.lag_ms_max = 0.0
        self._t_started = time.perf_counter()
        self._last_loud_t = 0.0
        self._silent_notified = False
        self._preroll.clear()
        if self._vad is not None:
            self._vad.reset()
        self._loop_t = threading.Thread(target=self._loop, name="engine", daemon=True)
        self._loop_t.start()
        self._mt_t = threading.Thread(target=self._mt_loop, name="mt", daemon=True)
        self._mt_t.start()
        if capture:
            self._cap = AudioCapture(self.cfg.audio, self._on_block, self._on_error)
            self._cap.start()
            self.device_name = self._cap.device_name
        self._emit(Event("status", text="started", meta={"device": self.device_name}))

    def stop(self) -> None:
        if not self.running:
            return
        self.running = False
        # 顺序很重要：先停生产者，再让消费者把队列里剩下的音频处理完。
        # 原来的顺序是 `_stop.set()` → 立刻退循环，采集线程最后补的那 0.5 秒静音
        # 和用户正在说的最后一句一起被丢掉：点了停止，最后一句永远等不到 final，
        # 屏幕上只有半条 partial，也没有译文。
        if self._cap:
            self._cap.stop()
            self._cap.join(timeout=2.0)
            stuck = self._cap.is_alive()
        else:
            stuck = False
        # 生产者已停：队列一空就收尾。只有设备卡死（join 超时）才给一点余量，
        # 否则每次停止都要白等一轮 deadline——那是把"稳"做成了"慢"。
        self._drain_deadline = time.perf_counter() + (1.0 if stuck else 0.0)
        if self._loop_t:
            self._loop_t.join(timeout=3.0)
        self._stop.set()
        try:
            self._mtq.put((0, "", False, time.perf_counter(), 0, 0), timeout=0.5)  # 唤醒翻译线程
        except queue.Full:
            pass
        if self._mt_t:
            self._mt_t.join(timeout=2.0)
        if hasattr(self._asr, "close"):
            try:
                self._asr.close()
            except Exception:
                pass
        # 关掉的识别器不能再复用（`_closed=True` 之后不会再重连）。
        # 置空让 `prepared` 变 False，下次 start 必定重新装配——
        # 不能指望所有调用方都记得先 invalidate()。
        self._asr = None
        try:
            self._usage.save(force=True)
        except Exception:
            pass
        self._emit(Event("status", text="stopped", meta={"summary": self._lat.summary()}))

    def invalidate(self) -> None:
        """配置变更后调用：丢掉已构建的供应商实例，下次 start 重新装配。"""
        self._asr = None
        self._mt = None

    def provider_name(self) -> str:
        """当前真正在跑的引擎名（降级后要反映降级目标，不是配置里那个）。"""
        return getattr(self._asr, "name", "") or self.cfg.asr.provider

    @property
    def usage(self) -> UsageTracker:
        return self._usage

    @property
    def prepared(self) -> bool:
        return self._asr is not None

    # ------------------------------------------------------------------ 外部输入
    def push(self, samples: np.ndarray) -> None:
        """供文件回放/测试直接灌音频，绕过采集线程。

        必须按 block_frames 切块：VAD 是按"每次 process = 一帧 block_ms"计时的，
        长度不齐的数组会让断句时序整体错位（最初这里就吃过这个亏）。
        """
        x = np.asarray(samples, dtype=np.float32).reshape(-1)
        n = self.cfg.audio.block_frames
        # 回放不是实时：12 秒的文件几毫秒就灌完了。时间戳必须按块推进，
        # 用墙钟会把 VAD 的开口/句尾时刻压成一团，`dur_s`、`落句_ms` 全失真。
        if not self._push_t:
            self._push_t = time.perf_counter()
        for i in range(0, x.size, n):
            self._push_seq += 1
            self._push_t += self.cfg.audio.block_ms / 1000.0
            frame = Frame(self._push_seq, self._push_t, x[i : i + n])
            try:
                self._q.put_nowait(frame)
            except queue.Full:
                self.dropped_frames += 1
                return

    # ------------------------------------------------------------------ 采集回调
    def _on_block(self, frame: Frame) -> None:
        try:
            self._q.put_nowait(frame)
        except queue.Full:
            # 丢可以，但要记账：原来这里 pass，掉帧只有 backlog 一个间接痕迹，
            # 事后谁也说不清"少的那几句"是识别不准还是根本没送进去。
            self.dropped_frames += 1

    def _on_error(self, e: Exception) -> None:
        self.error = f"{type(e).__name__}: {e}"
        self._emit(Event("error", text=self.error, meta={"scope": "capture"}))

    # ------------------------------------------------------------------ 主循环
    def _loop(self) -> None:
        last_status = 0.0
        last_sweep = 0.0
        while True:
            if self._asr_fatal and not self._asr_fallback_used:
                self._fallback_asr()
            try:
                frame = self._q.get(timeout=0.1)
            except queue.Empty:
                now = time.perf_counter()
                if self._drain_deadline and now >= self._drain_deadline:
                    # 停止中：队列已空（或等超时），把最后一句收掉再退
                    self._flush_on_stop(now)
                    break
                if self._stop.is_set():
                    break
                self._maybe_end_on_gap()
                # 句间静音期是结算指标的最佳时机：这时没有音频要处理
                self._sweep_awaiting(now)
                continue
            now = time.perf_counter()
            lag_ms = max(0.0, (now - frame.t) * 1000)
            self.lag_ms_max = max(self.lag_ms_max, lag_ms)
            backlog_ms = self._q.qsize() * self.cfg.audio.block_ms
            self._last_block_t = now
            try:
                self._process(frame, now, backlog_ms)
            except Exception as e:  # 单帧异常不能拖垮整条链路
                self._emit(Event("error", text=f"{type(e).__name__}: {e}", meta={"scope": "loop"}))

            if now - last_status > 1.0:
                last_status = now
                # 启动 10 秒还没听到过任何像样的声音：报一次，别让用户对着空窗口猜
                if (
                    not self._silent_notified
                    and not self._last_loud_t
                    and now - self._t_started > self._silent_hint_s
                ):
                    self._silent_notified = True
                    self._emit(
                        Event(
                            "status",
                            text="silent_capture",
                            meta={"source": self.cfg.audio.source, "device": self.device_name},
                        )
                    )
                if now - last_sweep > 2.0:
                    last_sweep = now
                    self._sweep_awaiting(now)
                self._emit(
                    Event(
                        "status",
                        text="running",
                        meta={
                            "backlog_ms": round(backlog_ms),
                            "decode_ms": round(getattr(self._asr, "last_decode_ms", 0.0), 1),
                            "device": self.device_name,
                            "block_ms": self.cfg.audio.block_ms,
                            "dropped_frames": self.dropped_frames,
                            "dropped_ms": round(
                                self.dropped_frames * self.cfg.audio.block_ms
                                + float(getattr(self._asr, "dropped_ms", 0.0))
                            ),
                            "lag_ms": round(lag_ms),
                            "lag_max_ms": round(self.lag_ms_max),
                        },
                    )
                )

    def _process(self, frame: Frame, wall: float, backlog_ms: float) -> None:
        # 段内一切时间戳都用**采集时刻**：主循环偶尔被占住时，
        # 用消费时刻会把句子起点整体推后，测出来的延迟跟着失真。
        now = frame.t
        res = self._vad.process(frame.pcm, now)
        if res.db > self.cfg.vad.floor_db + 6:
            self._last_loud_t = wall
        self._preroll.append(frame)

        if self._seg is None:
            if res.started:
                self._begin(res.onset_t, now)
                # 把开口前的缓冲补回去，避免吃掉首字
                for b in list(self._preroll):
                    self._feed(b.pcm, backlog_ms, b.t)
                self._preroll.clear()
            else:
                # 没在说话也别让云端干等着，见 _keepalive 的说明
                self._keepalive()
            return

        self._feed(frame.pcm, backlog_ms, now)
        if self._seg is None:
            return
        if res.ended:
            self._finalize(res.end_t, keep_vad=False)
        elif self._punct_end():
            # 句子在标点处收口：主动切段，让译文有机会定稿。
            # 走 `_roll` 而不是 `_finalize`：`_roll` 会立刻开新段并记住
            # 已交付的文本，下个 partial 才能把重复的前缀剥掉。
            self._roll(now)
        elif now - self._seg.t_onset > self.max_segment_s:
            # 中文硬切**等一个软停顿再切**：6 秒那一刀常落在词中间
            # （"嫉妒" → "极。/妒？"），等到 ≥200ms 的停顿，切点就在
            # 词/短语边界。最多多等 1.5 秒，等不到就照切。
            # 英文不等（`cut_grace_ms` 已经把最后一个词追回来了，
            # 而且词间有空格，劈开也能读）。
            if (
                self._rows.cjk
                and self._pol.cut_at_pause
                and not res.soft_break
                and (now - self._seg.t_onset) < self.max_segment_s + 1.5
            ):
                pass
            elif self._ready_to_cut(now):
                # 到点了也先别急着切：见 `_ready_to_cut`——最后一个词可能还在云端路上。
                # `cut=` 由引擎策略决定：无云端标点的引擎（百度/Azure/Google）
                # 这一刀就是句界，必须当场封行，否则会一路并成一千字一块。
                self._roll(now, cut=self._pol.cut_is_boundary)

    def _begin(self, onset_t: float, now: float) -> None:
        self._prewarm_mt()
        self._seg_id += 1
        self._cut_mark = -1
        self._seg = _Segment(id=self._seg_id, t_onset=onset_t, t_last_audio=now)
        self._timings[self._seg_id] = SegmentTiming(seg_id=self._seg_id, t_onset=onset_t)
        # 先告诉识别器"这句算第 N 段"，再 reset —— 顺序反了会把本段起点记到上一段
        if hasattr(self._asr, "set_segment"):
            self._asr.set_segment(self._seg_id)
        self._asr.reset()
        # 上一段落句时交付过的文本：云端可能还在同一个 utterance 里，
        # 它之后给的 partial 会带上这部分，必须剥掉
        if self._pending_strip:
            self._strip_from[self._seg_id] = self._pending_strip
            self._pending_strip = ""

    # ------------------------------------------------------------------ 识别降级
    def _on_asr_error(self, msg: str) -> None:
        # -3004/-3001 是整条链路级别的失败（无权限/鉴权错），不是单句问题
        if any(code in msg for code in ("-3004", "-3001", "permission", "No permission")):
            self._asr_fatal = True
        self._emit(Event("error", text=msg, meta={"scope": "asr"}))

    def _fallback_asr(self) -> None:
        """主识别不可用时自动切下一个。

        原版同时带 7 个识别供应商，任何一家挂了都不至于整块功能瘫痪。
        这里做最小可用版：实时识别无权限 → 本机模型 → 哑识别。

        只降级到「听得懂当前语言」的引擎：本机模型只有中英，日/韩落到它身上
        只会吐一堆乱码，那比不出字更难判断。
        """
        self._asr_fallback_used = True
        self._asr_fatal = False
        current = self.cfg.asr.provider
        lang = self._source_lang() or "zh"
        order = [p for p in ("sherpa_online", "null") if caps.supports(p, lang)]
        for provider in order:
            if provider == current:
                continue
            try:
                cfg2 = AppConfig.from_dict(self.cfg.to_dict())
                cfg2.asr.provider = provider
                new_asr = build_asr(cfg2, on_error=self._on_asr_error)
                if hasattr(new_asr, "warmup"):
                    new_asr.warmup()
            except Exception as e:
                self._emit(Event("error", text=f"降级到 {provider} 失败：{e}", meta={"scope": "asr"}))
                continue
            if hasattr(self._asr, "close"):
                try:
                    self._asr.close()
                except Exception:
                    pass
            self._asr = new_asr
            self._seg = None
            self._preroll.clear()
            if self._vad is not None:
                self._vad.reset()
            self.max_segment_s = float(
                getattr(self._asr, "preferred_max_segment_s", 0) or self.cfg.vad.max_segment_s
            )
            self._emit(
                Event(
                    "status",
                    text="asr_fallback",
                    meta={"from": current, "to": provider},
                )
            )
            return

    def _prewarm_mt(self) -> None:
        """开口瞬间就把翻译连接建好。

        企业网关/代理下，新建连接要 1.5–2.5s，而复用只要 0.4s。把建连放在说话开始的
        那一刻，等句子说完时连接已经热了——这 2 秒就藏在讲话过程里，用户感知不到。
        """
        if not hasattr(self._mt, "warmup"):
            return
        if time.perf_counter() - self._mt_warm_t < 45:
            return
        self._mt_warm_t = time.perf_counter()
        threading.Thread(target=self._mt.warmup, name="mt-warm", daemon=True).start()

    def _punct_end(self) -> bool:
        """识别结果刚说完一整句（末尾是句号）→ 立刻落句。

        **快速讲话的核心问题就在这里。** 本地 VAD 要等 1050ms 静音才判句尾，
        而快语速的英文句子之间往往只停 100–300ms，于是一段能拖到 `max_segment_s`
        （12–20 秒）。这段时间里 `partial` 一直在长，草稿译文就跟着一版一版地换，
        永远定不下来。

        模型吐出来的句号比静音可靠——它是在判断语义，不是判断音量。iTour 也是这么做的：
        末字符是标点才封句，否则沿用同一条结果继续累计（它的 `isOverlay`）。

        只看**本段新增的部分**：`_roll` 切开后新段的文本仍然带着上一段的全文，
        不剥掉的话每个 partial 都会命中"末尾是句号"，切成无数碎段。
        """
        seg = self._seg
        # 服务端自己报「这一句完了」的引擎（火山 definite）：这条信号比任何本地判据都准。
        # 它的 `enable_punc` 对**增量结果**也补句号（`It is a privilege.` 后面还有话），
        # 光看标点，32 秒能切出 32 段半句；有 definite 就先认 definite，
        # 标点留着当兜底和可读性（所以火山的 `punct_end` 仍然是开着的）。
        flag = getattr(self._asr, "take_sentence_flag", None)
        ready = bool(flag()) if flag is not None else False
        if seg is None or not seg.text.strip():
            return False
        if ready:
            return True
        # 片段式 final 的引擎（Google）：它给的句号是"这一小片稳定了"，
        # 不是"这句话说完了"。照它落句，32 秒能切出 63 段。
        if not self._pol.punct_end:
            return False
        # 整句下发的引擎（Qwen）还在逐字往外放：先别落句。
        # 落句会立刻把**全文**发出去，屏幕上的字一下子跳到底——缓释就白做了。
        # 等放完这一句（一般 0.5–1 秒）再落句，final 的文本就和屏幕上的一致，不跳。
        if self._pol.reveal_cps and seg.shown < len(seg.text):
            return False
        head = self._strip_from.get(seg.id, "")
        # 不能按字面切片：云端在停顿处插的句号会被下一包吃掉，
        # `startswith` 一旦不成立就会拿整段去判句号，切成无数碎段。
        tail = self._strip_head(head, seg.text)
        if len(tail.strip()) < PUNCT_MIN_CHARS:
            return False
        # **只认真句末**。云端在 VAD 停顿处补的句号（"…press." / "…have the."）
        # 也会让 ends_with_sentence 为真，按它落句就是把一句话从中间切成两段：
        # 上一段以 "press." 结尾，下一段从 "secretary." 开头——
        # 屏幕上每行都断在半句，每行首字母还是小写。
        return sentence_state(tail) == STRONG

    def _ready_to_cut(self, now: float) -> bool:
        """硬切之前等一拍：识别器的中间结果永远比音频晚 150–400ms。

        到 6 秒就切的话，最后那个词还没进 `seg.text`——它只能在下一段到达，
        于是**每一块的最后一个词都跑到下一块开头**（百度实测就是这个形状）。
        这里不改任何阈值的含义：只是把这一刀推迟到「文本又长了一点」
        （说明识别器已经追上刚才那批音频）或者宽限到期（云端卡住就照切不误）。

        `cut_grace_ms` 是每家的常数（百度 400 / Azure 300 / Google 250），
        写在 `capabilities.SubtitlePolicy` 里，各改各的，互不影响。
        """
        seg = self._seg
        if seg is None:
            return True
        grace = max(0, int(self._pol.cut_grace_ms)) / 1000.0
        if grace <= 0:
            return True
        if self._cut_mark < 0:
            self._cut_mark = len(seg.text)
            self._cut_at = now
            return False
        if len(seg.text) > self._cut_mark:
            return True
        return (now - self._cut_at) >= grace

    def _keepalive(self) -> None:
        """静音期间给云端送一小段静音，别让流被判定空转。

        **这是「说话期间一个字都不出、停止后才全部冒出来」的根因。**

        `_process()` 原来在"没有开口"时直接 return，一帧音频都不送。Google v2 在
        30 秒收不到客户端数据时会直接断流：日志实测 2026-10-31 23:18:33
        `Aborted: 409 Stream timed out after receiving no more client requests`。
        断流到重建的那几秒里 `accept()` 一直返回空，`_feed()` 的 `if not text: return`
        就把 partial 全部吞掉——屏幕不动，直到点停止触发 `_flush_on_stop()` 才一次性交出。
        百度也有同款空闲断开（-3101），一并兜住。

        只送 0.5 秒、15 秒一次：流保住了，静音也不会把账单撑起来。
        """
        now = time.perf_counter()
        if now - self._last_keepalive < 15.0:
            return
        self._last_keepalive = now
        try:
            silence = np.zeros(max(1, int(self.cfg.audio.samplerate * 0.5)), dtype=np.float32)
            self._asr.accept(silence)
        except Exception:
            pass

    def _feed(self, block: np.ndarray, backlog_ms: float, t: float) -> None:
        seg = self._seg
        if seg is None:
            return
        # 计费点就在这里：这块音频是真的发给云端了（静音段不会走到这里）
        self._usage.add(
            self.provider_name(), len(block) / max(1, self.cfg.audio.samplerate)
        )
        text = self._asr.accept(block)
        seg.t_last_audio = t
        if text:
            if len(text) < len(seg.text) and seg.text.startswith(text):
                # 识别器只回了半截（定稿部分被挪走、或内部重新分句）。
                # 字幕缩回去比多等半秒难看得多，先保留已经显示的长文本，
                # 落句时再用 final 纠正。真正改错的句子不会是「旧文本的前缀」，
                # 所以不会挡住识别纠正。
                text = seg.text
            seg.text = text
        if not seg.text:
            return
        if self._pol.reveal_cps and not seg.shown:
            # 新段的第一帧：屏幕上这一行已经长到哪儿了，游标就从哪儿开始。
            # 不这么做，累积型引擎换段后要空爬 0.7 秒才吐出第一个新字
            # （游标从 0 数到"已经显示的长度"，这段时间屏幕上什么都不动）。
            cur = self._rows.current
            if cur is not None and cur.full and seg.text.startswith(cur.full):
                seg.shown = len(cur.full)
                seg.last_shown = cur.full

        timing = self._timings.get(seg.id)
        now = time.perf_counter()
        # 整句下发时按字数缓释。**每帧都要推进**，不能等"文本变了"才动——
        # Qwen 是一整句一次到齐的，等文本变化的话第一帧就把整句刷上去。
        view = self._reveal(seg, seg.text, now)
        is_first = timing is not None and not timing.t_first_partial
        # 缓释引擎的刷新间隔压到 60ms：它本来就是"我们自己在控节奏"，
        # 120ms 一刷等于一次蹦四五个字，逐字的感觉就没了。
        gap = 0.06 if self._pol.reveal_cps else 0.12
        # 首字不节流：这一帧的延迟就是用户感知的"开口延迟"
        if view != seg.last_shown and (is_first or now - seg.last_emit_t >= gap):
            if is_first:
                timing.t_first_partial = now
            seg.last_emit_t = now
            seg.last_shown = view
            row_id, row_text = self._rows.preview(seg.id, view)
            self._emit(
                Event(
                    "partial",
                    row_id,
                    row_text,
                    meta={
                        "seg": seg.id,
                        "decode_ms": round(getattr(self._asr, "last_decode_ms", 0.0), 1),
                        "backlog_ms": round(backlog_ms),
                    },
                )
            )
        # 识别器自带流式译文时（TranslationRecognizer），原文和译文同步刷新，
        # 不需要额外调翻译接口——这是同传体验最好的一条路。
        if getattr(self._asr, "provides_translation", False) and hasattr(
            self._asr, "take_partial_translation"
        ):
            mt = self._asr.take_partial_translation()
            if mt and mt != seg.last_draft_mt:
                seg.last_draft_mt = mt
                self._note_draft(seg.id)
                self._emit(
                    Event("draft_translation", seg.id, mt, meta={"src": seg.text, "by": "asr"})
                )
        self._maybe_provisional(seg, now)

    def _reveal(self, seg: _Segment, text: str, now: float) -> str:
        """把「整句到齐」的原文按字数慢慢放出来（`SubtitlePolicy.reveal_cps`）。

        只改**显示**，不改 `seg.text`：落句、翻译、句界判断用的仍是全文。
        `reveal_cps=0` 的引擎（火山/阿里/百度/Azure/Google）直接原样返回，
        一个字都不受影响——这就是"改一个不影响另一个"。

        节奏：40 字/秒（中文正常语速的 8 倍、英文的 2 倍多）。
        之所以要快于语速，是因为文本本来就比声音晚到 1–2 秒——
        按真实语速放，字幕会永远落后；按 40 字/秒，一句话大约 1 秒铺完，
        屏幕上就是"一小段一小段往外冒"，而不是"隔两秒蹦一整句"。

        落后超过 24 字时额外加速（0.8 秒时间常数），
        保证不会"越拖越远、最后一次性跳完"。
        """
        rate = float(self._pol.reveal_cps or 0.0)
        if rate <= 0 or not text:
            return text
        if len(text) <= seg.shown:
            seg.shown = len(text)
            seg.shown_t = now
            return text
        # dt 要夹住：文本没变的那几秒不算"欠下的字数"，
        # 否则下一句一冒出来就按好几秒的量一口气刷完（等于没缓释）。
        dt = min(0.1, max(0.0, now - seg.shown_t)) if seg.shown_t else 0.0
        seg.shown_t = now
        backlog = len(text) - seg.shown
        # 小数余额：40 字/秒 ÷ 50 帧/秒 = 0.8 字/帧，不攒就永远只能"每帧一个字"（=50 字/秒）
        want = rate * dt + seg.reveal_carry
        step = int(want)
        seg.reveal_carry = want - step
        # 追赶：不管这句话多长，0.8 秒内铺完（文本本来就比声音晚 1–2 秒，
        # 缓释再慢就等于把延迟又加一遍）。
        step = max(step, int((backlog / 0.8) * dt))
        if not seg.shown and step < 1:
            step = 1            # 第一个字要立刻出来，不能等攒够
        if step < 1:
            return text[: seg.shown]
        n = min(len(text), seg.shown + step)
        # 别把英文单词劈成两半：往后补齐到词尾（中文没有空格，走不到这里）
        while 0 < n < len(text):
            if not (text[n - 1].isascii() and text[n].isascii()):
                break
            if not (text[n - 1].isalnum() and text[n].isalnum()):
                break
            n += 1
        seg.shown = n
        return text[:n]

    def _maybe_provisional(self, seg: _Segment, now: float) -> None:
        """边说边译的节流闸门。

        三个条件同时满足才发一次草稿翻译：够长、比上次明显变长、距上次够久。
        门槛太高会让短句整句说完都没出过译文（原来的 8 字/2 秒就是这个毛病）。
        """
        it = self.cfg.interim
        if not self._provisional_on or not it.enabled:
            return
        if now - seg.t_onset < it.after_s:
            return
        # 草稿翻的是**整行**的稳定前缀，不是这一段的：不然第二段开始
        # 屏幕上会先冒出一句只翻了后半截的译文，把前半句盖掉。
        row_id, row_text = self._rows.preview(seg.id, seg.text)
        stable = stable_prefix(row_text)
        if len(stable) < it.min_chars or len(stable) - seg.last_prov_len < it.grow_chars:
            return
        # 一口气说很长时（超过 120 字），草稿只翻最近一段：
        # 整段每 0.4s 重翻一次既费额度，又会让字幕块反复长高。
        if len(stable) > 120:
            stable = stable[-120:]
        if now - seg.last_prov_t < it.interval_s:
            return
        self._enqueue_draft(row_id, stable, now, seg_id=seg.id)
        seg.last_prov_t = now
        seg.last_prov_len = len(stable)

    def _note_draft(self, seg_id: int) -> None:
        """记下「译文第一次出现」的时刻，这是同传的真实体验指标。"""
        timing = self._timings.get(seg_id)
        if timing is not None and not timing.t_first_draft_mt:
            timing.t_first_draft_mt = time.perf_counter()

    def _finalize(self, end_t: float | None, keep_vad: bool, cut: bool = False) -> None:
        seg = self._seg
        if seg is None:
            return
        if hasattr(self._asr, "take_final"):
            self._finalize_async(seg, end_t, keep_vad, cut)
        else:
            self._finalize_sync(seg, end_t, keep_vad, cut)

    def _finalize_async(
        self, seg: _Segment, end_t: float | None, keep_vad: bool, cut: bool = False
    ) -> None:
        """落句：主循环里只取件，一秒都不等。

        识别器把每句的 final 按音频 offset 归好类，`take_final` 是纯非阻塞读。
        取到就直接发；取不到就拿最后一个 partial 顶着发（字幕不能空着等），
        这一句挂进待补队列，真 final 到了由 `_on_asr_final` 原地改写。

        顺带把"落句搬出主循环"的收益坐实：原来这里同步等 1.6 秒，
        期间整个主循环停止消费音频，队列越堆越多——"说得越久越卡"就出在这。
        """
        self._seg = None
        if not keep_vad:
            self._vad.reset()
        # 先取走「上一段交付过的文本」：取不到 final 走占位路径时也要清掉，
        # 否则这条记录会一直挂在字典里，下一条强制切段又叠一层
        self._strip_from.pop(seg.id, None)
        got = self._asr.take_final(seg.id)
        self._asr.reset()
        now = time.perf_counter()

        if got is not None:
            src, dst = got
            # 交付**云端给的全文**，不再在这里切前缀。
            # 行的归属已经由 RowAssembler 按文本判断（续写就还在同一行），
            # 这里再切一次反而会把"同一句话还在长"切成孤零零的碎片。
            raw = (src or seg.text).strip()
            # 不再 `cut_at_sentence`：累积型识别器下一包还会把这一句给全，
            # 在这里切掉没说完的半句，字幕会先缩回去再长出来（一闪一闪）。
            # 行本来就允许变长，没标点也只是"继续接"，不需要提前裁。
            text = raw
            if not _meaningful(text):
                self._timings.pop(seg.id, None)
                return
            pub = self._publish_final(seg, text, end_t, now, cut=cut)
            # 只给 _punct_end 用：下次判断"新长出来的那截有没有句号"
            self._pending_strip = raw
            if pub:
                row_id, full, _closed = pub
                if dst:
                    self._publish_translation(row_id, dst, by="asr", timing_id=seg.id)
                # 没有自带译文时，翻译由 `_publish_final_one` 按段入队
            # 长句在云端会被切成好几个 final。已经取到的可能只是第一片，
            # 后面还有碎片要过来——不登记的话它们会被当成"没人认领"直接丢掉，
            # 字幕就永远停在半句上。
            with self._fin_lock:
                self._awaiting[seg.id] = (seg, end_t or now, now)
            return

        # final 还没回来。先用最后一个 partial 顶上，绝不能等
        with self._fin_lock:
            self._awaiting[seg.id] = (seg, end_t or seg.t_last_audio or now, now)
        if _meaningful(seg.text):
            self._publish_final(seg, seg.text.strip(), end_t, now, placeholder=True)
            self._pending_strip = seg.text.strip()
        else:
            timing = self._timings.get(seg.id)
            if timing is not None:
                timing.t_speech_end = end_t or seg.t_last_audio or now

    def _finalize_sync(
        self, seg: _Segment, end_t: float | None, keep_vad: bool, cut: bool = False
    ) -> None:
        """同步落句：留给没有按句归属能力的识别器（百度、sherpa 等）。"""
        self._strip_from.pop(seg.id, None)
        raw = (self._asr.result() or seg.text).strip()
        text = raw
        now = time.perf_counter()
        self._seg = None
        self._asr.reset()
        if not keep_vad:
            self._vad.reset()

        timing = self._timings.get(seg.id)
        if not _meaningful(text):
            self._timings.pop(seg.id, None)
            return
        self._pending_strip = raw
        if timing is not None:
            timing.text = text
            timing.chars = len(text)
            timing.t_final = now
            timing.t_speech_end = end_t or seg.t_last_audio or now

        pub = self._publish_final(seg, text, end_t, now, cut=cut)
        if pub is None:
            return
        row_id, full, _closed = pub
        # 识别器自带译文（TranslationRecognizer，即原版的做法）时直接用，
        # 不再走翻译线程——否则会拿同一句话译两遍。
        if getattr(self._asr, "provides_translation", False):
            tr = ""
            if hasattr(self._asr, "take_translation"):
                tr = self._asr.take_translation() or ""
            if tr:
                self._publish_translation(row_id, tr, by="asr", timing_id=seg.id)
                self._settle(seg.id, tr)
        # 翻译由 `_publish_final_one` 按段入队

    def _on_asr_final(self, seg_id: int, src: str, dst: str) -> None:
        """识别器线程回调：这一句的真 final 到了，覆盖之前占位的那条字幕。

        注意这跑在 SDK 自己的线程上，不能碰 VAD / 主循环状态，只发事件。
        """
        with self._fin_lock:
            entry = self._awaiting.get(seg_id)
        if entry is None:
            return
        seg, end_t, _t = entry
        now = time.perf_counter()
        pub = None
        if src:
            pub = self._publish_final(seg, src.strip(), end_t, now)
        if dst and pub:
            self._publish_translation(pub[0], dst, by="asr", timing_id=seg_id)
        # 没有自带译文时，迟到改写触发的重新翻译由 `_publish_final_one` 按段入队
        # 不能在这里就摘掉：云端一句话可能切三片以上，摘早了后面的碎片又没人接。
        # 统一交给 _sweep_awaiting 按"最后一个碎片之后静默 8 秒"回收。
        with self._fin_lock:
            self._awaiting[seg_id] = (seg, end_t, now)

    def _publish_final(
        self,
        seg: _Segment,
        text: str,
        end_t: float | None,
        now: float,
        placeholder: bool = False,
        cut: bool = False,
    ) -> tuple[int, str, bool] | None:
        """落句。**中文走「按标点切行」，英文走原来的「行 = 连续句子流」。**

        中文这条是 iTour 的字幕逻辑：文本按行末标点（`。！？…、；：`，逗号不切）
        切成一段一段，**一段一行、一段一译，切出来就不再改**——观众看到的是
        "确定的字定下来，接着长下一个字"，句末/标点处切下一块交给翻译。

        为什么按标点而不是按句号：没有标点模型辅助时，服务端整句给标点，
        严格按句号切就是 60 字一块（辩论里的长句）；按标点切能拆成三四个短块。

        **英文不走这条路**（`_rows.cjk` 挡着）：英文标点会被云端改写
        （`... getting.` → `... getting to.`），跟着切是满屏碎块。
        英中那条线保持原样，互不影响。
        """
        if placeholder:
            return self._publish_final_one(seg, text, end_t, now, True, cut, seg.id)
        if self._rows.cjk and self._pol.phrase_mode:
            return self._publish_final_phrases(seg, text, end_t, now, cut)
        return self._publish_final_one(seg, text, end_t, now, False, cut, seg.id)

    def _new_seg_id(self) -> int:
        """切行时给后面几段一个新段号（一段一行，界面对得上）。"""
        self._seg_id += 1
        return self._seg_id

    def _diff_text(self, text: str) -> str:
        """`_diff_text_now` 的入口，顺带喂一次只读探针。

        **受控剥离打开时**（`dedupe.STRIP` + 仅阿里），用锚点判据的切点顶替旧水位；
        判据抛异常就退回旧逻辑——剥离绝不能因为自己出错而吞掉一整个识别结果。
        """
        base = self._diff_text_now(text)
        self._shadow_diff(text, base)          # 探针只记录"旧判据会怎么做"
        if not self._dedupe_strip:
            return base
        try:
            from . import dedupe as _dd

            p = _dd.plan(self._delivered_phrases, text)
        except Exception:
            return base
        return text[p.cut :] if p.cut is not None else base

    def _diff_text_now(self, text: str) -> str:
        """剥出这一版新交付的增量。**硬剥**，不吃标点。

        累积型识别器（火山/阿里）的 `take_final` 返回跨句全文，
        增量就是"已交付之后的那截"；增量型（百度/Azure）给的本身就是增量，
        `startswith` 不成立就原样返回。这里不走 `strip_head`——它会把
        前导标点当噪音剥掉，"，后半句" 的逗号就丢了。
        """
        if not self._delivered:
            return text
        if text.startswith(self._delivered):
            return text[len(self._delivered) :]
        return strip_head(self._delivered, text) or text

    def _shadow_diff(self, text: str, out: str) -> None:
        """阶段 2 只读探针：记录「如果换用锚点水位，本会剥到哪」。

        **不参与任何返回值**，并且**任何异常都在这里吃掉**——探针自己出错
        绝不能冒到管线线程上（第一次采集就是因为字段名撞了 `bench.note(kind=)`
        抛 TypeError，把整条落句线程打死，120 秒一条 final 都没有）。
        """
        if self._dedupe_shadow is None:
            return
        try:
            self._dedupe_shadow.observe(self._delivered_phrases, text, out)
        except Exception:
            self._dedupe_shadow = None      # 出错就自弃，别每句都抛一次

    def _publish_final_phrases(
        self, seg: _Segment, text: str, end_t: float | None, now: float, cut: bool
    ) -> tuple[int, str, bool] | None:
        """按行末标点切行：一段一行、一段一译。

        稳定段（末尾是行末标点）当场封行；尾巴（还没遇到标点）不封，
        留给下一版续写。每段自己一个段号，界面一段一块。
        """
        inc = self._diff_text(text)
        if not inc:
            return None
        parts = phrase_breaks(inc)
        if not parts:
            self._delivered = text
            return None
        pub = None
        for i, p in enumerate(parts):
            stable = bool(p) and p[-1] in PHRASE_BREAK
            sid = seg.id if i == 0 else self._new_seg_id()
            got = self._publish_final_one(
                seg, p, end_t, now, False, cut or stable, sid
            )
            if got:
                pub = got
                if p.strip():
                    self._delivered_phrases.append(p.strip())
        # 只留最近几条：水位锚点永远只用最后一条，留多了纯占内存
        if len(self._delivered_phrases) > 40:
            del self._delivered_phrases[:-40]
        self._delivered = text
        return pub

    def _publish_final_one(
        self,
        seg: _Segment,
        text: str,
        end_t: float | None,
        now: float,
        placeholder: bool,
        cut: bool,
        seg_id: int,
    ) -> tuple[int, str, bool] | None:
        # `cut=True` 时这一刀是本地硬切/切行的稳定段，必须当场封行
        #（见 commit 的说明）。
        row_id, full, closed = self._rows.commit(seg_id, text, cut=cut)
        # 同文不重发：UI 收到同一行的 final 会原地改写，
        # 频繁重发会让字幕块反复重排。版本号一并带出去，
        # 下游拿它丢弃乱序，不用再猜"这条比上一条新吗"。
        line = self._book.get(row_id)
        if not line.apply_source(full, placeholder=placeholder):
            return None
        text = full
        timing = self._timings.get(seg.id)
        if timing is not None:
            timing.text = text
            timing.chars = len(text)
            if not timing.t_final:
                # 时间戳只记第一次落句：这才是"话说完 → 字幕出现"的真实延迟
                timing.t_final = now
                timing.t_speech_end = end_t or seg.t_last_audio or now
            if not placeholder:
                timing.t_final_exact = now
        meta = {
            "dur_s": round(max(0.0, (end_t or now) - seg.t_onset), 2),
            "finalize_ms": round(max(0.0, now - (end_t or now)) * 1000, 1),
            "rev": line.rev,
            "seq": line.seq,
            "seg": seg_id,
            "closed": closed,
        }
        if placeholder:
            meta["placeholder"] = True
        # 帧时钟时间戳走旁路：基准脚本用「音频位置 0 的单调时间」把它换成音频位置，
        # 从而得到本行的开口/句尾。**不用 `dur_s`/`finalize_ms` 反推**——那两个字段
        # 一个取整、一个本身就在混算时钟，拿来当基准等于循环论证。
        # 键必须是 `row_id`（行号），不是 `seg_id`：一行可能由多段拼成，
        # 事件流里的 `seg_id` 字段装的也是行号，两边要对得上。
        bench.note("seg_clock", row=row_id, t_onset=seg.t_onset, t_end=end_t)
        self._emit(Event("final", row_id, text, meta=meta))
        # 一段一译：每行自己的译文贴自己的块。自带译文的引擎
        # （Azure/Qwen 一体）不走翻译线程，否则同一句会译两遍。
        if not placeholder and not getattr(self._asr, "provides_translation", False):
            self._enqueue_mt(row_id, full, line.rev, seg_id)
        return row_id, full, closed

    def _publish_translation(
        self,
        row_id: int,
        text: str,
        src_rev: int | None = None,
        *,
        draft: bool = False,
        by: str = "mt",
        timing_id: int | None = None,
    ) -> bool:
        """发一条译文。是否受理由 `Line` 判断（新旧、草稿/终稿、封口）。

        `row_id` 是**行**号（一行可能由多个 VAD 段拼成），`timing_id` 是段号，
        只用来记延迟指标。
        """
        if not self._translate:
            return False
        line = self._book.get(row_id)
        rev = line.rev if src_rev is None else src_rev
        if not line.apply_translation(text, rev, draft=draft):
            return False
        if draft:
            # 译文第一次出现 = 同传的真实体验指标，记在它被受理的那一刻
            self._note_draft(timing_id if timing_id is not None else row_id)
        timing = self._timings.get(timing_id if timing_id is not None else row_id)
        if timing is not None and not draft:
            timing.translation = text
            timing.t_translation = time.perf_counter()
        self._emit(
            Event(
                "draft_translation" if draft else "translation",
                row_id,
                text,
                meta={"by": by, "rev": rev, "seq": line.seq, "seg": timing_id},
            )
        )
        return True

    def _settle(self, seg_id: int, translation: str) -> None:
        """结算这一句的延迟指标。"""
        timing = self._timings.pop(seg_id, None)
        if timing is None:
            return
        timing.translation = translation
        timing.t_translation = time.perf_counter()
        stats = self._lat.record(timing)
        self._emit(Event("metric", seg_id, "", meta=stats))

    def _sweep_awaiting(self, now: float) -> None:
        """回收待补队列，并在这句话「不再变」之后才结算指标。

        云端把一句话切成好几个 final 时，首片到达后 0.5–1 秒还会再来碎片。
        如果首片就记指标，量出来的是"半句可见"，跟用户看到的不是一回事。
        所以等最后一块静默 1.5 秒再记账。

        同一时刻顺手**封口**：这行以后不会再被云端续写了。
        iTour 的 `655 Partial=false` 是同一件事，但它由标点推导；我们由
        "静默 1.5 秒"决定，并且显式发一条 `sealed` 事件——导播、导出、历史
        都靠它判断"这一行可以落库了"，不用再各自猜。
        """
        alive: set[int] = set()
        with self._fin_lock:
            alive = set(self._awaiting)
            settled = [k for k, v in self._awaiting.items() if now - v[2] >= 1.5]
            for k in settled:
                self._awaiting.pop(k, None)
        for k in settled:
            self._seal(k)
            self._record_metric(k)

        # 云端漏发 final 的兜底：8 秒还挂着就强收，别让内存一直长
        with self._fin_lock:
            stale = [k for k, v in self._awaiting.items() if now - v[2] > 8.0]
            for k in stale:
                self._awaiting.pop(k, None)
        for k in stale:
            self._seal(k)
            self._record_metric(k)

        for k in self._book.prune(alive):
            self._timings.pop(k, None)

    def _seal(self, seg_id: int) -> None:
        """给一行封口并发事件（重复封口不重发）。

        传进来的是段号，行号从 RowAssembler 查；查不到（例如占位段）就退回段号。

        **半句行不锁行装配**：这里封的是"译文不再改草稿"，不是"这句话说完了"。
        说话人中途停 1.5 秒（想词、换气）时行还是半句，这时 `_rows.close()` 会把
        RowAssembler 的当前行标记成已收口，下一段只能另起一行——于是
        "…the White House press." 和 "secretary." 变成两行。
        """
        row_id = self._rows.row_of(seg_id) or seg_id
        cur = self._rows.current
        if cur is not None and cur.id == row_id and sentence_state(cur.full) == STRONG:
            self._rows.close()
        line = self._book.get(row_id)
        if not line.seal():
            return
        self._emit(
            Event(
                "sealed",
                row_id,
                line.source,
                meta={
                    "rev": line.rev,
                    "seq": line.seq,
                    "translated": bool(line.translation),
                    "draft": line.draft,
                },
            )
        )

    def _record_metric(self, seg_id: int) -> None:
        timing = self._timings.pop(seg_id, None)
        if timing is None or not timing.text or not timing.t_speech_end:
            return
        stats = self._lat.record(timing)
        self._emit(Event("metric", seg_id, "", meta=stats))

    def _enqueue_mt(
        self, row_id: int, text: str, rev: int | None = None, seg_id: int | None = None
    ) -> None:
        """识别器没给译文时退回翻译线程。passthrough 会原样返回，别入队。"""
        if self._mt is None:
            return
        if getattr(self._mt, "name", "") == "passthrough":
            # 没有译文就是没有，不要伪造一个 t_translation 让"可见_ms"好看
            self._record_metric(seg_id)
            return
        if rev is None:
            rev = self._book.get(row_id).rev
        # 翻译按字符计费（百度翻译就是这么算的），入队时记一笔
        self._usage.add_chars(getattr(self._mt, "name", self.cfg.mt.provider), len(text))
        # 定稿**必须**进队：以前这里是 `if not full`，队列被草稿塞满时定稿直接丢，
        # 表现就是"前面几句有译文、后面一直不出现"——丢了这条这句就永远没有译文。
        # 满了先挤掉一条草稿：草稿丢了只是慢一拍，定稿丢了是整句消失。
        item = (row_id, text, False, time.perf_counter(), rev, seg_id or row_id)
        if not self._put_mt(item):
            # 队列满了。先挤草稿；一条草稿都没有（全是定稿，说明翻译已经严重滞后）
            # 就丢掉最旧的一条——那句大概率早该出而没出，留着只会把后面全堵死。
            # 注意这里必须只在**没放进去**时补放：原来少了个 else，
            # 成功入队后还会再 put 一次，同一句翻译被排两遍，队列一半是重复的。
            if not self._drop_one_draft():
                try:
                    self._mtq.get_nowait()
                except queue.Empty:
                    return
            if not self._put_mt(item):
                return
        # 同一行更早的定稿已经过时：这一行在一句里被切了好几段，
        # 每段都排一条翻译，队列被同一句话自己塞满，最新那句反而最后才轮到。
        self._prune_obsolete_mt(row_id, text)

    def _prune_obsolete_mt(self, row_id: int, text: str) -> int:
        """丢掉同一行里被更完整版本取代的定稿任务。返回丢掉几条。"""
        with self._mtq.mutex:
            keep, dropped = [], 0
            for it in self._mtq.queue:
                if it[0] == row_id and not it[2] and extends(it[1], text):
                    dropped += 1
                    continue
                keep.append(it)
            if dropped:
                self._mtq.queue.clear()
                self._mtq.queue.extend(keep)
                self._mtq.not_full.notify_all()
        return dropped

    def _put_mt(self, item: tuple[int, str, bool, float, int, int]) -> bool:
        try:
            self._mtq.put_nowait(item)
            return True
        except queue.Full:
            return False

    def _drop_one_draft(self, seg_id: int | None = None) -> bool:
        """丢掉队列里的一条草稿（优先同段）。返回是否真的丢掉了。

        直接操作 Queue 内部的 deque 要自己 notify `not_full`，
        否则 put 端会一直以为队列还是满的。
        """
        with self._mtq.mutex:
            for i, it in enumerate(self._mtq.queue):
                if it[2] and (seg_id is None or it[0] == seg_id):
                    del self._mtq.queue[i]
                    self._mtq.not_full.notify()
                    return True
        return False

    def _enqueue_draft(
        self, row_id: int, text: str, now: float, rev: int | None = None, seg_id: int | None = None
    ) -> None:
        """草稿不排队：同一段只留最新的一个。

        翻译接口慢（百度 0.5–2 秒/次）时，草稿按 0.45 秒的节奏入队会把 12 格队列
        塞满，后面的草稿全被丢掉，用户看到的是"整句说完才蹦出译文"。
        这里改成覆盖式：先清掉同段的旧草稿，再放新的——译文本就是"越新越有用"。
        """
        if rev is None:
            rev = self._book.get(row_id).rev
        self._drop_one_draft(row_id)
        self._put_mt((row_id, text, True, now, rev, seg_id or row_id))

    def _roll(self, now: float, cut: bool = False) -> None:
        """超长不落句：强制切一刀，保持字幕持续流动。

        切段之后要记住「上一段已经交付的文本」。云端的一个 utterance 往往比
        `max_segment_s` 长得多，切段并不会让它也断句——它之后给的 final 是
        **整个 utterance 的全文**，不是新段的增量。不剥掉已交付的部分，
        新段就会从这句话的开头重来一遍：实测一段 90 秒的英文讲话里，
        seg 18/21/23/24 全都以 "It is a privilege to cover this White House" 开头，
        字幕看上去就是同一句话反复出现。

        `cut=True` 表示这次是**时长到了**的硬切（不是标点收口）：
        对没有云端标点的引擎，这一刀就是句界，行要当场封口。
        """
        self._cut_mark = -1
        self._finalize(now, keep_vad=True, cut=cut)
        if self._vad.in_speech:
            self._begin(now, now)

    def _strip_repeat(self, seg_id: int, text: str) -> str:
        """去掉云端 final 里「上一段已经交付过」的前缀（只对强制切段生效）。

        只在前一段是被 `_roll` 切开时才启用：那种场景下云端一定还在同一个
        utterance 里，重复是必然的。正常换句时不碰，避免把用户真的重复说的话
        （"对对对"、"再说一遍"）当成残留删掉。
        """
        head = self._strip_from.pop(seg_id, "")
        return self._strip_head(head, text)

    @staticmethod
    def _strip_head(head: str, text: str) -> str:
        """剥掉上一段已交付的前缀（实现在 subtitle.strip_head，这里保留旧入口）。"""
        return strip_head(head, text)

    def _maybe_end_on_gap(self) -> None:
        """音频流断了（设备停、文件灌完）时的兜底落句。

        阈值必须大于 VAD 的静音阈值，否则会抢在 VAD 前面把句子切了——
        实测英文 1050ms 阈值配原来硬编码的 1.2s 只差 150ms，太紧。

        这里也补一段尾部静音：文件回放到最后一句时，云端往往还差最后一片
        没处理完，不等就会漏掉最后一句（Google 走同步 `result()` 时就是这么丢的）。
        只有"根本没有音频再来了"才走到这里，所以补静音不会打乱后面的话。
        """
        seg = self._seg
        if seg is None:
            return
        limit = max(1.2, self.cfg.vad.min_silence_ms / 1000 * 1.3)
        if time.perf_counter() - seg.t_last_audio > limit:
            self._tail_grace(seg)
            self._finalize(seg.t_last_audio, keep_vad=False)

    def _flush_on_stop(self, now: float) -> None:
        """停止前把「正在说的这一句」按已有音频落句。

        不能等 VAD 的 `ended`：用户说完立刻点停止时，静音还不够 650ms，
        等不到句尾判定。这里直接用最后一帧音频的时刻当句尾，
        让这句话走完整的落句 + 翻译链路——少一句，用户是看得见的。
        """
        seg = self._seg
        if seg is None:
            return
        self._tail_grace(seg)
        self._finalize(seg.t_last_audio or now, keep_vad=False)
        # 停止时最后一行大概没有句末标点，不主动收口它就永远不封口：
        # 这一行既不会进导出/历史，也不会触发 sealed。
        row = self._rows.current
        if row is not None and not row.closed:
            self._rows.close()
            self._seal(row.seg_id)

    def _tail_grace(self, seg: _Segment) -> None:
        """停止时补一段静音，把最后一句从云端「逼」出来。

        **最后几个词老是丢，就是因为停止太干脆。** 各家判句末靠的都是尾部静音：
        百度要 FIN_TEXT（连续讲话时它根本不发）、阿里要 `SentenceEnd`、
        Google 要服务端把最后一个音频片处理完、Azure 要 endpointing。
        点下停止就立刻 `take_final`，等于在它们还没判完的时候抢答案——
        屏幕上停在倒数第三四个字上。

        这里只做一件事：往 `accept()` 里再喂 0.2 秒一包的静音，
        等文本不再变长（0.3 秒没有新字就提前收工），最多等 `ms`（默认 `tail_grace_ms`）。
        **不动 VAD、不算采集量**（`_usage.add` 只在 `_feed` 里记），
        所以它不会把指标做脏，也不会额外切段。

        **只在停止时用，不要搬到每段落句上**（试过，已回退）：每段再喂 0.7 秒
        静音，等于往流里塞进几秒假静音，百度判完 FIN 后从头累积，
        下一段开头那几个字（"第一是""第二是"）会被它当上一句的尾巴丢掉。
        中文句界靠 `min_silence_ms_cjk=500` 落在句末，比补静音干净。
        """
        ms = int(getattr(self._pol, "tail_grace_ms", 0) or 0)
        if ms <= 0 or self._asr is None:
            return
        block = np.zeros(max(1, int(self.cfg.audio.samplerate * 0.2)), dtype=np.float32)
        deadline = time.perf_counter() + ms / 1000.0
        last_len = len(seg.text or "")
        last_grow = time.perf_counter()
        while time.perf_counter() < deadline:
            try:
                text = self._asr.accept(block)
            except Exception:
                break
            if text and len(text) > last_len:
                seg.text = text
                last_len = len(text)
                last_grow = time.perf_counter()
            elif time.perf_counter() - last_grow >= 0.3:
                break       # 已经 0.3 秒没有新字：云端判完了，别再空等
            time.sleep(0.05)

    # ------------------------------------------------------------------ 翻译线程
    def _mt_loop(self) -> None:
        while True:
            try:
                row_id, text, provisional, t_enq, rev, seg_id = self._mtq.get(timeout=0.1)
            except queue.Empty:
                # 停止时不能把已排队的最后一句译文扔掉：队列空了才退
                if self._stop.is_set():
                    break
                continue
            if not text:
                continue
            if provisional and (
                self._seg is None or self._rows.row_of(self._seg.id) != row_id
            ):
                continue  # 这一行已经收口，临时译文没有意义
            if provisional and self._has_final_job(row_id):
                continue
            # 排队太久才轮到的草稿已经跟不上原文，丢掉比显示更诚实
            if provisional and time.perf_counter() - t_enq > self.cfg.interim.stale_s:
                continue
            # 旁路记"排队多久 / 调用多久"：**只写观测日志，不碰 Event.meta**。
            # 外部只能看到 final → translation 的混合值，拆不开就只能猜瓶颈。
            t_deq = time.perf_counter()
            try:
                out = self._mt.translate(text, list(self._context))
            except TranslationError as e:
                self._note_mt(row_id, seg_id, rev, provisional, t_enq, t_deq, False)
                self._emit(Event("error", seg_id, str(e), meta={"scope": "mt"}))
                continue
            except Exception as e:
                self._note_mt(row_id, seg_id, rev, provisional, t_enq, t_deq, False)
                self._emit(Event("error", seg_id, f"{type(e).__name__}: {e}", meta={"scope": "mt"}))
                continue
            self._note_mt(row_id, seg_id, rev, provisional, t_enq, t_deq, bool(out), len(out or ""))
            if not out:
                continue

            # 该不该显示由 Line 决定：草稿不能盖终稿、旧版本不能盖新版本、
            # 封口之后不再接受草稿。这里只管发。
            if not self._publish_translation(
                row_id, out, rev, draft=provisional, timing_id=seg_id
            ):
                continue
            if provisional:
                continue

            self._context.append((text, out))
            self._settle(seg_id, out)

    def _note_mt(
        self,
        row_id: int,
        seg_id: int,
        rev: int,
        draft: bool,
        t_enq: float,
        t_deq: float,
        ok: bool,
        out_len: int = 0,
    ) -> None:
        """旁路记录一条翻译作业：排队多久、调用多久、成没成。

        **不改进程内事件契约**——`translation` 事件的 `meta` 一个键都不加，
        UI 与现有测试看到的仍是原来那一份。`bench` 关闭时这里是一次 `if` 返回。
        """
        bench.note(
            "mt",
            row=row_id,
            seg=seg_id,
            rev=rev,
            draft=bool(draft),
            wait_ms=round((t_deq - t_enq) * 1000, 1),
            call_ms=round((time.perf_counter() - t_deq) * 1000, 1),
            ok=bool(ok),
            out_len=out_len,
        )

    def _has_final_job(self, row_id: int) -> bool:
        with self._mtq.mutex:
            return any(i[0] == row_id and not i[2] for i in self._mtq.queue)

    # ------------------------------------------------------------------ 事件
    def _emit(self, ev: Event) -> None:
        # 错误必须留痕：无窗口启动时这些提示只在上飘一下就没了，事后没法查。
        # 写进 logs/app.log（stdout 已被 _ensure_streams 重定向）。
        if ev.kind == "error":
            try:
                scope = ev.meta.get("scope", "") or "app"
                print(f"[{time.strftime('%H:%M:%S')}] {scope}: {ev.text}", flush=True)
            except Exception:
                pass
        try:
            self._on_event(ev)
        except Exception:
            pass
