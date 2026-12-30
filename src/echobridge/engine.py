"""同传引擎：采音 → 断句 → 流式识别 → 断句提交 → 翻译 → 字幕事件。

三条线程，各管一段，互不阻塞：
    capture   只负责把设备音频读成 20ms 帧（不能被任何计算拖住）
    loop      VAD + 增量识别，CPU 密集，单线程串行，保证时序可解释
    mt        网络翻译，慢且不可控，必须隔离；临时译文可被后来的定稿覆盖

一个刻意的设计：字幕先出原文，译文随后覆盖。原文进到眼睛的成本只有 ASR 的延迟，
译文再慢也不会让屏幕空着——这是同传"跟得上"的关键观感。
"""

from __future__ import annotations

import inspect
import queue
import re
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace

import numpy as np

from . import bench
from .mt import interpreting as ip
from . import capabilities as caps
from .asr.aliyun_nls import AliyunNlsAsr, FinalAudio
from .asr.factory import build_asr
from .audio.capture import AudioCapture
from .audio.frame import Frame
from .audio.vad import build_vad
from .config import AppConfig, LOG_DIR
from .usage import UsageTracker
from .events import Event, SegmentTiming
from .metrics import LatencyLog, MtAudit
from .mt.base import TranslationError
from .mt.context import ContextScope, ContextSnapshot, ContextWindow
from .mt.factory import build_translator
from .mt.fast_interpreting import punct_equivalent
from .mt.glossary import Glossary, GlossaryError, InjectionPlan, TermHint, plan_injection
from .mt import numbers as spoken_numbers
from .term_watch import TermWatcher, watch_enabled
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
    chain_text,
    cumulative_text,
    caption_unit_sentences,
    live_caption_units,
    single_caption_sentence,
    is_prefix_version,
    open_tail,
    phrase_breaks,
    is_meaningful as _meaningful,
    punct_end_index,
    same_phrase,
    sentence_state,
    stable_prefix,
    tail_word,
    extends,
    strip_head,
)

# 句界规则与文本工具统一放在 subtitle.py（纯逻辑、可单测）。
# 这里保留同名符号，历史调用点与测试不受影响。

#: 入站缓冲容量（P4-07-B）。**含** feeder 已取出、尚未 put 成功的那 1 条。
#: 满了就在入口显式失败；这是瞬时未结上限 16 + `_mtq` 12 + 在译 1 = 29 的前半段。
MT_INBOX_CAP = 16
#: 草稿一次最多送这么多字。超过就在**句末**截断（不是硬截），
#: 否则界面按句对齐会把半句译文贴到错块上。
PROVISIONAL_MAX_CHARS = 600
#: 直通草稿上限与 `LlmTranslator.max_tokens = 1200` 对齐：超长无停顿段不再因截回
#: 同一前缀而永久停译（见 `_maybe_provisional`）。
DIRECT_PROVISIONAL_MAX_CHARS = 1200
#: 旁路 Hybrid VAD（只读本地静音，不截断上行）的冷却与长段催促阈值（秒）。
HYBRID_VAD_COOLDOWN_S = 1.8
HYBRID_VAD_LONG_AGE_S = 2.5
HYBRID_VAD_PAUSE_FORCE_S = 4.5

# 两条通道共用腾讯账号。按各自的最早发送时间限速，历史补译不会抢占当前句的额度。
# 任意 60 秒内，本引擎最多发 37 条当前句和 20 条历史终译。
LIVE_CAPTION_INTERVAL_S = 1.65
LIVE_CAPTION_HISTORY_INTERVAL_S = 3.0
LIVE_CAPTION_READ_TIMEOUT_S = 3.5
_EN_COMPOUND_PREFIXES = {"anti", "co", "ex", "non", "post", "pre", "pro", "re"}


@dataclass
class _Segment:
    id: int
    t_onset: float
    t_last_audio: float
    text: str = ""
    last_emit_t: float = 0.0
    last_prov_t: float = 0.0
    last_prov_len: int = 0
    last_prov_text: str = ""   # 上一次真正送翻的草稿原文（截断后），内容没变就不重复调
    last_draft_mt: str = ""   # 上次推送的草稿译文，避免同一句重复刷屏
    quiet_since: float | None = None
    # Gemini 可能把连续中文切在词中。只保留本段内已经取走的真实定稿。
    joined_zh: str = ""
    join_until: float = 0.0
    join_activity: bool | None = None
    peak_db: float = -120.0
    soft_pause_ms: int = 0
    pause_peak_db: float = -120.0
    #: 逐字上屏游标（`SubtitlePolicy.reveal_cps`）。服务端整句下发时，
    #: `text` 一下子到齐，这里只决定**屏幕**先显示到第几个字。
    shown: int = 0
    shown_t: float = 0.0
    reveal_carry: float = 0.0   # 逐字上屏的小数余额（速度慢于"每帧一个字"时要攒够再放）
    last_shown: str = ""      # 上一次真正发出去的那段文本
    aliyun_delivered: tuple[str, FinalAudio] | None = None
    aliyun_tail_ids: list[int] = field(default_factory=list)
    onset_known: bool = True
    t_audio_frame: float = 0.0


@dataclass(frozen=True)
class _LiveCaption:
    row: int
    seg: int
    rev: int
    index: int
    source: str
    full: str
    final: bool
    queued_at: float
    previous: tuple[int, str] | None = None


def glossary_bench_fields(
    plan: InjectionPlan,
    *,
    row: int,
    seg: int,
    provider: str,
    context_sent: int,
    prepare_ms: float,
) -> dict:
    """术语注入的观测字段：**默认不落原词/译法明文**。

    `bench.ALLOW_TEXT=False` 时只写数量、原因码和指纹；只有显式允许文本时才写
    `terms` 与冲突详情。订阅者收到的是同一份 record，所以脱敏必须在构造字段时完成，
    不能指望落盘层再过滤。
    """
    fields = {
        "row": row,
        "seg": seg,
        "provider": provider,
        "reason": plan.reason,
        "selected": plan.selected,
        "sent": plan.sent,
        "truncated": plan.truncated,
        "truncated_mandatory": plan.truncated_mandatory,
        "context_sent": int(context_sent),
        "prepare_ms": round(prepare_ms, 1),
    }
    if plan.conflict:
        fields["conflict_code"] = "glossary_conflict"
        fields["conflict_digest"] = bench.digest(plan.conflict)
    if bench.ALLOW_TEXT:
        fields["terms"] = [h.prompt_line() for h in plan.hints]
        if plan.conflict:
            fields["conflict"] = plan.conflict
    else:
        fields["terms_digest"] = [
            bench.digest(f"{h.source}\x1f{h.target}\x1f{'|'.join(h.matched)}")
            for h in plan.hints
        ]
    return fields


@dataclass(frozen=True)
class _StopCtx:
    """一次停止认领下来的**本场**对象。

    收尾全程只用这份快照，不再读 `self._run_no` / `self._asr` / `self._mt_t`：
    那些字段在停止过程中可能已经被新一场改写，按“届时的当前值”收尾就会去关
    新场的识别器、并把旧场的 stopped 标成新场的 run。
    """

    run: int
    asr: object
    mt: object
    cap: object
    loop_t: object
    mt_t: object
    feeder_t: object = None
    fast_mt: object = None
    host_deadline: float | None = None


class Engine:
    def __init__(self, cfg: AppConfig, on_event, *, clock=None) -> None:
        self.cfg = cfg
        self._on_event = on_event
        self.audio_observer = None
        # 计时可注入：单测用可控时钟核对分段归属，生产默认 perf_counter。
        self._clock = clock or time.perf_counter
        self._q: queue.Queue[Frame] = queue.Queue(maxsize=600)
        # 队列元素带上入队时刻：接口慢时草稿会过期，过期就别再显示（会误导）
        self._mtq: queue.Queue[tuple[int, str, bool, float, int, int]] = queue.Queue(maxsize=12)
        #: 被 `_prune_obsolete_mt` 实际移除的旧定稿：row/rev/by_rev。
        #: 只给探针/诊断读，不改进程内事件契约；正常取代不是失败。
        self._mt_superseded: list[dict] = []
        #: 关闭会话入队入口的闸门：stop 时先 close ASR（允许它刷尾），
        #: 再关闸；闸后到达的旧回调直接隔离，不再入队。
        # 可重入：`_enqueue_mt` 里的上下文快照可能再触发一次入队（测试/嵌套回调）
        self._mt_gate_lock = threading.RLock()
        #: 有界入站缓冲（P4-07-B）：ASR 回调只追加，不等待；`_mtq` 前的第二级等待。
        #: 容量 16 **含** feeder 已取出、尚未 put 成功的那 1 条（`_feeder_held`）。
        self._mt_inbox: deque[tuple] = deque()
        self._feeder_held: tuple | None = None
        #: 入站缓冲有货 / 停止时唤醒 feeder；与 `_mt_gate_lock` 共用一把锁。
        self._mt_inbox_cv = threading.Condition(self._mt_gate_lock)
        self._mai_draft_cv = threading.Condition(self._mt_gate_lock)
        self._mai_draft_job = None
        self._mai_draft_enabled = False
        self._mai_draft_busy = False
        self._mai_final_row = 0
        #: Gemini 直通路径的最新草稿译文：row -> (送译原文, 译文, rev)。
        #: 定稿同文时 0ms 晋升为终译，避免重复调用与闪回。
        self._direct_drafts: dict[int, tuple[str, str, int]] = {}
        #: close() 返回之后才置：代表本场不会再有新的 ASR 尾包。
        #: 只看 `_stop` 会提前退（close 还没交尾包时队列可能恰好为空）。
        self._feeder_stop = threading.Event()
        self._feeder_done = threading.Event()
        self._feeder_t: threading.Thread | None = None
        self._accept_finals = True
        #: 已确认（收到非占位定稿）的**音频段**：迟到占位不许再进拼行
        self._seg_confirmed: set[int] = set()
        #: 落句的短临界区：同段确认检查 → 拼行 → 原文受理 → 确认登记。
        #: 四步必须原子，否则占位能在"检查通过"与"拼行提交"之间被真定稿超车，
        #: 放行后拿到更大的 rev，真定稿的终译在发布核对时被判过期（A 的反例）。
        #: 只护字段与拼行状态，事件与翻译入队都在锁外。
        self._publish_lock = threading.RLock()
        self._mt_stale_dropped = 0
        #: 已接纳、正在跑（发布/入队）的 ASR 回调数。MT 必须等它归零才能退，
        #: 否则回调刚通过闸门、还没入队时 MT 就走了，那条定稿没有消费者。
        self._asr_inflight = 0
        #: 标记「当前线程是已接纳的 ASR 回调」：闸门关闭后，已接纳回调的入队
        #: 仍要放行（它属于本场），不能被当成迟到回调丢掉。
        self._cb_state = threading.local()
        #: 采集帧/设备错误的接收闸门：收尾时先关它，再等已收帧处理完。
        self._accept_frames = True
        self._stale_frames = 0
        #: 帧验场、入队、关闸共用的一把短锁。分开做的话，旧设备回调可能
        #: 在“验完 run”与“真正入队”之间被新一场抢走，帧就落进新场的队列。
        self._frame_lock = threading.Lock()
        #: 已经 close 过的识别器实例（按 id 记，保留引用防 id 复用）。
        #: 降级会关旧实例、停止收尾还会再关 ctx 里的那个——同一实例只能关一次。
        self._closed_asr: set[int] = set()
        self._closed_asr_refs: list = []
        #: start/stop 的状态认领锁。只保护字段切换，锁外才做 join/close/emit。
        # 可重入：`cap.start()` 失败会同步发 error 事件，处理器可能回调 stop()。
        self._state_lock = threading.RLock()
        self._stop = threading.Event()
        # 停止时不再立刻掐断消费者：先排空队列、把最后一句落完再退。
        # 时间是硬上限，设备卡死时也不能让 stop() 无限等。
        self._drain_deadline = 0.0
        self.dropped_frames = 0    # 队列满被丢掉的帧数（= 用户听不到、识别也不知道的那部分）
        self.lag_ms_max = 0.0      # 采集 → 消费的最大滞后，直接反映主循环被占住的程度
        self._last_lag_ms = 0.0    # 最近一帧的滞后，状态事件用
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
        # stop 的收尾分两段：`_stop_finalized` = 已认领（只允许一个收尾者），
        # `_stop_complete` = 收尾真正完成。`close()` 可能阻塞，期间不能让 start() 重开。
        self._stop_finalized = False
        self._stop_complete = True
        #: 每场停止的**实际**完成时刻：run -> monotonic。
        #: 宿主用 `completed_at <= deadline` 判超时。必须按场保留：下一场开始
        #: 停止时如果把它清掉，旧场已过期的等待会从 False 翻成 True。
        self._stop_done: dict[int, float] = {}
        self._stop_lock = threading.Lock()
        self._close_lock = threading.Lock()
        #: 场次号：start +1；stopped 事件带上它，界面据此忽略旧场通知。
        self._run_no = 0
        #: 识别**连接**号：start 与「降级安装新识别器」各 +1。
        #: 前缀必须按连接隔离：从阿里降级到本机后，新音频里合法复说的
        #: 「阀门保持开启。」不能被旧连接已交付的同一句剥掉；旧连接的迟到
        #: 回调也只能写回旧连接的账（A 的反例）。
        self._link_no = 0
        self._asr_closed = False
        self._invalidate_pending = False
        self._prod_done = threading.Event()
        self._prod_done.set()
        # ASR 的 close() 也可能补交最后一条定稿；close 完成前 MT 不能退。
        self._mt_exit_ok = threading.Event()
        self._mt_exit_ok.set()
        self._mt_busy = False
        self._mt_stop_signaled = False
        self._live_caption_cv = threading.Condition()
        self._live_caption_job: _LiveCaption | None = None
        self._live_caption_backlog: deque[_LiveCaption] = deque()
        self._live_caption_sent: dict[tuple[int, int], tuple[str, bool, tuple[int, str] | None]] = {}
        self._live_caption_out: dict[tuple[int, int], tuple[str, tuple[int, str] | None, str]] = {}
        self._live_caption_inflight: set[tuple[int, int]] = set()
        self._live_caption_last_at: dict[tuple[int, int], float] = {}
        self._live_caption_row_vid: dict[int, int] = {}
        self._live_caption_latest = (0, 0)
        self._live_caption_done = True
        self._live_caption_next_at = 0.0
        self._live_caption_history_next_at = 0.0
        # 测试/探针可调；生产默认 3s 等生产者、3.2s 等翻译队列（覆盖 2.8s 终译预算+收尾）。
        self._producer_timeout_s = 3.0
        self._mt_drain_timeout_s = 3.2
        self._stop_reports: dict[int, dict] = {}

        #: 原文"第几次输出"：按行记最后一次文本与版本号。绘制端用同一个
        #: `vid`，A→B→A 时第三次才不会被配成第一次。
        self._src_vid: dict[int, int] = {}
        self._src_last: dict[int, str] = {}
        self._seg: _Segment | None = None
        self._seg_id = 0
        #: 段号/当前段原子更新锁：区分「已分配最大 ID（_seg_id）」与「当前活跃段（_seg）」。
        #: 初始化之后所有对 _seg / _seg_id 的读写都必须通过本锁的统一方法完成。
        self._seg_lock = threading.Lock()
        #: 当前服务端连续音频回合的起点（None 表示未初始化，允许合法音频时间 t=0.0；
        #: 客户端软切不重置，仅所属当前回合的真实服务端 final 或实写成功的 audioStreamEnd 后重置）。
        self._server_turn_onset_t: float | None = None
        self._clock_lock = threading.Lock()
        self._server_turn_id: int | None = None
        self._server_link_epoch: int | None = None
        self._server_clock_reset_turns: set[tuple[int, int]] = set()
        self._pending_clock_resets: deque[tuple[int, int | None, int | None, str, float]] = deque()
        self._server_clock_reset_count = 0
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
        self._last_stream_end_t: float | None = None
        self._last_stream_end_fail_t: float | None = None
        self._last_stream_end_req_t: float | None = None
        self._timings: dict[int, SegmentTiming] = {}
        self._context: deque[tuple[str, str]] = deque(maxlen=max(1, cfg.mt.context_turns))
        # 上下文快照（P4-04-C1）：默认 None = 走旧 deque，行为与旧版一致。
        # 打开后每个任务入队时取一次快照，并按 会话+语言方向 隔离。
        self._ctxw: ContextWindow | None = None
        self._session_no = 0
        self._lat = LatencyLog()
        self._mt_audit: MtAudit | None = None
        self._mt_audit_enabled: bool = True
        self._continuous_speech_onset: float | None = None
        self._continuous_speech_end: float | None = None
        self._mai_display = (0, "")

        self._asr = None
        self._asr_fatal = False
        self._asr_fallback_used = False
        self._vad = None
        self.max_segment_s = cfg.vad.max_segment_s
        self._silence_cn_base = int(cfg.vad.min_silence_ms)
        self._mt_warm_t = 0.0
        self._mt = None
        # 术语表只在显式打开时加载；默认 None = 旧请求原样
        self._glossary = None
        self._term_domain = cfg.mt.glossary_domain
        self._interpreter: ip.Session | None = None
        #: 极速异步并发顺句管线（cfg.deepseek.fast_pipeline=True 时启用；替代 _interpreter）。
        self._fast_mt = None
        #: 极速管线下的轻量原文展示会话（仅用于原文防抖 display_source 与跨段复读去重，不触发旧 Offer/草稿入队）。
        self._fast_src_session: ip.Session | None = None
        self._fast_push_lock = threading.Lock()
        self._fast_push_last: tuple[int, str] = (-1, "")
        #: 每行首个有效 partial 的单调时间（time.perf_counter()），行内更新绝不重置。
        self._row_first_partial_mono: dict[int, float] = {}
        #: 极速管线在途 final（row_id -> rev），拒收/失败/完成时统一清理。
        self._fast_pending_finals: dict[int, int] = {}
        #: R8: 极速管线在途 final 代次（row_id -> generation），防止旧错清掉新版 pending。
        self._fast_pending_gen: dict[int, int] = {}
        self._fast_mt_failed_rows: dict[int, str] = {}
        self._fast_drain_report: dict[str, object] = {}
        #: 同回合交付 (run_no, link_epoch, delivery_id) → 行号映射（受 _publish_lock 保护），以及已封/已锁修订冲突账本。
        self._delivery_to_row: dict[tuple[int, int, int], tuple[int, int | None]] = {}
        self._revision_conflicts: dict[int, dict[str, object]] = {}
        self._provisional_on = False
        self._mt_stream_serial = 0
        #: 行 → 已经发出去的**流式预览**文本（草稿/终译的切片）。
        #: 每条翻译请求都是从整段原文的第一个字重新流一遍的，新一轮的头几个切片
        #: 必然比屏上那版短——不记住这个，译文就会「缩回去再长出来」。
        self._mt_preview_last: dict[int, str] = {}
        self._mt_preview_lock = threading.Lock()
        self._translate = cfg.mode == "interp"
        # 专业术语/专有名词旁路：独立线程，不占主翻译队列；只在本场 start 时激活。
        self._term_watch = (
            TermWatcher(cfg, self._on_terms_event, audit_dir=LOG_DIR)
            if getattr(cfg, "terms", None) is not None
            else None
        )
        # 本地用量：各家都没有公开的额度查询 API，只能自己记实际送出去的音频时长
        self._usage = UsageTracker()
        # 异步落句：已发过字幕、还在等真 final 的句子（等到了要原地修正）
        self._awaiting: dict[int, tuple[_Segment, float, float]] = {}
        #: 已经"显示安定"（封口 + 记指标）但**仍接纳迟到真定稿**的段。
        #: 原来 1.5 秒就把条目摘掉，8 秒兜底永远扫不到；迟到定稿也全被丢。
        self._settled_awaiting: set[int] = set()
        self._fin_lock = threading.Lock()
        # 取件与登记父行之间到达的同段回调。只在短暂的同步取件期间持有。
        self._taking_deliveries: dict[int, list[dict]] = {}
        # 所有"这一行现在长什么样"的状态都在这里：原文、译文、版本号、封口。
        # 以前是 _pub_src/_pub_dst 两个裸 dict，只防"同文重发"，防不住乱序。
        self._book = LineBook()
        self._caption_tail: Event | None = None
        self._caption_head: Event | None = None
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
        #: 全局前缀对应的**已交付音频段**。用段号顺序决定是否推进：
        #: 空闲时（`_seg is None`）迟到的旧段也不能把水位拉回去（A 的反例）。
        self._delivered_seg = 0
        #: 按 **(识别连接, 音频段)** 保存"这一段交付后的**累计**正文"。
        #: 迟到的真定稿必须拿**本段（或同连接前序段）的前缀**判空增量：
        #: 全局 `_delivered` 可能已经是被后面确认的段覆盖，或者前一段在本段
        #: 开口后才交付。连接号见 `_link_no`——降级后新旧连接的账分开放。
        self._seg_prefix: dict[tuple[int, int], str] = {}
        #: 已撤掉的行号。行号是界面退休台账；同一段后来真的有新尾句时不能
        #: 复用这个号（两个界面会按"已退休"丢掉事件），必须换一个新号。
        self._retired_rows: set[int] = set()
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
        meeting = (self.cfg.mt.provider == "deepseek" and self.cfg.mode == "interp"
                   and self.cfg.deepseek.interpreter and self.cfg.deepseek.asr_terms
                   and self.cfg.deepseek.glossary_path.strip()
                   and self.cfg.asr.provider in ("gemini_transcribe", "azure_speech"))
        if meeting:
            self._build_glossary()
        asr_cfg = self.cfg
        if meeting and self._glossary:
            field = "azure" if self.cfg.asr.provider == "azure_speech" else "gemini_transcribe"
            section = getattr(self.cfg, field)
            phrases = ip.recognition_terms(self._glossary, self._source_lang(), self.cfg.mt.target_lang,
                                           self._term_domain, section.phrases)
            asr_cfg = replace(self.cfg, **{field: replace(section, phrases=phrases)})
        elif (self.cfg.asr.provider == "azure_translate" and self.cfg.mode == "interp"
              and self.cfg.terms.azure_translate_hotwords is True):
            asr_cfg = self._azure_translation_config()
        self._asr = build_asr(asr_cfg, on_error=self._on_asr_error)
        if hasattr(self._asr, "warmup"):
            self._asr.warmup()
        # 识别器可以给出自己的建议切分长度（Google 30s、百度/Azure 20s）
        self.max_segment_s = float(
            getattr(self._asr, "preferred_max_segment_s", 0) or self.cfg.vad.max_segment_s
        )
        # 引擎的字幕策略里也有一份（无标点的引擎必须切得勤，否则一段能攒 400 字）。
        # 策略显式给了就按策略**收紧**，不给（0）才沿用引擎自述的 preferred_*。
        # 火山/阿里是 0，行为一点不变；百度写的是 20 秒，正是它 20 秒才落一句的原因。
        # 中文/日韩可以单独一套（`max_segment_s_cjk`）：整段解码的引擎靠"段短"换速度，
        # 但中文被劈开会留下半个词和假句号，宁可让它按自然停顿走到全局兜底。
        pol = self._pol
        cap = float(pol.max_segment_s)
        if cap:
            if pol.max_segment_s_cjk and self._source_lang().startswith(("zh", "yue", "ja", "ko")):
                cap = float(pol.max_segment_s_cjk)
            self.max_segment_s = min(self.max_segment_s, cap)
        # 断句阈值也一样由识别器提建议。服务端自己断句的引擎（Qwen LiveTranslate）
        # 要求本地别切太碎：本地先切一刀，服务端那一句还没 response.done，
        # 字幕就只能先占位、等迟到改写，观感上是一次明显的闪。
        pref_silence = int(getattr(self._asr, "preferred_min_silence_ms", 0) or 0)
        if pref_silence:
            self.cfg.vad.min_silence_ms = max(self.cfg.vad.min_silence_ms, pref_silence)
        self._bind_asr_final()
        vad = self.cfg.vad
        if self.cfg.asr.provider == "rumble2_flash" and self._source_lang() == "en":
            silence_ms = self.cfg.local_inference.rumble_english_silence_ms
            if silence_ms > 0:
                vad = replace(vad, min_silence_ms=silence_ms)
        self._vad = build_vad(vad, self.cfg.audio.block_ms)
        # 识别模式（只要原文）下翻译层整个空转：不建连接、不发草稿。
        # 放在这里而不是每次发事件时判断——省掉一次 TLS 建连和一堆空跑线程。
        self._translate = self.cfg.mode == "interp"
        if not self._translate or getattr(self._asr, "provides_translation", False):
            from .mt.base import PassthroughTranslator

            self._mt = PassthroughTranslator()
            self._provisional_on = False
        else:
            self._build_mt()
        if not meeting:
            self._build_glossary()
        self._build_context()

    def _azure_translation_config(self) -> AppConfig:
        """仅将本次选定的术语原文与别名加入 SDK 配置副本，保留手工热词。"""
        cfg = self.cfg
        path = str(cfg.terms.glossary_path or "").strip()
        if not path:
            return cfg
        try:
            glossary = Glossary.load(path)
            if glossary.validate():
                raise GlossaryError("术语表校验失败")
            phrases = ip.recognition_terms(
                glossary, self._source_lang(), cfg.mt.target_lang,
                cfg.terms.glossary_domain, cfg.azure.phrases,
            )
        except Exception:
            self._emit(Event("error", text="Azure 同传仅使用手工热词，请在专业术语页校验词表。",
                             meta={"scope": "terms"}))
            return cfg
        return replace(cfg, azure=replace(cfg.azure, phrases=phrases))

    def _bind_asr_final(self, run: int | None = None) -> None:
        asr = self._asr
        if run is not None and hasattr(asr, "set_run"):
            try:
                asr.set_run(int(run))
            except Exception:
                pass
        if hasattr(asr, "bind_stream_audit"):
            if (
                self._mt_audit is not None
                or hasattr(asr, "take_final_with_meta")
                or getattr(asr, "continuous_audio", False)
            ):
                bound_run = self._run_no if run is None else int(run)

                def stream_audit(kind: str, **fields):
                    self._on_asr_stream_audit(bound_run, kind, **fields)

                asr.bind_stream_audit(stream_audit)
            else:
                asr.bind_stream_audit(None)
        if hasattr(asr, "bind_interim_sink"):
            #: WP-2：ASR WS 线程收到 interim 文本 → 0ms 直送 FastMtPipeline（绕过 120ms UI 节流）。
            def raw_interim(text: str):
                if self._asr is not asr or not self._accept_finals:
                    return
                if run not in (None, self._run_no):
                    return
                self._on_asr_raw_interim(text)

            asr.bind_interim_sink(raw_interim)
        if not hasattr(asr, "bind_final_sink") and not hasattr(asr, "set_final_meta_callback"):
            return
        #: 连接号在**绑定这一刻**定格：回调带的是它所属的连接，不是回调到达时
        #: 引擎当前装着谁。降级后旧连接的迟到回调仍按旧连接的账处理，不能
        #: 把旧正文写进新连接的前缀表（A 的反例）。
        link = self._link_no
        if hasattr(asr, "bind_pending_sink"):
            def pending_draft(seg_id: int, text: str):
                if self._asr is not asr or not self._accept_finals or run not in (None, self._run_no):
                    return
                with self._fin_lock:
                    entry = self._awaiting.get(seg_id)
                if entry:
                    self._publish_final(entry[0], text, entry[1], self._clock(),
                                        placeholder=True, source_asr=asr, link=link)
            asr.bind_pending_sink(pending_draft)
        if hasattr(asr, "set_final_meta_callback"):
            # 优先且单独绑定带元数据的回调，避免与旧 bind_final_sink 同时触发造成重复交付。
            if run is None:

                def meta_plain_final(seg_id: int, src: str, dst: str, meta: dict | None = None):
                    self._on_asr_final(
                        seg_id, src, dst, source_asr=asr, link=link, meta=meta
                    )

                asr.set_final_meta_callback(meta_plain_final)
                if hasattr(asr, "set_final_confirm_callback"):
                    asr.set_final_confirm_callback(meta_plain_final)
            else:

                def meta_guarded_final(seg_id: int, src: str, dst: str, meta: dict | None = None):
                    self._on_asr_final_guarded(
                        run, seg_id, src, dst, source_asr=asr, link=link, meta=meta
                    )

                asr.set_final_meta_callback(meta_guarded_final)
                if hasattr(asr, "set_final_confirm_callback"):
                    asr.set_final_confirm_callback(meta_guarded_final)
            return
        if isinstance(asr, AliyunNlsAsr):

            def aliyun_final(seg_id: int, src: str, dst: str, audio: FinalAudio | None = None):
                if run is None:
                    self._on_asr_final(
                        seg_id, src, dst, audio=audio, source_asr=asr, link=link
                    )
                else:
                    self._on_asr_final_guarded(
                        run, seg_id, src, dst, audio=audio, source_asr=asr, link=link,
                    )

            asr.bind_final_sink(aliyun_final, with_audio=self._dedupe_strip)
        elif run is None:

            def plain_final(seg_id: int, src: str, dst: str):
                # **原识别器要一起带下去**：降级后这条迟到回调仍属于旧连接，
                # 自带的终译要按它的能力交付，不能按当前本机引擎再译一遍。
                self._on_asr_final(seg_id, src, dst, source_asr=asr, link=link)

            asr.bind_final_sink(plain_final)
        else:

            def guarded_final(seg_id: int, src: str, dst: str):
                self._on_asr_final_guarded(
                    run, seg_id, src, dst, source_asr=asr, link=link
                )

            asr.bind_final_sink(guarded_final)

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
            link=self._link_no,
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

    def _build_glossary(self) -> None:
        """显式打开时才加载术语表；失败只关闭术语注入，不影响翻译。

        关闭（默认）时 `_glossary is None`，`_mt_loop` 走旧签名，
        请求体与 P4-03 之前逐字节一致。
        """
        self._glossary = None
        self._term_domain = self.cfg.mt.glossary_domain
        meeting = (self.cfg.deepseek.glossary_path.strip()
                   if self.cfg.mt.provider == "deepseek" and self.cfg.mode == "interp"
                   and self.cfg.deepseek.interpreter else "")
        if meeting:
            self._term_domain = self.cfg.deepseek.glossary_domain
        if not meeting and not self.cfg.mt.glossary_enabled:
            return
        if not self._translate or getattr(self._mt, "name", "") == "passthrough":
            self._emit(
                Event(
                    "error",
                    text="术语注入已开启，但当前不构建独立 MT（识别模式或引擎自带译文），已忽略",
                    meta={"scope": "mt"},
                )
            )
            return
        path = meeting or (self.cfg.mt.glossary_path or "").strip()
        if not path:
            self._emit(
                Event(
                    "error",
                    text="术语注入已开启但未配置 mt.glossary_path，已关闭",
                    meta={"scope": "mt"},
                )
            )
            return
        try:
            glossary = Glossary.load(path)
            errors = glossary.validate()
            if errors:
                raise GlossaryError("；".join(errors[:5]))
        except Exception as exc:
            self._emit(
                Event(
                    "error",
                    text=f"术语表加载失败：{exc}｜已关闭术语注入",
                    meta={"scope": "mt"},
                )
            )
            return
        self._glossary = glossary

    def _build_context(self) -> None:
        """统一上下文窗口（批次 5B）：无论 legacy 还是 snapshot 配置，均从书稿单一有序来源取数。

        保留旧配置字段读取、不新增模式、不自动改用户配置。
        云端尊重 `cfg.mt.context_turns`，本地 llama.cpp 尊重 `cfg.local_mt.context_turns`；
        零轮明确发空列表，`context_budget_chars=0` 表示不限字符。
        """
        if not self._translate or getattr(self._mt, "name", "") == "passthrough":
            self._ctxw = None
            return
        mt_name = str(getattr(self._mt, "name", "") or self.cfg.mt.provider or "").strip().lower()
        if mt_name == "llamacpp":
            raw_turns = getattr(self.cfg.local_mt, "context_turns", 0)
        else:
            raw_turns = getattr(self.cfg.mt, "context_turns", 2)
        try:
            limit = int(raw_turns)
        except (TypeError, ValueError):
            limit = 0 if mt_name == "llamacpp" else 2
        try:
            budget = int(self.cfg.mt.context_budget_chars)
        except (TypeError, ValueError):
            budget = 0
        # budget 只约束上下文；待译正文永远整句送出，不参与预算
        self._ctxw = ContextWindow(limit=max(0, limit), budget=max(0, budget))

    def _new_session(self) -> None:
        """开新一场：会话号 +1，**两种模式都清旧上下文**。

        旧 deque 原来跨场保留（同一进程里停止再启动、甚至换供应商），
        新会话的第一个请求就会带上上一场的原文和译文。换语向同理：
        `LANG_NAMES` 变了、历史还是旧语言的句子，模型只能照着上一场翻。

        快照模式额外按**真实边界**重建水位：取此刻书稿里的最大行号
        （上一场遗留的行都算旧货），不能等第一次翻译时再用当前行反推。
        """
        self._session_no += 1
        # legacy deque 直接清空：会话/语向/供应商切换都走 start() → 这里。
        self._context.clear()
        if self._ctxw is not None:
            self._ctxw.begin(self._ctx_scope(), self._book.context_entries())

    def _ctx_scope(self) -> ContextScope:
        return ContextScope(
            session=self._session_no,
            src_lang=(self._source_lang() or "auto").lower(),
            dst_lang=(self.cfg.mt.target_lang or "auto").strip().lower(),
        )

    def _context_snapshot(self, row_id: int) -> ContextSnapshot | None:
        """入队那一刻的上下文快照；None = 没开快照模式，沿用出队时的旧 deque。

        快照连同 `scope` 一起进队列：出队时如果会话或语言方向已经变了，
        消费端会显式不用这份上下文（见 `_mt_loop`），而不是退回旧 deque。
        """
        if self._ctxw is None:
            return None
        if not getattr(self._mt, "supports_context", False):
            return None
        scope = self._ctx_scope()
        # 快照自带本次的裁剪计数：不能回头读窗口的"最近一次"，否则并发入队
        # 会互相覆盖，切语种还会继承上一个作用域的数。
        return self._ctxw.snapshot(
            scope, self._book.context_entries(), exclude=row_id
        )

    def _wants_spoken_interpreter(self) -> bool:
        """是否启用 DeepSeek 顺句驱动解释器（Gemini 直通路径也必须启用）。

        顺序驱动原则：已读译文锁定，定稿/续写只翻译尚未覆盖的新增原文、按序追加，
        不对整句重新翻译改写。Gemini 连续直通与其它识别器的 DeepSeek 同传一致走这里；
        仅当翻译器支持增量续译（`incremental`）且用户未关闭顺句口译时启用。
        """
        return bool(
            self._translate
            and self.cfg.mode == "interp"
            and (
                (self.cfg.mt.provider == "deepseek" and self.cfg.deepseek.interpreter)
                or self.cfg.mt.provider == "dashscope_mt"
            )
            and getattr(self._mt, "incremental", False)
        )

    def _fast_mt_enabled(self) -> bool:
        """极速管线只在「DeepSeek / 阿里云百炼极速翻译器 + 有 Key + fast_pipeline 开关」时启用。"""
        if not bool(getattr(self.cfg.deepseek, "fast_pipeline", False)):
            return False
        from .mt.deepseek import DeepSeekTranslator
        from .mt.dashscope_mt import DashScopeMtTranslator

        if isinstance(self._mt, DeepSeekTranslator):
            return bool(self.cfg.deepseek.resolved_key())
        if isinstance(self._mt, DashScopeMtTranslator):
            return bool(self.cfg.dashscope.ready())
        return False

    def _open_spoken_interpreter(self) -> None:
        self._context.clear()
        if self._fast_mt_enabled():
            try:
                self._open_fast_mt()
                return
            except Exception as exc:  # 装配失败回落旧顺句路径，绝不拖垮开场
                self._fast_mt = None
                print(f"[fast-mt] 初始化失败，回落旧顺句路径：{type(exc).__name__}: {exc}", flush=True)
        self._fast_mt = None
        self._interpreter = ip.Session(ip.Boundaries(
            self._glossary, self._source_lang(), self.cfg.mt.target_lang, self._term_domain))

    def _open_fast_mt(self) -> None:
        from .mt.deepseek import DeepSeekTranslator
        from .mt.dashscope_mt import DashScopeMtTranslator
        from .mt.fast_pipeline import FastMtPipeline

        l0_client = None
        if bool(getattr(self.cfg.deepseek, "turbo_local_draft", False)):
            try:
                from .mt.local_turbo_async import AsyncLocalTurboClient

                l0_client = AsyncLocalTurboClient(
                    self.cfg, target_lang=self.cfg.mt.target_lang
                )
            except Exception:  # 本地 L0 仅增压：缺失/启动失败静默降级为 None
                l0_client = None
        timeout_s = float(self.cfg.mt.timeout_s)
        if isinstance(self._mt, DashScopeMtTranslator):
            from .mt.dashscope_async import AsyncDashScopeClient

            key = self.cfg.dashscope.api_key.strip()
            client = AsyncDashScopeClient(
                key,
                region=str(self.cfg.dashscope.region or "beijing"),
                mt_model=str(getattr(self.cfg.dashscope, "mt_model", "") or "qwen-mt-flash"),
                prefix_model=str(getattr(self.cfg.dashscope, "mt_prefix_model", "") or "qwen-flash"),
                timeout_s=timeout_s,
            )
        else:
            from .mt.deepseek_async import AsyncDeepSeekClient

            key = self.cfg.deepseek.resolved_key()
            client = AsyncDeepSeekClient(
                key,
                base_url="https://api.deepseek.com",
                model="deepseek-flash",
                timeout_s=timeout_s,
            )
        self._interpreter = None
        self._fast_src_session = ip.Session(
            ip.Boundaries(
                self._glossary,
                self._source_lang(),
                self.cfg.mt.target_lang,
                self._term_domain,
            )
        )
        self._fast_mt = FastMtPipeline(
            client,
            on_publish=self._on_fast_mt_publish,
            on_audit=self._on_fast_mt_audit,
            on_error=self._on_fast_mt_error,
            l0_client=l0_client,
            glossary=self._glossary,
            source_lang=self._source_lang() or self.cfg.mt.source_lang or "auto",
            target_lang=self.cfg.mt.target_lang,
            glossary_domain=self._term_domain or "",
            glossary_limit=max(1, min(32, int(self.cfg.mt.glossary_limit or 8))),
            hedge_enabled=bool(getattr(self.cfg.deepseek, "hedge_enabled", False)),
            run_no=self._run_no,
            context_provider=self._context_snapshot if getattr(self._mt, "supports_context", True) else None,
        )

    # ------------------------------------------------------------------ 段号原子接口与时钟归属
    def _seg_snapshot(self) -> tuple[_Segment | None, int]:
        """原子读取 (当前活跃段对象, 已分配最大段 ID)。锁内不调外部回调/网络/ASR。"""
        with self._seg_lock:
            return self._seg, self._seg_id

    def _active_seg(self) -> _Segment | None:
        """原子读取当前活跃段对象。"""
        with self._seg_lock:
            return self._seg

    def _alloc_begin_seg(
        self,
        onset_t: float,
        now: float,
        *,
        onset_known: bool = True,
        t_audio_frame: float | None = None,
    ) -> tuple[_Segment, int]:
        """原子分配新段号并安装为当前活跃段，同时清硬切游标。"""
        frame_t = now if t_audio_frame is None else float(t_audio_frame)
        with self._seg_lock:
            self._seg_id += 1
            self._cut_mark = -1
            seg = _Segment(
                id=self._seg_id,
                t_onset=onset_t,
                t_last_audio=now,
                onset_known=bool(onset_known),
                t_audio_frame=frame_t,
            )
            self._seg = seg
            return seg, seg.id

    def _clear_seg(self, expected: _Segment | None = None) -> _Segment | None:
        """原子清空当前活跃段（指定 expected 时仅当仍为同一对象才清空）。"""
        with self._seg_lock:
            cur = self._seg
            if expected is not None and cur is not expected:
                return cur
            self._seg = None
            return cur

    def _record_first_partial_mono(self, row_id: int, mono: float | None = None) -> float:
        """记录每行首个有效 partial 的单调时间（time.perf_counter()），行内更新绝不重置。"""
        ts = time.perf_counter() if mono is None else float(mono)
        with self._fast_push_lock:
            existing = self._row_first_partial_mono.get(row_id)
            if existing is not None:
                return existing
            self._row_first_partial_mono[row_id] = ts
            if len(self._row_first_partial_mono) > 400:
                for k in list(self._row_first_partial_mono)[:200]:
                    self._row_first_partial_mono.pop(k, None)
            return ts

    def _get_first_partial_mono(self, row_id: int) -> float | None:
        with self._fast_push_lock:
            return self._row_first_partial_mono.get(row_id)

    def _clear_fast_pending(
        self,
        row_id: int,
        rev: int | None = None,
        *,
        run: int | None = None,
        generation: int | None = None,
    ) -> None:
        if run is not None and self._run_no > 0 and int(run) != self._run_no:
            return
        with self._fast_push_lock:
            cur_gen = self._fast_pending_gen.get(row_id)
            if (
                generation is not None
                and cur_gen is not None
                and int(generation) < cur_gen
            ):
                return
            cur = self._fast_pending_finals.get(row_id)
            if cur is not None and (rev is None or rev >= cur):
                self._fast_pending_finals.pop(row_id, None)
                if cur_gen is not None and (generation is None or int(generation) >= cur_gen):
                    self._fast_pending_gen.pop(row_id, None)

    @staticmethod
    def _call_with_optional_kwargs(fn, *args, **optional_kwargs):
        """按目标函数签名安全传入可选关键字参数（兼容尚未升级的 stub/pipeline）。"""
        kw: dict[str, object] = {}
        if optional_kwargs:
            try:
                sig = inspect.signature(fn)
                params = sig.parameters
                has_var_kw = any(
                    p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
                )
                for k, v in optional_kwargs.items():
                    if has_var_kw or k in params:
                        kw[k] = v
            except (TypeError, ValueError):
                pass
        return fn(*args, **kw)

    def _delivery_epoch_of(self, meta: dict | None, *, link: int | None = None) -> int:
        if meta is not None and meta.get("link_epoch") is not None:
            try:
                return int(meta["link_epoch"])
            except (TypeError, ValueError):
                pass
        if self._server_link_epoch is not None:
            return int(self._server_link_epoch)
        if link is not None:
            return int(link)
        return int(self._link_no)

    def _delivery_key(
        self,
        did: int | None,
        *,
        meta: dict | None = None,
        run: int | None = None,
        link: int | None = None,
    ) -> tuple[int, int, int] | None:
        if did is None:
            return None
        try:
            did_int = int(did)
        except (TypeError, ValueError):
            return None
        if run is not None:
            run_int = int(run)
        elif meta is not None and meta.get("run") is not None:
            try:
                run_int = int(meta["run"])
            except (TypeError, ValueError):
                run_int = int(self._run_no)
        else:
            run_int = int(self._run_no)
        ep_int = self._delivery_epoch_of(meta, link=link)
        return (run_int, ep_int, did_int)

    def _lookup_delivery_row(
        self,
        parent_did: int | None,
        *,
        meta: dict | None = None,
        link: int | None = None,
    ) -> tuple[int | None, bool]:
        """按场、连接和交付号认领父行。双方有回合号时还须属于同一回合。"""
        key = self._delivery_key(parent_did, meta=meta, link=link)
        if key is None:
            return None, False
        with self._publish_lock:
            parent = self._delivery_to_row.get(key)
        if parent is None:
            return None, False
        row_id, turn_id = parent
        incoming_turn = (meta or {}).get("turn_id")
        if turn_id is not None and incoming_turn is not None and turn_id != incoming_turn:
            return None, False
        if row_id in self._retired_rows:
            return None, False
        return int(row_id), True

    def _record_delivery_row(
        self,
        did: int | None,
        row_id: int,
        *,
        meta: dict | None = None,
        link: int | None = None,
    ) -> None:
        if row_id in self._retired_rows:
            return
        key = self._delivery_key(did, meta=meta, link=link)
        if key is None:
            return
        with self._publish_lock:
            self._delivery_to_row[key] = (int(row_id), (meta or {}).get("turn_id"))

    @staticmethod
    def _asr_has_pending_or_replay_hold(asr: object | None) -> bool:
        """ASR 存在待取队列/待处理修订/命中回放挂起时，禁止 interim 绕过进入锁定流程。"""
        if asr is None:
            return False
        for attr in ("take_sentence_flag", "has_pending_final", "has_pending_finals", "has_pending_revision"):
            val = getattr(asr, attr, None)
            if val is None:
                continue
            try:
                if callable(val):
                    if val():
                        return True
                elif bool(val):
                    return True
            except Exception:
                pass
        hold = getattr(asr, "pending_replay_hold", None)
        if hold is not None:
            try:
                if callable(hold):
                    if hold() is not None:
                        return True
                else:
                    return True
            except Exception:
                pass
        if bool(getattr(asr, "_replay_turn", False)):
            return True
        return False

    @staticmethod
    def _parse_valid_span(span: object) -> tuple[int, int] | None:
        if not isinstance(span, (tuple, list)) or len(span) != 2:
            return None
        try:
            a, b = int(span[0]), int(span[1])
        except (TypeError, ValueError):
            return None
        if a < 0 or b <= a:
            return None
        return (a, b)

    def _can_apply_sealed_span_patch(
        self,
        meta: dict,
        old_src: str,
        new_src: str,
        *,
        parent_hit_exact: bool,
    ) -> bool:
        """已封口行的受限补丁通道校验：必须同时具备 run/epoch/parent 精确命中、真服务端定稿与有效区间证据。"""
        if not parent_hit_exact:
            return False
        meta_run = meta.get("run")
        if meta_run is not None and self._run_no > 0:
            try:
                if int(meta_run) != self._run_no:
                    return False
            except (TypeError, ValueError):
                return False
        if not bool(meta.get("is_true_server_final", False)):
            return False
        prev_span = self._parse_valid_span(meta.get("prev_source_span"))
        new_span = self._parse_valid_span(meta.get("new_source_span"))
        if prev_span is None or new_span is None:
            return False
        p0, p1 = prev_span
        n0, n1 = new_span
        # 区间必须同源起点或存在有效重叠
        if p0 != n0 and max(p0, n0) >= min(p1, n1):
            return False
        prev_txt = str(meta.get("previous_text") or "").strip()
        if prev_txt:
            if (
                prev_txt != old_src
                and not punct_equivalent(prev_txt, old_src)
                and not is_prefix_version(prev_txt, old_src)
                and not is_prefix_version(old_src, prev_txt)
            ):
                return False
        # 属于边界补全 / 删重 / 同源重叠区间可证修订（如 g-zh-default 第 2 行去掉泄漏前缀 (1,37)->(0,28)）
        if is_prefix_version(old_src, new_src) or is_prefix_version(new_src, old_src):
            return True
        if bool(prev_txt) and (p0 == n0 or max(p0, n0) < min(p1, n1)):
            return True
        return False

    def _on_asr_stream_audit(self, run: int, kind: str, **fields) -> None:
        """转发 ASR 审计并消费 A4 的 audioStreamEnd 实写成功回执。"""
        if self._mt_audit is not None:
            try:
                self._mt_audit.note(kind, **fields)
            except Exception:
                pass
        if kind == "asr_stream_end_sent":
            if run != self._run_no:
                return
            self._queue_server_clock_reset(
                run,
                fields.get("link_epoch"),
                fields.get("turn_id"),
                "stream_end_sent",
                time.perf_counter(),
            )
        elif kind == "asr_stream_end_event" and fields.get("stage") == "failed":
            if run != self._run_no:
                return
            with self._clock_lock:
                self._last_stream_end_fail_t = time.perf_counter()

    def _queue_server_clock_reset(
        self,
        run: int,
        link_epoch: int | None,
        turn_id: int | None,
        source: str,
        wall: float,
    ) -> None:
        with self._clock_lock:
            self._pending_clock_resets.append((int(run), link_epoch, turn_id, source, float(wall)))

    def _note_active_server_turn(self, link_epoch: int | None, turn_id: int | None) -> None:
        if link_epoch is not None:
            ep = int(link_epoch)
            if self._server_link_epoch is None or ep > self._server_link_epoch:
                self._server_link_epoch = ep
                if turn_id is not None:
                    self._server_turn_id = int(turn_id)
                return
            if ep < self._server_link_epoch:
                return
        if turn_id is not None:
            tid = int(turn_id)
            if self._server_turn_id is None or tid > self._server_turn_id:
                self._server_turn_id = tid

    def _apply_server_clock_reset(
        self,
        run: int,
        link_epoch: int | None,
        turn_id: int | None,
        source: str,
        wall: float,
    ) -> bool:
        """仅在管线线程消费：仅对所属当前回合的真实 final 或实写成功 stream_end_sent 清零一次。"""
        if run != self._run_no:
            return False
        ep = None if link_epoch is None else int(link_epoch)
        tid = None if turn_id is None else int(turn_id)
        if ep is not None and self._server_link_epoch is not None and ep < self._server_link_epoch:
            return False
        if (
            tid is not None
            and self._server_turn_id is not None
            and (ep is None or self._server_link_epoch is None or ep == self._server_link_epoch)
            and tid < self._server_turn_id
        ):
            return False
        if ep is not None and tid is not None:
            key = (ep, tid)
            if key in self._server_clock_reset_turns:
                if source == "stream_end_sent":
                    self._last_stream_end_t = wall
                return False
            self._server_clock_reset_turns.add(key)
            if len(self._server_clock_reset_turns) > 256:
                self._server_clock_reset_turns = set(sorted(self._server_clock_reset_turns)[-128:])
        self._note_active_server_turn(ep, tid)
        self._server_turn_onset_t = None
        self._server_clock_reset_count += 1
        if source == "stream_end_sent":
            self._last_stream_end_t = wall
        return True

    def _drain_clock_resets(self) -> int:
        """在主循环排空 SDK/WS 线程投递的时钟重置回执，返回实际清零次数。"""
        items: list[tuple[int, int | None, int | None, str, float]] = []
        with self._clock_lock:
            while self._pending_clock_resets:
                items.append(self._pending_clock_resets.popleft())
        applied = 0
        for run, ep, tid, source, wall in items:
            if self._apply_server_clock_reset(run, ep, tid, source, wall):
                applied += 1
        return applied

    def _on_fast_mt_publish(self, pub) -> bool:
        """FastMtPipeline 的发布回调（在 fast-mt 异步线程执行，与旧 MT 线程同权）。

        明确返回 True（当前版本已受理）或 False（过期/撤回/拒收），
        便于管线仅在引擎受理后落地终态、客户端历史与成功审计。
        """
        pub_run = getattr(pub, "run_no", None)
        logical_id = str(getattr(pub, "logical_id", "") or "")
        attempt_id = str(getattr(pub, "attempt_id", "") or "")
        if pub_run is None and logical_id.startswith("r") and "-row" in logical_id:
            head = logical_id[1:logical_id.index("-row")]
            if head.isdigit():
                pub_run = int(head)
        if pub_run is not None and int(pub_run) > 0 and self._run_no > 0 and int(pub_run) != self._run_no:
            if not pub.draft:
                self._mt_note(
                    "mt_drop_stale",
                    run=self._run_no,
                    row=pub.row_id,
                    rev=pub.rev,
                    reason="stale_run",
                    logical_id=logical_id,
                    attempt_id=attempt_id,
                )
            return False
        accepted = bool(getattr(pub, "accepted", True))
        allow_history = bool(getattr(pub, "allow_history", True))
        reject_reason = str(getattr(pub, "reject_reason", "") or getattr(pub, "reason", "") or "rejected")
        pub_cap_rev = getattr(pub, "caption_revision", None)
        pub_cap_copy = dict(pub_cap_rev) if isinstance(pub_cap_rev, dict) else None
        raw_pub_gen = getattr(pub, "generation", None)
        pub_gen = int(raw_pub_gen) if raw_pub_gen is not None and int(raw_pub_gen) > 0 else None
        pub_replace_draft = bool(getattr(pub, "replace_draft", False))
        if not accepted:
            # 凡 accepted=False（如双错拒收或 forced_accept 诊断候选）：
            # 绝不更新双窗、绝不写入 _context、绝不记成功结算或后续 MT 历史。
            if not pub.draft:
                self._clear_fast_pending(pub.row_id, pub.rev, run=pub_run, generation=pub_gen)
                timing = self._timings.get(pub.seg_id)
                if timing is not None:
                    timing.row_id = pub.row_id
                    timing.rev = max(timing.rev, int(pub.rev or 0))
                    timing.last_status = reject_reason
                self._fast_mt_failed_rows[pub.row_id] = reject_reason
            self._mt_note(
                "mt_reject",
                run=self._run_no,
                row=pub.row_id,
                rev=pub.rev,
                reason=reject_reason,
                accepted=False,
                allow_history=allow_history,
                logical_id=logical_id,
                attempt_id=attempt_id,
            )
            return False
        if pub.row_id in self._retired_rows:
            if not pub.draft:
                self._clear_fast_pending(pub.row_id, pub.rev, run=pub_run, generation=pub_gen)
                self._note_mt_suppressed(pub.row_id, pub.rev, pub.text, reason="retired")
            return False
        allow_rev_override = bool(getattr(pub, "revision_override", False) or pub_cap_copy is not None)
        ok, reason = self._publish_translation_ex(
            pub.row_id,
            pub.text,
            pub.rev,
            draft=bool(pub.draft),
            by="mt",
            timing_id=pub.seg_id,
            source_text=pub.source_text,
            accept_prefix=True,
            spoken_breaks=pub.breaks,
            spoken_committed_len=int(pub.committed_len),
            urgent_paint=bool(pub.urgent_paint),
            numeric_update=pub.numeric_update,
            spoken_heard=pub.heard or None,
            check_locked_prefix=True,
            allow_revision_override=allow_rev_override,
            caption_revision=pub_cap_copy,
            generation=pub_gen,
            replace_draft=pub_replace_draft,
        )
        if not ok:
            if not pub.draft:
                self._clear_fast_pending(pub.row_id, pub.rev, run=pub_run, generation=pub_gen)
                if reason == "locked_prefix_mismatch":
                    self._fast_mt_failed_rows[pub.row_id] = reason
                    self._mt_note(
                        "mt_reject",
                        run=self._run_no,
                        row=pub.row_id,
                        rev=pub.rev,
                        reason=reason,
                        accepted=False,
                        logical_id=logical_id,
                        attempt_id=attempt_id,
                    )
                else:
                    self._note_mt_suppressed(pub.row_id, pub.rev, pub.text, reason=reason)
            return False
        if not pub.draft:
            self._clear_fast_pending(pub.row_id, pub.rev, run=pub_run, generation=pub_gen)
            self._fast_mt_failed_rows.pop(pub.row_id, None)
            if allow_history and accepted and self._ctxw is None:
                cur_line = self._book.find(pub.row_id)
                if cur_line is None or cur_line.source_confirmed:
                    self._context.append((pub.source_text, pub.text))
            self._settle(pub.seg_id, pub.text, row_id=pub.row_id, rev=pub.rev)
        return True

    def _on_fast_mt_audit(self, kind: str, fields: dict) -> None:
        """FastMtPipeline 审计回调：on_audit(kind, fields_dict) → _mt_note(kind, **fields)。

        管线按 ``(kind, dict)`` 契约调用，而 `_mt_note` 只收关键字参数；不转接就会
        抛 TypeError 并被管线静默吞掉，导致极速路径的 mt 审计记录全部丢失。
        热路径只非阻塞入队，写盘由 MtAudit 后台线程与收尾负责。
        """
        try:
            self._mt_note(kind, **dict(fields))
        except Exception:
            pass

    def _on_fast_mt_error(
        self,
        row_id: int,
        message: str,
        *,
        rev: int | None = None,
        run_no: int | None = None,
        generation: int | None = None,
    ) -> None:
        """极速管线 final 级失败：严格校验 (run_no, rev, generation) 后记终态并提示。"""
        if run_no is not None and self._run_no > 0 and int(run_no) != self._run_no:
            self._mt_note(
                "mt_drop_stale",
                run=self._run_no,
                row=row_id,
                rev=rev,
                generation=generation,
                reason="stale_run_error",
                detail=str(message),
            )
            return
        with self._fast_push_lock:
            cur_pending_rev = self._fast_pending_finals.get(row_id)
            cur_pending_gen = self._fast_pending_gen.get(row_id)
        if rev is not None and cur_pending_rev is not None and int(rev) < cur_pending_rev:
            self._mt_note(
                "mt_drop_stale",
                run=self._run_no,
                row=row_id,
                rev=rev,
                current_rev=cur_pending_rev,
                generation=generation,
                reason="stale_rev_error",
                detail=str(message),
            )
            return
        if generation is not None and cur_pending_gen is not None and int(generation) < cur_pending_gen:
            self._mt_note(
                "mt_drop_stale",
                run=self._run_no,
                row=row_id,
                rev=rev,
                generation=generation,
                current_gen=cur_pending_gen,
                reason="stale_gen_error",
                detail=str(message),
            )
            return
        line = self._book.find(row_id)
        if line is not None:
            with line._lock:
                if rev is not None and int(rev) < line.rev:
                    self._mt_note(
                        "mt_drop_stale",
                        run=self._run_no,
                        row=row_id,
                        rev=rev,
                        current_rev=line.rev,
                        generation=generation,
                        reason="stale_rev_error",
                        detail=str(message),
                    )
                    return
                if (
                    generation is not None
                    and line.revision_gen > 0
                    and int(generation) < line.revision_gen
                ):
                    self._mt_note(
                        "mt_drop_stale",
                        run=self._run_no,
                        row=row_id,
                        rev=rev,
                        generation=generation,
                        current_gen=line.revision_gen,
                        reason="stale_gen_error",
                        detail=str(message),
                    )
                    return
                if rev is not None and not line.draft and line.translation and int(rev) <= line.mt_rev:
                    return
        self._clear_fast_pending(row_id, rev, run=run_no, generation=generation)
        self._fast_mt_failed_rows[row_id] = str(message)
        self._mt_note(
            "mt_fail",
            run=self._run_no,
            row=row_id,
            rev=rev,
            generation=generation,
            reason=str(message),
        )
        err_meta: dict = {"scope": "mt", "row": row_id, "reason": str(message), "run": self._run_no}
        if rev is not None:
            err_meta["rev"] = int(rev)
            err_meta["src_rev"] = int(rev)
        if generation is not None:
            err_meta["generation"] = int(generation)
        self._emit(
            Event(
                "error",
                row_id,
                f"顺句翻译失败（{message}）",
                meta=err_meta,
            )
        )

    def _is_gemini_pure_replay(self, seg_id: int, text: str) -> bool:
        """Gemini 跨段纯回放：新段开头整条都是上一段已交付文本（含标点差异）。"""
        sess = self._fast_src_session
        if sess is None or self.cfg.asr.provider != "gemini_transcribe":
            return False
        if seg_id <= sess.last_final[0]:
            return False
        overlap = sess.replay_prefix(seg_id, text)
        return bool(overlap) and not ip.delta(overlap, text)

    def _on_asr_raw_interim(self, text: str) -> None:
        """ASR WS 线程的 0ms 原始 interim 推送：只做 O(1) 转发，绝不阻塞。"""
        fast = self._fast_mt
        if fast is None or not text:
            return
        asr = self._asr
        # 若识别器存在待取队列/待处理修订/命中回放挂起（含 pending_replay_hold），
        # 严禁绕过进入快轨/锁定流程，避免串行污染或锁死回放内容。
        if self._asr_has_pending_or_replay_hold(asr):
            return
        # 一次性读取 (seg, seg_id)，绝不在 _begin() 中间态读到 seg=None 且 _seg_id 已加一。
        seg, seg_id = self._seg_snapshot()
        if seg is None:
            # 连续音频回合制（如 GeminiTranscribeAsr）下新句首包到达时主循环尚未执行 _begin()：
            # 预判下一段号（_seg_id + 1）直送快轨，绝不作为已证实父行写入 _delivery_to_row。
            if (
                getattr(asr, "continuous_audio", False)
                and getattr(asr, "uses_server_turns", False)
            ):
                next_id = seg_id + 1
                if next_id in self._retired_rows:
                    return
                # 新段首包若整条都是上一句末尾重放：直接丢弃，不浪费一次翻译。
                if self._is_gemini_pure_replay(next_id, text):
                    return
                self._push_fast_mt_interim_by_id(next_id, next_id, text)
            return
        if seg.id in self._seg_confirmed or seg.id in self._retired_rows:
            return
        if self._is_gemini_pure_replay(seg.id, text):
            return
        self._push_fast_mt_interim(seg, text)

    @staticmethod
    def _accepts_first_partial_mono(fn) -> bool:
        try:
            sig = inspect.signature(fn)
            return "first_partial_mono" in sig.parameters or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            return False

    def _push_fast_mt_interim_by_id(self, row_id: int, seg_id: int, text: str) -> None:
        fast = self._fast_mt
        if fast is None or not text:
            return
        if row_id in self._retired_rows:
            return
        if self._asr_has_pending_or_replay_hold(self._asr):
            return
        with self._fast_push_lock:
            last_id, last_text = self._fast_push_last
            if last_id == seg_id and last_text == text:
                return
            self._fast_push_last = (seg_id, text)
        first_mono = self._record_first_partial_mono(row_id) if text.strip() else None
        line = self._book.find(row_id)
        rev = line.rev if line is not None else 0
        vid = self._src_vid.get(row_id, 0)
        if first_mono is not None and self._accepts_first_partial_mono(fast.submit_interim):
            fast.submit_interim(row_id, seg_id, text, rev, vid, first_partial_mono=first_mono)
        else:
            fast.submit_interim(row_id, seg_id, text, rev, vid)

    def _push_fast_mt_interim(self, seg: "_Segment", text: str) -> None:
        """把当前段的最新可见原文直送 FastMtPipeline（绕开 120ms UI 节流）。"""
        fast = self._fast_mt
        if fast is None or not text:
            return
        asr = self._asr
        if self._asr_has_pending_or_replay_hold(asr):
            return
        if self._is_gemini_pure_replay(seg.id, text):
            return
        if (getattr(asr, "uses_server_turns", False)
                or getattr(asr, "independent_segments", False)):
            row_id = seg.id
        else:
            row_id = self._rows.row_of(seg.id)
            if row_id is None:
                # 拼行型识别器尚未通过 _preview_row 确定行归属，避免回退 seg.id 导致错行。
                return
        if row_id in self._retired_rows:
            return
        self._push_fast_mt_interim_by_id(row_id, seg.id, text)

    def start(self, capture: bool = True) -> None:
        with self._state_lock:
            if self.running:
                return
            if not self._stop_complete:
                raise RuntimeError("上一场仍在排空，请等待停止完成")
            need_prepare = self._asr is None
        # 装配（可能连网）放在锁外：不能拿状态锁等网络。
        if need_prepare:
            self.prepare()
        with self._state_lock:
            # 装配期间可能有人调过 invalidate/stop：再判一次，绝不并行开第二套线程。
            if self.running:
                return
            if not self._stop_complete:
                raise RuntimeError("上一场仍在排空，请等待停止完成")
            # ---- 认领本场：字段切换与线程创建都在锁内，stop() 只能看到完整的一場 ----
            self._stop.clear()
            self.running = True
            # 场次自增与帧闸门重置必须在 `_frame_lock` 里：采集回调也是在这把锁内
            # 「验 run + 入队」，否则旧回调验完 run 再入队时，帧会落进新场。
            with self._frame_lock:
                self._run_no += 1
                run = self._run_no
                # 新一场 = 新连接：前缀账不能沿用上一场（同一 provider 也不行，
                # 上一场的已交付文本和这一场的音频没有对应关系）。
                self._link_no += 1
                self._accept_frames = True
                # 不清 `_q`：回放允许先 `push()` 再 `start()`（基准/回归都这么用）。
                # 旧场的残留帧已由 loop 在 flush 前排完，闸门关闭后也不会再进来。
            # 绑定本场专属的 final 回调：旧场 ASR 在 close 后迟到时，
            # 回调里的 run 号对不上，直接隔离，不能写进新一场。
            self._mai_display = (0, "")
            self._mai_final_row = 0
            self._direct_drafts.clear()
            self._mai_draft_job = None
            self._interpreter = None
            self._fast_mt = None
            self._fast_src_session = None
            with self._fast_push_lock:
                self._fast_push_last = (-1, "")
            direct_turn = caps.uses_direct_turn_interp(self.cfg)
            if self._wants_spoken_interpreter():
                self._open_spoken_interpreter()
            mt_name = getattr(self._mt, "name", "")
            self._mai_draft_enabled = (
                not self._interpreter and self._fast_mt is None and mt_name != "passthrough" and (
                    (caps.uses_reading_first_mai_zh(self.cfg) and mt_name == "deepseek")
                    or (direct_turn and mt_name not in ("", "passthrough"))
                )
            )
            self._continuous_speech_onset = None
            self._continuous_speech_end = None
            if self._mt_audit_enabled:
                if caps.uses_reading_first_mai_zh(self.cfg):
                    provider = getattr(self._mt, "name", None) or self.cfg.mt.provider
                    if provider != "passthrough":
                        self._mt_audit = MtAudit(
                            self._lat.path.parent, provider, run,
                            prefix="mai-mt", asr="azure_mai_sdk", clock=self._clock,
                        )
                elif caps.uses_gemini_zh_audit(self.cfg) or caps.uses_direct_turn_interp(self.cfg):
                    provider = getattr(self._mt, "name", None) or self.cfg.mt.provider
                    if provider != "passthrough":
                        self._mt_audit = MtAudit(
                            self._lat.path.parent, provider, run,
                            prefix="gemini-mt", asr="gemini_transcribe", clock=self._clock,
                        )
                elif caps.uses_google_zh_audit(self.cfg):
                    provider = getattr(self._mt, "name", None) or self.cfg.mt.provider
                    if provider != "passthrough":
                        self._mt_audit = MtAudit(
                            self._lat.path.parent, provider, run,
                            prefix="google-mt", asr="google", clock=self._clock,
                        )
                elif caps.uses_qwen_zh_audit(self.cfg):
                    provider = getattr(self._mt, "name", None) or self.cfg.mt.provider
                    if provider != "passthrough":
                        self._mt_audit = MtAudit(
                            self._lat.path.parent, provider, run,
                            prefix="qwen-mt", asr="qwen_cloud_asr", clock=self._clock,
                        )
            self._bind_asr_final(run)
            # 新一场：生产者/翻译线程的停机状态全部重置
            self._stop_finalized = False
            self._stop_complete = True
            self._asr_closed = False
            self._invalidate_pending = False
            self._prod_done.clear()
            self._mt_exit_ok.clear()
            self._mt_busy = False
            self._mt_stop_signaled = False
            with self._live_caption_cv:
                self._live_caption_job = None
                self._live_caption_backlog.clear()
                self._live_caption_sent.clear()
                self._live_caption_out.clear()
                self._live_caption_inflight.clear()
                self._live_caption_last_at.clear()
                self._live_caption_row_vid.clear()
                self._live_caption_latest = (0, 0)
                self._live_caption_done = bool(self._interpreter or self._fast_mt) or not (
                    self._translate and caps.uses_live_caption_units(self.cfg))
            # 新一场：入站缓冲与 feeder 停机状态一并重置。旧场残留的 held/inbox
            # 不能流进新场（旧场 stop 已把它们转交完，这里只是兜底清空）。
            self._feeder_stop.clear()
            self._feeder_done.clear()
            self._feeder_held = None
            self._mt_inbox.clear()
            self._accept_finals = True
            self._closed_asr.clear()
            self._closed_asr_refs.clear()
            self._asr_inflight = 0
            self._mt_stale_dropped = 0
            self._stale_frames = 0
            self._mt_superseded.clear()
            # 新一场：上下文快照模式整窗作废（旧 deque 模式保持原样，不清空）
            self._new_session()
            # 重开时清掉上一轮的残留状态，否则会接着上一句继续断句
            self._src_vid.clear()
            self._src_last.clear()
            # 等待表与"显示安定"标记都属于上一场；不清会把旧段带进新场
            self._awaiting.clear()
            self._settled_awaiting.clear()
            self._clear_seg()
            with self._clock_lock:
                self._pending_clock_resets.clear()
                self._last_stream_end_fail_t = None
            self._server_turn_onset_t = None
            self._server_turn_id = None
            self._server_link_epoch = None
            self._server_clock_reset_turns.clear()
            self._server_clock_reset_count = 0
            with self._fast_push_lock:
                self._row_first_partial_mono.clear()
                self._fast_pending_finals.clear()
                self._fast_pending_gen.clear()
                self._fast_push_last = (-1, "")
            self._fast_mt_failed_rows.clear()
            self._fast_drain_report.clear()
            with self._publish_lock:
                self._delivery_to_row.clear()
                self._revision_conflicts.clear()
            # 行装配也要重置：上一场最后一句没标点时行还开着，
            # 不重置会把这一场的第一句接到上一场那行后面。
            self._rows = self._new_rows()
            self._caption_tail = self._caption_head = None
            self._delivered = ""
            self._delivered_seg = 0
            self._seg_prefix.clear()
            self._retired_rows.clear()
            self._delivered_phrases = []
            self._pol = caps.subtitle_policy(self.cfg.asr.provider)
            self._drain_deadline = 0.0
            self.dropped_frames = 0
            self.lag_ms_max = 0.0
            self._last_lag_ms = 0.0
            self._t_started = time.perf_counter()
            self._last_loud_t = 0.0
            self._last_stream_end_t = None
            self._last_stream_end_req_t = None
            self._silent_notified = False
            self._preroll.clear()
            if self._vad is not None:
                self._vad.reset()
            self._loop_t = threading.Thread(
                target=self._loop_thread, name="engine", daemon=True
            )
            # 两级队列：inbox -> feeder -> _mtq。feeder 先起，MT 后起，避免
            # 首条定稿已在 inbox 里却迟迟没人转交。
            self._feeder_t = threading.Thread(
                target=self._mt_feeder_loop, name="mt-feeder", daemon=True
            )
            self._mt_t = threading.Thread(target=self._mt_loop, name="mt", daemon=True)
            # 采集回调按场绑定：旧设备在 stopped 之后补交的帧/错误不能进新场。
            self._cap = None
            cap = None
            if capture:
                cap = AudioCapture(
                    self.cfg.audio,
                    lambda frame, _run=run: self._on_block_for(_run, frame),
                    lambda err, _run=run: self._on_error_for(_run, err),
                )
                self._cap = cap
            # 线程/设备在锁内启动，stop() 拿到的线程快照一定是活的
            if self._term_watch is not None:
                self._term_watch.reload(self.cfg)
                self._term_watch.start(run)
            self._loop_t.start()
            self._feeder_t.start()
            self._mt_t.start()
            if cap is not None:
                cap.start()
                self.device_name = cap.device_name
        self._emit(Event("status", text="started", meta={"device": self.device_name}))

    def stop(self, run: int | None = None, *, deadline: float | None = None) -> None:
        """停止当前场次。`run` 非空时只停**这一场**；`deadline` 为宿主单调绝对截止时间。

        后台 stop 线程可能在重开之后才真正执行（等待线程先超时返回、用户又开了
        新一场）。不带场次校验的话，这个迟到的请求会把第 2 场停掉。
        """
        # 认领停止：与 start() 共用一把短锁，只会有一个线程改 running/run_no/_stop_complete。
        # 抢不到锁的 start() 会看到 running=True 直接返回，不会在收尾中途再开一场。
        with self._state_lock:
            if not self.running:
                return
            if run is not None and run != self._run_no:
                return
            self.running = False
            self._stop_finalized = False
            self._stop_complete = False
            # 固定本场对象：后面关 ASR、通知 MT、发 stopped 全用这份快照，
            # 不再读“届时的当前值”——那可能已经是下一场了。
            ctx = _StopCtx(
                run=self._run_no,
                asr=self._asr,
                mt=self._mt,
                cap=self._cap,
                loop_t=self._loop_t,
                mt_t=self._mt_t,
                feeder_t=self._feeder_t,
                fast_mt=self._fast_mt,
                host_deadline=deadline,
            )
            # cap.join 最多 2s，这期间 loop 不能因为 `_stop` 就退——尾帧还在路上。
            # **先给截止时间再置 `_stop`**：反过来的话，音频线程可能正好在
            # “已停 + deadline 仍为 0”的空队列分支里直接 break，尾句不落稿也不 flush。
            self._drain_deadline = time.perf_counter() + 3.0
            self._stop.set()
        if self._term_watch is not None:
            # 采集尾帧与识别器 close() 仍可交付本场定稿。先停止草稿，不抢先关术语。
            self._term_watch.begin_drain()
        # 锁外做所有可能阻塞的事：停设备、join、close、通知。
        # 顺序很重要：先停生产者，再让消费者把队列里剩下的音频处理完。
        # 原来的顺序是 `_stop.set()` → 立刻退循环，采集线程最后补的那 0.5 秒静音
        # 和用户正在说的最后一句一起被丢掉：点了停止，最后一句永远等不到 final，
        # 屏幕上只有半条 partial，也没有译文。
        if ctx.cap:
            ctx.cap.stop()
            ctx.cap.join(timeout=2.0)
            stuck = ctx.cap.is_alive()
        else:
            stuck = False
        # 生产者已停：队列一空就收尾。只有设备卡死（join 超时）才给一点余量，
        # 否则每次停止都要白等一轮 deadline——那是把"稳"做成了"慢"。
        self._drain_deadline = time.perf_counter() + (1.0 if stuck else 0.0)
        # 先让音频线程收尾，再让 MT 退。`_stop` 只是“准备停”，MT 还要等
        # `_prod_done`/`_mt_exit_ok`：ASR 回调可能在音频线程退出、close 刷尾时再交付定稿。
        if ctx.mt_t:
            self._await_producer_then_drain(ctx, self._producer_timeout_s)
        else:
            self._finish_stop(ctx)

    # ------------------------------------------------------------------ 停机排空
    def _mt_pending(self) -> dict:
        """两级等待 + 在译的原子快照。只用于停机状态与探针。

        `queued` 是**两级等待合计**：`inbox(含 held) + _mtq`；`queued_finals`
        是其中定稿的部分（草稿不进 inbox，只可能在 `_mtq`）。读取在同一把
        `_mt_gate_lock` 下完成，转交/取件也在锁内提交，三者互斥。
        """
        with self._mt_gate_lock:
            inbox = len(self._mt_inbox) + (1 if self._feeder_held is not None else 0)
            with self._mtq.mutex:
                items = [it for it in self._mtq.queue if len(it) > 1 and it[1]]
            finals = sum(1 for it in items if not it[2])
            busy = int(self._mt_busy) + int(self._mai_draft_busy)
            drafts = int(self._mai_draft_job is not None)
        fast = self._fast_mt
        fast_pending = fast.pending if fast is not None else 0
        fast_finals = getattr(fast, "pending_finals", fast_pending) if fast is not None else 0
        return {
            "queued": inbox + len(items) + drafts + fast_pending,
            "queued_finals": inbox + finals + fast_finals,
            "inbox": inbox,
            "inflight": busy,
            "producer_alive": 1 if (self._loop_t and self._loop_t.is_alive()) else 0,
        }

    def _await_producer_then_drain(self, ctx: _StopCtx, timeout: float) -> None:
        """先等音频/ASR 生产者结束，再关识别器、通知 MT 退、等队列排空。

        原来只等 MT 2 秒：音频线程还在跑、或 ASR 回调还会交付定稿时，
        MT 先退出，迟到的定稿就永远没有消费者。生产者的等待超时也只发
        `draining`，不报 `stopped`；由 watcher 等它真正结束后再收尾。
        """
        t = ctx.loop_t
        deadline = time.perf_counter() + max(0.0, timeout)
        next_report = 0.0
        while t is not None and t.is_alive():
            now = time.perf_counter()
            if now >= deadline:
                self._emit(
                    Event(
                        "status",
                        text="draining",
                        meta={**self._mt_pending(), "timeout": True, "run": ctx.run},
                    )
                )
                threading.Thread(
                    target=self._finish_after_producer,
                    args=(ctx, t),
                    name="producer-drain",
                    daemon=True,
                ).start()
                return
            if now >= next_report:
                self._emit(
                    Event(
                        "status",
                        text="draining",
                        meta={**self._mt_pending(), "timeout": False, "run": ctx.run},
                    )
                )
                next_report = now + 0.25
            t.join(timeout=0.05)
        self._prod_done.set()
        self._close_asr(ctx)
        self._signal_mt_stop(ctx)
        self._await_mt_drain(ctx, self._mt_drain_timeout_s)

    def _finish_after_producer(self, ctx: _StopCtx, t: threading.Thread) -> None:
        t.join()
        self._prod_done.set()
        self._close_asr(ctx)
        self._signal_mt_stop(ctx)
        self._await_mt_drain(ctx, self._mt_drain_timeout_s)

    def _close_asr_instance(self, asr) -> None:
        """关闭一个识别器实例；**同一实例只关一次**。

        降级会关掉被替换的旧实例，停止收尾又会关 `_StopCtx` 里那个——
        没有这层记账，旧实例被关两次、降级装上的新实例反而一次没关。
        """
        if asr is None:
            return
        with self._close_lock:
            key = id(asr)
            if key in self._closed_asr:
                return
            self._closed_asr.add(key)
            # 留引用：否则实例被回收后 id 可能复用，导致新实例被误判为“已关”
            self._closed_asr_refs.append(asr)
            if len(self._closed_asr_refs) > 16:
                self._closed_asr_refs.pop(0)
        if hasattr(asr, "close"):
            try:
                asr.close()
            except Exception:
                pass

        self._collect_recheck_usage(asr)

    def _collect_recheck_usage(self, asr) -> None:
        collect = getattr(asr, "take_extra_audio_seconds", None)
        if collect:
            self._usage.add(asr.name, collect())

    def _close_asr(self, ctx: _StopCtx) -> None:
        """关本场识别器（可能阻塞）。只关一次；用认领时的引用，不读当前 `_asr`。"""
        with self._close_lock:
            if self._asr_closed:
                return
            self._asr_closed = True
        self._close_asr_instance(ctx.asr)

    def _drop_pending_frames(self) -> None:
        """丢掉本场队列里没被消费的帧：它们属于旧场，不能流进下一场。"""
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                return
            self._stale_frames += 1

    def _signal_mt_stop(self, ctx: _StopCtx) -> None:
        """生产者已结束、识别器已关，才关接收闸并放 feeder/MT 走完。

        `_feeder_stop` 必须等到这里（`close()` 返回之后）才置：停止刚发起、
        close 还没交尾包时，「inbox 空 + 无 held + 在途 0」可能同时成立，
        提前置会让 feeder 退掉，下一刻到达的尾包就没人转交（B1a）。
        """
        if self._mt_stop_signaled:
            return
        self._mt_stop_signaled = True
        # 先关两道闸：close 已返回，之后到达的 ASR 回调/采集帧一律隔离；
        # 再通知 feeder 转入退出流程、放 MT 退出。
        with self._mt_gate_lock:
            self._accept_finals = False
            self._feeder_stop.set()
            self._mai_draft_job = None
            self._mt_inbox_cv.notify_all()
        with self._frame_lock:
            self._accept_frames = False
        # 到这一步 loop 已 flush 并退出，队列理论上是空的；仍清一次作兜底。
        self._drop_pending_frames()
        self._mt_exit_ok.set()
        # 哨兵只作尽力唤醒：`_mtq` 满时丢掉也不能影响排空，MT 每 10ms 轮询。
        try:
            self._mtq.put_nowait((0, "", False, time.perf_counter(), 0, 0))
        except queue.Full:
            pass

    def _await_mt_drain(self, ctx: _StopCtx, timeout: float = 2.0) -> None:
        """等翻译线程把队列排空；超时就报「仍在排空」，不报 stopped。

        `stopped` 必须等线程真正退出才发：原来 2 秒 join 一到就报停止，
        但队列里可能还有定稿，界面会允许重开，宿主退出时这些定稿就没了。
        """
        t = ctx.mt_t
        deadline = time.perf_counter() + max(0.0, timeout)
        next_report = 0.0
        fast = ctx.fast_mt or self._fast_mt
        if fast is not None:
            # 极速管线：若有宿主绝对截止时间，则并发等待在途终译至其截止时间且不超过宿主剩余预算；
            # 无宿主 deadline 时保持调用方传入的 timeout（兼容单测与探针）。
            t_drain0 = time.perf_counter()
            host_dl = getattr(ctx, "host_deadline", None)
            if host_dl is not None:
                host_rem = max(0.0, float(host_dl) - time.monotonic())
                stage_b = float(getattr(fast, "stage_budget_s", 2.8) or 2.8)
                inflight_fn = getattr(fast, "max_inflight_deadline_remaining", None)
                inflight_rem = float(inflight_fn()) if callable(inflight_fn) else 0.0
                target_wait = max(float(timeout), (inflight_rem + 0.35) if inflight_rem > 0 else (stage_b + 0.4))
                drain_budget = min(host_rem, target_wait)
            else:
                drain_budget = max(0.0, float(timeout))
            drain_ok = bool(fast.drain(timeout=drain_budget))
            drain_ms = round((time.perf_counter() - t_drain0) * 1000.0, 1)
            pending_finals = int(getattr(fast, "pending_finals", 0))
            unfinished_tasks = list(getattr(fast, "unfinished_shutdown_tasks", ()) or ())
            deliv_fn = getattr(fast, "delivery_report", None)
            deliv_rep = dict(deliv_fn()) if callable(deliv_fn) else {}
            all_latest_settled = bool(deliv_rep.get("all_latest_settled", drain_ok and not unfinished_tasks))
            delivery_complete_ok = bool(
                drain_ok
                and not unfinished_tasks
                and deliv_rep.get("delivery_complete_ok", drain_ok and pending_finals == 0)
            )
            self._fast_drain_report = {
                "run": ctx.run,
                "ok": bool(drain_ok and not unfinished_tasks),
                "drain_ms": drain_ms,
                "pending_finals": pending_finals,
                "unfinished_tasks": unfinished_tasks,
                "all_latest_settled": all_latest_settled,
                "delivery_complete_ok": delivery_complete_ok,
                "deliveries": deliv_rep.get("deliveries", {}),
            }
            self._mt_note(
                "mt_fast_drain",
                run=ctx.run,
                ok=bool(drain_ok and not unfinished_tasks),
                drain_ms=drain_ms,
                pending_finals=pending_finals,
                unfinished_count=len(unfinished_tasks),
                all_latest_settled=all_latest_settled,
                delivery_complete_ok=delivery_complete_ok,
            )
            if self._fast_mt is fast:
                self._fast_mt = None
                self._fast_src_session = None
        while t is not None and t.is_alive():
            now = time.perf_counter()
            if now >= deadline:
                self._emit(
                    Event(
                        "status",
                        text="draining",
                        meta={**self._mt_pending(), "timeout": True, "run": ctx.run},
                    )
                )
                threading.Thread(
                    target=self._drain_watch,
                    args=(ctx, t),
                    name="mt-drain",
                    daemon=True,
                ).start()
                return
            if now >= next_report:
                self._emit(
                    Event(
                        "status",
                        text="draining",
                        meta={**self._mt_pending(), "timeout": False, "run": ctx.run},
                    )
                )
                next_report = now + 0.25
            t.join(timeout=0.05)
        self._finish_stop(ctx)

    def _drain_watch(self, ctx: _StopCtx, t: threading.Thread) -> None:
        t.join()
        self._finish_stop(ctx)

    def _collect_unconfirmed_rows(self, fast_rep: dict) -> dict[int, str]:
        """逐行核对已确认源文的终译结案状态，绝不把队列为零等同于已交付或 UI 上屏确认。"""
        unconfirmed: dict[int, str] = {}
        need_mt = bool(
            self._translate
            and self._mt is not None
            and getattr(self._mt, "name", "") != "passthrough"
        )
        deliveries = dict(fast_rep.get("deliveries") or {}) if isinstance(fast_rep, dict) else {}
        for snap in self._book.snapshot_lines():
            rid = int(snap["row_id"])
            if rid in self._retired_rows:
                continue
            if snap["placeholder"]:
                continue
            src = (snap["confirmed_source"] or snap["source"] or "").strip()
            if not src:
                continue
            if rid in self._fast_mt_failed_rows:
                unconfirmed[rid] = str(self._fast_mt_failed_rows[rid])
                continue
            if rid in self._revision_conflicts:
                unconfirmed[rid] = "revision_conflict"
                continue
            if not snap.get("source_confirmed", True):
                unconfirmed[rid] = "source_unconfirmed"
                continue
            if need_mt:
                tr = (snap["translation"] or "").strip()
                rev = int(snap["rev"])
                mt_rev = int(snap["mt_rev"])
                drec = deliveries.get(f"{rid}:{rev}")
                if not tr:
                    reason = str((drec or {}).get("status") or "missing_final_translation")
                    unconfirmed[rid] = reason
                elif snap["draft"]:
                    unconfirmed[rid] = "draft_only"
                elif mt_rev < rev:
                    reason = str((drec or {}).get("status") or "stale_translation_rev")
                    unconfirmed[rid] = reason
        return unconfirmed

    def _finish_stop(self, ctx: _StopCtx) -> None:
        """排空完成后的收尾：关识别器、落用量、发 stopped。只做一次。"""
        with self._stop_lock:
            if self._stop_finalized:
                return
            self._stop_finalized = True
        # 兜底：没有 MT 线程的路径不会经过 `_signal_mt_stop`，这里再关一次帧闸门。
        with self._frame_lock:
            self._accept_frames = False
        self._drop_pending_frames()
        # close() 可能阻塞；这期间 `draining` 必须保持 True，不能 allow start()。
        self._close_asr(ctx)
        # 关掉的识别器不能再复用（`_closed=True` 之后不会再重连）。
        # 只摘**本场**的引用：万一期间已经被换成新实例，那是新场的，不能动。
        if self._asr is ctx.asr:
            self._asr = None
        # 兜底关闭本场极速管线（防止无 mt_t 路径跳过 _await_mt_drain 导致后台线程泄漏）。
        fast = ctx.fast_mt
        if fast is not None:
            if not getattr(fast, "closed", False):
                try:
                    fast.drain(timeout=2.0)
                except Exception:
                    try:
                        fast.close()
                    except Exception:
                        pass
            if self._fast_mt is fast:
                self._fast_mt = None
                self._fast_src_session = None
        self._mt_busy = False
        # feeder 正常情况下已由 MT 退出条件（`_feeder_done`）保证退出；
        # 这里兜底 join，避免没有 MT 线程的路径留下孤儿转交线程。
        feeder = ctx.feeder_t
        if feeder is not None and feeder.is_alive():
            feeder.join(timeout=0.5)
        if self._term_watch is not None:
            self._term_watch.stop(deadline=ctx.host_deadline)
        if self._invalidate_pending:
            # 排空期间调用过 invalidate：现在线程已退，才能安全丢掉旧 MT。
            if self._mt is ctx.mt:
                self._mt = None
            self._invalidate_pending = False
        if self._dedupe_strip:
            # close() 期间交付的独立尾句来不及等下一次静默扫描。
            with self._fin_lock:
                tail_ids = [
                    sid for seg, _, _ in self._awaiting.values() for sid in seg.aliyun_tail_ids
                ]
            for sid in tail_ids:
                self._seal(sid)
        try:
            self._usage.save(force=True)
        except Exception:
            pass
        # 摘要生成期间 `_stop_complete` 仍为 False：start() 不能抢跑。
        # 摘要算完才交接启动许可；stopped 带**本场**run，界面能忽略旧场迟到通知。
        if self._mt_audit is not None:
            self._mt_audit.note("drained", run=ctx.run, **self.pending)
            self._mt_audit.close()
            self._mt_audit = None
        summary = self._lat.summary()
        fast_rep = self._fast_drain_report if self._fast_drain_report.get("run") == ctx.run else {}
        pending_now = self.pending
        unconfirmed_rows = self._collect_unconfirmed_rows(fast_rep)
        if fast_rep:
            mt_drain_ok = bool(fast_rep.get("ok"))
            unfinished_tasks = list(fast_rep.get("unfinished_tasks") or ())
            all_latest_settled = bool(fast_rep.get("all_latest_settled", mt_drain_ok))
            delivery_complete_ok = bool(
                mt_drain_ok
                and all_latest_settled
                and not unfinished_tasks
                and fast_rep.get("delivery_complete_ok", False)
                and not self._fast_mt_failed_rows
                and not unconfirmed_rows
            )
        else:
            mt_drain_ok = pending_now.get("queued_finals", 0) == 0
            unfinished_tasks = []
            all_latest_settled = mt_drain_ok
            delivery_complete_ok = bool(
                mt_drain_ok
                and all_latest_settled
                and not self._fast_mt_failed_rows
                and not unconfirmed_rows
            )
        stop_report = {
            "run": ctx.run,
            "thread_exited": True,
            "mt_drain_ok": mt_drain_ok,
            "delivery_complete_ok": delivery_complete_ok,
            "all_latest_settled": all_latest_settled,
            "unfinished_tasks": unfinished_tasks,
            "unconfirmed_rows": unconfirmed_rows,
            "ui_caption_confirmed": False,
            "failed_rows": dict(self._fast_mt_failed_rows),
        }
        with self._state_lock:
            self._stop_reports[ctx.run] = stop_report
            if len(self._stop_reports) > 8:
                for old_run in sorted(self._stop_reports)[:-8]:
                    self._stop_reports.pop(old_run, None)
            self._stop_complete = True
            self._stop_done[ctx.run] = time.monotonic()
            # 只留最近几场：长进程跑很多轮时别无限长
            if len(self._stop_done) > 8:
                for old_run in sorted(self._stop_done)[:-8]:
                    self._stop_done.pop(old_run, None)
        self._emit(
            Event(
                "status",
                text="stopped",
                meta={
                    "summary": summary,
                    "drained": True,
                    "run": ctx.run,
                    "mt_drain_ok": mt_drain_ok,
                    "delivery_complete_ok": delivery_complete_ok,
                    "all_latest_settled": all_latest_settled,
                    "unfinished_tasks": unfinished_tasks,
                    "unconfirmed_rows": unconfirmed_rows,
                    "ui_caption_confirmed": False,
                },
            )
        )

    def invalidate(self) -> None:
        """配置变更后调用：丢掉已构建的供应商实例，下次 start 重新装配。"""
        if self.draining:
            # 旧识别器还在 close/排空，提前摘引用会让 _close_asr 找不到它；
            # 旧 MT 也还在消费队列。等 _finish_stop 收尾后再清。
            self._invalidate_pending = True
            return
        if not self.running:
            self._close_asr_instance(self._asr)
        self._asr = None
        self._mt = None
        if self._term_watch is not None:
            self._term_watch.stop()

    def reload_terms_config(self) -> None:
        """术语配置保存后刷新：重读术语表、重新判定模式是否启用旁路。"""
        if self._term_watch is not None:
            self._term_watch.reload(self.cfg, reload_glossary=True)

    def terms_glossary_status(self) -> tuple[int, str]:
        if self._term_watch is None:
            return 0, ""
        return self._term_watch.glossary_status()

    def _on_terms_event(self, row_id: int, meta: dict, mode: str) -> None:
        if meta.get("run") != self._run_no or row_id in self._retired_rows:
            return
        if not self.running and not self.draining:
            return
        self._emit(Event("terms", row_id, "", meta=dict(meta)))

    def provider_name(self) -> str:
        """当前真正在跑的引擎名（降级后要反映降级目标，不是配置里那个）。"""
        return getattr(self._asr, "name", "") or self.cfg.asr.provider

    @property
    def usage(self) -> UsageTracker:
        return self._usage

    @property
    def prepared(self) -> bool:
        return self._asr is not None

    @property
    def run_no(self) -> int:
        """当前场次号；stopped 事件里的旧场通知可据此忽略。"""
        return self._run_no

    @property
    def pending(self) -> dict:
        """停机还没结案的量。宿主超时时用它报 `queued_finals`。"""
        return self._mt_pending()

    def last_stop_report(self, run: int | None = None) -> dict:
        """返回指定场次（默认当前场）的分层停机账本（线程退出 / 内部排空 / 业务交付）。"""
        target = self._run_no if run is None else int(run)
        with self._state_lock:
            rep = self._stop_reports.get(target)
            return dict(rep) if rep is not None else {}

    def wait_drained(
        self,
        deadline: float | None = None,
        run: int | None = None,
        poll: float = 0.02,
    ) -> bool:
        """等**本场**排空完成。`deadline` 是 `time.monotonic()` 绝对时刻。

        与 `draining` 的区别：这里还要判“是不是同一场”。两个边界：

        1. `stop()` 刚发起、还没认领时，`running` 仍是 True、`_stop_complete`
           仍是 True（运行中的初值）。只看后者会立刻误判“已排空”，所以必须
           同时要求 `not running`；两个字段都在 `_state_lock` 里读，看不到
           认领的中间态。
        2. 等待期间如果已经开了新一场（`run_no` 变了），说明本场早就结束，
           直接返回 True，不要卡在新场里。

        `deadline` 由宿主在**发起停止时**一次算好，覆盖生产者等待、`close()`、
        MT 排空和收尾；不要在这里再叠一个“每段各 N 秒”。
        """
        target = self._run_no if run is None else run
        while True:
            with self._state_lock:
                done_at = self._stop_done.get(target)
                if self._run_no != target:
                    # 本场已经结束并开了新场：有完成时间就按它判，没记录算结束
                    return True if done_at is None else (
                        deadline is None or done_at <= deadline
                    )
                if not self.running and self._stop_complete:
                    if deadline is None or done_at is None:
                        return True
                    # **用实际完成时刻**判，不是“现在看到它完成了”——
                    # 轮询被调度拖到 deadline 之后才回来时，不能把超时报成成功。
                    return done_at <= deadline
            if deadline is not None and time.monotonic() >= deadline:
                return False
            time.sleep(max(0.001, poll))

    @property
    def draining(self) -> bool:
        """已 stop 但排空/收尾还没完成。此时不能重开，也不能报 stopped。

        `close()` 可能阻塞；`_stop_complete` 在 close/落盘/发事件全部结束后才置真。
        只看线程是否 alive 不够：线程早退了，收尾还卡在 close 里。
        """
        return bool(not self.running and not self._stop_complete)

    # ------------------------------------------------------------------ 外部输入
    def push(self, samples: np.ndarray) -> None:
        """供文件回放/测试直接灌音频，绕过采集线程。

        必须按 block_frames 切块：VAD 是按"每次 process = 一帧 block_ms"计时的，
        长度不齐的数组会让断句时序整体错位（最初这里就吃过这个亏）。
        """
        if not self._accept_frames and not self.running:
            self._stale_frames += 1
            return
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
    def _on_block_for(self, run: int, frame: Frame) -> None:
        """按场绑定的采集回调：旧设备在 stopped 之后补交的帧不能进新场。

        **验场、入队必须在同一把 `_frame_lock` 里**：分开做的话，旧设备回调
        验完 run 后被暂停，新一场把 run 加上去，它恢复时这一帧就落进了新场
        的队列。只判 run 也不够：停止宽限期内 `_accept_frames` 还开着（尾帧
        要收），收尾关闸后才拒收。
        """
        with self._frame_lock:
            if run != self._run_no or not self._accept_frames:
                self._stale_frames += 1
                return
            observer = self.audio_observer
            if observer is not None:
                observer(frame)
            self._put_frame(frame)

    def _put_frame(self, frame: Frame) -> None:
        try:
            self._q.put_nowait(frame)
        except queue.Full:
            # 丢可以，但要记账：原来这里 pass，掉帧只有 backlog 一个间接痕迹，
            # 事后谁也说不清"少的那几句"是识别不准还是根本没送进去。
            self.dropped_frames += 1

    def _on_block(self, frame: Frame) -> None:
        """无场次的旧入口（回放/测试）。正常采集走 `_on_block_for`。"""
        self._put_frame(frame)

    def _on_error_for(self, run: int, e: Exception) -> None:
        """设备错误同样按场绑定：旧场设备在 stopped 后报错，不能刷到新场界面。"""
        with self._frame_lock:
            if run != self._run_no or not self._accept_frames:
                self._stale_frames += 1
                return
        # 锁内只判场次；写日志/通知订阅者在锁外——慢日志不能拖住帧入队和关闸。
        # 事件自带 `run`，万一这期间换了场，界面也会按场过滤掉。
        self._on_error(e, run)

    def _on_error(self, e: Exception, run: int | None = None) -> None:
        self.error = f"{type(e).__name__}: {e}"
        meta: dict = {"scope": "capture"}
        if run is not None:
            # 界面据此过滤旧场设备错误：场次对不上就整条忽略
            meta["run"] = run
        self._emit(Event("error", text=self.error, meta=meta))

    # ------------------------------------------------------------------ 主循环
    def _loop_thread(self) -> None:
        """音频生产者的线程壳：退出时置 `_prod_done`；MT 还要等 ASR close 完。

        不能直接在 `_loop()` 的两个 break 前各写一次：异常退出也要置位，
        否则 MT 会一直等一个已经不存在的生产者。
        """
        try:
            self._loop()
        finally:
            self._prod_done.set()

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
                    # 到点：先在同一把帧锁里关闸（此后不会再有新帧进来），
                    # 再把**已经收下**的帧全部处理完，最后才 flush。顺序反了
                    # 就会「宽限期内已入队的帧还躺在队列里，被收尾当残留清掉」。
                    with self._frame_lock:
                        self._accept_frames = False
                    self._consume_received()
                    self._flush_on_stop(now)
                    break
                # 还在停机宽限期：`_stop` 已置位也不能立刻退——采集设备卡死时
                # 最后几帧可能稍后才到，必须等到 `_drain_deadline` 再 flush。
                if self._stop.is_set() and not self._drain_deadline:
                    break
                self._maybe_end_on_gap()
                # 句间静音期是结算指标的最佳时机：这时没有音频要处理
                self._sweep_awaiting(now)
                continue
            now = time.perf_counter()
            self._consume_frame(frame, now)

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
                            "backlog_ms": round(self._q.qsize() * self.cfg.audio.block_ms),
                            "decode_ms": round(getattr(self._asr, "last_decode_ms", 0.0), 1),
                            "device": self.device_name,
                            "block_ms": self.cfg.audio.block_ms,
                            "dropped_frames": self.dropped_frames,
                            "dropped_ms": round(
                                self.dropped_frames * self.cfg.audio.block_ms
                                + float(getattr(self._asr, "dropped_ms", 0.0))
                            ),
                            "lag_ms": round(self._last_lag_ms),
                            "lag_max_ms": round(self.lag_ms_max),
                        },
                    )
                )

    def _consume_frame(self, frame: Frame, now: float) -> None:
        """单帧消费：算滞后、记 backlog、交给 VAD/识别。"""
        lag_ms = max(0.0, (now - frame.t) * 1000)
        self._last_lag_ms = lag_ms
        self.lag_ms_max = max(self.lag_ms_max, lag_ms)
        backlog_ms = self._q.qsize() * self.cfg.audio.block_ms
        self._last_block_t = now
        try:
            self._process(frame, now, backlog_ms)
        except Exception as e:  # 单帧异常不能拖垮整条链路
            self._emit(Event("error", text=f"{type(e).__name__}: {e}", meta={"scope": "loop"}))

    def _consume_received(self) -> None:
        """把关闸前已收下的帧处理完（停止收尾用）。

        必须在 `_accept_frames=False` 之后调用：闸门开着时一直有新帧进队，
        这里永远排不完。
        """
        while True:
            try:
                frame = self._q.get_nowait()
            except queue.Empty:
                return
            self._consume_frame(frame, time.perf_counter())

    def _process_continuous(self, frame: Frame, wall: float, backlog_ms: float) -> None:
        """连续音频直通：每帧真实音频都送 Gemini，回合边界只认服务端 final。"""
        # 先在管线线程消费 SDK/WS 线程投递的时钟重置回执（不跨线程直接清新回合）。
        self._drain_clock_resets()
        asr = self._asr
        try:
            arr = np.asarray(frame.pcm, dtype=np.float32).reshape(-1)
            if arr.size and float(np.sqrt(np.mean(arr * arr))) > 0.02:
                self._last_loud_t = wall
        except Exception:
            pass
        # 旁路只读 VAD：只跟踪本地能量停顿，**绝不拦截上行音频**。
        # 它的唯一用途是判断"讲者停了"，向服务端补一个官方 Hybrid VAD 收口信号。
        vad_res = None
        if self._vad is not None:
            try:
                vad_res = self._vad.process(frame.pcm, frame.t)
            except Exception:
                vad_res = None
        if vad_res is not None:
            if vad_res.started:
                self._continuous_speech_onset = vad_res.onset_t
                self._mt_note(
                    "speech_onset",
                    run=self._run_no,
                    t_onset=vad_res.onset_t,
                    t_audio=frame.t,
                )
            elif vad_res.ended:
                self._continuous_speech_end = vad_res.end_t
        if (self._interpreter and vad_res is not None and vad_res.soft_break
                and backlog_ms < 250):
            # 与普通链路一致：停顿时让顺句试译的 Offer 采用更短的等待档位。
            self._interpreter.pause_until = wall + 0.45
        self._usage.add(self.provider_name(), len(frame.pcm) / max(1, self.cfg.audio.samplerate))
        text = asr.accept(frame.pcm)
        flag = bool(asr.take_sentence_flag()) if hasattr(asr, "take_sentence_flag") else False
        seg = self._active_seg()
        if seg is not None and seg.id in self._retired_rows:
            # 网络回调只退役旧预览。由音频线程给后续真实发言分配新段号。
            self._clear_seg(expected=seg)
            seg = None
        if seg is None:
            if not text and not flag:
                return
            known_onset = self._continuous_speech_onset
            if known_onset is not None and known_onset <= frame.t:
                self._continuous_speech_onset = None
                seg = self._begin(known_onset, frame.t, onset_known=True, t_audio_frame=frame.t)
            else:
                # 连续音频路径在无可靠语音边界时禁止拿建行时刻冒充开口时间。
                seg = self._begin(frame.t, frame.t, onset_known=False, t_audio_frame=frame.t)
        if seg is None:
            return
        if flag:
            if text:
                seg.text = text
            # take_sentence_flag() 只表示有待取件，不再一律推断为软切；
            # 真实来源（soft_cut / server_final）在 _finalize_async 中按 meta 精确归属。
            self._finalize(frame.t, keep_vad=True, cut=True)
            return
        with self._clock_lock:
            last_fail_t = self._last_stream_end_fail_t
        cooldown_ok = (
            (self._last_stream_end_t is None or wall - self._last_stream_end_t >= HYBRID_VAD_COOLDOWN_S)
            and (last_fail_t is None or wall - last_fail_t >= HYBRID_VAD_COOLDOWN_S)
            and (self._last_stream_end_req_t is None or wall - self._last_stream_end_req_t >= HYBRID_VAD_COOLDOWN_S)
        )
        if (vad_res is not None
                and hasattr(asr, "notify_speech_end")
                and (not hasattr(asr, "has_open_interim") or asr.has_open_interim())
                and cooldown_ok):
            # 区分未初始化（None）与合法音频时间 t=0.0，避免 t=0 被误判为未初始化。
            onset = seg.t_onset if self._server_turn_onset_t is None else self._server_turn_onset_t
            age = frame.t - onset
            pause_trigger = (
                vad_res.ended
                or (age >= HYBRID_VAD_LONG_AGE_S and vad_res.soft_break
                    and ends_with_sentence(seg.text))
                or (age >= HYBRID_VAD_PAUSE_FORCE_S and vad_res.soft_break)
            )
            if pause_trigger:
                # 只发官方的 audioStreamEnd，不在本地强切：服务端随后返回权威
                # final 自然收口，避免占位闪回与切碎下一句开头。
                has_receipt = hasattr(asr, "bind_stream_audit")
                try:
                    asr.notify_speech_end()
                except Exception:
                    # 发送异常只进入失败退避，绝不清零服务端回合时钟。
                    with self._clock_lock:
                        self._last_stream_end_fail_t = wall
                else:
                    if has_receipt:
                        # 仅记录请求退避防风暴，真实清零与 _last_stream_end_t 更新
                        # 只由 A4 的 asr_stream_end_sent 实写成功回执驱动。
                        self._last_stream_end_req_t = wall
                        self._drain_clock_resets()
                    else:
                        self._last_stream_end_t = wall
                        self._server_turn_onset_t = None
                        self._server_clock_reset_count += 1
        if not text:
            return
        seg.t_last_audio = frame.t
        if text == seg.text and seg.last_shown:
            self._maybe_provisional(seg, wall)
            return
        if self._server_turn_onset_t is None and text != seg.text:
            self._server_turn_onset_t = frame.t
        seg.text = text
        # WP-2：不等 120ms UI 节流，ASR 一吐字就直送极速翻译管线（0ms 派发）。
        self._push_fast_mt_interim(seg, text)
        timing = self._timings.get(seg.id)
        is_first = timing is not None and not timing.t_first_partial
        now = time.perf_counter()
        immediate_partial = getattr(asr, "continuous_audio", False) and getattr(asr, "uses_server_turns", False)
        if text != seg.last_shown and (is_first or immediate_partial or now - seg.last_emit_t >= 0.12):
            if is_first:
                timing.t_first_partial = now
            seg.last_emit_t = now
            seg.last_shown = text
            row_id, row_text = self._preview_row(seg.id, text)
            if is_first:
                timing.row_id = row_id
                self._mt_note(
                    "asr_first_partial",
                    run=self._run_no,
                    row=row_id,
                    seg=seg.id,
                    onset=timing.t_onset if timing.onset_known else None,
                    onset_known=timing.onset_known,
                    t_audio_frame=timing.t_audio_frame,
                )
            if row_text.strip():
                self._record_first_partial_mono(row_id, now)
            self._emit(
                Event(
                    "partial",
                    row_id,
                    row_text,
                    meta={
                        "seg": seg.id,
                        "decode_ms": round(getattr(asr, "last_decode_ms", 0.0), 1),
                        "backlog_ms": round(backlog_ms),
                        "vid": self._src_vid_for(row_id, row_text),
                    },
                )
            )
        self._maybe_provisional(seg, now)

    def _process(self, frame: Frame, wall: float, backlog_ms: float) -> None:
        if getattr(self._asr, "continuous_audio", False):
            self._process_continuous(frame, wall, backlog_ms)
            return
        # 段内一切时间戳都用**采集时刻**：主循环偶尔被占住时，
        # 用消费时刻会把句子起点整体推后，测出来的延迟跟着失真。
        now = frame.t
        res = self._vad.process(frame.pcm, now)
        if self._interpreter and res.soft_break and backlog_ms < 250:
            # The recognizer can lag the audio by a few frames. Never force
            # a cut, a turn change, or closure of a pending term on silence.
            self._interpreter.pause_until = wall + 0.45
        if res.db > self.cfg.vad.floor_db + 6:
            self._last_loud_t = wall
        self._preroll.append(frame)

        seg = self._active_seg()
        if seg is None:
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
        seg = self._active_seg()
        if seg is None:
            return
        if getattr(self._asr, "uses_server_turns", False):
            if self._punct_end():
                self._roll(now, cut=True)
            elif self._vad.in_speech:
                seg.quiet_since = None
            elif seg.quiet_since is None:
                seg.quiet_since = res.end_t if res.ended else now
            elif now - seg.quiet_since >= getattr(self._asr, "server_turn_grace_s", 2.0):
                # 服务没交付时仍可收尾，显示草稿，迟到定稿回原段补齐。
                self._finalize(seg.quiet_since, keep_vad=False, cut=True)
            if res.ended and hasattr(self._asr, "notify_speech_end"):
                self._asr.notify_speech_end()
            return
        if self._pol.pause_window_s:
            ms = self.cfg.audio.block_ms
            seg.peak_db = max(res.db, seg.peak_db - 0.004 * ms)
            if not seg.soft_pause_ms:
                seg.pause_peak_db = seg.peak_db
            drop = 9 if seg.soft_pause_ms else 13
            seg.soft_pause_ms = seg.soft_pause_ms + ms if seg.pause_peak_db - res.db >= drop else 0
        if res.ended:
            self._finalize(res.end_t, keep_vad=False)
        elif self._punct_end():
            # 句子在标点处收口：主动切段，让译文有机会定稿。
            # 走 `_roll` 而不是 `_finalize`：`_roll` 会立刻开新段并记住
            # 已交付的文本，下个 partial 才能把重复的前缀剥掉。
            self._roll(now)
        elif now - seg.t_onset > self.max_segment_s:
            # 中文硬切**等一个软停顿再切**：6 秒那一刀常落在词中间
            # （"嫉妒" → "极。/妒？"），等到 ≥200ms 的停顿，切点就在
            # 词/短语边界。最多多等 1.5 秒，等不到就照切。
            # 英文不等（`cut_grace_ms` 已经把最后一个词追回来了，
            # 而且词间有空格，劈开也能读）。
            age = now - seg.t_onset
            if self._pol.pause_window_s:
                # 连续讲话先等真实短停顿，未完的连接词再等下一次机会。
                raw_text = seg.text.rstrip()
                tail = raw_text.rstrip(".。！？!?，, ")
                window = (
                    self._pol.pause_window_s_cjk
                    if self._rows.cjk and self._pol.pause_window_s_cjk
                    else self._pol.pause_window_s
                )
                within_window = age < self.max_segment_s + window
                if self._rows.cjk:
                    # 中文连续讲话的气口通常只有 180–350ms（快语速辩论里 20 秒内
                    # 几乎没有 420ms 以上跌落）；且中文句末常以「的/们」收口，不能拿
                    # 英文/全表 `open_tail` 拦住，否则会拖满 24 秒攒出 200 字不分段。
                    if within_window:
                        required_ms = 260 if age < self.max_segment_s + 2.0 else 180
                    else:
                        required_ms = 140
                    # 慢模型（chirp_3）可能尚未给草稿；Google long 会在每个 interim 末尾
                    # 挂临时句号，必须剥掉标点后检查悬空连词/引语词，避免把「可是」「我问」「对方说」劈在句尾。
                    clean_tail = raw_text.rstrip(".。！？!?，；;,、 ")
                    complete = bool(clean_tail) and not (
                        clean_tail.endswith((
                            "可是", "但是", "因为", "所以", "如果", "虽然", "而且", "并且",
                            "或者", "还是", "不过", "然后", "就是", "只是", "不是", "而是",
                            "其实", "另外", "以及", "因此", "于是", "那么", "如果说", "就是说",
                            "是因为", "也就是说", "甚至", "比如", "譬如", "对方说", "我问",
                            "他说", "我说", "再来", "接着", "但是呢", "可是呢", "所以说",
                        ))
                        or clean_tail[-1] in "和与及或而但因把被从对之于在给向跟让使将用为连且并若虽既却"
                    )
                    hard_cap = self.max_segment_s + window + 2.0
                else:
                    required_ms = 420 if age >= 12.0 else 600
                    if not within_window:
                        required_ms = 200
                    # 慢模型可能尚未给草稿。较长停顿足以结束上传，让服务返回整句。
                    complete = bool(tail) and not open_tail(tail + ".")
                    hard_cap = self.max_segment_s + window + 4.0
                paused = seg.soft_pause_ms >= required_ms
                if paused and (
                    complete
                    or (self._rows.cjk and not clean_tail and seg.soft_pause_ms >= 420)
                    or seg.soft_pause_ms >= 720
                ):
                    self._finalize(now, keep_vad=False, cut=True)
                    self._preroll.clear()
                # 快语速到达目标时长时，留一段找停顿的余量，避免在发音中关流。
                elif age >= hard_cap and self._ready_to_cut(now):
                    self._roll(now, cut=self._pol.cut_is_boundary)
            elif (self._pol.cut_at_pause and not res.soft_break
                  and age < self.max_segment_s + 1.5
                  and (self._rows.cjk or self._pol.cut_at_pause_latin)):
                pass
            elif self._ready_to_cut(now):
                # 到点了也先别急着切：见 `_ready_to_cut`——最后一个词可能还在云端路上。
                # `cut=` 由引擎策略决定：无云端标点的引擎（百度/Azure/Google）
                # 这一刀就是句界，必须当场封行，否则会一路并成一千字一块。
                self._roll(now, cut=self._pol.cut_is_boundary)

    def _begin(
        self,
        onset_t: float,
        now: float,
        *,
        onset_known: bool = True,
        t_audio_frame: float | None = None,
    ) -> _Segment:
        self._prewarm_mt()
        frame_t = now if t_audio_frame is None else float(t_audio_frame)
        seg, seg_id = self._alloc_begin_seg(
            onset_t, now, onset_known=onset_known, t_audio_frame=frame_t
        )
        if self._server_turn_onset_t is None:
            self._server_turn_onset_t = onset_t
        self._timings[seg_id] = SegmentTiming(
            seg_id=seg_id,
            t_onset=onset_t if onset_known else 0.0,
            onset_known=bool(onset_known),
            t_audio_frame=frame_t,
        )
        # 先告诉识别器"这句算第 N 段"，再 reset —— 顺序反了会把本段起点记到上一段
        if hasattr(self._asr, "set_segment"):
            self._asr.set_segment(seg_id)
        self._asr.reset()
        # 上一段落句时交付过的文本：云端可能还在同一个 utterance 里，
        # 它之后给的 partial 会带上这部分，必须剥掉（严格使用局部 seg_id，避免裸读 _seg_id）
        if self._pending_strip:
            self._strip_from[seg_id] = self._pending_strip
            self._pending_strip = ""
        return seg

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

        **预热在锁外，安装必须在 `_state_lock` 里复核场次与运行状态**：
        预热可能阻塞好几秒，期间 `stop()` 完全可能已经认领并把旧实例关了。
        不复核就会出现「旧 ASR 被关两次、新实例一次没关、还被下一场复用」。
        """
        self._asr_fallback_used = True
        self._asr_fatal = False
        current = self.cfg.asr.provider
        run = self._run_no
        lang = self._source_lang() or "zh"
        order = [p for p in ("rumble2_flash", "null") if caps.supports(p, lang)]
        for provider in order:
            if provider == current:
                continue
            new_asr = None
            try:
                cfg2 = AppConfig.from_dict(self.cfg.to_dict())
                cfg2.asr.provider = provider
                new_asr = build_asr(cfg2, on_error=self._on_asr_error)
                if hasattr(new_asr, "warmup"):
                    new_asr.warmup()
            except Exception as e:
                # 建了一半的实例也要关掉，不能留在那里占连接
                self._close_asr_instance(new_asr)
                self._emit(
                    Event("error", text=f"降级到 {provider} 失败：{e}", meta={"scope": "asr"})
                )
                continue
            with self._state_lock:
                if not self.running or run != self._run_no:
                    stale = True
                else:
                    stale = False
                    old = self._asr
                    self._asr = new_asr
                    # **换识别器 = 换连接**：前缀账从这里另起一本。新连接的首段
                    # 不能继承旧连接已交付的文本（新音频里合法复说的同一句会被
                    # 剥掉），旧连接的迟到回调也只能写回旧连接那一本。
                    self._link_no += 1
                    # 拼行也要建边界：新连接首段说同一句也是独立发言，不能并回
                    # 旧连接的行（否则沿用旧 rev/终译，界面合成一次）。
                    self._rows.set_link(self._link_no)
                    # 旧连接的"上一段已交付文本"不能从新音频里剥字。
                    self._pending_strip = ""
                    self._strip_from.clear()
                    self._bind_asr_final(run)
                    if isinstance(old, AliyunNlsAsr):
                        self._delivered = ""
                        self._delivered_phrases.clear()
            if stale:
                # 停止已认领：候选不能装进这一场，就地关掉（只关一次）
                self._close_asr_instance(new_asr)
                return
            # 旧实例可能已经被停止流程关过；同一实例只关一次
            self._close_asr_instance(old)
            self._clear_seg()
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
        seg = self._active_seg()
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
        if not self._pol.punct_end or getattr(self._asr, "rolling_audio_preview", False):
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
        seg = self._active_seg()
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
        if getattr(self._asr, "independent_segments", False):
            return  # 两句之间没有打开的识别流，静音会白开一次请求。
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
        seg = self._active_seg()
        if seg is None:
            return
        # 计费点就在这里：这块音频是真的发给云端了（静音段不会走到这里）
        self._usage.add(
            self.provider_name(), len(block) / max(1, self.cfg.audio.samplerate)
        )
        text = self._asr.accept(block)
        seg.t_last_audio = t
        if getattr(self._asr, "snapshot_is_final", False):
            # 同一回包交给随后的定稿路径，避免先作为草稿触发一次排版。
            return
        server_turns = getattr(self._asr, "uses_server_turns", False)
        if text and getattr(seg, "joined_zh", ""):
            text = ip.join_turn(seg.joined_zh, text, draft=not self._asr.take_sentence_flag())
        if text:
            if not server_turns and len(text) < len(seg.text) and seg.text.startswith(text):
                # 识别器只回了半截（定稿部分被挪走、或内部重新分句）。
                # 字幕缩回去比多等半秒难看得多，先保留已经显示的长文本，
                # 落句时再用 final 纠正。真正改错的句子不会是「旧文本的前缀」，
                # 所以不会挡住识别纠正。
                text = seg.text
            seg.text = text
        if not seg.text:
            return
        # WP-2：帧轮询路径同样 0ms 直送（FastPipeline 内部按 raw_text 去重）。
        self._push_fast_mt_interim(seg, seg.text)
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
        if (
            server_turns
            and (
                self._is_chirp3()
                or caps.uses_qwen_zh_audit(self.cfg)
                or (caps.uses_caption_en_audit(self.cfg) and self.cfg.asr.provider in ("qwen_cloud_asr", "google"))
            )
            and hasattr(self._asr, "take_sentence_flag")
            and self._asr.take_sentence_flag()
        ):
            # 连续流已收口成整句，下一微秒由 _process._punct_end -> _roll 发出真 final，
            # 跳过瞬态 partial 避免 _live_caption_loop 与主翻译队列并发重复送译同一句。
            if is_first:
                timing.t_first_partial = now
            seg.last_shown = view
            return
        # 缓释引擎的刷新间隔压到 60ms：它本来就是"我们自己在控节奏"，
        # 120ms 一刷等于一次蹦四五个字，逐字的感觉就没了。
        gap = 0.06 if self._pol.reveal_cps else 0.12
        azure_snapshot = None
        # 首字不节流：这一帧的延迟就是用户感知的"开口延迟"
        if view != seg.last_shown and (is_first or now - seg.last_emit_t >= gap):
            if is_first:
                timing.t_first_partial = now
            seg.last_emit_t = now
            seg.last_shown = view
            row_id, row_text = self._preview_row(seg.id, view)
            if row_id not in self._retired_rows:
                if not server_turns and self._fast_mt is not None:
                    self._push_fast_mt_interim_by_id(row_id, seg.id, row_text)
                event = Event(
                    "partial",
                    row_id,
                    row_text,
                    meta={
                        "run": self._run_no,
                        "seg": seg.id,
                        "decode_ms": round(getattr(self._asr, "last_decode_ms", 0.0), 1),
                        "backlog_ms": round(backlog_ms),
                        # 原文这一版的输出序号：绘制端按同一个 vid 配对
                        "vid": self._src_vid_for(row_id, row_text),
                    },
                )
                if (self.cfg.mode == "interp" and getattr(self._asr, "name", "") == "azure_translate"
                        and self._term_watch is not None and self._term_watch.active
                        and self.cfg.terms.source_mode in ("ai", "hybrid")):
                    azure_snapshot = self._asr.take_aligned_partial()
                    covered, target = azure_snapshot
                    self._emit(event, paired_term_target=target if covered == row_text else "")
                else:
                    self._emit(event)
        # 识别器自带流式译文时（TranslationRecognizer），原文和译文同步刷新，
        # 不需要额外调翻译接口——这是同传体验最好的一条路。
        if getattr(self._asr, "provides_translation", False) and hasattr(
            self._asr, "take_partial_translation"
        ):
            aligned = getattr(self._asr, "take_aligned_partial", None)
            coverage, mt = azure_snapshot if azure_snapshot is not None else (
                aligned() if aligned else (None, self._asr.take_partial_translation())
            )
            if aligned and coverage != seg.last_shown:
                mt = ""  # 对应的原文仍在 120 ms 节流窗口内，下一帧再一起显示。
            if mt and mt != seg.last_draft_mt:
                seg.last_draft_mt = mt
                # **按行号发布，不能拿段号直接 emit**：一行可能由多段拼成，
                # 段号 != 行号，界面按行号查不到就会被丢掉（自带译文的引擎
                # 表现为"只有句末才有译文"）。走 Line 还能拿到版本/封口核对。
                row_id = seg.id if server_turns else self._rows.row_of(seg.id)
                if row_id is not None:
                    pause = getattr(self._asr, "take_partial_pause", None)
                    self._publish_translation_ex(
                        row_id, mt, draft=True, by="asr", timing_id=seg.id, source_text=coverage,
                        speech_pause_ms=pause() if pause is not None else 0,
                    )
                # 行还没建（极早期）就丢弃：没有行号/版本的事件界面一定丢，
                # 记了"译文首字"指标反而是假数据。下一帧 partial 会再给一次。
        self._maybe_provisional(seg, now)

    def _preview_row(self, seg_id: int, text: str) -> tuple[int, str]:
        if (getattr(self._asr, "uses_server_turns", False)
                or getattr(self._asr, "independent_segments", False)):
            return seg_id, text
        return self._rows.preview(seg_id, text)

    def _src_vid_for(self, row_id: int, text: str) -> int:
        """原文这一版的输出序号：文本变了才 +1。

        和译文 `seq` 一样，用来把"事件"和"绘制"锁到同一次输出上。
        只按行号记，不跨行；同一行 A→B→A 会得到 1/2/3。
        """
        if self._src_last.get(row_id) != text:
            self._src_last[row_id] = text
            self._src_vid[row_id] = self._src_vid.get(row_id, 0) + 1
        return self._src_vid.get(row_id, 0)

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
        if (self._interpreter or self._fast_mt is not None
                or not self._provisional_on or not it.enabled):
            return
        if caps.uses_live_caption_units(self.cfg):
            return  # 悬浮条的当前句走独立的短请求，历史队列只保留定稿。
        direct = caps.uses_direct_turn_interp(self.cfg)
        reading_first = caps.uses_reading_first_mai_zh(self.cfg)
        if direct:
            # 顺句直通草稿：首译 0.45s / 4 字（英文 2 词），之后 0.65s 且新增 >=5 字（或新增标点）。
            after_s = 0.45
            min_chars = 4
            grow_chars = 5
            interval_s = 0.65
        elif reading_first:
            first_draft = seg.last_prov_len == 0
            after_s = max(it.after_s, 0.55)
            min_chars = max(it.min_chars, 7)
            grow_chars = max(it.grow_chars, 8)
            interval_s = max(it.interval_s, 0.95) if not first_draft else it.interval_s
        else:
            after_s = it.after_s
            min_chars = it.min_chars
            grow_chars = it.grow_chars
            interval_s = it.interval_s
        if now - seg.t_onset < after_s:
            return
        # 草稿翻的是**整行**的稳定前缀，不是这一段的：不然第二段开始
        # 屏幕上会先冒出一句只翻了后半截的译文，把前半句盖掉。
        row_id, row_text = self._preview_row(seg.id, seg.text)
        if direct:
            stable = row_text.strip()
        else:
            stable = (
                row_text.strip()
                if (self._is_chirp3() and (self._is_chirp3_confirmed(seg.id) or ends_with_sentence(row_text)))
                else stable_prefix(row_text)
            )
        if direct and not re.search(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]", stable):
            if len(stable.split()) < 2:
                return
        if self.cfg.mt.provider == "llamacpp" and self.cfg.mt.source_lang == "en":
            min_words = 4 if self.cfg.asr.provider == "rumble2_flash" else 6
            if len(stable.split()) < min_words:
                return
        grown = len(stable) - seg.last_prov_len
        added = stable[seg.last_prov_len:] if len(stable) > seg.last_prov_len else ""
        new_punct = direct and bool(re.search(r"[，。！？,.!?;:；：、…]", added))
        if len(stable) < min_chars or (grown < grow_chars and not new_punct):
            return
        # 一口气说很长时，草稿最多带这么多字：整段每 0.5s 重翻一次既费额度，
        # 又会让字幕块反复长高。**不能只截最近一段**——界面按句把译文贴到块上，
        # 只翻尾巴会让整段对齐失败、译文贴到第一块（"译文错位"的老毛病）。
        # 截断点退到句末，宁可少翻一句，也不要给半句。
        text = stable
        cap = DIRECT_PROVISIONAL_MAX_CHARS if direct else PROVISIONAL_MAX_CHARS
        if len(text) > cap:
            text = text[:cap]
            cut = max(text.rfind("。"), text.rfind("！"), text.rfind("？"),
                      text.rfind(". "), text.rfind("? "), text.rfind("! "))
            if cut >= min_chars:
                text = text[: cut + 1]
        # 截断后内容没变就不必再调一次（原文只是超出了上限还在长）
        if text == getattr(seg, "last_prov_text", ""):
            seg.last_prov_len = len(stable)
            if (direct and len(stable) > cap + 40
                    and hasattr(self._asr, "notify_speech_end")):
                # 极端无停顿场景（SMART 不软切 interim）仍越过上限：催促服务端结单，
                # 不再让整段永久停在旧草稿上（29 秒零译文更新的假死）。
                try:
                    self._asr.notify_speech_end()
                except Exception:
                    pass
            return
        if now - seg.last_prov_t < interval_s:
            return
        queued = self._enqueue_draft(row_id, text, seg_id=seg.id)
        seg.last_prov_t = now
        if not queued:
            return  # 忙时不积攒草稿；下个节流周期可以重试同一段稳定前缀。
        seg.last_prov_len = len(stable)
        seg.last_prov_text = text

    def _note_draft(self, seg_id: int) -> None:
        """记下「译文第一次出现」的时刻，这是同传的真实体验指标。"""
        timing = self._timings.get(seg_id)
        if timing is not None and not timing.t_first_draft_mt:
            timing.t_first_draft_mt = self._clock()
            if self._mt_audit is not None:
                self._mt_audit.note(
                    "first_draft",
                    run=self._run_no,
                    seg=seg_id,
                    row=timing.row_id or seg_id,
                    onset=timing.t_onset if timing.onset_known else None,
                    onset_known=timing.onset_known,
                )

    def _finalize(self, end_t: float | None, keep_vad: bool, cut: bool = False) -> None:
        seg = self._active_seg()
        if seg is None:
            return
        if hasattr(self._asr, "take_final"):
            asr = self._asr
            try:
                self._finalize_async(seg, end_t, keep_vad, cut)
            finally:
                if hasattr(asr, "end_segment"):
                    asr.end_segment(seg.id)
        else:
            self._finalize_sync(seg, end_t, keep_vad, cut)

    def _retract_delivery_row(
        self, target_row: int, meta: dict, *, preview: str | None = None
    ) -> None:
        """撤销已归属的行，同时废弃在途预译和界面、记录中的旧版本。"""
        did, parent_did = meta.get("delivery_id"), meta.get("parent_delivery_id")
        reason = "server_final_retract" if preview is None else "covered_preview"
        with self._publish_lock:
            if target_row in self._retired_rows:
                return
            line = self._book.find(target_row)
            old_src = line.source if line is not None else ""
            if preview is not None:
                if target_row in self._seg_confirmed:
                    return
                if line is not None and old_src and (not line.placeholder or not preview.startswith(old_src)):
                    return
                # 与占位的受理共用临界区，迟到占位不能换一个新行号复活。
                self._note_confirmed(target_row, None)
            new_rev = (line.rev + 1) if line is not None else 1
            self._retired_rows.add(target_row)
            self._book.remove(target_row)
        with self._fin_lock:
            self._awaiting.pop(target_row, None)
            self._settled_awaiting.discard(target_row)
        self._timings.pop(target_row, None)
        with self._fast_push_lock:
            self._fast_pending_finals.pop(target_row, None)
            self._fast_pending_gen.pop(target_row, None)
        self._fast_mt_failed_rows.pop(target_row, None)
        fast = self._fast_mt
        if fast is not None and hasattr(fast, "revoke_for_revision"):
            self._call_with_optional_kwargs(
                fast.revoke_for_revision,
                target_row,
                new_rev,
                old_src,
                "",
            )
        self._mt_note(
            "asr_retract",
            run=self._run_no,
            row=target_row,
            delivery_id=did,
            parent_delivery_id=parent_did,
            turn_id=meta.get("turn_id"),
            old_source=old_src,
        )
        self._emit(
            Event(
                "retract",
                target_row,
                "",
                meta={
                    "run": self._run_no,
                    "seg": target_row,
                    "reason": reason,
                    "turn_id": meta.get("turn_id"),
                    "delivery_id": did,
                    "parent_delivery_id": parent_did,
                },
            )
        )

    def _handle_delivery_with_meta(
        self,
        seg: _Segment,
        text: str,
        end_t: float | None,
        now: float,
        *,
        cut: bool = False,
        audio: FinalAudio | None = None,
        source_asr: object | None = None,
        link: int | None = None,
        meta: dict | None = None,
        paired_target: str = "",
    ) -> tuple[int, str, bool] | None:
        """统一处理带回合/交付元数据的终稿与同回合修订（非 Gemini meta=None 时走原路径）。"""
        if meta is None:
            return self._publish_final(
                seg, text, end_t, now, cut=cut, audio=audio, source_asr=source_asr, link=link,
                paired_target=paired_target,
            )
        origin = str(meta.get("origin") or "")
        did = meta.get("delivery_id")
        parent_did = meta.get("parent_delivery_id")
        is_revision = bool(meta.get("is_revision", False))
        is_retract = bool(meta.get("is_retract", False)) or origin == "retract"
        is_confirm = bool(meta.get("is_confirm", False))
        is_true_server_final = bool(meta.get("is_true_server_final", False))
        source_confirmed = is_true_server_final and origin not in (
            "soft_cut", "open_unconfirmed", "stop_placeholder"
        )
        meta_run = meta.get("run")
        if meta_run is not None and self._run_no > 0:
            try:
                if int(meta_run) != self._run_no:
                    self._mt_note(
                        "asr_stale_run_drop",
                        run=self._run_no,
                        meta_run=int(meta_run),
                        seg=seg.id,
                        delivery_id=did,
                        turn_id=meta.get("turn_id"),
                    )
                    return None
            except (TypeError, ValueError):
                pass
        if origin == "replay":
            self._mt_note(
                "asr_replay_drop",
                run=self._run_no,
                seg=seg.id,
                delivery_id=did,
                turn_id=meta.get("turn_id"),
            )
            return None
        if is_retract:
            target_row, parent_hit_exact = self._lookup_delivery_row(
                parent_did, meta=meta, link=link
            )
            if target_row is None or not parent_hit_exact or not is_true_server_final:
                self._mt_note(
                    "asr_retract_orphan",
                    run=self._run_no,
                    seg=seg.id,
                    delivery_id=did,
                    parent_delivery_id=parent_did,
                    link_epoch=meta.get("link_epoch"),
                    turn_id=meta.get("turn_id"),
                )
                return None
            self._retract_delivery_row(target_row, meta)
            return None
        if is_confirm:
            target_row, parent_hit_exact = self._lookup_delivery_row(
                parent_did, meta=meta, link=link
            )
            if target_row is None or not parent_hit_exact or not source_confirmed:
                return None
            if target_row in self._retired_rows:
                return None
            line = self._book.find(target_row)
            if line is None:
                return None
            cur_src = (text or line.source).strip()
            with line._lock:
                line.source_confirmed = True
                line.confirmed_source = cur_src
                line.origin = origin or "server_final"
                line.truncated = False
                line.incomplete_reason = ""
                line.seq += 1
                cur_rev = line.rev
                cur_seq = line.seq
                cur_gen = line.revision_gen
                has_final_tr = bool((line.translation or "").strip()) and not bool(line.draft) and line.mt_rev >= line.rev
            self._record_delivery_row(did, target_row, meta=meta, link=link)
            self._emit(
                Event(
                    "final",
                    target_row,
                    cur_src,
                    meta={
                        "run": self._run_no,
                        "rev": cur_rev,
                        "seq": cur_seq,
                        "vid": self._src_vid_for(target_row, cur_src),
                        "seg": target_row,
                        "revision_gen": cur_gen,
                        "origin": origin or "server_final",
                        "is_true_server_final": True,
                        "is_confirm": True,
                        "truncated": False,
                        "turn_id": meta.get("turn_id"),
                        "delivery_id": did,
                        "parent_delivery_id": parent_did,
                    },
                )
            )
            with self._fast_push_lock:
                already_pending = self._fast_pending_finals.get(target_row) == cur_rev
            if not has_final_tr and not already_pending and not getattr(source_asr or self._asr, "provides_translation", False):
                self._enqueue_mt(target_row, cur_src, cur_rev, target_row)
            return (target_row, cur_src, False)
        if is_revision:
            target_row, parent_hit_exact = self._lookup_delivery_row(
                parent_did, meta=meta, link=link
            )
            if target_row is None and parent_did is None:
                if seg.id not in self._retired_rows and self._book.find(seg.id) is not None:
                    target_row = seg.id
            if target_row is None and parent_did is not None:
                self._mt_note(
                    "asr_revision_orphan",
                    run=self._run_no,
                    seg=seg.id,
                    delivery_id=did,
                    parent_delivery_id=parent_did,
                    link_epoch=meta.get("link_epoch"),
                    turn_id=meta.get("turn_id"),
                )
                return None
            if target_row is not None:
                if target_row in self._retired_rows:
                    return None
                line = self._book.find(target_row)
                preapplied_rev: tuple[int, int, dict] | None = None
                if line is not None:
                    with line._lock:
                        old_src = (line.confirmed_source or line.source or "").strip()
                        old_tr = (line.translation or "").strip()
                        old_rev = int(line.rev)
                        is_placeholder = bool(line.placeholder)
                        is_sealed = bool(line.sealed)
                        was_source_confirmed = bool(line.source_confirmed)
                        committed_len = int(line.committed_len or 0)
                        has_final_tr = bool(old_tr) and not bool(line.draft)
                    new_src = text.strip()
                    # 1) 纯标点变化：原位更新源文，不报冲突、不触发整句重译；若为权威定稿则同步升级确认状态
                    if old_src and new_src and new_src != old_src and punct_equivalent(old_src, new_src):
                        with line._lock:
                            line.source = new_src
                            if source_confirmed:
                                line.source_confirmed = True
                                line.confirmed_source = new_src
                                line.origin = origin or "server_final"
                                line.truncated = False
                                line.incomplete_reason = ""
                            line.seq += 1
                            cur_rev = line.rev
                            cur_seq = line.seq
                        self._emit(
                            Event(
                                "final",
                                target_row,
                                new_src,
                                meta={
                                    "run": self._run_no,
                                    "rev": cur_rev,
                                    "seq": cur_seq,
                                    "is_punct_revision": True,
                                    "origin": origin or "server_final",
                                    "is_true_server_final": source_confirmed,
                                    "truncated": False if source_confirmed else bool(meta.get("truncated", False)),
                                    "turn_id": meta.get("turn_id"),
                                    "delivery_id": did,
                                    "parent_delivery_id": parent_did,
                                },
                            )
                        )
                        self._record_delivery_row(did, target_row, meta=meta, link=link)
                        return (target_row, new_src, False)

                    # 2) 已封口行（sealed=True）：区分「未确认行转正 / 带有效区间证据的受限补丁通道」与「无证据强改冲突保护」
                    if not is_placeholder and is_sealed and old_src and new_src and new_src != old_src:
                        can_patch = (
                            (not was_source_confirmed and source_confirmed and parent_hit_exact)
                            or self._can_apply_sealed_span_patch(
                                meta, old_src, new_src, parent_hit_exact=parent_hit_exact
                            )
                        )
                        if can_patch:
                            rev_rec = {
                                "row": target_row,
                                "delivery_id": did,
                                "parent_delivery_id": parent_did,
                                "turn_id": meta.get("turn_id"),
                                "link_epoch": meta.get("link_epoch"),
                                "old_rev": old_rev,
                                "old_source": old_src,
                                "new_source": new_src,
                                "old_translation": old_tr,
                                "had_final_translation": has_final_tr,
                                "prev_source_span": meta.get("prev_source_span"),
                                "new_source_span": meta.get("new_source_span"),
                                "reason": "sealed_span_patch",
                            }
                            applied = line.apply_revision_source(
                                new_src,
                                run=self._run_no,
                                parent_delivery_id=parent_did,
                                reason="sealed_span_patch",
                                keep_target_len=0,
                                origin=seg.id,
                                rev_rec=rev_rec,
                            )
                            if applied is not None:
                                new_rev, new_seq, new_gen, cap_rev = applied
                                preapplied_rev = (new_rev, new_seq, cap_rev)
                                with self._fast_push_lock:
                                    self._fast_pending_gen[target_row] = new_gen
                                fast = self._fast_mt
                                if fast is not None and hasattr(fast, "revoke_for_revision"):
                                    self._call_with_optional_kwargs(
                                        fast.revoke_for_revision,
                                        target_row,
                                        new_rev,
                                        old_src,
                                        new_src,
                                        caption_revision=dict(cap_rev),
                                    )
                                self._mt_note(
                                    "asr_sealed_span_patch",
                                    run=self._run_no,
                                    caption_revision=dict(cap_rev),
                                    **rev_rec,
                                )
                        elif not is_prefix_version(old_src, new_src):
                            # 保留 R6 无证据强改封口行的冲突保护契约
                            conflict = {
                                "row": target_row,
                                "delivery_id": did,
                                "parent_delivery_id": parent_did,
                                "turn_id": meta.get("turn_id"),
                                "old_source": old_src,
                                "new_source": new_src,
                            }
                            with self._publish_lock:
                                self._revision_conflicts[target_row] = conflict
                            self._mt_note("asr_revision_conflict", run=self._run_no, **conflict)
                            self._emit(
                                Event(
                                    "error",
                                    target_row,
                                    f"同回合修订与已锁内容冲突：{old_src} -> {new_src}",
                                    meta={"scope": "asr", "run": self._run_no, "reason": "revision_conflict", **conflict},
                                )
                            )
                            return None

                    # 3) 未封口实质修订（姓名/数字/否定/边界改写，含在途未锁草稿）：
                    #    在行锁内原子递增 rev 与 revision_gen、清锁、构造不可变 caption_revision 并在原行原地重译。
                    if (
                        preapplied_rev is None
                        and not is_placeholder
                        and not is_sealed
                        and (committed_len > 0 or has_final_tr or (self._fast_mt is not None and not is_prefix_version(old_src, new_src)))
                        and old_src
                        and new_src != old_src
                        and not is_prefix_version(old_src, new_src)
                    ):
                        rev_rec = {
                            "row": target_row,
                            "delivery_id": did,
                            "parent_delivery_id": parent_did,
                            "turn_id": meta.get("turn_id"),
                            "old_rev": old_rev,
                            "old_source": old_src,
                            "new_source": new_src,
                            "old_translation": old_tr,
                            "had_final_translation": has_final_tr,
                            "reason": "fact_revision",
                        }
                        applied = line.apply_revision_source(
                            new_src,
                            run=self._run_no,
                            parent_delivery_id=parent_did,
                            reason="fact_revision",
                            keep_target_len=0,
                            origin=seg.id,
                            rev_rec=rev_rec,
                        )
                        if applied is not None:
                            new_rev, new_seq, new_gen, cap_rev = applied
                            preapplied_rev = (new_rev, new_seq, cap_rev)
                            with self._fast_push_lock:
                                self._fast_pending_gen[target_row] = new_gen
                            fast = self._fast_mt
                            if fast is not None and hasattr(fast, "revoke_for_revision"):
                                self._call_with_optional_kwargs(
                                    fast.revoke_for_revision,
                                    target_row,
                                    new_rev,
                                    old_src,
                                    new_src,
                                    caption_revision=dict(cap_rev),
                                )
                            self._mt_note(
                                "asr_fact_revision",
                                run=self._run_no,
                                caption_revision=dict(cap_rev),
                                **rev_rec,
                            )
                pub = self._publish_final_one(
                    seg,
                    text,
                    end_t,
                    now,
                    False,
                    cut,
                    target_row,
                    independent=True,
                    source_asr=source_asr,
                    link=link,
                    preapplied_revision=preapplied_rev,
                    delivery_meta=meta,
                )
                self._record_delivery_row(did, target_row, meta=meta, link=link)
                if pub and source_confirmed and meta.get("covered_preview"):
                    preview_id, tail = meta["covered_preview"]
                    active = self._active_seg()
                    if active is None or active.id != preview_id:
                        with self._fin_lock:
                            entry = self._awaiting.get(preview_id)
                        active = entry[0] if entry else None
                    if active is not None and active.id != target_row and tail.startswith(active.text.strip()):
                        self._retract_delivery_row(preview_id, meta, preview=tail)
                return pub
        pub = self._publish_final(
            seg, text, end_t, now, cut=cut, audio=audio, source_asr=source_asr, link=link,
            delivery_meta=meta,
        )
        if pub is not None:
            self._record_delivery_row(did, pub[0], meta=meta, link=link)
        return pub

    def _finalize_async(
        self, seg: _Segment, end_t: float | None, keep_vad: bool, cut: bool = False
    ) -> None:
        if not hasattr(self._asr, "take_final_with_meta"):
            return self._take_and_publish(seg, end_t, keep_vad, cut)
        # 适配器出队后即可回调。先登记一个短期收件处，发布期间不持锁，
        # 避免同步回调或网络线程早于父行登记，也不在音频线程等待云端。
        with self._fin_lock:
            self._taking_deliveries[seg.id] = []
        try:
            self._take_and_publish(seg, end_t, keep_vad, cut)
        finally:
            with self._fin_lock:
                pending = self._taking_deliveries.pop(seg.id)
        for callback in pending:
            self._on_asr_final(seg.id, **callback)

    def _take_and_publish(
        self, seg: _Segment, end_t: float | None, keep_vad: bool, cut: bool
    ) -> None:
        """落句：主循环里只取件，一秒都不等。

        识别器把每句的 final 按音频 offset 归好类，`take_final` 是纯非阻塞读。
        取到就直接发；取不到就拿最后一个 partial 顶着发（字幕不能空着等），
        这一句挂进待补队列，真 final 到了由 `_on_asr_final` 原地改写。

        顺带把"落句搬出主循环"的收益坐实：原来这里同步等 1.6 秒，
        期间整个主循环停止消费音频，队列越堆越多——"说得越久越卡"就出在这。
        """
        self._clear_seg(expected=seg)
        if not keep_vad and self._vad is not None:
            self._vad.reset()
        # 先取走「上一段交付过的文本」：取不到 final 走占位路径时也要清掉，
        # 否则这条记录会一直挂在字典里，下一条强制切段又叠一层
        self._strip_from.pop(seg.id, None)
        asr = self._asr
        if getattr(asr, "uses_server_turns", False):
            # SDK 取件一返回就可能回调真定稿，须先让该段可被回调查到。
            now = time.perf_counter()
            with self._fin_lock:
                self._awaiting[seg.id] = (seg, end_t or seg.t_last_audio or now, now)
        source_asr = asr if isinstance(asr, AliyunNlsAsr) else None
        with_audio = self._dedupe_strip and source_asr is not None
        final_meta: dict | None = None
        if hasattr(asr, "take_final_with_meta"):
            got, final_meta = (
                asr.take_final_with_meta(seg.id, with_audio=True)
                if with_audio else asr.take_final_with_meta(seg.id)
            )
        else:
            got = asr.take_final(seg.id, with_audio=True) if with_audio else asr.take_final(seg.id)
        asr.reset()
        now = time.perf_counter()

        # Hybrid VAD 时钟归属：有元数据时按 origin / is_true_server_final / turn_id 精确判断，
        # 软切绝不清零；仅所属当前回合的真实服务端 final 清零一次。无元数据保持旧语义。
        effective_cut = cut
        if final_meta is not None:
            origin = str(final_meta.get("origin") or "")
            is_true = bool(final_meta.get("is_true_server_final", False))
            ep = final_meta.get("link_epoch")
            tid = final_meta.get("turn_id")
            self._note_active_server_turn(ep, tid)
            # 队内替换沿用原交付号。首次出队直接交付修订后的正文。
            # 异步修订始终走父行查找，未知父号不能借此新建一行。
            if (
                is_true and origin == "server_final" and final_meta.get("is_revision")
                and final_meta.get("revised_in_queue") and final_meta.get("delivery_id") is not None
                and final_meta["delivery_id"] == final_meta.get("parent_delivery_id")
            ):
                final_meta = dict(final_meta, is_revision=False, parent_delivery_id=None)
            if is_true:
                self._apply_server_clock_reset(self._run_no, ep, tid, origin or "server_final", now)
                effective_cut = False
            elif origin == "soft_cut":
                effective_cut = True
        elif not cut:
            self._server_turn_onset_t = None
            self._server_clock_reset_count += 1

        if got is not None:
            src, dst = got[:2]
            audio = got[2] if with_audio else None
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
            pub = self._handle_delivery_with_meta(
                seg,
                text,
                end_t,
                now,
                cut=effective_cut,
                audio=audio,
                source_asr=asr,
                meta=final_meta,
                paired_target=dst or "",
            )
            # 只给 `_punct_end` 用：下次判断"新长出来的那截有没有句号"。
            # **只有真的交付了才推进**：迟到旧段的空增量/被撤行短包不能把
            # 当前段的已交付前缀改回旧文本（A 的反例）。
            if pub is not None:
                self._pending_strip = raw
            if pub:
                row_id, full, _closed = pub
                if dst:
                    if getattr(asr, "uses_server_turns", False):
                        self._publish_translation_ex(row_id, dst, by="asr", timing_id=seg.id,
                                                     source_text=raw)
                    else:
                        self._publish_translation(row_id, dst, by="asr", timing_id=seg.id)
                # 没有自带译文时，翻译由 `_publish_final_one` 按段入队
            # 长句在云端会被切成好几个 final。已经取到的可能只是第一片，
            # 后面还有碎片要过来——不登记的话它们会被当成"没人认领"直接丢掉，
            # 字幕就永远停在半句上。
            with self._fin_lock:
                self._awaiting.setdefault(seg.id, (seg, end_t or now, now))
                # 本段重新登记 = 正文可能又变了：允许下一轮重新封口
                self._settled_awaiting.discard(seg.id)
            return

        # final 还没回来。先用最后一个 partial 顶上，绝不能等
        with self._fin_lock:
            if seg.id in self._retired_rows:
                self._awaiting.pop(seg.id, None)
                return
            self._awaiting.setdefault(seg.id, (seg, end_t or seg.t_last_audio or now, now))
            self._settled_awaiting.discard(seg.id)
        # Rumble's live text is already visible under this segment ID. Leave
        # that draft in place during the full-audio decode.
        if _meaningful(seg.text) and not getattr(asr, "rolling_audio_preview", False):
            self._publish_final(seg, seg.text.strip(), end_t, now, placeholder=True)
            self._pending_strip = seg.text.strip()
        else:
            timing = self._timings.get(seg.id)
            if timing is not None:
                timing.t_speech_end = end_t or seg.t_last_audio or now

    def _finalize_sync(
        self, seg: _Segment, end_t: float | None, keep_vad: bool, cut: bool = False
    ) -> None:
        """同步落句：留给没有按句归属能力的识别器（如百度）。"""
        self._strip_from.pop(seg.id, None)
        # 这一次落句归**这个实例**：降级可能在 result() 之后插进来，
        # 不能到发布时再读 `self._asr`（那会按新连接的能力与连接号记账）。
        asr = self._asr
        raw = (asr.result() or seg.text).strip()
        text = raw
        now = time.perf_counter()
        self._clear_seg(expected=seg)
        if not cut:
            self._server_turn_onset_t = None
            self._server_clock_reset_count += 1
        asr.reset()
        if not keep_vad and self._vad is not None:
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

        pub = self._publish_final(seg, text, end_t, now, cut=cut, source_asr=asr)
        if pub is None:
            return
        row_id, full, _closed = pub
        # 识别器自带译文（TranslationRecognizer，即原版的做法）时直接用，
        # 不再走翻译线程——否则会拿同一句话译两遍。
        if getattr(asr, "provides_translation", False):
            tr = ""
            if hasattr(asr, "take_translation"):
                tr = asr.take_translation() or ""
            if tr:
                self._publish_translation(row_id, tr, by="asr", timing_id=seg.id)
                self._settle(seg.id, tr)
        # 翻译由 `_publish_final_one` 按段入队

    def _on_asr_final_guarded(
        self, run: int, seg_id: int, src: str, dst: str, *,
        audio: FinalAudio | None = None, source_asr: object | None = None,
        link: int | None = None, meta: dict | None = None,
    ) -> None:
        """ASR 回调入口：**先**判场次与接收闸门，再碰书稿/事件。

        只在场次上判不够：`stopped` 之后场次号还没变，旧识别器的尾包会带着
        原文和自带译文直接发布。闸门（`_accept_finals`）由 `_signal_mt_stop`
        在 `close()` 返回后关闭，所以：
          - close 之前被接纳的回调，整段跑完（发布 + 入队）才减在途；
          - close 之后到达的回调，一条事件都不发。
        在途计数也挡住 MT 提前退出：回调还没入队时 MT 走了，那条定稿没人消费。
        """
        with self._mt_gate_lock:
            if run != self._run_no or not self._accept_finals:
                self._mt_stale_dropped += 1
                return
            self._asr_inflight += 1
            self._cb_state.accepted = True
        try:
            if source_asr is None and meta is None:
                self._on_asr_final(seg_id, src, dst, link=link)
            else:
                self._on_asr_final(
                    seg_id, src, dst, audio=audio, source_asr=source_asr, link=link, meta=meta
                )
        finally:
            self._cb_state.accepted = False
            with self._mt_gate_lock:
                self._asr_inflight -= 1

    def _on_asr_final(
        self, seg_id: int, src: str, dst: str, *,
        audio: FinalAudio | None = None, source_asr: object | None = None,
        link: int | None = None, meta: dict | None = None,
    ) -> None:
        """识别器线程回调：这一句的真 final 到了，覆盖之前占位的那条字幕。

        注意这跑在 SDK 自己的线程上，不能碰 VAD / 主循环状态，只发事件；
        服务端时钟重置仅投递带代号的结果，由管线线程消费，绝不跨线程直接清新回合。
        `link` 由回调绑定处带进来：旧连接降级后的迟到回调仍按旧连接的
        前缀账处理，不读当前连接（A 的反例）。
        """
        now = time.perf_counter()
        with self._fin_lock:
            pending = self._taking_deliveries.get(seg_id)
            if pending is not None and meta is not None:
                pending.append(dict(src=src, dst=dst, audio=audio, source_asr=source_asr,
                                    link=link, meta=dict(meta)))
                return
            entry = self._awaiting.get(seg_id)
        if entry is None:
            # 迟到同回合修订可能发生在该段已被 _sweep_awaiting 回收之后：
            # 若 meta 携带 parent_delivery_id 能映射到原行，仍原地对账而不丢弃或新建第二行。
            if meta is not None and (meta.get("is_revision") or meta.get("is_retract") or meta.get("is_confirm")):
                parent_did = meta.get("parent_delivery_id")
                mapped_row, _exact = self._lookup_delivery_row(
                    parent_did, meta=meta, link=link
                )
                if mapped_row is None and parent_did is None:
                    if seg_id not in self._retired_rows and self._book.find(seg_id) is not None:
                        mapped_row = seg_id
                if mapped_row is not None and mapped_row not in self._retired_rows:
                    seg = _Segment(
                        id=mapped_row, t_onset=now, t_last_audio=now, onset_known=False, t_audio_frame=now
                    )
                    end_t = now
                    if bool(meta.get("is_true_server_final", False)):
                        self._queue_server_clock_reset(
                            self._run_no,
                            meta.get("link_epoch"),
                            meta.get("turn_id"),
                            str(meta.get("origin") or "server_final"),
                            now,
                        )
                    if src or meta.get("is_retract"):
                        self._handle_delivery_with_meta(
                            seg,
                            (src or "").strip(),
                            end_t,
                            now,
                            audio=audio,
                            source_asr=source_asr,
                            link=link,
                            meta=meta,
                        )
            return
        seg, end_t, _t = entry
        # 仅投递带代号的时钟重置回执给管线线程消费，绝不跨线程直接覆写新回合时钟。
        if meta is not None:
            if bool(meta.get("is_true_server_final", False)):
                self._queue_server_clock_reset(
                    self._run_no,
                    meta.get("link_epoch"),
                    meta.get("turn_id"),
                    str(meta.get("origin") or "server_final"),
                    now,
                )
        else:
            self._queue_server_clock_reset(self._run_no, None, None, "legacy_final", now)
        if not src and getattr(source_asr, "rolling_audio_preview", False) and seg.last_shown:
            # An empty full-audio result supersedes this segment's speculative row.
            self._retired_rows.add(seg_id)
            self._book.remove(seg_id)
            with self._fin_lock:
                self._awaiting.pop(seg_id, None)
            self._timings.pop(seg_id, None)
            self._emit(Event("retract", seg_id, "", meta={"run": self._run_no, "seg": seg_id, "reason": "empty_final"}))
            return
        pub = None
        if src or (meta is not None and meta.get("is_retract")):
            pub = self._handle_delivery_with_meta(
                seg,
                (src or "").strip(),
                end_t,
                now,
                audio=audio,
                source_asr=source_asr,
                link=link,
                meta=meta,
                paired_target=dst or "",
            )
        if dst and getattr(source_asr or self._asr, "uses_server_turns", False):
            target_row = pub[0] if pub else seg_id
            self._publish_translation_ex(
                target_row, dst, by="asr", timing_id=seg_id, source_text=src.strip()
            )
        elif dst and pub:
            self._publish_translation(pub[0], dst, by="asr", timing_id=seg_id)
        # 没有自带译文时，迟到改写触发的重新翻译由 `_publish_final_one` 按段入队
        # 不能在这里就摘掉：云端一句话可能切三片以上，摘早了后面的碎片又没人接。
        # 统一交给 _sweep_awaiting 按"最后一个碎片之后静默 8 秒"回收。
        with self._fin_lock:
            self._awaiting[seg_id] = (seg, end_t, now)
            # 迟到真定稿把这一行重新打开了：允许下一轮重新封口/记指标。
            # `_record_metric` 是 pop 语义，指标已经结过的不会再记一遍。
            self._settled_awaiting.discard(seg_id)

    def _publish_final(
        self,
        seg: _Segment,
        text: str,
        end_t: float | None,
        now: float,
        placeholder: bool = False,
        cut: bool = False,
        *,
        audio: FinalAudio | None = None,
        source_asr: object | None = None,
        link: int | None = None,
        delivery_meta: dict | None = None,
        paired_target: str = "",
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
        owner = source_asr or self._asr
        if getattr(owner, "uses_server_turns", False) or getattr(owner, "independent_segments", False):
            if not placeholder and getattr(seg, "joined_zh", ""):
                text = seg.joined_zh + text
                paired_target = ""  # SDK 的本次译文不覆盖附加的前文。
            return self._publish_final_one(
                seg, text, end_t, now, placeholder, cut, seg.id, independent=True,
                source_asr=source_asr, link=link, delivery_meta=delivery_meta, paired_target=paired_target,
            )
        if placeholder:
            return self._publish_final_one(
                seg, text, end_t, now, True, cut, seg.id,
                source_asr=source_asr, link=link,
            )
        if self._rows.cjk and self._pol.phrase_mode:
            return self._publish_final_phrases(
                seg, text, end_t, now, cut, audio=audio, source_asr=source_asr, link=link,
            )
        return self._publish_final_one(
            seg, text, end_t, now, False, cut, seg.id,
            source_asr=source_asr, link=link,
        )

    def _new_seg_id(self) -> int:
        """切行时给后面几段一个新段号（一段一行，与 _begin 共用 _seg_lock 消除裸写）。"""
        with self._seg_lock:
            self._seg_id += 1
            return self._seg_id

    def _fresh_row_id(self, row_id: int) -> int:
        """已退休的行号不能复用：界面会按"已退休"丢掉该行的事件。

        撤行后同一段后来又真的有新尾句时，换一个新号另起一行；没撤过的行
        保持原号（不改变正常拼行语义）。
        """
        return self._new_seg_id() if row_id in self._retired_rows else row_id

    def _seg_prefix_for(self, seg_id: int, link: int | None = None) -> str:
        """这一版真定稿该拿哪段正文判增量（按**识别连接 + 音频段顺序**）。

        * 本段已经交付过 → 本段的累计正文（同段后续回包）；
        * 本段还没交付 → **同一连接**里段号更小、最近一个已交付段的累计正文。
          前一段可能在本段开口之后、首次真定稿之前才确认，不能只在 `_begin`
          拍一次快照（A 的反例）；
        * 都没有 → **空前缀**。不能退回全局水位：首段迟到时全局水位可能已经是
          后起段交付的正文，拿它当前缀会把首段真正的前两句当"已交付"剥掉
          （A 的反例）；
        * 降级换了连接（`_link_no`）→ 旧连接的账不参与，新连接从自己的首段
          开始累计。

        `link` 由回调绑定处传入：旧连接的迟到回调按旧连接取前缀，不读当前连接。
        """
        link_id = self._link_no if link is None else link
        key = (link_id, seg_id)
        with self._publish_lock:
            own = self._seg_prefix.get(key)
            if own:
                return own
            best = -1
            text = ""
            for (lk, k), v in self._seg_prefix.items():
                if lk == link_id and k < seg_id and v and k > best:
                    best, text = k, v
            return text if best >= 0 else ""

    def _diff_text(self, text: str, *, base: str | None = None) -> str:
        """默认水位，顺带喂一次只读探针。"""
        out = self._diff_text_now(text, base=base)
        self._shadow_diff(text, out)
        return out

    def _diff_text_now(self, text: str, *, base: str | None = None) -> str:
        """剥出这一版新交付的增量。**硬剥**，不吃标点。

        累积型识别器（火山/阿里）的 `take_final` 返回跨句全文，
        增量就是"已交付之后的那截"；增量型（百度/Azure）给的本身就是增量，
        `startswith` 不成立就原样返回。这里不走 `strip_head`——它会把
        前导标点当噪音剥掉，"，后半句" 的逗号就丢了。
        """
        delivered = self._delivered if base is None else base
        if not delivered:
            return text
        if text.startswith(delivered):
            return text[len(delivered) :]
        return strip_head(delivered, text) or text

    def _shadow_diff(self, text: str, out: str) -> None:
        """阶段 2 只读探针：记录「如果换用锚点水位，本会剥到哪」。

        **不参与任何返回值**，并且**任何异常都在这里吃掉**——探针自己出错
        绝不能冒到管线线程上（第一次采集就是因为字段名撞了 `bench.note(kind=)`
        抛 TypeError，把整条落句线程打死，120 秒一条 final 都没有）。
        """
        if self._dedupe_shadow is None or not isinstance(self._asr, AliyunNlsAsr):
            return
        try:
            self._dedupe_shadow.observe(self._delivered_phrases, text, out)
        except Exception:
            self._dedupe_shadow = None      # 出错就自弃，别每句都抛一次

    def _publish_final_phrases(
        self, seg: _Segment, text: str, end_t: float | None, now: float, cut: bool, *,
        audio: FinalAudio | None = None, source_asr: object | None = None,
        link: int | None = None,
    ) -> tuple[int, str, bool] | None:
        """按行末标点切行：一段一行、一段一译。

        稳定段（末尾是行末标点）当场封行；尾巴（还没遇到标点）不封，
        留给下一版续写。每段自己一个段号，界面一段一块。
        """
        asr = self._asr if source_asr is None else source_asr
        active = asr is self._asr
        link_id = self._link_no if link is None else link
        strip = active and self._dedupe_strip and isinstance(asr, AliyunNlsAsr)
        prefix_end = 0
        # 按**本连接**的段号顺序取累计正文：本段交付过就用本段，
        # 否则用同一连接里最近一个已交付的前序段。前一段可能在本段开口后才确认；
        # 换了连接（降级）则不跨账。
        prefix = self._seg_prefix_for(seg.id, link_id)
        if strip:
            if self._dedupe_shadow is not None:
                self._shadow_diff(text, self._diff_text_now(text))
            previous = seg.aliyun_delivered
            if previous is not None and audio is not None:
                old_text, old_audio = previous
                if (
                    audio.stream is old_audio.stream
                    and audio.boundaries[:len(old_audio.boundaries)] == old_audio.boundaries
                    and text.startswith(old_text)
                    and text[-1] in PHRASE_BREAK
                ):
                    prefix_end = old_audio.boundaries[-1].end_char
            inc = text[prefix_end:]
        elif active:
            # 用**本段链路**的已交付前缀判增量：全局水位可能已被后面确认的段
            # 覆盖（第三段定稿后，第二段才回一个只有累计前缀的短包）。
            inc = self._diff_text(text, base=prefix)
        else:
            # 降级关闭旧识别器时仍可能交付迟到尾句。它不能使用或更新新识别器的水位。
            inc = text
        # 逐段前缀剥不动时，退回**全局已交付链**再试一次：同一句话跨了
        # 好几个 VAD 段、云端只给后半截时，只有全局水位接得上（段 4 回
        # "阀门保持开启。请立即撤离现场。在集合点等候。"，逐段前缀是
        # "请立即撤离现场。"，不在句首就剥不掉）。两处都对不上才当新内容。
        if (
            inc == text
            and self._delivered
            and self._delivered != prefix
            # **只借更早或同段的全局水位**：首段迟到时全局水位来自后段，
            # 借了就会把首段自己的前两句当"已交付"剥掉（A 的反例，用例
            # `test_late_first_final_does_not_borrow_later_prefix`）。
            and self._delivered_seg <= seg.id
        ):
            alt = strip_head(self._delivered, text)
            if alt and alt != text:
                inc = alt
        if not inc:
            # 整句在上一版里已经交付过。**仍要读作一次真定稿**：这个音频段
            # 要登记确认，本段 partial 改错的预览也要纠回来——否则界面会一直
            # 显示那段错误预览，下一段续写还会从错误文本后面接（A 的反例）。
            return self._publish_final_one(
                seg, text, end_t, now, False, cut, seg.id, repair=True,
                source_asr=asr, link=link_id,
            )
        # `cum` 是**全局已交付链**（这一场到目前为止交付过的文字）：历史用例、
        # 基准与 `_diff_text` 的默认水位都按它取前缀，所以这里仍然前接。
        # 逐段水位另算（见下方 `_seg_prefix` 的写入）：那条要求"确实剥掉了
        # 前缀"，否则会把上一段全文粘进来，下一段永远对不上、整段重发。
        cum = chain_text(prefix, inc)
        parts = phrase_breaks(inc)
        pub = None
        delivered = []
        all_closed = bool(parts)
        for i, p in enumerate(parts):
            stable = bool(p) and p[-1] in PHRASE_BREAK
            # 原段的闭合行已经交付。给新增的片段分配新段号，避免迟到的续片覆盖旧行。
            # 已被撤掉的行号也不能复用（界面按退休丢弃该行事件），换新号。
            sid = (
                self._new_seg_id()
                if (prefix_end or i)
                else self._fresh_row_id(seg.id)
            )
            got = self._publish_final_one(
                seg, p, end_t, now, False, cut or stable, sid,
                independent=bool(prefix_end), source_asr=asr, link=link_id,
            )
            all_closed = all_closed and got is not None and got[1] == p and got[2]
            if got:
                pub = got
                delivered.append(p)
                if prefix_end:
                    seg.aliyun_tail_ids.append(sid)
        if strip:
            # 只有整版都已交付、且最后一片确实收口，才可作为下次的剥离水位。
            if audio is not None and all_closed and audio.boundaries[-1].end_char == len(text):
                seg.aliyun_delivered = (text, audio)
            else:
                seg.aliyun_delivered = None
        with self._state_lock:
            if asr is self._asr:
                # **按段号顺序推进全局前缀**：空闲时（`_seg is None`）迟到的
                # 旧段也不能把它拉回去；只有同段或更晚的段才能更新。
                if seg.id >= self._delivered_seg:
                    self._delivered = cum
                    self._delivered_seg = seg.id
                    self._delivered_phrases.extend(delivered)
                    del self._delivered_phrases[:-40]
        with self._publish_lock:
            # 本段自己的累计正文：再来同段定稿时按它判增量。
            # **用 `cumulative_text` 不用 `cum`**：前缀对不上（新一段从别的
            # 话题开始）时，`cum` 会把上一段全文粘进来，下一段拿这个假水位
            # 永远对不上，于是整段重发、同一句出现三四遍。
            # `cum` 只留给全局 `_delivered`，它的语义是"这一场交付过的文字"。
            self._seg_prefix[(link_id, seg.id)] = cumulative_text(prefix, inc, text)
        return pub

    def _note_confirmed(self, seg_id: int, audio_seg: int | None) -> None:
        """登记「这个音频段已收到真定稿」。

        **按音频段记，不按行记**：一行可能由多段拼成，记在行上会把下一段的
        正常占位也拦掉。行号与音频段号都记一份——调用方有时传的是行号
        （`independent` 分支），有时是音频段号。必须在 `_publish_lock` 内调用。
        """
        self._seg_confirmed.add(seg_id)
        if audio_seg is not None:
            self._seg_confirmed.add(audio_seg)

    def _publish_final_one(
        self,
        seg: _Segment,
        text: str,
        end_t: float | None,
        now: float,
        placeholder: bool,
        cut: bool,
        seg_id: int,
        *,
        independent: bool = False,
        repair: bool = False,
        source_asr: object | None = None,
        link: int | None = None,
        preapplied_revision: tuple[int, int, dict] | None = None,
        delivery_meta: dict | None = None,
        paired_target: str = "",
    ) -> tuple[int, str, bool] | None:
        # **同段确认检查、拼行、原文受理、确认登记放进同一个短临界区。**
        # 分开做的话，占位可以在"检查通过"之后、"拼行提交"之前被真定稿超车：
        # 放行后它照样拿到更大的 rev，真定稿的终译在发布核对时被判过期，
        # 两个界面封口后都没有译文（A 的并发反例）。事件与翻译入队在锁外。
        audio_seg = getattr(seg, "id", None)
        #: 译文能力看**这段定稿是谁产出的**：降级后旧识别器的迟到回调不能被
        #: 当成当前本机引擎，再送去外部 MT（那会同一行两次发布：by=asr + by=mt）。
        provider_asr = self._asr if source_asr is None else source_asr
        with self._publish_lock:
            link_id = self._link_no if link is None else int(link)
            # **同段迟到占位在改拼行状态之前拦**：`_rows.commit()` 会改行的
            # 累积文本/收口状态，改完再拒就晚了——下一段续写时已经确认的条件
            # 会丢（A 的并发反例）。
            if placeholder and (
                seg_id in self._seg_confirmed
                or (audio_seg is not None and audio_seg in self._seg_confirmed)
            ):
                return None
            retract_row: int | None = None
            if repair:
                # 真定稿与已确认正文同文（`_publish_final_phrases` 判成整句已交付）：
                # 行装配不会自己改回来，用权威正文把这一段的预览纠回去。
                #
                # **必须取 `confirmed_source`，不能取 `line.source`**：本段的占位
                # 可能已经把错误预览写进 `source`（"阀门保持开启，仅当警报解除"），
                # 拿它当定稿会把错的条件转正、还送去翻译（A 的反例）。
                row_id = self._rows.row_of(seg_id)
                if row_id is None:
                    # 这一行已经撤过：同一确认的重复下发，不再发 retract
                    self._note_confirmed(seg_id, audio_seg)
                    return None
                line = self._book.find(row_id)
                body = (line.confirmed_source if line is not None else "").strip()
                got = (
                    self._rows.restore(seg_id, body)
                    if (line is not None and body)
                    else None
                )
                if body:
                    if got is None:
                        # 有已确认正文、但这一行已经不是当前行：保留，不撤
                        self._note_confirmed(seg_id, audio_seg)
                        return None
                    row_id, full, closed = got
                else:
                    # 没有已确认正文。整行撤销还要求**这一行只由本段产生**：
                    # 别的段往里接过内容就不能删（A 的反例）。
                    self._note_confirmed(seg_id, audio_seg)
                    if not self._rows.only_segment(row_id, seg_id):
                        return None
                    retract_row = self._rows.retract(seg_id)
                    if retract_row is None:
                        return None
                    # 行号退休：同一段后来真的有新尾句时不能复用这个号；同时从书稿移除，绝不进入上下文历史
                    self._retired_rows.add(retract_row)
                    self._book.remove(retract_row)
                    # 这一段没有可见字幕，别把它算进"话说完 → 字幕出现"的延迟
                    self._timings.pop(seg_id, None)
            elif independent:
                # 已确认归属的迟到完整句单独成行，不改变另一个正在接收 partial 的行。
                # 行号已退休（该段撤过行）时换新号，否则界面会把事件丢掉。
                row_id, full, closed = self._fresh_row_id(seg_id), text, True
                line = self._book.get(row_id)
            else:
                # `cut=True` 时这一刀是本地硬切/切行的稳定段，必须当场封行
                #（见 commit 的说明）。
                row_id, full, closed = self._rows.commit(
                    seg_id, text, cut=cut, link=link_id, confirmed=not placeholder
                )
                line = self._book.get(row_id)
            cap_rev: dict | None = None
            if retract_row is None:
                if preapplied_revision is not None:
                    rev, seq, cap_rev_raw = preapplied_revision
                    cap_rev = dict(cap_rev_raw)
                    src_rev = rev
                    same_text = False
                    if not placeholder:
                        self._note_confirmed(seg_id, audio_seg)
                    text = full.strip()
                    vid = self._src_vid_for(row_id, text)
                    row_rev_gen = int(cap_rev.get("generation") or 0)
                else:
                    origin_val = str(delivery_meta.get("origin") or "") if delivery_meta else ""
                    eff_confirmed = (
                        bool(delivery_meta.get("is_true_server_final", False))
                        and origin_val not in ("soft_cut", "open_unconfirmed", "stop_placeholder")
                        if delivery_meta is not None
                        else True
                    )
                    eff_truncated = (
                        bool(delivery_meta.get("truncated", False)) and not eff_confirmed
                        if delivery_meta is not None
                        else False
                    )
                    eff_inc_reason = (
                        str(delivery_meta.get("incomplete_reason") or "") if eff_truncated else ""
                    )
                    src_rev, status, snap = line.apply_source_snapshot(
                        full,
                        placeholder=placeholder,
                        origin=seg_id,
                        note_same_segment=True,
                        source_confirmed=eff_confirmed,
                        delivery_origin=origin_val,
                        truncated=eff_truncated,
                        incomplete_reason=eff_inc_reason,
                    )
                    if status == "empty":
                        return None
                    if not placeholder:
                        self._note_confirmed(seg_id, audio_seg)
                    seq = snap.seq
                    row_rev_gen = snap.revision_gen
                    same_text = src_rev is None        # "same"：改不动
                    if same_text and placeholder:
                        return None
                    if same_text and snap.src_seg == seg_id:
                        return None
                    rev = snap.rev if same_text else src_rev
                    if same_text:
                        if not repair and not independent:
                            self._rows.restore(seg_id, snap.source)
                            full = snap.source
                    text = full
                    vid = self._src_vid_for(row_id, text)
        if retract_row is not None:
            # 撤行事件在锁外发：界面要删控件，不占着落句临界区。
            self._mt_note("retract", run=self._run_no, row=retract_row, seg=seg_id, reason="phantom_preview")
            self._emit(
                Event(
                    "retract",
                    retract_row,
                    "",
                    meta={"run": self._run_no, "seg": seg_id, "reason": "phantom_preview"},
                )
            )
            return None
        # ---- 以下都在锁外：计时、事件、翻译入队 ----
        timing = self._timings.get(seg.id)
        if timing is not None:
            timing.text = text
            timing.chars = len(text)
            timing.row_id = row_id
            timing.rev = max(timing.rev, int(rev or 0))
            if not timing.t_final:
                # 时间戳只记第一次落句：这才是"话说完 → 字幕出现"的真实延迟
                timing.t_final = now
                timing.t_speech_end = end_t or seg.t_last_audio or now
            if not placeholder:
                timing.t_final_exact = now
        onset_known = bool(getattr(seg, "onset_known", True))
        audio_frame_t = float(getattr(seg, "t_audio_frame", 0.0) or seg.t_onset)
        meta = {
            "run": self._run_no,
            "t_onset": seg.t_onset,
            "onset_known": onset_known,
            "t_audio_frame": audio_frame_t,
            "dur_s": round(max(0.0, (end_t or now) - seg.t_onset), 2),
            "finalize_ms": round(max(0.0, now - (end_t or now)) * 1000, 1),
            "rev": rev,
            "seq": seq,
            "vid": vid,
            "seg": seg_id,
            "closed": closed,
            "link": link_id,
            "revision_gen": row_rev_gen,
        }
        if placeholder:
            meta["placeholder"] = True
        if cap_rev is not None:
            meta["caption_revision"] = dict(cap_rev)
            if cap_rev.get("generation") is not None:
                meta["generation"] = int(cap_rev["generation"])
        if delivery_meta is not None:
            dm_origin = str(delivery_meta.get("origin") or "")
            dm_confirmed = (
                bool(delivery_meta.get("is_true_server_final", False))
                and dm_origin not in ("soft_cut", "open_unconfirmed", "stop_placeholder")
            )
            meta["origin"] = dm_origin
            meta["is_true_server_final"] = dm_confirmed
            meta["truncated"] = bool(delivery_meta.get("truncated", False)) and not dm_confirmed
            if delivery_meta.get("turn_id") is not None:
                meta["turn_id"] = delivery_meta.get("turn_id")
            if delivery_meta.get("delivery_id") is not None:
                meta["delivery_id"] = delivery_meta.get("delivery_id")
            if delivery_meta.get("parent_delivery_id") is not None:
                meta["parent_delivery_id"] = delivery_meta.get("parent_delivery_id")
            if delivery_meta.get("source_span") is not None:
                meta["source_span"] = delivery_meta.get("source_span")
            if meta["truncated"] and delivery_meta.get("incomplete_reason"):
                meta["incomplete_reason"] = str(delivery_meta.get("incomplete_reason"))
        # 帧时钟时间戳走旁路：基准脚本用「音频位置 0 的单调时间」把它换成音频位置，
        # 从而得到本行的开口/句尾。**不用 `dur_s`/`finalize_ms` 反推**——那两个字段
        # 一个取整、一个本身就在混算时钟，拿来当基准等于循环论证。
        # 键必须是 `row_id`（行号），不是 `seg_id`：一行可能由多段拼成，
        # 事件流里的 `seg_id` 字段装的也是行号，两边要对得上。
        bench.note("seg_clock", row=row_id, t_onset=seg.t_onset, t_end=end_t)
        if self._mt_audit is not None:
            self._mt_audit.note(
                "source_final",
                run=self._run_no,
                row=row_id,
                seg=seg_id,
                rev=rev,
                placeholder=bool(placeholder),
                onset=seg.t_onset if onset_known else None,
                onset_known=onset_known,
                t_audio_frame=audio_frame_t,
                t_speech_end=end_t or seg.t_last_audio or now,
                src_len=len(text),
            )
        self._emit(Event("final", row_id, text, meta=meta))
        if not placeholder and self._term_watch is not None:
            if self.cfg.mode == "interp" and getattr(provider_asr, "name", "") == "azure_translate":
                self._term_watch.submit_final(row_id, text, rev, paired_target=paired_target)
            else:
                self._term_watch.submit_final(row_id, text, rev)
        # 一段一译：每行自己的译文贴自己的块。自带译文的引擎
        # （Azure/Qwen 一体）不走翻译线程，否则同一句会译两遍。
        # **按产出这段定稿的识别器判**：降级后旧识别器的迟到回调仍自带终译，
        # 不能再按当前本机引擎送去外部 MT（A 的反例）。
        if (
            not placeholder
            and not getattr(provider_asr, "provides_translation", False)
            and (not same_text or not self._line_has_final_translation(row_id))
        ):
            # 同文定稿（正文没变）默认不重复送译；但如果这一行还没有终译（只有草稿或没有
            # 译文），必须补一次终译，否则行会一直停在草稿态直到收尾（末尾行漏译）。
            if cap_rev is not None:
                try:
                    self._enqueue_mt(row_id, text, src_rev, seg_id, caption_revision=cap_rev)
                except TypeError:
                    self._enqueue_mt(row_id, text, src_rev, seg_id)
            else:
                self._enqueue_mt(row_id, text, src_rev, seg_id)
        return row_id, text, closed

    def _line_has_final_translation(self, row_id: int) -> bool:
        line = self._book.find(row_id)
        if line is None:
            return False
        return bool((line.translation or "").strip()) and not bool(getattr(line, "draft", False))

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
        """发一条译文（布尔版）。理由码见 `_publish_translation_ex`。"""
        ok, _reason = self._publish_translation_ex(
            row_id, text, src_rev, draft=draft, by=by, timing_id=timing_id
        )
        return ok

    def _publish_translation_ex(
        self,
        row_id: int,
        text: str,
        src_rev: int | None = None,
        *,
        draft: bool = False,
        by: str = "mt",
        timing_id: int | None = None,
        source_text: str | None = None,
        accept_prefix: bool | None = None,
        stream_id: int | None = None,
        preview_request: str | None = None,
        caption_index: int | None = None,
        caption_source: str = "",
        caption_only: bool = False,
        caption_committed: bool = False,
        caption_previous: tuple[int, str] | None = None,
        speech_pause_ms: int = 0,
        spoken_breaks: tuple | None = None,
        numeric_update: tuple | None = None,
        spoken_heard: str | None = None,
        spoken_committed_len: int | None = None,
        urgent_paint: bool = False,
        check_locked_prefix: bool = False,
        allow_revision_override: bool = False,
        caption_revision: dict | None = None,
        generation: int | None = None,
        replace_draft: bool = False,
    ) -> tuple[bool, str]:
        """发一条译文，返回 (是否受理, 理由码)。

        **版本核对与写入在同一把行锁里**（`Line.try_accept_translation`）：
        先比对 `line.rev` 再调受理，两步之间原文可以再长一版，旧译文照样上屏
        （A 的第二个并发反例）。`source_text` 是这条译文对应的原文全文，
        由调用方在提交时锁定，不再从 `line` 现读。

        `row_id` 是**行**号（一行可能由多个 VAD 段拼成），`timing_id` 是段号，
        只用来记延迟指标。
        """
        if not self._translate:
            return False, "disabled"
        if draft and preview_request != "final" and row_id > 0 and row_id <= self._mai_final_row:
            return False, "stale_source"
        if draft and self._mai_display[0] and self._fast_mt is None:
            displayed_row, displayed_text = self._mai_display
            if row_id < displayed_row:
                return False, "stale_source"
            if (row_id == displayed_row and source_text and preview_request != "final"
                    and not is_prefix_version(source_text, displayed_text)):
                return False, "stale_source"
        if row_id in self._retired_rows:
            # 这一行已经被撤掉（真定稿证明它只是错误预览）：迟到的译文
            # 不许再把它画回来，也不许写进书稿。
            return False, "retired"
        line = self._book.get(row_id)
        # 前缀版本是否受理按**引擎策略**：累积型（火山/阿里/Qwen）行会一路变长，
        # 只否"被改写"的旧译；硬切封口的引擎保持严格核对，行为一字不变。
        if accept_prefix is None:
            accept_prefix = bool(getattr(self._pol, "mt_accept_prefix", False))
        # 受理在行锁里一次完成：`rev`/`seq`/`source`/`revision_gen` 全取**受理那一刻**的不可变快照。
        # `_emit` 可能被挂起，事件带出去的状态就是面板和记录的唯一权威，绝不解锁后回读 Line。
        (
            ok,
            reason,
            rev,
            seq,
            attach,
            matched_cap_rev,
            row_gen,
            snap,
            draft_replaced,
        ) = line.try_accept_translation_snapshot(
            text,
            src_rev,
            draft=draft,
            source_text=source_text,
            accept_prefix=accept_prefix,
            **({"spoken_committed_len": spoken_committed_len} if spoken_committed_len is not None else {}),
            **({"numeric_update": numeric_update} if numeric_update is not None else {}),
            **({"require_exact_source": True} if by == "asr" and not draft and source_text is not None else {}),
            **({"preview_request": preview_request} if preview_request is not None else {}),
            **({"check_locked_prefix": True} if check_locked_prefix else {}),
            **({"allow_revision_override": True} if allow_revision_override else {}),
            **({"caption_revision": dict(caption_revision)} if isinstance(caption_revision, dict) else {}),
            **({"generation": int(generation)} if generation is not None else {}),
            **({"replace_draft": True} if replace_draft else {}),
        )
        if not ok:
            return False, reason
        if not draft and self._term_watch is not None:
            if (by == "asr" and self.cfg.asr.provider == "azure_translate"
                    and source_text and source_text.strip() == snap.source.strip() and rev == snap.rev):
                # 同段同文的迟到译文没有第二个 final，沿用受理时核对过的原文与版本。
                self._term_watch.submit_translation(row_id, text, azure_ref=(rev, source_text.strip()))
            else:
                self._term_watch.submit_translation(row_id, text)
        if preview_request is None:
            # 正式译文（写进 Line 的那条）到了：**它就是屏上这一版的基线**。
            # 下一条流式请求的头几个切片比它短就压住，等流过它再换。
            # （不能在这里清空——清了下一次请求又从第一个字开始缩回去。）
            with self._mt_preview_lock:
                self._mt_preview_last[row_id] = (text or "").strip()
                if len(self._mt_preview_last) > 400:
                    for k in list(self._mt_preview_last)[:200]:
                        self._mt_preview_last.pop(k, None)
        if not draft:
            # 对账的第二端：**只有外部 MT** 的发布与 `mt_submit` 配对。
            # 识别器自带终译（`by="asr"`）从来没有 submit，混进 `mt_publish`
            # 会让账本凭空多出一条结案（submitted=2/published=3/unknown=1）。
            # 它按自己的来源单独记账，事件与体验采样照旧。
            kind = "mt_publish" if by == "mt" else f"{by}_publish"
            self._mt_note(kind, run=self._run_no, row=row_id, rev=rev)
        if draft:
            # 译文第一次出现 = 同传的真实体验指标，记在它被受理的那一刻
            self._note_draft(timing_id if timing_id is not None else row_id)
        timing = self._timings.get(timing_id if timing_id is not None else row_id)
        if timing is not None and not draft:
            timing.translation = text
            timing.t_translation = time.perf_counter()
        # 内容修订号只来自书稿 Line（matched_cap_rev 或 line.revision_gen），绝不混用调度请求号。
        out_gen: int | None = None
        if matched_cap_rev is not None and matched_cap_rev.get("generation") is not None:
            out_gen = int(matched_cap_rev["generation"])
        elif row_gen > 0:
            out_gen = int(row_gen)
        snap_source = snap.source or (source_text or "")
        self._emit(
            Event(
                "draft_translation" if draft else "translation",
                row_id,
                text,
                meta={
                    "run": self._run_no,
                    "by": by,
                    # `rev`/`src_rev` 是**实际覆盖**的原文版本（送译时那一版）；
                    # 前缀版本被受理时它比当前正文旧，界面不能拿它判迟到。
                    "rev": rev,
                    "src_rev": rev,
                    "cover_rev": rev,
                    # 草稿可截到句末，且 partial 不一定有独立 rev。展示端需要实际送译的文本。
                    "cover_text": source_text if source_text is not None else (snap_source if not draft else None),
                    **({"row_source": snap_source} if not draft and snap_source else {}),
                    "revision_gen": int(row_gen),
                    **({"generation": out_gen} if out_gen is not None else {}),
                    **({"caption_revision": dict(matched_cap_rev)} if matched_cap_rev is not None else {}),
                    **({"replace_draft": True} if draft_replaced else {}),
                    **({"spoken_breaks": spoken_breaks} if spoken_breaks is not None else {}),
                    **({"spoken_numbers": numeric_update} if numeric_update else {}),
                    **({"spoken_heard": spoken_heard} if spoken_heard and spoken_heard != source_text else {}),
                    # WP-5 两区渲染：亮字锁 [0:spoken_committed_len) 永不改口，之后是灰字尾区。
                    **({"spoken_committed_len": int(spoken_committed_len)}
                       if spoken_committed_len is not None else {}),
                    # WP-5 直绘快车道：跳过 24ms 合并与 16ms 布局定时器，立即同步绘制。
                    **({"urgent_paint": True} if urgent_paint else {}),
                    **({"speech_pause_ms": speech_pause_ms} if speech_pause_ms else {}),
                    # **界面按 `attach_rev` 判迟到**：受理那一刻正文到哪一版，
                    # 这条译文就挂在哪一版下。前缀版本 cover 旧、attach 新，
                    # 只有这样"引擎受理"与"界面接收"才是同一套口径。
                    "attach_rev": attach,
                    "seq": seq,
                    "seg": timing_id,
                    **({"stream_preview": stream_id} if stream_id is not None else {}),
                    **({"caption_index": caption_index, "caption_source": caption_source}
                       if caption_index is not None else {}),
                    **({"caption_previous": caption_previous} if caption_previous else {}),
                    **({"caption_only": True} if caption_only else {}),
                    **({"caption_committed": True} if caption_committed else {}),
                },
            )
        )
        return True, "ok"

    def _settle(
        self,
        seg_id: int,
        translation: str,
        *,
        row_id: int | None = None,
        rev: int | None = None,
    ) -> None:
        """结算或更新这一句的延迟指标（保留计时条目，不因首次结算丢掉后续修订跟踪）。"""
        timing = self._timings.get(seg_id)
        if timing is None:
            return
        timing.translation = translation
        timing.t_translation = self._clock()
        if row_id is not None:
            timing.row_id = int(row_id)
        if rev is not None:
            timing.rev = max(timing.rev, int(rev))
        timing.settled_count += 1
        timing.last_status = "settled"
        timing.metric_recorded_rev = timing.rev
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
        self._collect_recheck_usage(self._asr)
        pending_fn = getattr(self._asr, "pending_final_ids", None)
        pending = pending_fn() if pending_fn else set()
        with self._fin_lock:
            alive = set(self._awaiting)
            # **显示安定**（1.5 秒）：封口 + 结算指标，但**不摘条目**——
            # 摘了之后 `_on_asr_final` 查不到，迟到的真定稿就永远进不来。
            settled = [
                (k, v[0])
                for k, v in self._awaiting.items()
                if now - v[2] >= 1.5 and k not in self._settled_awaiting and k not in pending
            ]
            for k, _ in settled:
                self._settled_awaiting.add(k)
        for k, seg in settled:
            self._seal(k)
            for tail_id in list(getattr(seg, "aliyun_tail_ids", ())):
                self._seal(tail_id)
            self._record_metric(k)

        # **停止接纳**（8 秒）：这才真正摘条目，内存有界。
        # 与"显示安定"分开记：两件事的截止时间不一样，不能一次 pop 兼两用。
        with self._fin_lock:
            stale = [k for k, v in self._awaiting.items() if now - v[2] > 8.0 and k not in pending]
            for k in stale:
                self._awaiting.pop(k, None)
                self._settled_awaiting.discard(k)
        for k in stale:
            self._seal(k)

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
        if not line.source_confirmed or line.placeholder:
            return
        sealed_ok, snap = line.seal_snapshot()
        if not sealed_ok:
            return
        self._emit(
            Event(
                "sealed",
                row_id,
                snap.source,
                meta={
                    "run": self._run_no,
                    "rev": snap.rev,
                    "seq": snap.seq,
                    "revision_gen": snap.revision_gen,
                    "translated": bool(snap.translation),
                    "draft": snap.draft,
                },
            )
        )

    def _record_metric(self, seg_id: int) -> None:
        timing = self._timings.get(seg_id)
        if timing is None or not timing.text or not timing.t_speech_end:
            return
        if timing.metric_recorded_rev == timing.rev and (timing.settled_count > 0 or timing.metric_recorded_rev >= 0):
            return
        timing.metric_recorded_rev = timing.rev
        stats = self._lat.record(timing)
        self._emit(Event("metric", seg_id, "", meta=stats))

    def _enqueue_mt(
        self,
        row_id: int,
        text: str,
        rev: int | None = None,
        seg_id: int | None = None,
        *,
        caption_revision: dict | None = None,
    ) -> None:
        """入队闸门：close 后到达的旧会话回调直接隔离。

        例外是**已接纳**的回调（`_cb_state.accepted`）：它可能在 close 期间
        还在发布/入队，属于本场，不能把它的定稿当迟到丢掉。它在途计数归零前
        MT 不会退，所以这条一定会被消费。
        """
        with self._mt_gate_lock:
            if not self._accept_finals and not getattr(
                self._cb_state, "accepted", False
            ):
                self._mt_stale_dropped += 1
                return
            self._enqueue_mt_locked(
                row_id, text, rev, seg_id, caption_revision=caption_revision
            )

    def _enqueue_mt_locked(
        self,
        row_id: int,
        text: str,
        rev: int | None = None,
        seg_id: int | None = None,
        *,
        caption_revision: dict | None = None,
    ) -> None:
        """识别器没给译文时退回翻译线程。passthrough 会原样返回，别入队。"""
        if self._mt is None:
            return
        if getattr(self._mt, "name", "") == "passthrough":
            # 没有译文就是没有，不要伪造一个 t_translation 让"可见_ms"好看
            self._record_metric(seg_id)
            return
        if self._fast_mt is not None:
            # 极速并发顺句管线：定稿直达 Commit 通道（0ms 抢占、无队列等待）。
            if rev is None:
                rev = self._book.get(row_id).rev
            cap_gen = (
                int(caption_revision["generation"])
                if isinstance(caption_revision, dict) and caption_revision.get("generation") is not None
                else None
            )
            with self._fast_push_lock:
                self._fast_pending_finals[row_id] = int(rev)
                if cap_gen is not None:
                    self._fast_pending_gen[row_id] = cap_gen
            first_mono = self._get_first_partial_mono(row_id)
            self._mt_note("mt_submit", run=self._run_no, row=row_id, rev=rev)
            opt_kw: dict[str, object] = {}
            if first_mono is not None:
                opt_kw["first_partial_mono"] = first_mono
            if isinstance(caption_revision, dict):
                opt_kw["caption_revision"] = dict(caption_revision)
            self._call_with_optional_kwargs(
                self._fast_mt.submit_final,
                row_id,
                seg_id or row_id,
                text,
                rev,
                self._context_snapshot(row_id),
                **opt_kw,
            )
            return
        if self._interpreter:
            self._drop_one_draft(row_id)
        elif self._mai_draft_enabled:
            self._mai_final_row = max(self._mai_final_row, row_id)
            if self._mai_draft_job and self._mai_draft_job[0] <= self._mai_final_row:
                self._mai_draft_job = None
        elif caps.uses_reading_first_mai_zh(self.cfg):
            self._drop_one_draft(row_id)
        elif self.cfg.mt.provider == "llamacpp":
            # 本地单机推理：排队中的草稿给定稿让路（同一台 CPU 上抢线程只会两个都慢）。
            self._drop_one_draft()
        if rev is None:
            rev = self._book.get(row_id).rev
        # 上下文在**入队这一刻**定下来（快照模式）；legacy 模式该位为 None，
        # 出队时仍读旧 deque，请求与旧版一致。
        item = (
            row_id,
            text,
            False,
            self._clock(),
            rev,
            seg_id or row_id,
            self._context_snapshot(row_id),
        )
        # 逐条对账的第一端：**应译**就登记，不是"入队成功"才登记。
        # 容量判断在登记之后：否则拒收的键没有 submit，对账里会被算成
        # `unknown`（凭空出现），"16 发布 + 1 拒收"看起来就不平。
        self._mt_note("mt_submit", run=self._run_no, row=row_id, rev=rev)
        # 满队时**先替换**同一行的可撤回旧版（inbox / held / `_mtq` 里还未开跑的），
        # 再查容量。原来先查容量再替换：28 条积压时，带条件从句的新版直接被拒，
        # 旧版排空后上屏——用户看到的是已经被原文否定的那句。
        if self._replace_obsolete_mt(row_id, text, rev, item):
            self._mt_inbox_cv.notify()
            return
        # 迟到的旧任务单独结案：这一行已经有更新版本在排队，旧稿翻译出来
        # 也过不了发布核对。直接记终态，不排队、不占容量、不浪费一次调用。
        if self._has_newer_pending(row_id, rev):
            self._note_mt_suppressed(row_id, rev, "", reason="stale_source")
            return
        # **接纳 = 入队，同一步**：在 `_mt_gate_lock` 内一次完成「查占用 + 追加」，
        # 不存在“已获准但没位置”的中间态。满了直接显式失败，绝不挤掉已接纳的定稿
        # （5a）。容量是两级合计：inbox(含 held) 16 + `_mtq` 12。
        inbox_used = len(self._mt_inbox) + (1 if self._feeder_held is not None else 0)
        if inbox_used >= MT_INBOX_CAP:
            self._fail_final(item, "queue_overflow_final_dropped")
            return
        self._mt_inbox.append(item)
        self._mt_inbox_cv.notify()
        # 同一行更早的定稿已经过时：这一行在一句里被切了好几段，
        # 每段都排一条翻译，队列被同一句话自己塞满，最新那句反而最后才轮到。
        # 这是**正常取代**，不是队列拒绝；不记失败事件。
        self._prune_obsolete_mt(row_id, text, rev)

    def _fail_final(self, item: tuple, reason: str) -> None:
        """队列满时定稿没能入队/被挤掉：发一条显式失败，别静默丢。

        `Event("error")` 是现有契约，面板/日志已经会显示；`meta` 里带
        `row/rev/reason`，离线账本与导出可以按行号+版本对账。
        草稿不走这里：草稿丢一条只是慢一拍，不算有效定稿。
        """
        if len(item) < 5 or (len(item) > 2 and item[2]):
            return
        row_id, rev = item[0], item[4]
        # 拒收必须记账：满队丢定稿是**失败**，不是"被取代"，
        # 两者混在一起对账就永远平不了。
        self._mt_note("mt_reject", run=self._run_no, row=row_id, rev=rev, reason=reason)
        self._emit(
            Event(
                "error",
                row_id,
                "翻译队列已满，定稿被丢弃",
                meta={
                    "scope": "mt",
                    "reason": reason,
                    "row": row_id,
                    "rev": rev,
                },
            )
        )

    @staticmethod
    def _is_obsolete(old: tuple, row_id: int, new_rev: int, new_text: str) -> bool:
        """同行的旧任务是否该被这一版取代。

        **低版本绝不替换高版本**：迟到的旧稿（rev 更小）就算文本更长、就算
        新稿是它的前缀，也不能挤掉已经排队的新版。反过来，同一句从较长的
        `rev1` 纠正为较短的 `rev2` 时，`extends(rev2, rev1)` 是成立的——只看
        前缀就会让 `rev1` 把排队中的 `rev2` 换掉，随后 `rev1` 又被发布检查
        拦下，排空后这行连译文都没有（A 的并发反例）。

        两条判据（都要求 `new_rev >= old` 的版本号）：
        * **版本号更新**：中文的条件从句常加在句首，`extends()` 只认句尾续写，
          只看文本会把"仅当警报解除，阀门保持开启"判成不相关；
        * **同版本号但文本是续写**：直接调用/测试里 rev 可能相同（未走书稿），
          这时退回原来的前缀判据，避免把同一条重复排队。
        """
        if old[0] != row_id or old[2]:
            return False
        if old[4] > new_rev:
            return False
        return old[4] < new_rev or extends(old[1], new_text)

    def _has_newer_pending(self, row_id: int, rev: int) -> bool:
        """同一行是否已经有**更新版本**的待译任务（feeder / inbox / `_mtq`）。"""
        with self._mt_gate_lock:
            held = self._feeder_held
            if held is not None and held[0] == row_id and not held[2] and held[4] > rev:
                return True
            for it in self._mt_inbox:
                if it[0] == row_id and not it[2] and it[4] > rev:
                    return True
            with self._mtq.mutex:
                for it in self._mtq.queue:
                    if it[0] == row_id and not it[2] and it[4] > rev:
                        return True
        return False

    def _mark_superseded(self, old: tuple, new_rev: int) -> None:
        """记一条"旧版被新版本取代"：正常归宿，不算失败。"""
        self._mt_superseded.append({"row": old[0], "rev": old[4], "by_rev": new_rev})
        self._mt_note(
            "mt_superseded", run=self._run_no, row=old[0], rev=old[4], by_rev=new_rev
        )

    def _replace_obsolete_mt(
        self, row_id: int, text: str, new_rev: int, item: tuple
    ) -> bool:
        """在**同一临界区**里把同行的可撤回旧版原地换掉，返回是否换成功。

        三处都要看：feeder 手里的、inbox 里排队的、`_mtq` 里还没被取走的。
        换掉而不是"丢掉再追加"：队列长度不变，满队时也不会因为"先删后加"
        中间被别的行插入而丢掉新版。已经在跑的那条撤不回，只能让它跑完，
        发布前再由版本核对挡住（见 `_mt_loop`）。

        **判定只看版本号，不看文本前缀**：中文的条件从句常加在句首
        （"仅当警报解除，阀门保持开启"），`extends()` 只认句尾续写，
        会把这种"更完整的新版"判成不相关，结果新版被拒、旧版上屏。
        """
        replaced: tuple | None = None
        with self._mt_gate_lock:
            held = self._feeder_held
            if (
                held is not None
                and self._is_obsolete(held, row_id, new_rev, text)
            ):
                self._feeder_held = item
                replaced = held
            else:
                for i, it in enumerate(self._mt_inbox):
                    if self._is_obsolete(it, row_id, new_rev, text):
                        self._mt_inbox[i] = item
                        replaced = it
                        break
                if replaced is None:
                    with self._mtq.mutex:
                        for i, it in enumerate(self._mtq.queue):
                            if self._is_obsolete(it, row_id, new_rev, text):
                                self._mtq.queue[i] = item
                                self._mtq.not_full.notify()
                                replaced = it
                                break
            if replaced is None:
                return False
            self._mark_superseded(replaced, new_rev)
            if len(self._mt_superseded) > 200:
                del self._mt_superseded[:-200]
            return True

    def _prune_obsolete_mt(self, row_id: int, text: str, new_rev: int = -1) -> int:
        """丢掉同一行里被更完整版本取代的定稿任务。返回丢掉几条。

        三处都要扫：旧版本可能还停在 inbox（未转交）、正被 feeder 拿着
        （`_feeder_held`）、或已在 `_mtq`。撤回 held 时把它置空，feeder 在
        下一次 put 前会核对身份并放弃——否则旧版本还会被转交，账本漏记。
        """
        removed: list[tuple] = []
        with self._mt_gate_lock:
            held = self._feeder_held
            if (
                held is not None
                and self._is_obsolete(held, row_id, new_rev, text)
            ):
                removed.append(held)
                self._feeder_held = None
            if self._mt_inbox:
                keep: deque[tuple] = deque()
                for it in self._mt_inbox:
                    if self._is_obsolete(it, row_id, new_rev, text):
                        removed.append(it)
                    else:
                        keep.append(it)
                if len(keep) != len(self._mt_inbox):
                    self._mt_inbox = keep
            with self._mtq.mutex:
                keep_q = []
                for it in self._mtq.queue:
                    if self._is_obsolete(it, row_id, new_rev, text):
                        removed.append(it)
                        continue
                    keep_q.append(it)
                # 已在 `_mtq.mutex` 内：不能用 `qsize()`（它会再拿同一把非可重入锁）。
                if len(keep_q) != len(self._mtq.queue):
                    self._mtq.queue.clear()
                    self._mtq.queue.extend(keep_q)
                    self._mtq.not_full.notify_all()
        for it in removed:
            self._mark_superseded(it, new_rev)
        if len(self._mt_superseded) > 200:
            del self._mt_superseded[:-200]
        return len(removed)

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
        self, row_id: int, text: str, rev: int | None = None, seg_id: int | None = None,
        *, offer: ip.Offer | None = None,
    ) -> bool:
        with self._mt_gate_lock:
            if not self._accept_finals and not getattr(
                self._cb_state, "accepted", False
            ):
                self._mt_stale_dropped += 1
                return False
            return self._enqueue_draft_locked(row_id, text, rev, seg_id, offer=offer)

    def _enqueue_draft_locked(
        self, row_id: int, text: str, rev: int | None = None, seg_id: int | None = None,
        *, offer: ip.Offer | None = None,
    ) -> bool:
        """草稿不排队：同一段只留最新的一个。

        翻译接口慢（百度 0.5–2 秒/次）时，草稿按 0.45 秒的节奏入队会把 12 格队列
        塞满，后面的草稿全被丢掉，用户看到的是"整句说完才蹦出译文"。
        这里改成统一覆盖：先清掉同段的旧草稿，再放新的——译文本就是"越新越有用"。

        **入队时刻必须取 `self._clock()`**：队列里的时间戳只服务消费端的
        `wait_ms` 与 `stale_s` 过期判断，两者都用引擎时钟。调用方的 `now` 是
        **节流时间**，来源随路径不同（实时采集是 `perf_counter()`，回放是
        按 `block_ms` 推进的合成帧时钟，显示路径还会重取 `perf_counter()`）——
        它不该、也不能充当 MT 入队时间：一旦与引擎时钟不同源，消费端就会算出
        负等待，或把还没过期的草稿判成过期。节流仍由 `_maybe_provisional`
        用调用方 `now` 判断，两笔账各记各的。
        """
        if (offer or self.cfg.mt.provider == "llamacpp") and (
            self._mt_busy or self._mt_inbox or self._feeder_held is not None or not self._mtq.empty()
        ):
            return False
        if rev is None:
            rev = self._book.get(row_id).rev
        item = (row_id, text, True, self._clock(), rev, seg_id or row_id,
                self._context_snapshot(row_id))
        if offer:
            item += (offer,)
        if self._mai_draft_enabled:
            if self._stop.is_set() or row_id <= self._mai_final_row or row_id < self._mai_display[0]:
                return False
            self._mai_draft_job = item
            self._mai_draft_cv.notify()
            return True
        if caps.uses_reading_first_mai_zh(self.cfg):
            if row_id < self._mai_display[0] or self._book.get(row_id).sealed:
                return False
            self._drop_one_draft()
        else:
            self._drop_one_draft(row_id)
        return self._put_mt(item)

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
        if self._vad.in_speech or getattr(self._asr, "keep_server_turn_open", False):
            self._begin(now, now, onset_known=False, t_audio_frame=now)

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
        seg = self._active_seg()
        if seg is None:
            return
        limit = max(1.2, self.cfg.vad.min_silence_ms / 1000 * 1.3)
        if time.perf_counter() - seg.t_last_audio > limit:
            if hasattr(self._asr, "notify_speech_end"):
                self._asr.notify_speech_end()
            self._tail_grace(seg)
            self._finalize(seg.t_last_audio, keep_vad=False)

    def _flush_on_stop(self, now: float) -> None:
        """停止前把「正在说的这一句」按已有音频落句。

        不能等 VAD 的 `ended`：用户说完立刻点停止时，静音还不够 650ms，
        等不到句尾判定。这里直接用最后一帧音频的时刻当句尾，
        让这句话走完整的落句 + 翻译链路——少一句，用户是看得见的。
        """
        seg = self._active_seg()
        if seg is None:
            return
        if hasattr(self._asr, "notify_speech_end"):
            self._asr.notify_speech_end()
        self._tail_grace(seg)
        if getattr(self._asr, "keep_server_turn_open", False):
            if seg.id in self._retired_rows and hasattr(self._asr, "open_interim_text"):
                # 补静音期间旧尾段可能被吸收，随后又收到下一回合。仅接回新正文。
                self._clear_seg(expected=seg)
                fresh = self._asr.open_interim_text()
                if fresh or self._asr.take_sentence_flag():
                    seg = self._begin(seg.t_last_audio or now, now, onset_known=False)
                    seg.text = fresh
            # 尾部静音可能一次触发多个 SDK 句段，逐条结算后再关闭当前段。
            while self._asr.take_sentence_flag():
                self._roll(seg.t_last_audio or now, cut=True)
            seg = self._active_seg()
            if seg is None:
                return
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
            if getattr(self._asr, "uses_server_turns", False):
                if self._asr.take_sentence_flag():
                    break
                if text:
                    seg.text = ip.join_turn(getattr(seg, "joined_zh", ""), text, draft=True)
                time.sleep(0.05)
                continue
            if text and len(text) > last_len:
                seg.text = text
                last_len = len(text)
                last_grow = time.perf_counter()
            elif time.perf_counter() - last_grow >= 0.3:
                break       # 已经 0.3 秒没有新字：云端判完了，别再空等
            time.sleep(0.05)

    # ------------------------------------------------------------------ 入站转交
    def _feeder_step(self) -> bool:
        """feeder 的一步：把 held 转交出去，或从 inbox 取一条。

        返回 True 表示这一步有进展（转交成功或取到新任务），False 表示
        当前无事可做（空/满/该退出）。容量等待不在这里：`put_nowait` 是
        非阻塞的，满了就返回 False，由线程循环在**锁外**短睡重试——
        拿着 `_mt_gate_lock` 等 `_mtq` 满会挡住所有 ASR 回调（B3 第②步）。
        转交成功与 `_feeder_held` 清除在同一次短临界区提交（B2）。
        """
        with self._mt_gate_lock:
            # 退出条件：**close 之后**（`_feeder_stop`）且手里/inbox 全空，
            # 也没有已获准但尚未入队的 ASR 回调。只看 `_stop` 会提前退（B1a）。
            if (
                self._feeder_stop.is_set()
                and not self._mt_inbox
                and self._feeder_held is None
                and self._asr_inflight == 0
            ):
                self._feeder_done.set()
                return False
            if self._feeder_held is None:
                if not self._mt_inbox:
                    return False
                self._feeder_held = self._mt_inbox.popleft()
            item = self._feeder_held
            try:
                self._mtq.put_nowait(item)
            except queue.Full:
                return False
            self._feeder_held = None
            return True

    def _mt_feeder_loop(self) -> None:
        """持续把已接纳的定稿转入工作队列。"""
        while True:
            if self._feeder_step():
                continue
            with self._mt_gate_lock:
                if self._feeder_done.is_set():
                    return
                # 等新任务 / 容量 / 停止信号；50ms 回来看一次退出条件。
                self._mt_inbox_cv.wait(0.05)

    def _take_mt(self, timeout: float = 0.1):
        """从 `_mtq` 取件，并把 `_mt_busy` 置起来——同一把短锁内提交。

        `get_nowait` 是非阻塞的，所以可以放在 `_mt_gate_lock` 内；等待在
        锁外轮询。这样「已出队、未计入 inflight」的窗口不存在，
        `queued_finals + inflight` 不会少一条（任务卡 §2.3-2）。
        """
        deadline = time.perf_counter() + max(0.0, timeout)
        while True:
            with self._mt_gate_lock:
                if caps.uses_reading_first_mai_zh(self.cfg):
                    # 保持终译 FIFO。若仅有草稿，先让 feeder 转入已接纳的终译。
                    if self._mt_inbox or self._feeder_held is not None:
                        self._feeder_step()
                    with self._mtq.mutex:
                        pending = self._mtq.queue
                        if pending and pending[0][2]:
                            for i, job in enumerate(pending):
                                if not job[2] and job[1]:
                                    del pending[i]
                                    pending.appendleft(job)
                                    break
                try:
                    item = self._mtq.get_nowait()
                except queue.Empty:
                    item = None
                else:
                    self._mt_busy = True
                    return item
            if time.perf_counter() >= deadline:
                return None
            time.sleep(0.01)

    # ------------------------------------------------------------------ 翻译线程
    def _close_mt_preview(self, row_id: int, stream_id: int, *, discard: bool = False) -> None:
        meta = {"stream_end": stream_id}
        if discard:
            meta["discard_preview"] = True
        self._emit(Event("draft_translation", row_id, "", meta=meta))

    def _preview_regressed(self, row_id: int, out: str) -> bool:
        """这一条流式预览切片是不是「比屏上那版还短、而且是它的前缀」。

        每条草稿/终译请求都从**整段原文的第一个字**重新流一遍。上一轮已经流到
        「胆固醇沉积或斑块几乎总是罪魁祸首」，新一轮的头几个切片只有「胆固醇」
        「胆固醇沉积」——直接发出去，屏幕上的译文就先缩回去再长出来。实测千问
        3.1 一行 20 秒里这种回缩每秒都有一次。

        **只压预览切片，不会吞掉任何一条译文**：完整响应到货时 `_mt_loop` 末尾
        还会发一条不带 `preview_request` 的正式译文（写进 `Line.translation`），
        预览被压住只是让屏上先留着更长的那一版。
        """
        with self._mt_preview_lock:
            last = self._mt_preview_last.get(row_id, "")
            if last and len(out) <= len(last) and last.startswith(out):
                return True
            self._mt_preview_last[row_id] = out
            if len(self._mt_preview_last) > 400:
                for k in list(self._mt_preview_last)[:200]:
                    self._mt_preview_last.pop(k, None)
            return False

    def _read_mt_stream(
        self, row_id: int, seg_id: int, rev: int, provisional: bool, text: str,
        context: list[tuple[str, str]], terms: list[TermHint] | None, stream_id: int,
        *, caption: tuple[int, str] | None = None, source_text: str | None = None,
        paired: bool = False,
    ) -> str:
        previous = ""
        last_at = None

        def on_progress(out: str) -> None:
            nonlocal previous, last_at
            now = self._clock()
            # 首段直接发，后续合并到最多每 80 ms 一次，让 Qt 有时间绘制。
            if paired or out == previous or (last_at is not None and now - last_at < 0.08):
                return
            # 按句送译的悬浮条（caption）每句一条，基线不同，别拿行级基线压它
            if provisional and 0 < row_id <= self._mai_final_row:
                return
            if (caption is not None and provisional
                    and (caps.uses_caption_zh_audit(self.cfg) or caps.uses_caption_en_audit(self.cfg))):
                line = self._book.get(row_id)
                if (
                    row_id < self._live_caption_latest[0]
                    or line.sealed
                    or (not line.placeholder and line.rev > rev)
                    or (line.translation and not line.draft and line.mt_rev >= rev)
                ):
                    return
            if caption is None and self._preview_regressed(row_id, out):
                return
            previous, last_at = out, now
            self._publish_translation_ex(
                row_id, out, rev, draft=True, timing_id=seg_id, source_text=source_text or text,
                stream_id=stream_id,
                preview_request="caption" if caption else ("draft" if provisional else "final"),
                caption_index=caption[0] if caption else None,
                caption_source=caption[1] if caption else "",
            )

        try:
            options = {"terms": terms, "on_progress": on_progress}
            if caption is not None:
                limit = 6.0 if self._uses_caption_backfill() else LIVE_CAPTION_READ_TIMEOUT_S
                options["read_timeout_s"] = min(self.cfg.mt.timeout_s, limit)
            return self._mt.translate_stream(text, context, **options)
        except Exception:
            if caption is None:
                self._close_mt_preview(row_id, stream_id, discard=True)
            raise

    def _queue_google_caption_backlog_locked(
        self, ev: Event, units: list[str], end_exclusive: int, now: float,
    ) -> bool:
        """为 Google 多块段补齐已封口或被改写的前序句块（调用方须持有 `_live_caption_cv`）。"""
        queued = False
        min_row = max(0, self._live_caption_latest[0] - 1)
        if self._live_caption_backlog:
            self._live_caption_backlog = deque(
                j for j in self._live_caption_backlog if j.row >= min_row
            )
        qwen_zh = caps.uses_qwen_zh_audit(self.cfg)
        audited_en = caps.uses_caption_en_audit(self.cfg)
        for i in range(end_exclusive):
            unit = units[i].strip()
            if not _meaningful(unit):
                continue
            previous = ev.meta.get("caption_previous") if i == 0 else None
            prev_sent = self._live_caption_sent.get((ev.seg_id, i))
            if prev_sent == (unit, True, previous):
                continue
            if ((qwen_zh or audited_en) and prev_sent is not None and prev_sent[1]
                    and prev_sent[2] == previous and same_phrase(prev_sent[0], unit)):
                continue
            job = _LiveCaption(
                row=ev.seg_id, seg=ev.meta.get("seg", ev.seg_id),
                rev=ev.meta.get("rev", 0), index=i,
                source=unit, full=ev.text, final=True, queued_at=now,
                previous=previous,
            )
            found = False
            for pos, existing in enumerate(self._live_caption_backlog):
                if existing.row == ev.seg_id and existing.index == i:
                    found = True
                    if (existing.source != unit or existing.rev < job.rev
                            or existing.previous != previous):
                        self._live_caption_backlog[pos] = job
                        queued = True
                    break
            if not found:
                self._live_caption_backlog.append(job)
                queued = True
        return queued

    def _uses_caption_backfill(self) -> bool:
        return (
            self.cfg.asr.provider in ("google", "gemini_transcribe")
            or caps.uses_qwen_zh_audit(self.cfg)
            or caps.uses_caption_en_audit(self.cfg)
        )

    def _is_chirp3(self) -> bool:
        return self.cfg.asr.provider == "google" and self.cfg.google.model == "chirp_3"

    def _is_chirp3_confirmed(self, seg_id: int) -> bool:
        fn = getattr(self._asr, "is_turn_confirmed", None)
        return bool(fn and fn(seg_id))

    def _has_live_caption_for_row(self, row_id: int) -> bool:
        with self._live_caption_cv:
            return any(r == row_id for r, _ in self._live_caption_sent)

    def _offer_live_caption(self, ev: Event) -> None:
        units = live_caption_units(ev.text, self.cfg)
        final = ev.kind == "final" and not ev.meta.get("placeholder")
        tail = units[-1] if units else ""
        confirmed_chirp3 = (
            not final
            and self._is_chirp3()
            and (self._is_chirp3_confirmed(ev.seg_id) or ends_with_sentence(tail))
        )
        qwen_zh = caps.uses_qwen_zh_audit(self.cfg)
        audited_en = caps.uses_caption_en_audit(self.cfg)
        held_qwen = (
            not final
            and (qwen_zh or (audited_en and self.cfg.asr.provider in ("qwen_cloud_asr", "google")))
            and bool(getattr(self._asr, "is_turn_held", lambda: False)())
        )
        text = tail if (final or confirmed_chirp3 or held_qwen) else stable_prefix(tail)
        backfill = self._uses_caption_backfill()
        audited_zh = caps.uses_caption_zh_audit(self.cfg)
        audited = audited_zh or audited_en
        if (caps.uses_google_zh_audit(self.cfg) or self._is_chirp3()) and ev.meta.get("placeholder"):
            return
        if not final and audited:
            line = self._book.get(ev.seg_id)
            if line.sealed or (not line.placeholder and line.rev > ev.meta.get("rev", 0)) or (
                line.translation and not line.draft and line.mt_rev >= ev.meta.get("rev", 0)
            ):
                return
        if not final and not confirmed_chirp3 and self.cfg.mt.source_lang == "en" and (last_word := tail_word(text)):
            if last_word in _EN_COMPOUND_PREFIXES:
                text = tail.rstrip(".?!")
            elif open_tail(text + "."):
                if backfill:
                    # 稀疏草稿可能只回一次，句尾介词不应拦住已说完的长前缀。
                    while text and open_tail(text + "."):
                        text = text.rpartition(" ")[0].rstrip(" ,;:")
                    # The recognizer has already continued beyond this prefix.
                    # Two complete words are enough for a draft; a lone word waits.
                    if len(text.split()) < 2:
                        text = ""
                else:
                    text = ""
        index = len(units) - 1
        with self._live_caption_cv:
            key = (ev.seg_id, ev.meta["vid"])
            if self._live_caption_done:
                return
            now = self._clock()
            if backfill:
                if ev.meta["vid"] < self._live_caption_row_vid.get(ev.seg_id, 0):
                    return
                self._live_caption_row_vid[ev.seg_id] = ev.meta["vid"]
                if len(self._live_caption_row_vid) > 256:
                    for old_row in sorted(self._live_caption_row_vid)[:-128]:
                        self._live_caption_row_vid.pop(old_row, None)
                if key < self._live_caption_latest:
                    # 上一行（仍在悬浮条可见）的多块真定稿如果在新行开口后才到，
                    # 不能整条丢弃——把其中漏译或被改写的句块补进 backlog，不抢当前行草稿位。
                    if (not audited and final and len(units) > 1
                            and ev.seg_id >= self._live_caption_latest[0] - 1):
                        if self._queue_google_caption_backlog_locked(ev, units, len(units), now):
                            self._live_caption_cv.notify()
                    return
                self._live_caption_latest = key
                has_pair = index == 0 and bool(ev.meta.get("caption_previous"))
                if audited and final and not has_pair:
                    # 审计路径定稿由主翻译队列收敛（0ms 缓存晋升 / 缺块补齐 / 整行一次完成）；
                    # 立即清掉当前行及更早行的残余句块任务，防止旧行多块串行补译与主队列并发打架。
                    # 注：英译中跨行双句配对（caption_previous）须继续走句块通道产出联合译文。
                    if self._live_caption_job and self._live_caption_job.row <= ev.seg_id:
                        self._live_caption_job = None
                    if self._live_caption_backlog:
                        self._live_caption_backlog = deque(
                            j for j in self._live_caption_backlog if j.row > ev.seg_id
                        )
                    return
                if len(units) > 1:
                    limit = len(units) if final else len(units) - 1
                    queued_backlog = self._queue_google_caption_backlog_locked(ev, units, limit, now)
                    if final:
                        if self._live_caption_job and self._live_caption_job.row == ev.seg_id:
                            self._live_caption_job = None
                        if queued_backlog:
                            self._live_caption_cv.notify()
                        return
                    if queued_backlog:
                        self._live_caption_cv.notify()
                elif final and self._is_chirp3() and audited_zh:
                    if self._live_caption_job and self._live_caption_job.row <= ev.seg_id:
                        self._live_caption_job = None
                    return
            else:
                if key < self._live_caption_latest:
                    return
                self._live_caption_latest = key
            min_draft_chars = (
                max(self.cfg.interim.min_chars, 6)
                if (qwen_zh and not held_qwen and not ends_with_sentence(text))
                else self.cfg.interim.min_chars
            )
            if not final and (not self.cfg.interim.enabled or len(text) < min_draft_chars):
                # 句首还短时撤掉上一句等待发送的草稿。
                old = self._live_caption_job
                if old and (old.row != ev.seg_id or old.index != index):
                    self._live_caption_job = None
                return
            if not text:
                return
            old = self._live_caption_job
            if (old and old.row == ev.seg_id and old.index == index
                and old.final and not final and is_prefix_version(text, old.source)):
                return
            self._live_caption_job = _LiveCaption(
                row=ev.seg_id, seg=ev.meta.get("seg", ev.seg_id),
                rev=ev.meta.get("rev", 0), index=index,
                source=text, full=ev.text, final=final, queued_at=now,
                previous=ev.meta.get("caption_previous") if index == 0 else None,
            )
            self._live_caption_cv.notify()

    def _read_live_caption(self, job: _LiveCaption, stream_id: int | None) -> None:
        delivered = False
        audited_zh = caps.uses_caption_zh_audit(self.cfg)
        audited_en = caps.uses_caption_en_audit(self.cfg)
        audited = audited_zh or audited_en
        t_start = self._clock()
        out = ""
        try:
            snapshot = self._context_snapshot(job.row)
            if snapshot is not None:
                context = list(snapshot.pairs)
            elif self._ctxw is not None:
                context = []
            else:
                context = list(self._context.copy())
            request = chain_text(job.previous[1], job.source) if job.previous else job.source
            with self._mt_gate_lock:
                self._usage.add_chars(self.cfg.mt.provider, len(request))
            if stream_id is not None:
                out = self._read_mt_stream(
                    job.row, job.seg, job.rev, not job.final, request, context, None,
                    stream_id, caption=(job.index, job.source), source_text=job.full, paired=bool(job.previous),
                )
            else:
                out = self._mt.translate(request, context)
            t_end = self._clock()
            if self._mt_audit is not None:
                self._mt_audit.note(
                    "caption_mt",
                    run=self._run_no,
                    row=job.row,
                    seg=job.seg,
                    rev=job.rev,
                    idx=job.index,
                    committed=bool(job.final),
                    wait_ms=round((t_start - job.queued_at) * 1000, 1),
                    call_ms=round((t_end - t_start) * 1000, 1),
                    ok=bool(out),
                    in_len=len(request),
                    out_len=len(out or ""),
                )
            if out:
                qwen_zh = caps.uses_qwen_zh_audit(self.cfg)
                publish_rev = job.rev
                publish_committed = job.final
                if audited and not job.final:
                    line = self._book.get(job.row)
                    already_final = bool(line.translation and not line.draft and line.mt_rev >= job.rev)
                    if line.sealed or already_final:
                        if self._mt_audit is not None:
                            self._mt_audit.note(
                                "caption_drop_stale",
                                run=self._run_no,
                                row=job.row,
                                rev=job.rev,
                                idx=job.index,
                                reason="sealed_or_newer_rev",
                            )
                        return
                    if not line.placeholder and line.rev > job.rev:
                        # 千问 3.1 刚定稿但主队列尚在途时，只要本条草稿仍是当前定稿的有效前缀，
                        # 立即放行显示并写入缓存，避免主队列波动期间屏幕空白干等。
                        if qwen_zh and is_prefix_version(job.source, line.source):
                            publish_rev = line.rev
                            publish_committed = same_phrase(job.source, line.source)
                        else:
                            if self._mt_audit is not None:
                                self._mt_audit.note(
                                    "caption_drop_stale",
                                    run=self._run_no,
                                    row=job.row,
                                    rev=job.rev,
                                    idx=job.index,
                                    reason="sealed_or_newer_rev",
                                )
                            return
                self._publish_translation_ex(
                    job.row, out, publish_rev, draft=True, timing_id=job.seg, source_text=job.full,
                    preview_request="caption", caption_index=job.index, caption_source=job.source,
                    caption_only=True, caption_committed=publish_committed, caption_previous=job.previous,
                )
                if audited:
                    cap_sig = (
                        self._run_no,
                        (self._source_lang() or "").lower(),
                        (self.cfg.mt.target_lang or "").lower(),
                        tuple(context),
                    )
                    with self._live_caption_cv:
                        self._live_caption_out[(job.row, job.index)] = (job.source, job.previous, out, cap_sig)
                        if len(self._live_caption_out) > 256:
                            for old_key in sorted(self._live_caption_out)[:-128]:
                                self._live_caption_out.pop(old_key, None)
                if self._mt_audit is not None:
                    self._mt_audit.note(
                        "caption_publish",
                        run=self._run_no,
                        row=job.row,
                        rev=publish_rev,
                        idx=job.index,
                        committed=bool(publish_committed),
                    )
                delivered = True
        except Exception as exc:
            if self._mt_audit is not None:
                self._mt_audit.note(
                    "caption_fail",
                    run=self._run_no,
                    row=job.row,
                    rev=job.rev,
                    idx=job.index,
                    committed=bool(job.final),
                    reason=type(exc).__name__,
                )
            self._emit(Event("error", job.row, str(exc), meta={"scope": "mt", "caption_only": True}))
        finally:
            if not delivered and self._uses_caption_backfill():
                with self._live_caption_cv:
                    if self._live_caption_sent.get((job.row, job.index)) == (job.source, job.final, job.previous):
                        self._live_caption_sent.pop((job.row, job.index), None)
            if stream_id is not None:
                self._close_mt_preview(job.row, stream_id)

    def _try_cached_qwen_final(
        self, row_id: int, text: str, *, context: list[tuple[str, str]] | None = None
    ) -> str:
        """千问 3.1 中译英定稿仅在完整缓存且场次/语向/历史输入一致时复用。"""
        units = live_caption_units(text, self.cfg)
        if not units or len(units) > 2:
            return ""
        want_sig = (
            self._run_no,
            (self._source_lang() or "").lower(),
            (self.cfg.mt.target_lang or "").lower(),
            tuple(context or ()),
        )
        parts: list[str] = []
        with self._live_caption_cv:
            for idx, unit in enumerate(units):
                cached = self._live_caption_out.get((row_id, idx))
                if cached is None or cached[1] is not None or not same_phrase(cached[0], unit):
                    return ""
                if len(cached) >= 4 and cached[3] != want_sig:
                    return ""
                parts.append(cached[2].strip())
        return " ".join(p for p in parts if p)

    def _resolve_en_caption_final(
        self,
        row_id: int,
        seg_id: int,
        rev: int,
        text: str,
        context: list[tuple[str, str]],
        terms: list[TermHint] | None = None,
    ) -> tuple[str, bool] | None:
        """英译中句块定稿收敛：全块命中缓存时 0ms 晋升，多块缺块/改写时按块补译（绝不把 3–7 块合并成 1 坨）。

        返回 ``(full_translation, zero_call)``；单块未命中或超长退化时返回 ``None`` 交主队列常规翻译。
        """
        units = live_caption_units(text, self.cfg)
        if not units or len(units) > 16:
            return None
        resolved: list[str | None] = [None] * len(units)
        needs_commit: list[bool] = [False] * len(units)
        if not terms:
            want_sig = (
                self._run_no,
                (self._source_lang() or "").lower(),
                (self.cfg.mt.target_lang or "").lower(),
                tuple(context or ()),
            )
            with self._live_caption_cv:
                for idx, unit in enumerate(units):
                    cached = self._live_caption_out.get((row_id, idx))
                    if (
                        cached is not None
                        and cached[1] is None
                        and same_phrase(cached[0], unit)
                        and (len(cached) < 4 or cached[3] == want_sig)
                    ):
                        out_piece = cached[2].strip()
                        if out_piece:
                            resolved[idx] = out_piece
                            prev_sent = self._live_caption_sent.get((row_id, idx))
                            if not (
                                prev_sent is not None
                                and prev_sent[1]
                                and prev_sent[2] is None
                                and same_phrase(prev_sent[0], unit)
                            ):
                                needs_commit[idx] = True
        missing = [i for i, piece in enumerate(resolved) if piece is None]
        if not missing:
            for idx, unit in enumerate(units):
                if needs_commit[idx]:
                    self._publish_translation_ex(
                        row_id, resolved[idx] or "", rev, draft=True, timing_id=seg_id,
                        source_text=text, preview_request="caption", caption_index=idx,
                        caption_source=unit, caption_only=True, caption_committed=True,
                    )
                    with self._live_caption_cv:
                        self._live_caption_sent[(row_id, idx)] = (unit, True, None)
            full = ""
            for piece in resolved:
                full = chain_text(full, piece or "")
            return (full, True) if full else None
        if len(units) <= 1:
            return None

        def _translate_unit(unit_text: str, unit_ctx: list[tuple[str, str]]) -> str:
            with self._mt_gate_lock:
                self._usage.add_chars(getattr(self._mt, "name", self.cfg.mt.provider), len(unit_text))
            if terms:
                return (self._mt.translate(unit_text, unit_ctx, terms=terms) or "").strip()
            return (self._mt.translate(unit_text, unit_ctx) or "").strip()

        # 多块定稿（如 Gemini 暂停/长段润色改写 3–7 块）一律按句块独立补齐，
        # 缺失 >=3 块时 3 路并发提速，既消除整行重翻合句导致的巨块坍缩，又压低排空延迟。
        if len(missing) <= 2:
            block_ctx = list(context)
            for idx, unit in enumerate(units):
                piece = resolved[idx]
                if piece is None:
                    piece = _translate_unit(unit, block_ctx)
                    if not piece:
                        return None
                    resolved[idx] = piece
                    needs_commit[idx] = True
                    with self._live_caption_cv:
                        self._live_caption_out[(row_id, idx)] = (unit, None, piece)
                block_ctx = (block_ctx + [(unit, piece)])[-6:]
        else:
            def _job(idx: int) -> tuple[int, str]:
                prior = [
                    (units[j], resolved[j] or "")
                    for j in range(max(0, idx - 2), idx)
                    if resolved[j]
                ]
                return idx, _translate_unit(units[idx], (list(context) + prior)[-6:])

            with ThreadPoolExecutor(max_workers=min(3, len(missing))) as pool:
                futures = [pool.submit(_job, idx) for idx in missing]
                for fut in futures:
                    idx, piece = fut.result()
                    if not piece:
                        return None
                    resolved[idx] = piece
                    needs_commit[idx] = True
                    with self._live_caption_cv:
                        self._live_caption_out[(row_id, idx)] = (units[idx], None, piece)

        line = self._book.get(row_id)
        if not line.placeholder and line.rev > rev:
            return None
        for idx, unit in enumerate(units):
            if needs_commit[idx]:
                self._publish_translation_ex(
                    row_id, resolved[idx] or "", rev, draft=True, timing_id=seg_id,
                    source_text=text, preview_request="caption", caption_index=idx,
                    caption_source=unit, caption_only=True, caption_committed=True,
                )
                with self._live_caption_cv:
                    self._live_caption_sent[(row_id, idx)] = (unit, True, None)
        full = ""
        for piece in resolved:
            full = chain_text(full, piece or "")
        return (full, False) if full else None

    def _live_caption_loop(self) -> None:
        last: _LiveCaption | None = None
        interval = self.cfg.interim.interval_s
        if self.cfg.mt.provider != "deepseek":
            interval = max(LIVE_CAPTION_INTERVAL_S, interval)
        qwen_zh = caps.uses_qwen_zh_audit(self.cfg)
        audited_en = caps.uses_caption_en_audit(self.cfg)
        backfill = self._uses_caption_backfill()
        audited_zh = caps.uses_caption_zh_audit(self.cfg)
        audited = audited_zh or audited_en
        parallel_slots = qwen_zh or audited_en
        while True:
            with self._live_caption_cv:
                while True:
                    backlog_idx = next(
                        (i for i, j in enumerate(self._live_caption_backlog)
                         if (j.row, j.index) not in self._live_caption_inflight),
                        -1,
                    )
                    backlog_ready = backlog_idx >= 0
                    pending = self._live_caption_job
                    pending_ready = (
                        pending is not None
                        and (pending.row, pending.index) not in self._live_caption_inflight
                    )
                    if (self._live_caption_done and not self._live_caption_backlog
                            and (pending is None or not pending.final)):
                        return
                    if backlog_ready or pending_ready:
                        if audited and backlog_ready:
                            wait = 0.0
                        elif parallel_slots and pending_ready and (
                            pending.final
                            or (pending.row, pending.index) not in self._live_caption_sent
                        ):
                            wait = 0.0
                        elif qwen_zh and pending_ready:
                            last_t = self._live_caption_last_at.get((pending.row, pending.index), 0.0)
                            wait = max(0.0, last_t + 0.85 - self._clock())
                        elif audited_en and pending_ready:
                            last_t = self._live_caption_last_at.get((pending.row, pending.index), 0.0)
                            wait = max(0.0, last_t + 0.8 - self._clock())
                        else:
                            wait = self._live_caption_next_at - self._clock()
                        if wait <= 0:
                            break
                        self._live_caption_cv.wait(wait)
                    else:
                        self._live_caption_cv.wait()
                if backlog_ready:
                    job = self._live_caption_backlog[backlog_idx]
                    del self._live_caption_backlog[backlog_idx]
                else:
                    job, self._live_caption_job = self._live_caption_job, None
                now = self._clock()
                stale_limit = max(self.cfg.interim.stale_s, 10.0) if (backfill and job.final) else self.cfg.interim.stale_s
                if now - job.queued_at > stale_limit:
                    continue
                if audited and not (job.final and job.previous):
                    line = self._book.get(job.row)
                    if (
                        job.row < self._live_caption_latest[0]
                        or line.sealed
                        or (not line.placeholder and line.rev > job.rev)
                        or (line.translation and not line.draft and line.mt_rev >= job.rev)
                    ):
                        if self._mt_audit is not None:
                            self._mt_audit.note(
                                "caption_drop_stale",
                                run=self._run_no,
                                row=job.row,
                                rev=job.rev,
                                idx=job.index,
                                reason="stale_before_dispatch",
                            )
                        continue
                promote_out = ""
                if backfill:
                    if job.row < self._live_caption_latest[0] - 1:
                        continue
                    prev_sent = self._live_caption_sent.get((job.row, job.index))
                    if prev_sent is not None and prev_sent[2] == job.previous:
                        same_as_prev = (
                            same_phrase(prev_sent[0], job.source)
                            if (qwen_zh or audited_en)
                            else (job.source == prev_sent[0])
                        )
                        if (is_prefix_version(job.source, prev_sent[0])
                                and (not job.final or (prev_sent[1] and same_as_prev))):
                            continue
                        if (qwen_zh or audited_en) and prev_sent[1] and same_as_prev:
                            continue
                        # 千问 3.1 中译英同块非 committed 增量草稿防频繁闪改：
                        # 正常前缀增长须至少新增 >=10 字（或遇分句标点 >=6 字）且非末尾整句定型才续翻；
                        # 若原文改字（非前缀）或整句到达句末/候选软切锁则立刻放行。
                        if (
                            qwen_zh
                            and not job.final
                            and is_prefix_version(prev_sent[0], job.source)
                            and not ends_with_sentence(job.source)
                        ):
                            grown = len(job.source) - len(prev_sent[0])
                            has_clause_mark = job.source[-1:] in "，；,;"
                            if grown < (6 if has_clause_mark else 10):
                                continue
                        # 英译中同块增量防闪改节流：非首译且未到句末时，要求新增 >=15 字符或新出现句末标点。
                        if (
                            audited_en
                            and not job.final
                            and is_prefix_version(prev_sent[0], job.source)
                            and not ends_with_sentence(job.source)
                        ):
                            grown = len(job.source) - len(prev_sent[0])
                            has_new_sent = punct_end_index(job.source) > punct_end_index(prev_sent[0])
                            if not has_new_sent and grown < 15:
                                continue
                    if (
                        audited
                        and job.final
                        and prev_sent is not None
                        and not prev_sent[1]
                        and (
                            same_phrase(prev_sent[0], job.source)
                            if (qwen_zh or audited_en)
                            else prev_sent[0] == job.source
                        )
                        and prev_sent[2] == job.previous
                    ):
                        cached = self._live_caption_out.get((job.row, job.index))
                        if (
                            cached is not None
                            and cached[1] == job.previous
                            and (
                                same_phrase(cached[0], job.source)
                                if (qwen_zh or audited_en)
                                else cached[0] == job.source
                            )
                        ):
                            promote_out = cached[2]
                    self._live_caption_sent[(job.row, job.index)] = (job.source, job.final, job.previous)
                    if len(self._live_caption_sent) > 256:
                        for old_key in sorted(self._live_caption_sent)[:-128]:
                            self._live_caption_sent.pop(old_key, None)
                elif last and (last.row, last.index, last.previous) == (job.row, job.index, job.previous):
                    if is_prefix_version(job.source, last.source) and (
                        not job.final or last.final and job.source == last.source
                    ):
                        continue
                if promote_out:
                    last = job
                else:
                    stream_id = None
                    if getattr(self._mt, "streaming", False):
                        self._mt_stream_serial += 1
                        stream_id = self._mt_stream_serial
                    last = job
                    self._live_caption_next_at = now + interval
                    if parallel_slots:
                        self._live_caption_last_at[(job.row, job.index)] = now
                        if len(self._live_caption_last_at) > 256:
                            for old_key in sorted(self._live_caption_last_at)[:-128]:
                                self._live_caption_last_at.pop(old_key, None)
                        self._live_caption_inflight.add((job.row, job.index))
            if promote_out:
                self._publish_translation_ex(
                    job.row, promote_out, job.rev, draft=True, timing_id=job.seg, source_text=job.full,
                    preview_request="caption", caption_index=job.index, caption_source=job.source,
                    caption_only=True, caption_committed=True, caption_previous=job.previous,
                )
                if self._mt_audit is not None:
                    self._mt_audit.note(
                        "caption_publish",
                        run=self._run_no,
                        row=job.row,
                        rev=job.rev,
                        idx=job.index,
                        committed=True,
                    )
                continue
            try:
                self._read_live_caption(job, stream_id)
            finally:
                if parallel_slots:
                    with self._live_caption_cv:
                        self._live_caption_inflight.discard((job.row, job.index))
                        self._live_caption_cv.notify_all()

    def _direct_draft_loop(self) -> None:
        while True:
            with self._mai_draft_cv:
                self._mai_draft_cv.wait_for(lambda: self._mai_draft_job is not None or not self._mai_draft_enabled)
                if not self._mai_draft_enabled:
                    return
                job, self._mai_draft_job = self._mai_draft_job, None
                self._mai_draft_busy = True
            try:
                self._execute_mt(job, captioned=False)
            finally:
                with self._mai_draft_cv:
                    self._mai_draft_busy = False

    def _mai_draft_loop(self) -> None:
        """兼容旧名称：单槽草稿线程已泛化为 `_direct_draft_loop`。"""
        return self._direct_draft_loop()

    def _mt_loop(self) -> None:
        if self._mai_draft_enabled:
            worker = threading.Thread(target=self._direct_draft_loop, name="direct-draft", daemon=True)
            worker.start()
            try:
                self._run_mt_jobs()
            finally:
                with self._mai_draft_cv:
                    self._mai_draft_job = None
                    self._mai_draft_enabled = False
                    self._mai_draft_cv.notify()
                worker.join()
            return
        if self._live_caption_done:
            self._run_mt_jobs()
            return
        n_workers = (
            2
            if (caps.uses_qwen_zh_audit(self.cfg) or caps.uses_caption_en_audit(self.cfg))
            else 1
        )
        workers = [
            threading.Thread(
                target=self._live_caption_loop,
                name="mt-caption" if n_workers == 1 else f"mt-caption-{i + 1}",
                daemon=True,
            )
            for i in range(n_workers)
        ]
        for worker in workers:
            worker.start()
        try:
            self._run_mt_jobs()
        finally:
            with self._live_caption_cv:
                self._live_caption_done = True
                self._live_caption_cv.notify_all()
            for worker in workers:
                worker.join()

    def _run_mt_jobs(self) -> None:
        captioned = not self._live_caption_done
        while True:
            if captioned:
                delay = self._live_caption_history_next_at - self._clock()
                if delay > 0:
                    # 等额时尚未取件，队列可以继续用新定稿替换同一行的旧稿。
                    time.sleep(delay)
            item = self._take_mt(0.1)
            if item is None:
                # 停止时不能把已排队的最后一句译文扔掉：队列空了才退。
                # 但上游生产者可能还在交付迟到定稿（ASR 回调），必须等
                # `_mt_exit_ok`（生产者结束 + ASR close 完成）后才能退，
                # 否则最后一条迟到定稿入队时已无消费者。
                # 退出判断和“闸门关闭+入队”共用 `_mt_gate_lock`：拿到锁后
                # 再查一次队列，避免刚判空就被 close 回调补进一条。
                # feeder 也必须已经退出：它手里/inbox 里可能还有定稿。
                with self._mt_gate_lock:
                    # 手动构造的测试引擎可能没有 feeder 线程（单级队列退化），
                    # 这时不能等 `_feeder_done`；生产 `start()` 一定会建 feeder。
                    feeder_done = self._feeder_done.is_set() or self._feeder_t is None
                    if (
                        self._stop.is_set()
                        and self._mt_exit_ok.is_set()
                        and feeder_done
                        and not self._mt_inbox
                        and self._feeder_held is None
                        and self._mtq.empty()
                        and self._asr_inflight == 0
                    ):
                        break
                continue
            try:
                self._execute_mt(item, captioned)
            finally:
                self._mt_busy = False

    def _interpret(self, item, context, t_deq):
        """Only this MT consumer can extend the spoken record, including previews."""
        row, text, draft, queued, rev, seg = item[:6]
        session = self._interpreter
        offer = item[7] if draft and len(item) > 7 else None
        original = session.rows.setdefault(row, ip.Spoken())
        if offer and (original.source != offer.anchor or original.fragment or self._stop.is_set()):
            return
        state = session.align(original, text)
        number_change = False
        live_en = session.boundaries.fast_en and ip.english(text)
        live_zh = session.boundaries.fast_zh and bool(re.search(r"[\u3400-\u9fff]", text))
        reading_zh = live_zh and self.cfg.asr.provider == "gemini_transcribe"
        remaining = ip.delta(state.source, text)
        if reading_zh and remaining is None and not state.fragment:
            # The final may drop a replayed prefix or change the last word
            # of a previous clause. Continue at its confirmed punctuation.
            if state.heard and state.heard != state.source and ip.covered(state.heard, text):
                state = replace(state, source=state.heard)
                remaining = ip.delta(state.source, text)
            elif span := (state.repaired_span(text) or ip.revised_clause_span(state.source, text)
                          or ip.revised_tail_span(state.source, text)):
                state = replace(state, source=text[:span[1]].rstrip(), heard=state.heard or state.source)
                remaining = text[span[1]:].strip()
        if draft and not state.source and reading_zh:
            last_row, _ = session.last_final
            if row == last_row + 1:
                overlap = session.replay_prefix(row, text)
                if overlap:
                    remaining = ip.delta(overlap, text)
                    if not remaining or len(ip.keys(remaining)) < 6:
                        return
        if offer and (remaining != offer.options[-1] or number_change or state is not original):
            return
        if draft and remaining == "" and not number_change:
            return
        line = self._book.get(row)

        def current():
            if row in self._retired_rows:
                return False
            if draft:
                latest = session.latest.get(row, (0, text))[1]
                return not line.sealed and ip.delta(text, latest) is not None
            return line.rev <= rev or ip.delta(text, line.source) is not None

        def stale():
            if not draft:
                self._note_mt_suppressed(row, rev, "", reason="stale_source")
            elif not offer and not state.fragment and not line.sealed:
                # An ASR rollback while the request was in flight can be
                # transient. A sent but never published prefix is not spoken.
                # Allow it again on reconfirmation, unless a newer job owns it.
                with self._mt_gate_lock:
                    when, sent = session.sent.get(row, (0, ""))
                    if sent == text and when <= t_deq:
                        session.sent[row] = (when, state.source)

        if not current():
            return stale()
        if number_change:
            # Deliver the corrected prefix before requesting any new speech.
            old = ip.join(original.target, original.fragment)
            new = ip.join(state.target, state.fragment)
            if old != new:
                self._publish_translation_ex(
                    row, new, rev, draft=True, timing_id=seg, source_text=text,
                    preview_request="draft" if draft else "final", spoken_breaks=state.breaks,
                    numeric_update=(old, new, state.breaks), spoken_heard=state.heard or state.source)
            session.rows[row] = state
            bench.note("mt_number_update", row=row, rev=rev, target_changed=old != new)
        breaks = state.layout(text, reading_zh=reading_zh)
        locked, _ = state.confirmed(text)
        correction = remaining is None or bool(state.fragment and ip.delta(state.pending, text) is None)
        resume = ""
        if correction:
            previous = state.pending or state.source
            # If ASR revised the last word during streaming, the fragment still
            # belongs to the first reading. Locate the next clause by its original
            # boundary, even if the corrected word appears again much later.
            span = (ip.revised_clause_span(previous, text) or ip.revised_tail_span(previous, text)) if reading_zh and state.fragment else None
            if draft and (ip.delta(text, previous) is not None
                          or not (span or live_en or (live_zh and ip.anchored_extension(previous, text)))):
                return
            # Reconcile ASR changes locally. The reader has already spoken this
            # prefix, so never request an editorial response or repeat it.
            remaining = text[span[1]:].strip() if span else ip.unspoken_tail(previous, text)
            if draft and not remaining:
                return
            parts = [remaining]
            if state.fragment:
                breaks = state.layout(state.pending, reading_zh=reading_zh)
                # Even an interrupted preview belongs to the original speech.
                # Finish that piece from the original input, never its rewrite.
                pending_piece = ip.delta(state.source, state.pending)
                if state.completion:
                    locked = ip.join(locked, state.completion)
                elif pending_piece:
                    resume = pending_piece
                    parts.insert(0, resume)
                else:
                    locked = ip.join(locked, state.fragment)
            elif state.period and not ends_with_sentence(locked):
                locked += state.period
        else:
            parts = [remaining]
        started = self._clock()
        # Release a confirmed stop on the still-visible block before waiting
        # for another network round trip. Keep its existing layout until words
        # arrive for the next block, even if that request fails or goes stale.
        if not correction and remaining and not state.fragment and locked != state.target:
            ok, _ = self._publish_translation_ex(
                row, locked, rev, draft=True, timing_id=seg, source_text=text,
                preview_request="draft" if draft else "final", spoken_breaks=state.breaks,
                spoken_heard=state.heard or state.source)
            if ok:
                state.target, state.period = locked, ""
                session.rows[row] = state
        heard = state.heard or state.source
        if correction and state.fragment and state.completion:
            heard = ip.join(heard, ip.delta(state.source, state.pending) or "")
        out = locked
        count = 0
        first = None
        cfg = self.cfg.mt
        used_terms = []
        try:
            for index, piece in enumerate(parts):
                if not piece:
                    continue
                if not current():
                    return stale()
                partial = state.fragment if not correction or (resume and index == 0) else ""
                history = [(s[-180:], t[-220:]) for s, t in context[-2:]] if cfg.context_turns else []
                src, dst = ip.carry_over(history, state) if not correction else ("", "")
                step = ip.Continuation(
                    history[:-1] if dst else history,
                    src or heard[-180:], dst or out[-240:], partial,
                    carry=bool(dst), split_word=ip.broken_word(src, piece),
                    negative=live_zh and ip.negative_statement(piece), offer=offer,
                )
                if draft and live_en and not correction and not offer:
                    # Only pass a grammatical hint. Unstable ASR words should
                    # never be mistaken for text to translate.
                    following = ip.delta(text, session.latest.get(row, (0, text))[1])
                    step.subject = ip.before_predicate(piece, following)
                plan = plan_injection(
                    self._glossary, ip.term_text(piece), src_lang=self._source_lang() or "auto",
                    dst_lang=cfg.target_lang, domain=self._term_domain or None,
                    limit=max(1, min(32, int(cfg.glossary_limit or 8))),
                )
                if self._glossary is not None:
                    bench.note("mt_glossary", **glossary_bench_fields(
                        plan, row=row, seg=seg, provider="deepseek", context_sent=len(step.history),
                        prepare_ms=(self._clock() - started) * 1000))
                terms = session.preferred(plan.hints, piece, out[-120:])
                if offer and (terms or step.carry or correction):
                    return
                last_emit = None
                base = out

                def progress(raw):
                    nonlocal last_emit, first
                    now = self._clock()
                    if offer or correction or (last_emit is not None and now-last_emit < 0.08):
                        return
                    # Only release complete words. Never expose an unverified mandatory term.
                    chunk = ip.readable(raw, step)
                    if (not chunk or not current()
                            or (step.negative and not ip.has_negative(ip.join(partial, chunk)))):
                        return
                    if step.retry_negative:
                        return
                    visible = ip.join(partial, chunk)
                    if check_numbers and re.search(r"[0-9]", visible):
                        return
                    if not visible.startswith(state.fragment) or ip.missing_terms(terms, visible):
                        return
                    ok, _ = self._publish_translation_ex(
                        row, ip.join(base, visible), rev, draft=True, timing_id=seg,
                        source_text=text, preview_request="draft" if draft else "final",
                        spoken_breaks=breaks, spoken_heard=heard)
                    if ok:
                        state.pending, state.fragment, state.completion = text, visible, ""
                        last_emit = now
                        if first is None:
                            first = now

                fixed = "" if partial else ip.fixed_translation(piece, terms, cfg.target_lang)
                check_numbers = (not partial and not fixed and bool(re.search(r"[0-9]", piece))
                                 and not any(re.search(r"[0-9]", t.source + t.target) for t in terms))
                for attempt in range(2):
                    if attempt:
                        step.retry_terms = tuple(h.target for h in missing)
                    if fixed and not attempt:
                        addition = fixed
                        bench.note("mt_fixed_term", row=row, rev=rev)
                    else:
                        with self._mt_gate_lock:
                            self._usage.add_chars("deepseek", len(piece))
                        count += len(piece)
                        raw = self._mt.translate_stream(
                            piece, step, terms=terms, on_progress=progress,
                            read_timeout_s=1.2 if offer else (3.5 if draft else min(8.0, cfg.timeout_s)))
                        if offer:
                            # No fragment, protocol token or unconfirmed option may
                            # reach either view. Consume exactly the selected prefix.
                            choice = offer.decode(raw, cfg.target_lang)
                            latest = session.latest.get(row, (0, ""))[1]
                            if (not choice or not current() or self._stop.is_set()
                                    or not offer.matches(text, latest)):
                                bench.note("mt_trial_hold", row=row, reason="wait" if not choice else "revision")
                                return
                            selected, raw = choice
                            text = text[:len(text)-len(piece)] + selected
                            piece = selected
                            breaks = state.layout(text, reading_zh=reading_zh)
                            bench.note("mt_trial_choice", row=row, chars=len(piece), pace=offer.pace, pause=offer.pause)
                        addition = ip.without_echo(raw, step.target, partial, carry=step.carry,
                                                   split_word=step.split_word)
                    result = ip.join(partial, addition)
                    lost_negative = step.negative and not ip.has_negative(result)
                    if (not correction and not lost_negative and state.pending == text and state.fragment
                            and result.startswith(state.fragment) and not ip.missing_terms(terms, result)):
                        # Never publish a stale result directly. A later final
                        # must first match its exact interrupted source span.
                        state.completion = result
                    if not current():
                        return stale()
                    missing = ip.missing_terms(terms, result)
                    if lost_negative and not attempt:
                        step.retry_negative = True
                        continue
                    if not missing or attempt:
                        break
                if lost_negative:
                    bench.note("mt_negative_unconfirmed", row=row, rev=rev)
                    if draft:
                        return
                    raise TranslationError("否定句未通过译文核对")
                if not addition:
                    raise TranslationError("顺句翻译没有返回新增内容")
                if missing:
                    if draft:
                        return
                    # Preserve useful output, but expose unmatched required terms explicitly.
                    result += " 【" + " / ".join(h.target for h in missing) + "】"
                    bench.note("mt_term_miss", row=row, count=len(missing))
                if not correction and not result.startswith(state.fragment):
                    raise TranslationError("顺句响应与已显示译文不一致")
                if out.endswith((".", "。")) and result.startswith(out[-1]):
                    result = result[1:].lstrip()
                out = ip.join(out, result)
                heard = ip.join_reading(heard, piece, text) if reading_zh else ip.join(heard, piece)
                if not missing:
                    used_terms.append((terms, result))
            out = out.strip()
            period = ""
            if draft and out.endswith((".", "。")) and not out.endswith("..."):
                period, out = out[-1], out[:-1].rstrip()
            if not out:
                raise TranslationError("顺句翻译为空")
        except Exception as exc:
            if offer and isinstance(exc, TranslationError):
                bench.note("mt_trial_hold", row=row, reason="unavailable")
                return
            self._fail_mt(row, rev, type(exc).__name__, draft=draft, cause=exc)
            self._emit(Event("error", seg, str(exc) if isinstance(exc, TranslationError)
                             else f"顺句翻译失败（{type(exc).__name__}）", meta={"scope": "mt"}))
            return
        end = self._clock()
        self._note_mt(row, seg, rev, draft, queued, t_deq, started, started, end, True,
                      len(out), in_len=count, context_sent=min(2, len(context)), context_state="spoken")
        if not current():
            return stale()
        ok, reason = self._publish_translation_ex(
            row, out, rev, draft=draft, timing_id=seg, source_text=text,
            accept_prefix=True, spoken_breaks=breaks, spoken_heard=heard)
        if not ok:
            if not draft:
                self._note_mt_suppressed(row, rev, out, reason=reason)
            return
        for terms, result in used_terms:
            session.remember(terms, result)
        following = ()
        if draft and reading_zh:
            latest = session.latest.get(row, (0, text))[1]
            following = tuple(ip.keys(ip.delta(text, latest) or "")[:4])
        session.rows[row] = ip.Spoken(text, out, breaks, period=period, heard=heard, following=following)
        session.number_views.pop(row, None)
        if offer:
            with self._mt_gate_lock:
                # A regular continuation may already be queued behind the trial.
                if session.sent.get(row, (-1, ""))[0] <= queued:
                    session.sent[row] = (queued, text)
        bench.note("mt_interpret", row=row, rev=rev, draft=draft, input_chars=count,
                   correction=correction, first_ms=round(((first or end)-queued)*1000))
        if not draft:
            if self._ctxw is None:
                self._context.append((heard, out))
            self._settle(seg, out, row_id=row, rev=rev)

    def _execute_mt(self, item: tuple, captioned: bool) -> None:
        # 老任务（含 stop 唤醒哨兵）只有 6 位；第 7 位是入队时的上下文快照。
        # 快照为 None = 没开快照模式，沿用出队时读旧 deque 的老行为。
        row_id, text, provisional, t_enq, rev, seg_id = item[:6]
        ctx = item[6] if len(item) > 6 else None
        if not text:
            # 哨兵/空任务：这也是"已出队"，在途必须复位，否则停机排空
            # 会一直看到 inflight=1，等到超时才肯收尾。
            if row_id or self._mt_audit is None:
                self._fail_mt(row_id, rev, "empty_text", draft=provisional)
            return
        t_deq = self._clock()
        if provisional and self.cfg.mt.provider == "llamacpp":
            with self._mt_gate_lock:
                if self._mt_inbox or self._feeder_held is not None or not self._mtq.empty():
                    return
        if provisional and (row_id < self._mai_display[0] or self._book.get(row_id).sealed):
            # 这一行已经封口（云端不会再续写）→ 草稿上不了屏，别再花钱调接口。
            # **不能按"当前段换了行"判**：一行可能横跨好几个 VAD 段，
            # 段一换就丢掉草稿，正好丢在说话中间。
            return
        # **不要因为同一行有定稿在排队就丢掉草稿**：定稿翻译要 1–2 秒，
        # 这期间屏幕上什么都没有，正是用户说的"非要等一句话结束才翻译"。
        # iTour 的 654 就是"临时译文先上屏"；草稿与定稿在 Line 里各有归属，
        # 定稿到达后自然会盖掉草稿，不需要在这里提前让路。
        # 排队太久才轮到的草稿已经跟不上原文，丢掉比显示更诚实
        if provisional and self._clock() - t_enq > self.cfg.interim.stale_s:
            return
        # 旁路记"排队多久 / 准备多久 / 调用多久"：**只写观测日志，不碰 Event.meta**。
        # 外部只能看到 final → translation 的混合值，拆不开就只能猜瓶颈。
        supports_ctx = bool(getattr(self._mt, "supports_context", False))
        # 快照模式用入队那一刻的内容；legacy 仍读旧 deque（行为不变）。
        # `_context` 只由本线程在终译成功后追加，任务执行期间不会变。
        if ctx is None:
            if self._ctxw is None:
                context = list(self._context.copy())
                ctx_state = "legacy"
            else:
                # 快照模式但 provider 不吃上下文：不给，也不退回旧 deque
                context = []
                ctx_state = "unsupported"
        elif ctx.scope != self._ctx_scope():
            # 入队后跨了会话/语种：旧方向的句子一句都不发，但**照常翻译**，
            # 不能因此丢掉定稿，也不能把 legacy 的 deque 混进来。
            context = []
            ctx_state = "scope_mismatch"
        else:
            context = list(ctx.pairs)
            ctx_state = "ok" if context else "empty"
        if self._interpreter is not None:
            return self._interpret(item, context, t_deq)
        ctx_sent = len(context) if supports_ctx else 0
        # 因字符预算被丢掉的上文条数（待译正文从不受预算影响）
        ctx_trimmed = ctx.trimmed if (ctx is not None and supports_ctx) else 0
        plan = None
        t_prep_done = t_deq
        if (not provisional or caps.uses_direct_turn_interp(self.cfg)) and self._glossary is not None:
            # 旧路径术语只在定稿注入；直通路径草稿与定稿均注入，确保译文术语一致。
            # 截断/冲突都记在 bench，不阻断这句翻译。
            try:
                limit = max(1, min(32, int(self.cfg.mt.glossary_limit or 8)))
            except (TypeError, ValueError):
                limit = 8
            plan = plan_injection(
                self._glossary,
                text,
                src_lang=self._source_lang() or "auto",
                dst_lang=self.cfg.mt.target_lang or "auto",
                domain=(str(self.cfg.mt.glossary_domain or "").strip() or None),
                limit=limit,
                provider_mode=getattr(self._mt, "glossary_mode", "none"),
            )
            t_prep_done = self._clock()
            prepare_ms = (t_prep_done - t_deq) * 1000
            bench.note(
                "mt_glossary",
                **glossary_bench_fields(
                    plan,
                    row=row_id,
                    seg=seg_id,
                    provider=getattr(self._mt, "name", ""),
                    context_sent=ctx_sent,
                    prepare_ms=prepare_ms,
                ),
            )
        terms = list(plan.hints) if plan is not None and plan.hints else None
        if not provisional and caps.uses_direct_turn_interp(self.cfg):
            if self._try_promote_direct_draft(row_id, text, rev, seg_id, plan, context=context):
                return
        cached_final = (
            self._try_cached_qwen_final(row_id, text, context=context)
            if (not provisional and caps.uses_qwen_zh_audit(self.cfg) and not terms)
            else ""
        )
        en_resolved: tuple[str, bool] | None = None
        if not cached_final and not provisional and caps.uses_caption_en_audit(self.cfg):
            t_en_start = self._clock()
            try:
                en_resolved = self._resolve_en_caption_final(row_id, seg_id, rev, text, context, terms=terms)
            except TranslationError as e:
                t_call_end = self._clock()
                self._note_mt(
                    row_id, seg_id, rev, provisional, t_enq, t_deq,
                    t_prep_done, t_en_start, t_call_end, False,
                    in_len=len(text),
                    context_sent=ctx_sent,
                    context_state=ctx_state,
                    context_trimmed=ctx_trimmed,
                )
                self._fail_mt(row_id, rev, type(e).__name__, draft=provisional, cause=e.__cause__)
                self._emit(Event("error", seg_id, str(e), meta={"scope": "mt"}))
                return
            except Exception as e:
                t_call_end = self._clock()
                self._note_mt(
                    row_id, seg_id, rev, provisional, t_enq, t_deq,
                    t_prep_done, t_en_start, t_call_end, False,
                    in_len=len(text),
                    context_sent=ctx_sent,
                    context_state=ctx_state,
                    context_trimmed=ctx_trimmed,
                )
                self._fail_mt(row_id, rev, type(e).__name__, draft=provisional, cause=e.__cause__)
                self._emit(Event("error", seg_id, f"{type(e).__name__}: {e}", meta={"scope": "mt"}))
                return
            if en_resolved is not None:
                out, zero_call = en_resolved
                t_call_start = t_en_start
                t_call_end = t_call_start if zero_call else self._clock()
                stream_id = None
        if cached_final:
            t_call_start = self._clock()
            out = cached_final
            t_call_end = t_call_start
            stream_id = None
        elif en_resolved is not None:
            pass
        else:
            # 调用起止直接取时钟：log 构造/写盘发生在 prep_done 与 call_start 之间，
            # 只进 overhead，不会混进 call_ms。
            # 字符计量放在**真正调用前**：入队后被挤掉/过期的草稿没有送给
            # provider，不能算一次翻译调用（P4-07-A）。
            with self._mt_gate_lock:
                self._usage.add_chars(getattr(self._mt, "name", self.cfg.mt.provider), len(text))
            t_call_start = self._clock()
            if captioned:
                interval = (self.cfg.interim.interval_s if self.cfg.mt.provider == "deepseek"
                            else LIVE_CAPTION_HISTORY_INTERVAL_S)
                self._live_caption_history_next_at = t_call_start + interval
            stream_id = None
            try:
                allow_stream = getattr(self._mt, "streaming", False) and (
                    not caps.uses_direct_turn_interp(self.cfg)
                    and not captioned
                    or (
                        self._is_chirp3()
                        and (caps.uses_google_zh_audit(self.cfg) or caps.uses_caption_en_audit(self.cfg))
                        and not provisional
                        and not self._book.get(row_id).translation
                        and not self._has_live_caption_for_row(row_id)
                        and "…" not in text
                        and len(live_caption_units(text, self.cfg)) == 1
                        and (single_caption_sentence(text) if caps.uses_google_zh_audit(self.cfg) else True)
                    )
                    or (
                        caps.uses_qwen_zh_audit(self.cfg)
                        and not provisional
                        and not self._book.get(row_id).translation
                        and not self._has_live_caption_for_row(row_id)
                        and "…" not in text
                        and len(live_caption_units(text, self.cfg)) <= 2
                    )
                )
                if caps.uses_reading_first_mai_zh(self.cfg) and self._book.get(row_id).translation:
                    allow_stream = False
                if allow_stream:
                    with self._mt_gate_lock:
                        self._mt_stream_serial += 1
                        stream_id = self._mt_stream_serial
                if (provisional and caps.uses_direct_turn_interp(self.cfg)
                        and getattr(self._mt, "streaming", False)
                        and hasattr(self._mt, "translate_stream")):
                    line = self._book.get(row_id)
                    had_readable = bool((line.translation or "").strip())
                    last_prog = [0.0]

                    def _on_direct_progress(preview: str) -> None:
                        if had_readable or not preview:
                            return
                        tick = self._clock()
                        if tick - last_prog[0] < 0.08:
                            return
                        last_prog[0] = tick
                        self._publish_translation_ex(
                            row_id, preview, rev, draft=True, timing_id=seg_id,
                            source_text=text, preview_request="draft",
                        )

                    out = self._mt.translate_stream(
                        text, context, on_progress=_on_direct_progress,
                        terms=(list(plan.hints) if plan is not None and plan.hints else None),
                    )
                elif stream_id is not None:
                    out = self._read_mt_stream(
                        row_id, seg_id, rev, provisional, text, context,
                        terms, stream_id,
                    )
                elif plan is not None and plan.hints:
                    out = self._mt.translate(text, context, terms=list(plan.hints))
                else:
                    out = self._mt.translate(text, context)
                t_call_end = self._clock()
            except TranslationError as e:
                t_call_end = self._clock()
                self._note_mt(
                    row_id, seg_id, rev, provisional, t_enq, t_deq,
                    t_prep_done, t_call_start, t_call_end, False,
                    in_len=len(text),
                    context_sent=ctx_sent,
                    context_state=ctx_state,
                    context_trimmed=ctx_trimmed,
                )
                self._fail_mt(row_id, rev, type(e).__name__, draft=provisional, cause=e.__cause__)
                self._emit(Event("error", seg_id, str(e), meta={"scope": "mt"}))
                return
            except Exception as e:
                t_call_end = self._clock()
                self._note_mt(
                    row_id, seg_id, rev, provisional, t_enq, t_deq,
                    t_prep_done, t_call_start, t_call_end, False,
                    in_len=len(text),
                    context_sent=ctx_sent,
                    context_state=ctx_state,
                    context_trimmed=ctx_trimmed,
                )
                self._fail_mt(row_id, rev, type(e).__name__, draft=provisional, cause=e.__cause__)
                self._emit(Event("error", seg_id, f"{type(e).__name__}: {e}", meta={"scope": "mt"}))
                return
        self._note_mt(
            row_id, seg_id, rev, provisional, t_enq, t_deq,
            t_prep_done, t_call_start, t_call_end, bool(out), len(out or ""),
            in_len=len(text),
            context_sent=ctx_sent,
            context_state=ctx_state,
            context_trimmed=ctx_trimmed,
        )
        # 在途状态要**覆盖到这条作业真正结案**（发布/失败/同文），
        # 否则停机排空会在"调用已返回、还没发布"的缝里看到 inflight=0，
        # 提前判 drained，最后一条译文被丢。
        if not out:
            if stream_id is not None:
                self._close_mt_preview(row_id, stream_id, discard=True)
            self._fail_mt(row_id, rev, "empty_output", draft=provisional)
            return

        # 该不该显示由 Line 决定：草稿不能盖终稿、旧版本不能盖新版本、
        # 封口之后不再接受草稿。这里只管发。
        # **原文版本核对与受理在同一把行锁里**：满队时新版可能被拒、或新版
        # 还在排队，这条旧版译文一旦上屏，观众看到的就是已被原文否定的那句
        # （"阀门保持开启" 没有 "仅当警报解除"）。核对与写入分开做的话，
        # 中间原文再长一版，旧译文照样会过检查（A 的第二个并发反例）。
        ok, reason = self._publish_translation_ex(
            row_id, out, rev, draft=provisional, timing_id=seg_id,
            # 草稿同样带送译快照：草稿也可能在原文改写后才回来，
            # 只靠"草稿不核对"会把它贴到已经不是同一句的正文上。
            source_text=text,
        )
        if stream_id is not None:
            self._close_mt_preview(row_id, stream_id, discard=not ok)
        if not ok:
            if not provisional:
                self._note_mt_suppressed(row_id, rev, out, reason=reason)
            return
        if provisional:
            if caps.uses_direct_turn_interp(self.cfg) and ok:
                draft_sig = (
                    self._run_no,
                    (self._source_lang() or "").lower(),
                    (self.cfg.mt.target_lang or "").lower(),
                    tuple((h.source, h.target, bool(h.mandatory)) for h in (plan.hints if plan is not None else ())),
                    tuple(context),
                )
                with self._mt_gate_lock:
                    if row_id > self._mai_final_row:
                        self._direct_drafts[row_id] = (text, out, rev, draft_sig)
                        if len(self._direct_drafts) > 64:
                            for stale_row in list(self._direct_drafts)[:-32]:
                                self._direct_drafts.pop(stale_row, None)
            return

        if self._ctxw is None:
            self._context.append((text, out))
        self._settle(seg_id, out, row_id=row_id, rev=rev)

    @staticmethod
    def _direct_norm(text: str) -> str:
        return re.sub(r"[\s。.!?！？,，;；:：]+$", "", (text or "").strip())

    def _try_promote_direct_draft(
        self,
        row_id: int,
        text: str,
        rev: int,
        seg_id: int | None,
        plan,
        *,
        context: list[tuple[str, str]] | None = None,
    ) -> bool:
        """定稿与已完整返回的草稿“同一输入”（含场次、语向、术语、历史、正文）一致时才复用，绝不跳输入核对。"""
        if rev is None:
            return False
        with self._mt_gate_lock:
            rec = self._direct_drafts.get(row_id)
        if not rec:
            return False
        prev_text, out, _prev_rev = rec[0], rec[1], rec[2]
        prev_sig = rec[3] if len(rec) >= 4 else None
        if not out or self._direct_norm(prev_text) != self._direct_norm(text):
            return False
        cur_sig = (
            self._run_no,
            (self._source_lang() or "").lower(),
            (self.cfg.mt.target_lang or "").lower(),
            tuple((h.source, h.target, bool(h.mandatory)) for h in (plan.hints if plan is not None else ())),
            tuple(context or ()),
        )
        if prev_sig is not None and prev_sig != cur_sig:
            return False
        if plan is not None and any(h.mandatory for h in plan.hints):
            limit = max(1, min(32, int(self.cfg.mt.glossary_limit or 8)))
            try:
                draft_plan = plan_injection(
                    self._glossary, prev_text,
                    src_lang=self._source_lang() or "auto",
                    dst_lang=self.cfg.mt.target_lang or "auto",
                    domain=(str(self.cfg.mt.glossary_domain or "").strip() or None),
                    limit=limit,
                    provider_mode=getattr(self._mt, "glossary_mode", "none"),
                )
            except Exception:
                return False
            new_mandatory = {h.source for h in plan.hints if h.mandatory}
            old_mandatory = {h.source for h in draft_plan.hints if h.mandatory}
            if new_mandatory - old_mandatory:
                return False
        ok, reason = self._publish_translation_ex(
            row_id, out, rev, draft=False, timing_id=seg_id or row_id, source_text=text,
        )
        self._mt_note("mt_promote", run=self._run_no, row=row_id, rev=rev,
                      ok=bool(ok), reason=reason)
        if not ok:
            return False
        with self._mt_gate_lock:
            self._direct_drafts.pop(row_id, None)
        if self._ctxw is None:
            self._context.append((text, out))
        self._settle(seg_id or row_id, out, row_id=row_id, rev=rev)
        return True

    def _fail_mt(self, row_id: int, rev: int, reason: str, *, draft: bool = False,
                 cause: BaseException | None = None) -> None:
        """翻译作业没有产出：记终态。

        **草稿和定稿必须分开记**：草稿从来没进过 `_mt_inbox`，没有 `mt_submit`；
        给它记 `mt_fail` 会在对账里变成"未知结案"，把一次草稿失败算成定稿拒收。
        草稿失败只作诊断（`mt_draft_fail`），不进定稿账本。
        """
        kind = "mt_draft_fail" if draft else "mt_fail"
        bench.note(kind, run=self._run_no, row=row_id, rev=rev, reason=reason)
        if self._mt_audit is not None:
            self._mt_audit.note(kind, run=self._run_no, row=row_id, rev=rev, reason=reason,
                                cause=type(cause).__name__ if cause else None)

    def _note_mt_suppressed(
        self, row_id: int, rev: int, out: str, *, reason: str = ""
    ) -> None:
        """定稿跑完但没能上屏：区分"同文去重"和"版本过期"。

        两种都是**正常终态**，不是失败：同文去重说明这一行已经是这句译文；
        版本过期说明用户已经看到更新的版本。不记的话，提交过的键没有归宿，
        对账会把它们报成失踪。
        """
        # 受理被挡时的理由码直接决定终态，不再靠"当前译文是否等于这条"去猜：
        # 原文已被取代（stale_source）与同文去重（same_text）是两回事，
        # 混成一条会把"条件从句丢了"的旧版记成"正常去重"。
        if reason == "same_text":
            kind = "mt_dup"
        elif reason in ("stale_source", "older_rev", "after_final_draft"):
            kind = "mt_drop_stale"
        else:
            line = self._book.get(row_id)
            cur = (line.translation or "").strip()
            kind = "mt_dup" if cur and cur == (out or "").strip() else "mt_drop_stale"
        self._mt_note(kind, run=self._run_no, row=row_id, rev=rev)

    @property
    def mt_audit(self) -> MtAudit | None:
        return self._mt_audit

    def _mt_note(self, kind: str, **fields) -> None:
        bench.note(kind, **fields)
        if self._mt_audit is not None:
            self._mt_audit.note(kind, **fields)

    def _note_mt(
        self,
        row_id: int,
        seg_id: int,
        rev: int,
        draft: bool,
        t_enq: float,
        t_deq: float,
        t_prep_done: float,
        t_call_start: float,
        t_call_end: float,
        ok: bool,
        out_len: int = 0,
        in_len: int = 0,
        *,
        context_sent: int = 0,
        context_state: str = "",
        context_trimmed: int = 0,
        dispatch_ms: float | None = None,
        ttft_ms: float | None = None,
        decode_ms: float | None = None,
        prompt_tokens: int | None = None,
        cache_hit_tokens: int | None = None,
        http_version: str = "",
        route: str = "",
        hedged: bool | None = None,
    ) -> None:
        """旁路记录一条翻译作业：排队 / 准备 / 日志开销 / 调用四段。

        **直接取时刻相减，不再用"总耗时减准备"反推排队**；四段之和与总耗时的
        差额写 `closure_ms`。任一段为负都记 `timing_error` 并发异常事件，**不截零**。
        **不改进程内事件契约**——`translation` 事件的 `meta` 一个键都不加。
        """
        wait_ms = (t_deq - t_enq) * 1000
        prepare_ms = (t_prep_done - t_deq) * 1000
        overhead_ms = (t_call_start - t_prep_done) * 1000
        call_ms = (t_call_end - t_call_start) * 1000
        total_ms = (t_call_end - t_enq) * 1000
        closure_ms = total_ms - (wait_ms + prepare_ms + overhead_ms + call_ms)

        negative = [
            name
            for name, value in (
                ("wait", wait_ms),
                ("prepare", prepare_ms),
                ("overhead", overhead_ms),
                ("call", call_ms),
            )
            if value < -1e-6
        ]
        if negative:
            timing_error = "negative:" + ",".join(negative)
        elif abs(closure_ms) > 0.05:
            timing_error = f"closure:{closure_ms:.3f}ms"
        else:
            timing_error = ""
        if timing_error:
            self._emit(
                Event(
                    "error",
                    seg_id,
                    f"翻译计时异常：{timing_error}",
                    meta={"scope": "mt"},
                )
            )

        self._mt_note(
            "mt",
            row=row_id,
            seg=seg_id,
            rev=rev,
            draft=bool(draft),
            wait_ms=round(wait_ms, 1),
            prepare_ms=round(prepare_ms, 1),
            overhead_ms=round(overhead_ms, 1),
            call_ms=round(call_ms, 1),
            total_ms=round(total_ms, 1),
            closure_ms=round(closure_ms, 3),
            timing_error=timing_error,
            ok=bool(ok),
            out_len=out_len,
            # 实发待译字符数：费用按这个累加，不用 out_len 反推
            in_len=in_len,
            # 实际带上的上下文条数与状态：核对快照/开关/作用域是否生效
            context_sent=context_sent,
            context_state=context_state,
            context_trimmed=context_trimmed,
            # WP-6 极速管线细粒度埋点：仅在有值时写入（旧路径字节不变）。
            **({"dispatch_ms": round(dispatch_ms, 1)} if dispatch_ms is not None else {}),
            **({"ttft_ms": round(ttft_ms, 1)} if ttft_ms is not None else {}),
            **({"decode_ms": round(decode_ms, 1)} if decode_ms is not None else {}),
            **({"prompt_tokens": int(prompt_tokens)} if prompt_tokens is not None else {}),
            **({"cache_hit_tokens": int(cache_hit_tokens)} if cache_hit_tokens is not None else {}),
            **({"http_version": http_version} if http_version else {}),
            **({"route": route} if route else {}),
            **({"hedged": bool(hedged)} if hedged is not None else {}),
        )

    # ------------------------------------------------------------------ 事件
    def _note_caption_row(self, ev: Event) -> Event | None:
        """Tag adjacent English rows, including a first final arriving behind the next partial."""
        if ev.kind not in ("partial", "final", "retract") or caption_unit_sentences(self.cfg) != 2:
            return None
        with self._publish_lock:
            head, tail = self._caption_head, self._caption_tail
            ev.meta.setdefault("link", self._link_no)
            if tail is None or ev.seg_id > tail.seg_id:
                # A row already paired with its predecessor cannot start another pair.
                head = tail if tail and not tail.meta.get("caption_previous") else None
                self._caption_head = head
                tail = None
            updating_head = head is not None and ev.seg_id == head.seg_id
            old = head if updating_head else tail
            if old and ev.seg_id != old.seg_id:
                return None
            if old and ev.kind != "retract" and ev.meta.get("vid", 0) < old.meta.get("vid", 0):
                return None
            if updating_head:
                self._caption_head = head = ev
            else:
                self._caption_tail = tail = ev
            if (not head or not tail or head.kind != "final" or head.meta.get("placeholder")
                    or tail.kind == "retract" or head.meta.get("link") != tail.meta.get("link")
                    or not ends_with_sentence(head.text) or not single_caption_sentence(head.text)
                    or not single_caption_sentence(tail.text)):
                return None
            previous = (head.seg_id, head.text)
            if updating_head:
                # A delivered event may already be on the GUI queue. Copy its metadata
                # for the refreshed MT request, and tell the views via the new head event.
                ev.meta["caption_next"] = tail.seg_id
                tail = Event(tail.kind, tail.seg_id, tail.text, tail.t,
                             {**tail.meta, "caption_previous": previous})
                self._caption_tail = tail
                return tail
            ev.meta["caption_previous"] = previous
            return None

    def _emit(self, ev: Event, *, paired_term_target: str | None = None) -> None:
        if (ev.kind in ("partial", "final") and ev.seg_id >= self._mai_display[0]
                and self._fast_mt is None
                and caps.uses_reading_first_mai_zh(self.cfg)):
            with self._mt_gate_lock:
                displayed_row, _ = self._mai_display
                if ev.seg_id >= displayed_row:
                    if ev.seg_id > displayed_row:
                        self._drop_one_draft(displayed_row)
                        if self._mai_draft_job and self._mai_draft_job[0] < ev.seg_id:
                            self._mai_draft_job = None
                    self._mai_display = (ev.seg_id, ev.text)
        session = self._interpreter
        fast_active = self._fast_mt is not None
        caption_update = None if (session or fast_active) else self._note_caption_row(ev)
        candidate = ""
        offer = None
        if session and ev.kind in ("partial", "final"):
            with self._mt_gate_lock:
                old_text = session.latest.get(ev.seg_id, (0, ""))[1]
                candidate = session.observe(ev.seg_id, ev.meta.get("vid", 0), ev.text,
                                            self._clock(), self.cfg.interim, ev.kind == "partial")
                if session.latest.get(ev.seg_id) == (ev.meta.get("vid", 0), ev.text):
                    session.number_preview(ev.seg_id, ev.text, ev.kind == "final", ev.meta)
                    if not candidate and ev.kind == "partial" and not self._mt_busy:
                        offer = session.offer(ev.seg_id, old_text, ev.text, self._clock(), self.cfg.interim)
                shown = session.display_source(
                    ev.seg_id, old_text, ev.text, ev.kind == "final", candidate,
                    self.cfg.asr.provider == "gemini_transcribe")
                if not shown.strip() and ev.text.strip():
                    # Gemini 首包/早期改词时 preview 可能返回空串（本行尚无任何已展示原文）。
                    # 空串写进 spoken_source 会让界面 `_src_raw[seg]=("",)` →
                    # `_resize_blocks(seg, 0)`，把紧随其后的首条 urgent 译文吃掉；
                    # 尚无展示内容时按语义回落原始原文。跨段纯回放仍由 replay 判据截住。
                    last_row, _ = session.last_final
                    echo = (ev.kind == "partial" and ev.seg_id > last_row
                            and bool(session.replay_prefix(ev.seg_id, ev.text)))
                    if not echo:
                        shown = ev.text
                ev.meta["spoken_source"] = shown
                if self.cfg.asr.provider == "gemini_transcribe":
                    last_row, _ = session.last_final
                    if ev.kind == "final" and not ev.meta.get("placeholder") and ev.seg_id >= last_row:
                        session.last_final = (ev.seg_id, ev.text)
                    elif candidate and ev.seg_id > last_row:
                        # Retain the full source for revision tracking. The MT
                        # consumer skips only the replayed prefix on first use.
                        overlap = session.replay_prefix(ev.seg_id, candidate)
                        if overlap:
                            fresh = ip.delta(overlap, candidate)
                            if ip.english(candidate):
                                if len(ip.keys(candidate)) < 10:
                                    candidate = ""
                            elif (not session.boundaries.fast_zh or ev.seg_id != last_row + 1
                                  or not fresh or len(ip.keys(fresh)) < 6):
                                candidate = ""
        elif fast_active and self._fast_src_session is not None and ev.kind in ("partial", "final"):
            # 极速管线开启时保留轻量的原文防抖与跨段复读去重，但不触发旧 Offer/旧草稿入队。
            src_sess = self._fast_src_session
            with self._mt_gate_lock:
                old_vid, old_text = src_sess.latest.get(ev.seg_id, (-1, ""))
                vid = ev.meta.get("vid", 0)
                if vid >= old_vid:
                    src_sess.latest[ev.seg_id] = (vid, ev.text)
                is_gemini = self.cfg.asr.provider == "gemini_transcribe"
                shown = src_sess.display_source(
                    ev.seg_id, old_text, ev.text, ev.kind == "final", "", is_gemini
                )
                if is_gemini:
                    last_row, _ = src_sess.last_final
                    if ev.kind == "final" and not ev.meta.get("placeholder") and ev.seg_id >= last_row:
                        src_sess.last_final = (ev.seg_id, ev.text)
                    elif ev.kind == "partial" and (shown or ev.text) and ev.seg_id > last_row:
                        # shown 为空（新行首包被 preview 扣住、或整条回放被 display_source
                        # 压成空）时用原始 partial 再判一次复读：整条都是上一句末尾重放的
                        # 新段仍然暂缓成行；纯回放截掉后剩下的新内容照常展示。
                        probe = shown or ev.text
                        overlap = src_sess.replay_prefix(ev.seg_id, probe)
                        if overlap:
                            fresh = ip.delta(overlap, probe)
                            if fresh:
                                shown = fresh
                            elif ev.seg_id not in self._src_last or not shown:
                                # 整条 partial 都是上一句末尾重放：若本行尚无任何译文/
                                # 尚无已展示原文，先暂缓发原文事件，避免建出空壳行阻挡绘制。
                                return
                if not shown.strip() and ev.text.strip():
                    # 尚无展示内容时回落原始原文：绝不把空串写成 spoken_source。
                    # 空串会让界面 `_src_raw[seg]=("",)` → `_resize_blocks(seg, 0)`，
                    # 把首条 urgent 译文整个吃掉（en→zh 首绘被拖到第二条 partial）。
                    shown = ev.text
                ev.meta["spoken_source"] = shown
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
        if self._term_watch is not None and ev.kind == "partial" and ev.text:
            # 术语旁路不等整句定稿：句中稳定前缀先同步匹配/节流抽取，定稿再收口。
            try:
                if paired_term_target is None:
                    self._term_watch.submit_partial(ev.seg_id, ev.text)
                else:
                    self._term_watch.submit_partial(ev.seg_id, ev.text, paired_target=paired_term_target)
            except Exception:
                pass
        if candidate:
            with self._mt_gate_lock:
                if (session is self._interpreter
                        and session.latest.get(ev.seg_id) == (ev.meta.get("vid", 0), ev.text)
                        and self._enqueue_draft(ev.seg_id, candidate, seg_id=ev.meta.get("seg"))):
                    session.sent[ev.seg_id] = (self._clock(), candidate)
        elif offer:
            with self._mt_gate_lock:
                span = ip.covered(offer.anchor, ev.text)
                if (span and session is self._interpreter
                        and session.latest.get(ev.seg_id) == (ev.meta.get("vid", 0), ev.text)
                        and self._enqueue_draft(ev.seg_id, ev.text[:span[1]] + offer.options[-1],
                                                seg_id=ev.meta.get("seg"), offer=offer)):
                    session.tried[ev.seg_id] = (self._clock(), offer.options[-1])
        if not self._live_caption_done and ev.kind in ("partial", "final") and "vid" in ev.meta:
            self._offer_live_caption(caption_update or ev)
