"""WP-4: 极速同传管线（线程安全提交 + asyncio 后台循环 + 草稿/落锁/对冲/重试）。

调用方可以在任意线程以 0 阻塞方式调用 :meth:`FastMtPipeline.submit_interim` /
:meth:`FastMtPipeline.submit_final`；所有网络流式请求都跑在独立的后台事件循环线程里。
草稿绘制、LocalAgreement-2 落锁、数字原位同步、统一终译校验与防编造逻辑全部复用
:mod:`echobridge.mt.fast_interpreting`。
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import copy
import inspect
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from . import deepseek_async as _deepseek_async_mod
from .deepseek_async import StreamResult
from .fast_interpreting import (
    FastRowState,
    FinalValidationResult,
    _en_word_count,
    _han_count,
    _is_substantive_delta,
    check_factual_integrity,
    punct_equivalent,
    sanitize_stream_tail,
    should_dispatch,
    should_dispatch_l0,
    source_negative,
    sync_numbers_inplace,
    try_commit_prefix,
    try_deterministic_term_repair,
    validate_final_candidate,
)
from .glossary import plan_injection
from .interpreting import covered, delta, join, term_text, unspoken_tail

__all__ = ["FastPublish", "FastMtPipeline"]


@dataclass
class FastPublish:
    row_id: int
    seg_id: int
    rev: int
    text: str
    draft: bool
    committed_len: int
    urgent_paint: bool
    source_text: str
    heard: str = ""
    breaks: tuple = ()
    numeric_update: tuple | None = None
    final: bool = False
    hedged: bool = False
    route: str = ""
    dispatch_ms: float | None = None
    ttft_ms: float | None = None
    decode_ms: float | None = None
    prompt_tokens: int = 0
    cache_hit_tokens: int = 0
    http_version: str = ""
    wait_ms: float | None = None
    call_ms: float | None = None
    reason: str = ""
    # Round 6 扩展字段（均带默认值，向后兼容）
    accepted: bool = True
    allow_history: bool = True
    reject_reason: str = ""
    src_rev: int = 0
    generation: int = 0
    logical_id: str = ""
    attempt_id: str = ""
    first_partial_mono: float | None = None
    # Round 7 扩展字段（均带默认值，向后兼容）
    run_no: int | None = None
    revision_override: bool = False
    stage_ts: dict = field(default_factory=dict)
    # Round 8 扩展字段（均带默认值，向后兼容）
    caption_revision: dict | None = None
    # Batch 1：普通草稿清除/整段替换标志（替代伪造 caption_revision，绝不依赖 reason 拼写）
    replace_draft: bool = False


@dataclass
class _CommittedPrefixProvenance:
    """已亮/已锁前缀的来源追踪记录（用于检测行首删旧尾、覆盖收缩与跨行污染）。"""

    row_id: int
    committed_source: str = ""
    committed_target: str = ""
    source_span: tuple[int, int] = (0, 0)
    committed_rev: int = 0
    generation: int = 0
    full_source: str = ""


@dataclass(frozen=True)
class _RevisionAuth:
    """按 (row_id, rev, generation) 索引的精细化修订授权。"""

    row_id: int
    rev: int
    generation: int
    caption_revision: dict | None = None
    reason: str = ""
    allow_for_later_rev: bool = False


_FACT_CONFLICT_REASONS: tuple[str, ...] = (
    "unsourced_expansion",
    "ungrounded_entity",
    "missing_entity",
    "ungrounded_number",
    "missing_number",
    "currency_mismatch",
    "unsourced_negation",
    "missing_negation",
    "negation_scope_mismatch",
    "unit_mismatch",
    "date_mismatch",
    "time_period_mismatch",
    "direction_mismatch",
    "comparator_mismatch",
    "trend_mismatch",
    "binding_mismatch",
)


def _classify_reject_layer(reason: str) -> str:
    """将失败/拒收原因归类到分层标签，便于审计检索。"""
    r = (reason or "").strip().lower()
    if not r:
        return ""
    if r == "deadline_exceeded" or "timeout" in r:
        return "timeout"
    if r in ("missing_negation", "unsourced_negation", "negation_scope_mismatch"):
        return "negation"
    if r == "missing_mandatory_terms":
        return "terms"
    if r in _FACT_CONFLICT_REASONS:
        return "fact"
    if r in ("locked_source_conflict", "locked_prefix_mismatch", "stale_revision", "unowned_prefix_revoked"):
        return "ownership"
    if r.startswith("incomplete_stream") or r in ("empty_tail", "empty_translation", "punctuation_only_tail", "truncated_tail"):
        return "completeness"
    if r == "rejected_by_engine" or r.startswith("publish_exception"):
        return "engine"
    if r == "shutdown_cancelled":
        return "shutdown"
    return "validation"


@dataclass(frozen=True)
class _CompletedTailMeta:
    run: int
    row_id: int
    gen: int
    source_text: str
    src_rev: int
    committed_target: str
    complete: bool
    route: str
    finish_reason: str = ""
    request_sig: tuple = ()


def _round1(value: float | None) -> float | None:
    if value is None:
        return None
    return round(float(value), 1)


_SENTENCE_ENDS = ".?!。！？"


def _ensure_terminal_punct(target: str, source_text: str, target_lang: str = "zh") -> str:
    """批次 4：取消双重标点加工，原样保留模型已给出的句末形式（绝不造出 'old,.'）。"""
    return target


def _result_is_complete(res: StreamResult | None) -> bool:
    """仅接受客户端明确标定 complete=True、无错、非空且协议正常结束的真实完成结果。"""
    if res is None or res.error:
        return False
    if getattr(res, "complete", False) is not True:
        return False
    if not (getattr(res, "text", "") or "").strip():
        return False
    fr = (getattr(res, "finish_reason", "") or "").strip().lower()
    if fr and fr not in ("stop", "end_turn", "non_stream_ok"):
        return False
    return True


class FastMtPipeline:
    """顺句驱动极速翻译管线。"""

    _DEFAULT_STAGE_BUDGET_S: float = 2.8
    _ADOPT_REMEDY_RESERVE_S: float = 0.65
    _MIN_ATTEMPT_BUDGET_S: float = 0.08

    def __init__(
        self,
        client,
        *,
        on_publish: Callable[[FastPublish], None],
        on_audit: Callable[[str, dict], None] | None = None,
        on_error: Callable[[int, str], None] | None = None,
        l0_client=None,
        glossary=None,
        source_lang: str = "auto",
        target_lang: str = "zh",
        glossary_domain: str = "",
        glossary_limit: int = 8,
        hedge_enabled: bool = False,
        hedge_delay_s: float | None = None,
        run_no: int = 0,
        clock: Callable[[], float] = time.perf_counter,
        auto_warmup: bool = True,
        max_rows: int = 256,
        stage_budget_s: float = 2.8,
        context_provider: Callable[[int], object] | None = None,
    ) -> None:
        self._client = client
        self._l0_client = l0_client
        self._on_publish = on_publish
        self._on_audit = on_audit
        self._on_error = on_error
        self._glossary = glossary
        self._source_lang = source_lang
        self._target_lang = target_lang
        self._glossary_domain = glossary_domain
        self._glossary_limit = int(glossary_limit)
        self._hedge_enabled = bool(hedge_enabled)
        self._hedge_delay_s = hedge_delay_s
        self._run_no = int(run_no)
        self._clock = clock
        self._max_rows = max(16, int(max_rows))
        self._stage_budget_s = max(0.05, min(float(stage_budget_s), self._DEFAULT_STAGE_BUDGET_S))
        self._context_provider = context_provider
        self._client_accepts_history = self._detect_client_accepts_history(client)

        self._rows: dict[int, FastRowState] = {}
        # row_id -> [(gen, source_text, committed_target, task)]
        self._spec_tasks: dict[int, list[tuple[int, str, str, asyncio.Task]]] = {}
        self._spec_meta: dict[asyncio.Task, dict] = {}
        # row_id -> (rev, task)
        self._commit_tasks: dict[int, tuple[int, asyncio.Task]] = {}
        self._commit_gen: dict[int, int] = {}
        self._final_rev: dict[int, int] = {}
        self._final_src: dict[int, str] = {}
        # row_id -> 本地 L0 极速草稿任务（仅铺灰字，永不落锁）
        self._l0_tasks: dict[int, asyncio.Task] = {}
        self._adopted_specs: set[asyncio.Task] = set()
        self._revoked_tasks: set[asyncio.Task] = set()
        # 事件循环内真实后台任务（warmup / 恢复探测 / 败方清理 / 超时领养清理）
        self._bg_tasks: set[asyncio.Task] = set()
        self._cleanup_tasks: set[asyncio.Task] = set()
        self._cancelled_once: set[asyncio.Task] = set()
        self._unfinished_shutdown_tasks: tuple[str, ...] = ()

        self._active_gen: dict[int, int] = {}
        self._gen = 0
        self._logical_seq = 0
        self._attempt_seq = 0
        self._ttft_window: deque[float] = deque(maxlen=20)
        self._last_publish_at: dict[int, float] = {}
        self._last_published_text: dict[int, str] = {}
        self._last_published_source: dict[int, str] = {}
        # 已完整结束的 spec 译文尾区：row_id -> (source_text, committed_target, full_tail_target)
        self._completed_tail: dict[int, tuple[str, str, str]] = {}
        self._completed_tail_meta: dict[int, _CompletedTailMeta] = {}
        # 写入 _completed_tail 的 spec 代号：旧代号完成得晚时不得清除/覆盖新代号的缓存尾。
        self._completed_tail_gen: dict[int, int] = {}

        self._count_lock = threading.Lock()
        self._shutdown_lock = threading.Lock()
        self._delivery_lock = threading.Lock()
        self._pending_interim_lock = threading.Lock()
        # row_id -> (seg_id, raw_text, rev, vid, t_recv, first_partial_mono, history_pairs)
        self._pending_interims: dict[int, tuple] = {}
        self._scheduled_interim_rows: set[int] = set()
        self._deliveries: dict[tuple[int, int, int], dict] = {}
        self._latest_final_key: dict[int, tuple[int, int, int]] = {}
        self._latest_final_gen: dict[int, int] = {}
        self._revision_auths: dict[tuple[int, int, int], _RevisionAuth] = {}
        self._prefix_provenance: dict[int, _CommittedPrefixProvenance] = {}
        # R7 Step 4: S2 本地草稿分阶段计时与原因码统计（线程安全，低开销）
        self._l0_row_ts: dict[int, dict] = {}
        self._l0_reason_counts: dict[str, int] = {}
        self._shutdown_started = False
        self._pending_finals = 0
        self._pending_spec = 0
        self._draining = False
        self._closed = False
        self._idle = threading.Event()
        self._idle.set()
        self._finals_idle = threading.Event()
        self._finals_idle.set()

        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run_loop, name="fast-mt-async", daemon=True
        )
        self._warmup_future: concurrent.futures.Future | None = None
        self._l0_warmup_future: concurrent.futures.Future | None = None
        self._thread.start()
        if auto_warmup:
            if self._client is not None:
                self._warmup_future = concurrent.futures.Future()
            if self._l0_client is not None:
                self._l0_warmup_future = concurrent.futures.Future()
            try:
                self._loop.call_soon_threadsafe(self._start_warmups_async)
            except RuntimeError:
                if self._warmup_future is not None and not self._warmup_future.done():
                    self._warmup_future.set_result(False)
                if self._l0_warmup_future is not None and not self._l0_warmup_future.done():
                    self._l0_warmup_future.set_result(False)

    # ------------------------------------------------------------------ 线程 / 循环

    def _register_bg_task(self, task: asyncio.Task, *, cleanup: bool = False) -> None:
        self._bg_tasks.add(task)
        if cleanup:
            self._cleanup_tasks.add(task)

        def _done(t: asyncio.Task) -> None:
            self._bg_tasks.discard(t)
            self._cleanup_tasks.discard(t)
            self._cancelled_once.discard(t)
            self._revoked_tasks.discard(t)
            if not t.cancelled():
                try:
                    t.exception()
                except Exception:
                    pass

        task.add_done_callback(_done)

    def _cancel_task_once(self, task: asyncio.Task | None, *, track_cleanup: bool = False) -> None:
        """只向协程发出一次取消，避免二次取消打断已在执行的 async finally 清理。"""
        if task is None or task.done():
            return
        self._revoked_tasks.add(task)
        if track_cleanup:
            self._register_bg_task(task, cleanup=True)
        if task not in self._cancelled_once:
            self._cancelled_once.add(task)
            task.cancel()

    def _start_warmups_async(self) -> None:
        if self._closed:
            for fut in (self._warmup_future, self._l0_warmup_future):
                if fut is not None and not fut.done():
                    fut.set_result(False)
            return

        def _spawn(client, fut: concurrent.futures.Future | None, name: str) -> None:
            if client is None:
                return
            warmup_fn = getattr(client, "warmup", None)
            if not callable(warmup_fn):
                if fut is not None and not fut.done():
                    fut.set_result(False)
                return
            try:
                coro = warmup_fn()
                task = asyncio.create_task(coro, name=name)
            except Exception as exc:
                if fut is not None and not fut.done():
                    fut.set_exception(exc)
                return
            self._register_bg_task(task)

            def _resolve(t: asyncio.Task) -> None:
                if fut is None or fut.done():
                    return
                if t.cancelled():
                    fut.cancel()
                    return
                try:
                    exc = t.exception()
                except BaseException:
                    fut.cancel()
                    return
                if exc is not None:
                    fut.set_exception(exc)
                else:
                    fut.set_result(t.result())

            task.add_done_callback(_resolve)

        _spawn(self._client, self._warmup_future, "mt-client-warmup")
        _spawn(self._l0_client, self._l0_warmup_future, "mt-l0-warmup")

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_forever()
        finally:
            try:
                pending = [t for t in asyncio.all_tasks(self._loop) if not t.done()]
                for task in pending:
                    task.cancel()
                if pending:
                    self._loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
                self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            except Exception:
                pass
            finally:
                try:
                    self._loop.close()
                except Exception:
                    pass

    def _flush_loop(self, timeout: float = 1.0) -> None:
        """Wait until callbacks queued before this call have run on the loop."""
        done = threading.Event()

        def _mark() -> None:
            done.set()

        try:
            self._loop.call_soon_threadsafe(_mark)
        except RuntimeError:
            return
        done.wait(timeout)

    async def _shutdown_async(
        self, *, cancel_timeout: float = 0.8, aclose_timeout: float = 1.0
    ) -> tuple[str, ...]:
        """在事件循环内先撤销旧代、单次取消并等待全部异步 finally 真正完成，再执行 aclose()。"""
        self._closed = True
        with self._pending_interim_lock:
            self._pending_interims.clear()
            self._scheduled_interim_rows.clear()
        for rid in list(self._active_gen.keys()):
            self._active_gen[rid] = self._active_gen.get(rid, 0) + 1
        for rid in list(self._commit_gen.keys()):
            self._commit_gen[rid] = self._commit_gen.get(rid, 0) + 1

        current = asyncio.current_task()
        tasks = [
            t for t in asyncio.all_tasks(self._loop)
            if t is not current and not t.done()
        ]
        for t in tasks:
            self._cancel_task_once(t)

        unfinished: list[str] = []
        if tasks:
            done, pending = await asyncio.wait(tasks, timeout=max(0.05, cancel_timeout))
            for t in done:
                if not t.cancelled():
                    try:
                        t.exception()
                    except BaseException:
                        pass
            if pending:
                unfinished = [getattr(t, "get_name", lambda: repr(t))() for t in pending]
                self._unfinished_shutdown_tasks = tuple(unfinished)
                self._call(
                    self._on_audit,
                    "mt_shutdown_timeout",
                    {
                        "run": self._run_no,
                        "pending_count": len(pending),
                        "pending_tasks": unfinished,
                        "timeout_ms": round(cancel_timeout * 1000.0, 1),
                    },
                )

        if self._client is not None:
            aclose_fn = getattr(self._client, "aclose", None)
            if callable(aclose_fn):
                try:
                    await asyncio.wait_for(aclose_fn(), timeout=max(0.05, aclose_timeout))
                except Exception:
                    pass
        if self._l0_client is not None:
            l0_aclose = getattr(self._l0_client, "aclose", None)
            if callable(l0_aclose):
                try:
                    await asyncio.wait_for(l0_aclose(), timeout=max(0.05, aclose_timeout))
                except Exception:
                    pass
        return tuple(unfinished)

    def _shutdown(
        self,
        *,
        join_timeout: float = 1.5,
        aclose_timeout: float = 1.0,
        cancel_timeout: float = 0.8,
    ) -> bool:
        with self._shutdown_lock:
            self._closed = True
            if self._shutdown_started:
                already_started = True
            else:
                self._shutdown_started = True
                already_started = False
        if already_started:
            if (
                self._thread.is_alive()
                and threading.current_thread() is not self._thread
            ):
                self._thread.join(timeout=join_timeout)
            return not self._unfinished_shutdown_tasks

        try:
            running = self._loop.is_running()
        except Exception:
            running = False
        if running:
            total_wait = cancel_timeout + (aclose_timeout * 2.0) + 0.5
            try:
                fut = asyncio.run_coroutine_threadsafe(
                    self._shutdown_async(
                        cancel_timeout=cancel_timeout,
                        aclose_timeout=aclose_timeout,
                    ),
                    self._loop,
                )
                fut.result(timeout=total_wait)
            except Exception:
                pass
            try:
                self._loop.call_soon_threadsafe(self._loop.stop)
            except Exception:
                pass
        if (
            self._thread.is_alive()
            and threading.current_thread() is not self._thread
        ):
            self._thread.join(timeout=join_timeout)
        return not self._unfinished_shutdown_tasks

    # ------------------------------------------------------------------ 公开接口

    @property
    def pending(self) -> int:
        with self._count_lock:
            return self._pending_finals + self._pending_spec

    @property
    def pending_finals(self) -> int:
        with self._count_lock:
            return self._pending_finals

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def unfinished_shutdown_tasks(self) -> tuple[str, ...]:
        return self._unfinished_shutdown_tasks

    @property
    def stage_budget_s(self) -> float:
        return self._stage_budget_s

    def _register_delivery(
        self,
        row_id: int,
        rev: int,
        generation: int,
        logical_id: str,
        enqueued_at: float,
        deadline_mono: float,
    ) -> tuple[int, int, int]:
        key = (self._run_no, int(row_id), int(rev))
        with self._delivery_lock:
            prev_key = self._latest_final_key.get(row_id)
            if prev_key is not None and prev_key != key:
                prev_rec = self._deliveries.get(prev_key)
                if prev_rec is not None and not prev_rec.get("settled"):
                    prev_rec["status"] = "superseded"
                    prev_rec["reason"] = f"superseded_by_rev_{rev}"
                    prev_rec["settled"] = True
            self._deliveries[key] = {
                "run": self._run_no,
                "row": int(row_id),
                "rev": int(rev),
                "generation": int(generation),
                "logical_id": logical_id,
                "enqueued_at": float(enqueued_at),
                "deadline_mono": float(deadline_mono),
                "status": "pending",
                "reason": "",
                "settled": False,
            }
            self._latest_final_key[row_id] = key
            self._latest_final_gen[row_id] = int(generation)
        return key

    def _settle_delivery(
        self,
        row_id: int,
        rev: int,
        generation: int,
        status: str,
        reason: str = "",
    ) -> bool:
        """幂等结算逻辑交付：最新有效版本只能结算一次；旧代不得覆写新代终态。"""
        key = (self._run_no, int(row_id), int(rev))
        with self._delivery_lock:
            rec = self._deliveries.get(key)
            if rec is None:
                return False
            if rec.get("settled"):
                return False
            if generation > 0 and rec.get("generation", 0) > generation:
                return False
            rec["status"] = status
            rec["reason"] = str(reason or "")
            rec["settled"] = True
            rec["settled_at"] = self._clock()
            return True

    def mark_retracted(self, row_id: int) -> None:
        """外部合法撤回该行时标记交付终态，避免记作缺译或错误。"""
        with self._delivery_lock:
            key = self._latest_final_key.get(row_id)
            if key is not None:
                rec = self._deliveries.get(key)
                if rec is not None and not rec.get("settled"):
                    rec["status"] = "retracted"
                    rec["reason"] = "retracted"
                    rec["settled"] = True
                    rec["settled_at"] = self._clock()

    @staticmethod
    def _detect_client_accepts_history(client) -> bool:
        fn = getattr(client, "stream_translate", None)
        if not callable(fn):
            return False
        try:
            sig = inspect.signature(fn)
            return "history" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _extract_history_pairs(context_snap) -> tuple[tuple[str, str], ...] | None:
        if context_snap is None:
            return None
        pairs = getattr(context_snap, "pairs", None)
        if pairs is not None:
            return tuple((str(s), str(t)) for s, t in pairs)
        if isinstance(context_snap, (list, tuple)):
            out: list[tuple[str, str]] = []
            for item in context_snap:
                if isinstance(item, (list, tuple)) and len(item) >= 2:
                    out.append((str(item[0]), str(item[1])))
            return tuple(out)
        return None

    def _snapshot_context_for_enqueue(self, row_id: int, context_snap=None) -> tuple[tuple[str, str], ...] | None:
        """任务入队时取一次书稿有序上下文快照；已有显式快照优先消费。"""
        if context_snap is not None:
            return self._extract_history_pairs(context_snap)
        if self._context_provider is not None:
            try:
                snap = self._context_provider(int(row_id))
            except Exception:
                return ()
            pairs = self._extract_history_pairs(snap)
            return () if pairs is None else pairs
        return None

    def _add_client_turn(self, row_id: int, rev: int, heard: str, target: str) -> None:
        """接入书稿单一历史（context_provider）后禁止客户端按返回顺序写入第二份历史。"""
        if self._context_provider is not None:
            return
        fn = getattr(self._client, "add_turn", None)
        if not callable(fn):
            return
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            has_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            kw: dict[str, object] = {}
            if has_kw or "row_id" in params:
                kw["row_id"] = int(row_id)
            if has_kw or "rev" in params:
                kw["rev"] = int(rev)
            if kw:
                self._call(fn, heard, target, **kw)
            else:
                self._call(fn, heard, target)
        except Exception:
            self._call(fn, heard, target)

    def _revoke_client_row(self, row_id: int) -> None:
        """按行撤销客户端历史上下文，防止修订/撤回后的旧事实污染后续翻译。"""
        fn = getattr(self._client, "revoke_row", None)
        if callable(fn):
            self._call(fn, int(row_id))

    def _record_prefix_provenance(
        self,
        state: FastRowState,
        *,
        full_source: str,
        rev: int,
        generation: int,
    ) -> None:
        """记录当前行已锁前缀对应的源文范围、版本与代次。"""
        if not state.committed_source and not state.committed_target:
            self._prefix_provenance.pop(state.row_id, None)
            return
        cs = state.committed_source or ""
        span = (0, len(cs))
        if cs and full_source:
            cov = covered(cs, full_source)
            if cov is not None:
                span = (0, cov[1])
        self._prefix_provenance[state.row_id] = _CommittedPrefixProvenance(
            row_id=state.row_id,
            committed_source=cs,
            committed_target=state.committed_target or "",
            source_span=span,
            committed_rev=int(rev),
            generation=int(generation),
            full_source=full_source or cs,
        )

    def _is_committed_prefix_owned(self, state: FastRowState, new_source: str) -> bool:
        """判断当前行已锁前缀是否仍被最新源文合法拥有。"""
        cs = (state.committed_source or "").strip()
        if not cs:
            return True
        ns = (new_source or "").strip()
        if not ns:
            return False
        if delta(cs, ns) is not None or punct_equivalent(cs, ns):
            return True
        cov = covered(cs, ns)
        if cov is not None:
            matched_prefix = ns[: cov[1]]
            if punct_equivalent(cs, matched_prefix):
                return True
        return False

    def _register_revision_auth(
        self,
        row_id: int,
        rev: int,
        generation: int,
        caption_revision: dict | None,
        *,
        reason: str = "fact_revision",
        allow_for_later_rev: bool = False,
    ) -> None:
        key = (int(row_id), int(rev), int(generation))
        cap_copy = dict(caption_revision) if isinstance(caption_revision, dict) else None
        with self._delivery_lock:
            self._revision_auths[key] = _RevisionAuth(
                row_id=int(row_id),
                rev=int(rev),
                generation=int(generation),
                caption_revision=cap_copy,
                reason=str(reason or ""),
                allow_for_later_rev=bool(allow_for_later_rev),
            )

    def _resolve_revision_auth(
        self,
        row_id: int,
        rev: int,
        generation: int,
        explicit_cap_rev: dict | None = None,
    ) -> tuple[bool, dict | None]:
        """按 (row_id, rev, generation) 查找当前交付对应的修订授权。"""
        if isinstance(explicit_cap_rev, dict):
            return True, dict(explicit_cap_rev)
        rid = int(row_id)
        rv = int(rev)
        gen = int(generation)
        with self._delivery_lock:
            exact = self._revision_auths.get((rid, rv, gen))
            if exact is not None:
                return True, (dict(exact.caption_revision) if exact.caption_revision else None)
            best_same_rev: _RevisionAuth | None = None
            best_later: _RevisionAuth | None = None
            for (a_rid, a_rev, a_gen), auth in self._revision_auths.items():
                if a_rid != rid:
                    continue
                if a_rev == rv and (a_gen == 0 or a_gen <= gen):
                    if best_same_rev is None or a_gen >= best_same_rev.generation:
                        best_same_rev = auth
                elif auth.allow_for_later_rev and a_rev <= rv:
                    if best_later is None or (a_rev, a_gen) >= (best_later.rev, best_later.generation):
                        best_later = auth
            chosen = best_same_rev or best_later
            if chosen is None:
                return False, None
            cap_copy = dict(chosen.caption_revision) if chosen.caption_revision else None
            if cap_copy is not None and chosen.allow_for_later_rev and int(cap_copy.get("to_rev", -1)) != rv:
                from_rev = int(cap_copy.get("from_rev", chosen.rev))
                cap_gen = int(cap_copy.get("generation", gen) or gen or 1)
                cap_copy["to_rev"] = rv
                cap_copy["generation"] = cap_gen
                cap_copy["id"] = f"r{self._run_no}-row{rid}-v{from_rev}->{rv}-g{cap_gen}"
            return True, cap_copy

    def _consume_revision_auth(self, row_id: int, rev: int, generation: int) -> None:
        """仅消费本代及更早版本的授权，绝不清除新版本/新代次的授权。"""
        rid = int(row_id)
        rv = int(rev)
        gen = int(generation)
        with self._delivery_lock:
            to_drop = [
                k
                for k, auth in self._revision_auths.items()
                if k[0] == rid
                and (
                    k[1] < rv
                    or (k[1] == rv and (k[2] == 0 or k[2] <= gen))
                    or (auth.allow_for_later_rev and k[1] <= rv and k[2] <= gen)
                )
            ]
            for k in to_drop:
                self._revision_auths.pop(k, None)

    @staticmethod
    def _row_revision_gen(cap_rev: dict | None) -> int:
        """仅返回来自书稿真实原文修订的行级 revision_gen；调度号 _gen 绝不进入内容排序。"""
        if isinstance(cap_rev, dict):
            raw = cap_rev.get("generation")
            if raw is not None:
                try:
                    val = int(raw)
                    if val > 0:
                        return val
                except (TypeError, ValueError):
                    pass
        return 0

    def _is_generation_superseded(self, row_id: int, commit_gen: int) -> bool:
        with self._delivery_lock:
            return self._latest_final_gen.get(int(row_id), 0) > int(commit_gen)

    def _check_and_revoke_unowned_prefix(
        self,
        state: FastRowState,
        new_source: str,
        new_rev: int,
        *,
        force: bool = False,
        reason: str = "unowned_prefix_revoked",
    ) -> bool:
        """检测并撤掉本行已无来源依据的旧预译前缀：收回为普通预览清除/整段替换，绝不伪造 caption_revision。"""
        if not state.committed_source and not state.committed_target:
            return False
        if not force and self._is_committed_prefix_owned(state, new_source):
            return False
        row_id = state.row_id
        old_cs = state.committed_source
        old_ct = state.committed_target
        had_locked = bool(old_ct)
        self._prefix_provenance.pop(row_id, None)

        state.committed_source = ""
        state.committed_target = ""
        state.committed_heard = ""
        state.committed_complete = False
        state.committed_finish_reason = ""
        state.committed_request_sig = ()
        state.breaks = ()
        state.withheld_period = ""
        state.withheld_cluster = ""
        state.source_retracted = False
        if had_locked:
            state.draft_reset_pending = True
        self._invalidate_row_drafts(state)
        self._cancel_specs(row_id)
        self._cancel_l0(row_id)
        self._gen += 1
        revoke_gen = self._gen
        self._active_gen[row_id] = revoke_gen
        self._revoke_client_row(row_id)

        self._call(
            self._on_audit,
            "mt_prefix_revoked",
            {
                "run": self._run_no,
                "row": row_id,
                "rev": int(new_rev),
                "reason": str(reason),
                "had_locked": had_locked,
            },
        )
        return True

    def revoke_for_revision(
        self,
        row_id: int,
        new_rev: int,
        old_src: str = "",
        new_src: str = "",
        *,
        caption_revision: dict | None = None,
    ) -> None:
        """同回合实质修订（实体/数字/否定变化）：按 (row_id, rev, generation) 登记授权、撤销旧锁与上下文。"""
        if self._closed:
            return
        cap_copy = dict(caption_revision) if isinstance(caption_revision, dict) else None
        cap_gen = 0
        if cap_copy is not None and cap_copy.get("generation") is not None:
            try:
                cap_gen = int(cap_copy["generation"])
            except (TypeError, ValueError):
                cap_gen = 0
        rev_reason = (
            str(cap_copy.get("reason") or "fact_revision")
            if cap_copy is not None
            else f"fact_revision_rev_{new_rev}"
        )
        with self._delivery_lock:
            self._revision_auths[(int(row_id), int(new_rev), cap_gen)] = _RevisionAuth(
                row_id=int(row_id),
                rev=int(new_rev),
                generation=cap_gen,
                caption_revision=cap_copy,
                reason=rev_reason,
                allow_for_later_rev=False,
            )
            prev_key = self._latest_final_key.get(row_id)
            if prev_key is not None:
                prev_rec = self._deliveries.get(prev_key)
                if prev_rec is not None and not prev_rec.get("settled"):
                    prev_rec["status"] = "superseded"
                    prev_rec["reason"] = f"fact_revision_rev_{new_rev}"
                    prev_rec["settled"] = True

        # 立即按行撤销客户端上下文，防止后续任意请求复用已作废的旧行译文
        self._revoke_client_row(row_id)

        def _do_revoke() -> None:
            self._gen += 1
            self._active_gen[row_id] = self._gen
            self._commit_gen[row_id] = self._gen
            self._cancel_specs(row_id)
            self._cancel_l0(row_id)
            prev_commit = self._commit_tasks.pop(row_id, None)
            if prev_commit is not None and not prev_commit[1].done():
                self._cancel_task_once(prev_commit[1], track_cleanup=True)
            self._drop_completed_tail(row_id)
            self._prefix_provenance.pop(row_id, None)
            self._last_published_text.pop(row_id, None)
            self._last_published_source.pop(row_id, None)
            self._revoke_client_row(row_id)
            st = self._rows.get(row_id)
            if st is not None:
                st.committed_source = ""
                st.committed_target = ""
                st.committed_heard = ""
                st.breaks = ()
                st.withheld_period = ""
                st.withheld_cluster = ""
                st.live_tail_source = ""
                st.live_tail_target = ""
                st.live_tail_committed = ""
                st.prev_tail_hypothesis = ""
                st.committed_complete = False
                st.committed_finish_reason = ""
                st.committed_request_sig = ()
                st.sealed = False
                st.source_retracted = False
                st.l0_active = False
                st.latest_rev = max(st.latest_rev, int(new_rev))

        try:
            self._loop.call_soon_threadsafe(_do_revoke)
        except RuntimeError:
            pass

    def max_inflight_deadline_remaining(self) -> float:
        now = self._clock()
        max_rem = 0.0
        with self._delivery_lock:
            for rec in self._deliveries.values():
                if not rec.get("settled"):
                    dl = rec.get("deadline_mono")
                    if isinstance(dl, (int, float)):
                        rem = float(dl) - now
                        if rem > max_rem:
                            max_rem = rem
        return max_rem

    def _note_l0_reason(self, row_id: int, reason: str, **fields) -> None:
        with self._delivery_lock:
            self._l0_reason_counts[reason] = self._l0_reason_counts.get(reason, 0) + 1
            rec = self._l0_row_ts.setdefault(int(row_id), {})
            rec["l0_outcome"] = reason
            for k, v in fields.items():
                if v is not None:
                    rec[k] = v

    def _note_row_stage(self, row_id: int, key: str, val: float) -> None:
        with self._delivery_lock:
            rec = self._l0_row_ts.setdefault(int(row_id), {})
            rec.setdefault(key, float(val))

    def l0_telemetry_report(self) -> dict:
        """返回 S2 本地草稿分阶段计时与原因码聚合统计（未启动/抢占/晚于云端/校验拦截/首发）。"""
        with self._delivery_lock:
            return {
                "run": self._run_no,
                "reason_counts": dict(self._l0_reason_counts),
                "rows": {str(k): dict(v) for k, v in self._l0_row_ts.items()},
            }

    def delivery_report(self) -> dict:
        with self._delivery_lock:
            deliveries_out: dict[str, dict] = {}
            for (_run, rid, rev), rec in self._deliveries.items():
                deliveries_out[f"{rid}:{rev}"] = {
                    "run": rec["run"],
                    "row": rec["row"],
                    "rev": rec["rev"],
                    "generation": rec["generation"],
                    "status": rec["status"],
                    "reason": rec["reason"],
                    "settled": bool(rec["settled"]),
                    "deadline_mono": rec.get("deadline_mono"),
                }
            latest_missing: list[int] = []
            latest_failed: dict[int, str] = {}
            for rid, key in self._latest_final_key.items():
                rec = self._deliveries.get(key)
                if rec is None or not rec.get("settled"):
                    latest_missing.append(rid)
                elif rec["status"] not in ("delivered", "retracted", "superseded"):
                    latest_failed[rid] = f"{rec['status']}:{rec.get('reason', '')}".rstrip(":")
        all_settled = len(latest_missing) == 0
        complete_ok = (
            all_settled
            and len(latest_failed) == 0
            and not self._unfinished_shutdown_tasks
            and self.pending_finals == 0
        )
        return {
            "run": self._run_no,
            "all_latest_settled": all_settled,
            "delivery_complete_ok": complete_ok,
            "missing_latest_rows": sorted(latest_missing),
            "failed_latest_rows": latest_failed,
            "unfinished_shutdown_tasks": list(self._unfinished_shutdown_tasks),
            "deliveries": deliveries_out,
        }

    def _emit_error(
        self,
        row_id: int,
        message: str,
        *,
        rev: int | None = None,
        generation: int | None = None,
    ) -> None:
        fn = self._on_error
        if fn is None:
            return
        try:
            sig = inspect.signature(fn)
            params = sig.parameters
            has_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            kw: dict = {}
            if has_kw or "rev" in params:
                kw["rev"] = rev
            if has_kw or "run_no" in params:
                kw["run_no"] = self._run_no
            if generation is not None and int(generation) > 0 and (has_kw or "generation" in params):
                kw["generation"] = int(generation)
            if kw:
                fn(row_id, message, **kw)
            else:
                fn(row_id, message)
        except Exception:
            try:
                fn(row_id, message)
            except Exception:
                pass

    def submit_interim(
        self,
        row_id: int,
        seg_id: int,
        raw_text: str,
        rev: int = 0,
        vid: int = 0,
        *,
        first_partial_mono: float | None = None,
        context_snap=None,
    ) -> None:
        if self._closed or self._draining:
            return
        now = self._clock()
        history_pairs = self._snapshot_context_for_enqueue(row_id, context_snap)
        schedule = False
        with self._pending_interim_lock:
            prev = self._pending_interims.get(row_id)
            if prev is not None:
                prev_rev = int(prev[2])
                if rev > 0 and prev_rev > 0 and rev < prev_rev:
                    return
                prev_fp = prev[5]
                if prev_fp is not None:
                    first_partial_mono = (
                        prev_fp if first_partial_mono is None else min(prev_fp, first_partial_mono)
                    )
            self._pending_interims[row_id] = (
                seg_id,
                raw_text,
                rev,
                vid,
                now,
                first_partial_mono,
                history_pairs,
            )
            if row_id not in self._scheduled_interim_rows:
                self._scheduled_interim_rows.add(row_id)
                schedule = True
        if schedule:
            try:
                self._loop.call_soon_threadsafe(self._drain_pending_interim, row_id)
            except RuntimeError:
                with self._pending_interim_lock:
                    self._scheduled_interim_rows.discard(row_id)
                    self._pending_interims.pop(row_id, None)

    def _drain_pending_interim(self, row_id: int) -> None:
        with self._pending_interim_lock:
            self._scheduled_interim_rows.discard(row_id)
            item = self._pending_interims.pop(row_id, None)
        if item is None or self._closed or self._draining:
            return
        seg_id, raw_text, rev, vid, t_recv, first_partial_mono, history_pairs = item
        self._on_interim_async(
            row_id,
            seg_id,
            raw_text,
            rev,
            vid,
            t_recv,
            first_partial_mono,
            history_pairs,
        )

    def submit_final(
        self,
        row_id: int,
        seg_id: int,
        text: str,
        rev: int = 0,
        context_snap=None,
        *,
        first_partial_mono: float | None = None,
        caption_revision: dict | None = None,
    ) -> None:
        if self._closed:
            return
        # 终译优先：立即丢弃该行尚未发出的过期预译，但保留其最早首字时间戳。
        with self._pending_interim_lock:
            dropped = self._pending_interims.pop(row_id, None)
        if dropped is not None and dropped[5] is not None:
            first_partial_mono = (
                dropped[5] if first_partial_mono is None else min(dropped[5], first_partial_mono)
            )
        cap_copy = dict(caption_revision) if isinstance(caption_revision, dict) else None
        history_pairs = self._snapshot_context_for_enqueue(row_id, context_snap)
        with self._count_lock:
            self._pending_finals += 1
            self._idle.clear()
            self._finals_idle.clear()
        try:
            self._loop.call_soon_threadsafe(
                self._on_final_async,
                row_id,
                seg_id,
                text,
                rev,
                history_pairs,
                self._clock(),
                first_partial_mono,
                cap_copy,
            )
        except RuntimeError:
            with self._count_lock:
                if self._pending_finals > 0:
                    self._pending_finals -= 1
                if self._pending_finals == 0:
                    self._finals_idle.set()
                if self._pending_finals == 0 and self._pending_spec == 0:
                    self._idle.set()

    def _cancel_all_specs(self) -> None:
        with self._pending_interim_lock:
            self._pending_interims.clear()
            self._scheduled_interim_rows.clear()
        for row_id in list(self._spec_tasks.keys()):
            lst = self._spec_tasks.pop(row_id, None)
            if not lst:
                continue
            for _gen, _src, _comm, task in lst:
                if task in self._adopted_specs:
                    continue
                self._cancel_task_once(task, track_cleanup=True)
        for row_id in list(self._l0_tasks.keys()):
            self._cancel_l0(row_id)

    def drain(
        self,
        timeout: float | None = None,
        *,
        deadline_mono: float | None = None,
    ) -> bool:
        if self._closed:
            rep = self.delivery_report()
            return bool(
                self.pending_finals == 0
                and not self._unfinished_shutdown_tasks
                and rep.get("delivery_complete_ok", True)
            )
        eff_timeout = (self._stage_budget_s + 0.4) if timeout is None else max(0.0, float(timeout))
        now0 = self._clock()
        drain_deadline = float(deadline_mono) if deadline_mono is not None else (now0 + eff_timeout)
        self._draining = True
        try:
            self._loop.call_soon_threadsafe(self._cancel_all_specs)
        except RuntimeError:
            pass
        rem_flush = max(0.0, drain_deadline - self._clock())
        self._flush_loop(min(rem_flush, 0.5))

        # 并发等待在途终译至各自截止时间，且不超过宿主绝对截止时间（禁止按行串行累加）
        ok = False
        while True:
            if self._finals_idle.is_set():
                ok = True
                break
            now = self._clock()
            rem_host = drain_deadline - now
            if rem_host <= 0.0:
                ok = False
                break
            inflight_rem = self.max_inflight_deadline_remaining()
            if inflight_rem > 0.0:
                wait_cap = min(rem_host, inflight_rem + 0.15)
            else:
                wait_cap = min(rem_host, 0.20)
            if self._finals_idle.wait(min(wait_cap, 0.05)):
                ok = True
                break
            if inflight_rem <= 0.0 and self._clock() >= drain_deadline:
                ok = False
                break

        with self._count_lock:
            if self._pending_finals:
                ok = False
        rem_close = max(0.25, min(1.0, drain_deadline - self._clock() if drain_deadline > self._clock() else 0.4))
        clean_ok = self._shutdown(
            join_timeout=1.5,
            aclose_timeout=1.0,
            cancel_timeout=rem_close,
        )
        # 兜底：若还有任何最新有效版本因关闭前尚未运行到 CancelledError 而未结算，强制记 shutdown_cancelled
        unresolved: list[tuple[int, int, int]] = []
        with self._delivery_lock:
            for rid, key in self._latest_final_key.items():
                rec = self._deliveries.get(key)
                if rec is not None and not rec.get("settled"):
                    unresolved.append((rid, rec["rev"], rec["generation"]))
        for rid, rrev, rgen in unresolved:
            if self._settle_delivery(rid, rrev, rgen, "shutdown_cancelled", "shutdown_cancelled"):
                self._audit_mt(
                    row_id=rid,
                    seg_id=rid,
                    rev=rrev,
                    draft=False,
                    source_text=self._final_src.get(rid, ""),
                    out_text="",
                    ok=False,
                    wait_ms=0.0,
                    call_ms=0.0,
                    total_ms=0.0,
                    dispatch_ms=0.0,
                    error="shutdown_cancelled",
                    accepted=False,
                    reject_reason="shutdown_cancelled",
                )
                self._emit_error(rid, "shutdown_cancelled", rev=rrev)
        return bool(ok and clean_ok)

    def close(self, *, cancel_timeout: float = 0.8, aclose_timeout: float = 0.8) -> None:
        self._shutdown(
            join_timeout=max(1.0, cancel_timeout + aclose_timeout),
            aclose_timeout=aclose_timeout,
            cancel_timeout=cancel_timeout,
        )

    # ------------------------------------------------------------------ 内部工具

    @staticmethod
    def _call(fn, *args, **kwargs) -> None:
        if fn is None:
            return
        try:
            fn(*args, **kwargs)
        except Exception:
            pass

    def _next_logical_id(self, kind: str, row_id: int, rev: int) -> str:
        self._logical_seq += 1
        return f"r{self._run_no}-row{row_id}-rev{rev}-{kind}-{self._logical_seq}"

    def _next_attempt_id(self, logical_id: str) -> str:
        self._attempt_seq += 1
        return f"{logical_id}:a{self._attempt_seq}"

    def _release_final(self) -> None:
        with self._count_lock:
            if self._pending_finals > 0:
                self._pending_finals -= 1
            if self._pending_finals == 0:
                self._finals_idle.set()
            if self._pending_finals == 0 and self._pending_spec == 0:
                self._idle.set()

    def _prune_sealed_rows(self) -> None:
        """有界淘汰已 sealed 且无活跃任务的旧行状态，防止长会话内存线性增长。"""
        if len(self._rows) <= self._max_rows:
            return
        target = max(1, self._max_rows // 2)
        sealed_ids = sorted(
            rid
            for rid, st in self._rows.items()
            if st.sealed
            and rid not in self._commit_tasks
            and rid not in self._spec_tasks
        )
        for rid in sealed_ids:
            if len(self._rows) <= target:
                break
            self._rows.pop(rid, None)
            self._active_gen.pop(rid, None)
            self._commit_gen.pop(rid, None)
            self._final_rev.pop(rid, None)
            self._final_src.pop(rid, None)
            self._last_publish_at.pop(rid, None)
            self._last_published_text.pop(rid, None)
            self._completed_tail.pop(rid, None)
            self._completed_tail_meta.pop(rid, None)
            self._completed_tail_gen.pop(rid, None)
            l0_task = self._l0_tasks.pop(rid, None)
            if l0_task is not None and not l0_task.done():
                self._cancel_task_once(l0_task, track_cleanup=True)

    def _cancel_specs(self, row_id: int) -> None:
        lst = self._spec_tasks.pop(row_id, None)
        if not lst:
            return
        for _gen, _src, _comm, task in lst:
            self._cancel_task_once(task, track_cleanup=True)

    def _client_history_sig(self) -> tuple[tuple[str, str], ...]:
        """提取当前客户端有效历史对的不可变签名，供“同一输入”比对。"""
        hist = getattr(self._client, "history", None)
        if hist is None:
            hist = getattr(self._client, "_turns", ())
        try:
            return tuple((str(s), str(t)) for s, t in (hist or ()))
        except Exception:
            return ()

    def _build_request_sig(
        self,
        row_id: int,
        committed_target: str,
        hints,
        tags,
        *,
        history_sig: tuple[tuple[str, str], ...] | None = None,
    ) -> tuple:
        """构建与结果有关的“同一输入”签名（不含时钟、日志号或调度号，包含场次/行号归属）。"""
        terms_sig = tuple(
            (str(getattr(h, "source", "")), str(getattr(h, "target", "")), bool(getattr(h, "mandatory", False)))
            for h in (hints or ())
        )
        tags_sig = tuple(str(t) for t in (tags or ()) if str(t))
        hist_sig = self._client_history_sig() if history_sig is None else history_sig
        route_kind = "prefix" if committed_target else "full"
        return (
            int(self._run_no),
            int(row_id),
            str(self._source_lang or "").strip().lower(),
            str(self._target_lang or "").strip().lower(),
            terms_sig,
            hist_sig,
            str(committed_target or ""),
            tags_sig,
            route_kind,
        )

    def _store_completed_tail(
        self,
        row_id: int,
        gen: int,
        source_text: str,
        committed: str,
        tail: str,
        *,
        src_rev: int = 0,
        complete: bool = False,
        route: str = "",
        finish_reason: str = "",
        request_sig: tuple = (),
    ) -> None:
        """记录已完结 spec 的缓存尾；旧代号或不完整流不得覆盖/污染缓存。"""
        if not complete or not tail:
            self._drop_completed_tail(row_id, gen)
            return
        if gen < self._completed_tail_gen.get(row_id, -1):
            return
        self._completed_tail[row_id] = (source_text, committed, tail)
        self._completed_tail_meta[row_id] = _CompletedTailMeta(
            run=self._run_no,
            row_id=row_id,
            gen=gen,
            source_text=source_text,
            src_rev=int(src_rev),
            committed_target=committed,
            complete=bool(complete),
            route=str(route or ""),
            finish_reason=str(finish_reason or ""),
            request_sig=tuple(request_sig),
        )
        self._completed_tail_gen[row_id] = gen

    def _drop_completed_tail(self, row_id: int, gen: int | None = None) -> None:
        """清除缓存尾；给了 gen 时旧代号晚到不得误删新代号的缓存尾。"""
        if gen is not None and gen < self._completed_tail_gen.get(row_id, -1):
            return
        self._completed_tail.pop(row_id, None)
        self._completed_tail_meta.pop(row_id, None)
        self._completed_tail_gen.pop(row_id, None)

    def _invalidate_row_drafts(self, state: FastRowState) -> None:
        """源文发生撤回时，立即作废不相容草稿、缓存与未落锁尾区。"""
        state.live_tail_target = ""
        state.live_tail_source = ""
        state.live_tail_committed = ""
        state.prev_tail_hypothesis = ""
        state.committed_complete = False
        state.committed_finish_reason = ""
        state.committed_request_sig = ()
        self._drop_completed_tail(state.row_id)
        self._last_published_text.pop(state.row_id, None)
        self._last_published_source.pop(state.row_id, None)

    def _cancel_l0(self, row_id: int) -> None:
        task = self._l0_tasks.pop(row_id, None)
        if task is not None and not task.done():
            self._cancel_task_once(task, track_cleanup=True)

    def _on_l0_done(self, row_id: int, task: asyncio.Task) -> None:
        if self._l0_tasks.get(row_id) is task:
            self._l0_tasks.pop(row_id, None)
        self._cancelled_once.discard(task)
        self._revoked_tasks.discard(task)
        if not task.cancelled():
            try:
                task.exception()
            except Exception:
                pass

    def _cancel_older_specs(self, row_id: int, gen: int) -> None:
        lst = self._spec_tasks.get(row_id)
        if not lst:
            return
        keep: list[tuple[int, str, str, asyncio.Task]] = []
        for g, src, comm, task in lst:
            if g < gen:
                self._cancel_task_once(task, track_cleanup=True)
            else:
                keep.append((g, src, comm, task))
        if keep:
            self._spec_tasks[row_id] = keep
        else:
            self._spec_tasks.pop(row_id, None)

    def _on_spec_done(self, row_id: int, task: asyncio.Task) -> None:
        self._adopted_specs.discard(task)
        self._spec_meta.pop(task, None)
        self._cancelled_once.discard(task)
        self._revoked_tasks.discard(task)
        lst = self._spec_tasks.get(row_id)
        if lst is not None:
            for i, (_g, _s, _c, t) in enumerate(lst):
                if t is task:
                    del lst[i]
                    break
            if not lst:
                self._spec_tasks.pop(row_id, None)
        with self._count_lock:
            if self._pending_spec > 0:
                self._pending_spec -= 1
            if self._pending_finals == 0 and self._pending_spec == 0:
                self._idle.set()
        if not task.cancelled():
            try:
                task.exception()
            except Exception:
                pass

    def _hedge_delay(self) -> float:
        if self._hedge_delay_s is not None:
            return max(0.0, float(self._hedge_delay_s))
        if not self._ttft_window:
            return 0.38
        values = sorted(self._ttft_window)
        idx = min(len(values) - 1, int(0.65 * (len(values) - 1)))
        p65 = values[idx]
        return max(0.28, min(0.50, float(p65 or 0.0) / 1000.0))

    def _prepare_terms(self, source_text: str):
        try:
            plan = plan_injection(
                self._glossary,
                term_text(source_text),
                src_lang=self._source_lang,
                dst_lang=self._target_lang,
                domain=self._glossary_domain or None,
                limit=self._glossary_limit,
            )
            return list(plan.hints)
        except Exception:
            return []

    def _publish_row(
        self,
        state: FastRowState,
        *,
        draft: bool,
        urgent: bool,
        source_text: str,
        final: bool = False,
        reason: str = "",
        text: str | None = None,
        numeric_update: tuple | None = None,
        hedged: bool = False,
        route: str = "",
        dispatch_ms: float | None = None,
        ttft_ms: float | None = None,
        decode_ms: float | None = None,
        prompt_tokens: int = 0,
        cache_hit_tokens: int = 0,
        http_version: str = "",
        wait_ms: float | None = None,
        call_ms: float | None = None,
        committed_len: int | None = None,
        heard: str | None = None,
        rev: int | None = None,
        seg_id: int | None = None,
        accepted: bool = True,
        allow_history: bool = True,
        reject_reason: str = "",
        generation: int = 0,
        logical_id: str = "",
        attempt_id: str = "",
        draft_complete: bool = False,
        revision_override: bool = False,
        caption_revision: dict | None = None,
        replace_draft: bool = False,
        stage_ts: dict | None = None,
    ):
        if text is None:
            text = join(state.committed_target, state.live_tail_target)
        clean = (text or "").strip()
        if not clean:
            return None
        if committed_len is None:
            committed_len = len(state.committed_target)
        committed_len = max(0, min(int(committed_len), len(clean)))
        use_rev = state.latest_rev if rev is None else int(rev)
        eff_replace_draft = bool(replace_draft or (state.draft_reset_pending and caption_revision is None))
        now = self._clock()
        pub = FastPublish(
            row_id=state.row_id,
            seg_id=state.seg_id if seg_id is None else int(seg_id),
            rev=use_rev,
            text=clean,
            draft=bool(draft),
            committed_len=committed_len,
            urgent_paint=bool(urgent),
            source_text=source_text,
            heard=state.committed_heard if heard is None else heard,
            breaks=tuple(state.breaks),
            numeric_update=numeric_update,
            final=bool(final),
            hedged=bool(hedged),
            route=route,
            dispatch_ms=dispatch_ms,
            ttft_ms=ttft_ms,
            decode_ms=decode_ms,
            prompt_tokens=int(prompt_tokens or 0),
            cache_hit_tokens=int(cache_hit_tokens or 0),
            http_version=str(http_version or ""),
            wait_ms=wait_ms,
            call_ms=call_ms,
            reason=reason,
            accepted=bool(accepted),
            allow_history=bool(allow_history),
            reject_reason=str(reject_reason or ""),
            src_rev=use_rev,
            generation=int(generation),
            logical_id=str(logical_id or ""),
            attempt_id=str(attempt_id or ""),
            first_partial_mono=state.first_partial_mono,
            run_no=self._run_no if self._run_no > 0 else None,
            revision_override=bool(revision_override or caption_revision is not None),
            stage_ts=dict(stage_ts or {}),
            caption_revision=dict(caption_revision) if isinstance(caption_revision, dict) else None,
            replace_draft=eff_replace_draft,
        )
        engine_accepted = bool(accepted)
        cb_error: Exception | None = None
        if self._on_publish is not None:
            try:
                cb_ret = self._on_publish(pub)
                if cb_ret is False:
                    engine_accepted = False
            except Exception as exc:
                engine_accepted = False
                cb_error = exc
        pub._engine_accepted = engine_accepted  # type: ignore[attr-defined]
        pub._cb_error = cb_error  # type: ignore[attr-defined]
        if accepted and engine_accepted:
            if eff_replace_draft:
                state.draft_reset_pending = False
            if state.row_first_readable_mono is None:
                state.row_first_readable_mono = now
            if route != "local_l0" and state.row_first_cloud_mono is None:
                state.row_first_cloud_mono = now
            if final or (committed_len and committed_len > 0):
                self._note_row_stage(state.row_id, "t_first_stable", now)
            self._last_published_text[state.row_id] = clean
            self._last_published_source[state.row_id] = source_text
        return pub

    def _audit_mt(
        self,
        *,
        row_id: int,
        seg_id: int,
        rev: int,
        draft: bool,
        source_text: str,
        out_text: str,
        ok: bool,
        wait_ms: float | None,
        call_ms: float | None,
        total_ms: float | None,
        dispatch_ms: float | None = None,
        ttft_ms: float | None = None,
        decode_ms: float | None = None,
        prompt_tokens: int = 0,
        cache_hit_tokens: int = 0,
        http_version: str = "",
        route: str = "",
        hedged: bool = False,
        hedge_won: bool = False,
        adopted: bool = False,
        http_ms: float | None = None,
        validate_ms: float | None = None,
        client_truncated: bool = False,
        error: str = "",
        actual_model: str = "",
        predicted_route: str = "",
        finish_reason: str = "",
        complete: bool | None = None,
        logical_id: str = "",
        attempt_id: str = "",
        accepted: bool | None = None,
        reject_reason: str = "",
        reject_layer: str = "",
        rejected_candidate_raw: str = "",
        repaired_candidate: str = "",
        first_partial_mono: float | None = None,
        row_wait_ms: float | None = None,
    ) -> None:
        if self._on_audit is None:
            return
        if http_ms is None and (ttft_ms is not None or decode_ms is not None):
            # 真实 HTTP 耗时 = 首字节等待 + 解码；与含领养尾等的 call_ms 解耦。
            http_ms = float(ttft_ms or 0.0) + float(decode_ms or 0.0)
        fields = {
            "run": self._run_no,
            "row": row_id,
            "seg": seg_id,
            "rev": rev,
            "draft": bool(draft),
            "wait_ms": _round1(wait_ms),
            "prepare_ms": 0.0,
            "overhead_ms": 0.0,
            "call_ms": _round1(call_ms),
            "http_ms": _round1(http_ms),
            "total_ms": _round1(total_ms),
            "closure_ms": 0.0,
            "timing_error": "",
            "ok": bool(ok),
            "out_len": len(out_text or ""),
            "in_len": len(source_text or ""),
            "context_sent": 0,
            "context_state": "fast",
            "context_trimmed": 0,
            "dispatch_ms": _round1(dispatch_ms),
            "ttft_ms": _round1(ttft_ms),
            "decode_ms": _round1(decode_ms),
            "prompt_tokens": int(prompt_tokens or 0),
            "cache_hit_tokens": int(cache_hit_tokens or 0),
            "http_version": str(http_version or ""),
            "route": str(route or ""),
            "hedged": bool(hedged),
            "hedge_won": bool(hedge_won),
            "adopted": bool(adopted),
            "error": str(error or ""),
        }
        if validate_ms is not None:
            fields["validate_ms"] = _round1(validate_ms)
        if client_truncated:
            fields["client_truncated"] = True
        if actual_model:
            fields["actual_model"] = str(actual_model)
        if predicted_route:
            fields["predicted_route"] = str(predicted_route)
        if finish_reason:
            fields["finish_reason"] = str(finish_reason)
        if complete is not None:
            fields["complete"] = bool(complete)
        if logical_id:
            fields["logical_id"] = str(logical_id)
        if attempt_id:
            fields["attempt_id"] = str(attempt_id)
        if accepted is not None:
            fields["accepted"] = bool(accepted)
        if reject_reason:
            fields["reject_reason"] = str(reject_reason)
            layer = str(reject_layer or _classify_reject_layer(reject_reason))
            if layer:
                fields["reject_layer"] = layer
        elif reject_layer:
            fields["reject_layer"] = str(reject_layer)
        if rejected_candidate_raw:
            fields["rejected_candidate_raw"] = str(rejected_candidate_raw)
        if repaired_candidate:
            fields["repaired_candidate"] = str(repaired_candidate)
        if first_partial_mono is not None:
            fields["first_partial_mono"] = round(float(first_partial_mono), 6)
        if row_wait_ms is not None:
            fields["row_wait_ms"] = _round1(row_wait_ms)
        self._call(self._on_audit, "mt", fields)

    # ------------------------------------------------------------------ 统一终译校验封装

    def _validate_final(
        self,
        state: FastRowState,
        text: str,
        raw_tail: str,
        hints,
        *,
        res: StreamResult | None = None,
        stream_complete: bool | None = None,
        finish_reason: str | None = None,
    ) -> FinalValidationResult:
        if stream_complete is None:
            stream_complete = False if res is None else _result_is_complete(res)
        if finish_reason is None:
            finish_reason = "" if res is None else str(getattr(res, "finish_reason", "") or "")
        return validate_final_candidate(
            state,
            text,
            raw_tail,
            hints,
            target_lang=self._target_lang,
            stream_complete=bool(stream_complete),
            finish_reason=finish_reason,
        )

    # ------------------------------------------------------------------ 流式请求（含对冲与共享截止时间）

    def _default_route(self, has_prefix: bool) -> str:
        """流式阶段的默认路由名：百炼客户端不得冒充 DeepSeek 的 beta_prefix/chat。"""
        route_fn = getattr(self._client, "default_route", None)
        if callable(route_fn):
            try:
                route = route_fn(bool(has_prefix))
                if route:
                    return str(route)
            except Exception:
                pass
        if type(self._client).__name__ == "AsyncDashScopeClient":
            return "qwen_flash_prefix" if has_prefix else "qwen_mt_flash"
        return "beta_prefix" if has_prefix else "chat"

    def _remaining_budget(self, deadline_mono: float | None, fallback: float | None = None) -> float | None:
        if deadline_mono is None:
            return fallback
        rem = deadline_mono - self._clock()
        if fallback is not None:
            return min(rem, fallback)
        return rem

    async def _call_model(
        self,
        *,
        source_text: str,
        committed_target: str,
        hints,
        tags,
        relay,
        hedge: bool,
        state: FastRowState | None = None,
        hedged_flag: dict | None = None,
        is_final: bool = False,
        timeout_s: float | None = None,
        deadline_mono: float | None = None,
        logical_id: str = "",
        parent_id: str = "",
        row_id: int = 0,
        seg_id: int = 0,
        rev: int = 0,
        gen: int = 0,
        history: tuple[tuple[str, str], ...] | None = None,
    ) -> tuple[StreamResult, bool]:
        """Send one stream_translate request under shared absolute deadline, optionally racing a hedge copy."""
        loop = asyncio.get_running_loop()
        winner: asyncio.Future = loop.create_future()

        def make_cb(slot: int):
            def cb(cumulative: str) -> None:
                if winner.done():
                    try:
                        if winner.result() != slot:
                            return
                    except Exception:
                        return
                try:
                    valid = bool(relay(slot, cumulative))
                except Exception:
                    valid = False
                if valid and not winner.done():
                    try:
                        winner.set_result(slot)
                    except Exception:
                        pass

            return cb

        async def safe_run(slot: int) -> StreamResult:
            rem = self._remaining_budget(deadline_mono, timeout_s)
            if rem is not None and rem <= 0.0:
                return StreamResult(error="deadline_exceeded")
            attempt_id = self._next_attempt_id(logical_id or f"r{self._run_no}-row{row_id}")
            ctx_var = getattr(_deepseek_async_mod, "MT_REQUEST_CTX", None)
            ctx_token = None
            if ctx_var is not None:
                perf_deadline = (time.perf_counter() + rem) if rem is not None else None
                req_ctx = {
                    "run": self._run_no,
                    "row": row_id,
                    "seg": seg_id,
                    "rev": rev,
                    "generation": gen,
                    "logical_id": logical_id,
                    "parent_id": parent_id,
                    "attempt_id": attempt_id,
                    "deadline_mono": perf_deadline,
                    "slot": slot,
                }
                try:
                    ctx_token = ctx_var.set(req_ctx)
                except Exception:
                    ctx_token = None
            try:
                kwargs = dict(
                    source_text=source_text,
                    committed_target=committed_target,
                    terms=hints,
                    target_lang=self._target_lang,
                    source_lang=self._source_lang,
                    tags=tags,
                    on_delta=make_cb(slot),
                )
                if history is not None and self._client_accepts_history:
                    kwargs["history"] = history
                if rem is not None:
                    kwargs["timeout_s"] = rem
                coro = self._client.stream_translate(**kwargs)
                if rem is not None:
                    res = await asyncio.wait_for(coro, timeout=max(0.001, rem))
                else:
                    res = await coro
                if res is not None and hasattr(res, "attempt_id") and not getattr(res, "attempt_id", ""):
                    try:
                        res.attempt_id = attempt_id
                    except Exception:
                        pass
                return res
            except asyncio.TimeoutError:
                return StreamResult(error="deadline_exceeded")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                return StreamResult(error=f"{type(exc).__name__}: {exc}")
            finally:
                if ctx_var is not None and ctx_token is not None:
                    try:
                        ctx_var.reset(ctx_token)
                    except Exception:
                        pass

        async def result_of(task: asyncio.Task) -> StreamResult:
            if task.cancelled():
                return StreamResult(error="cancelled")
            try:
                if task.done():
                    return task.result()
                rem = self._remaining_budget(deadline_mono)
                if rem is not None:
                    if rem <= 0.0:
                        self._cancel_task_once(task, track_cleanup=True)
                        return StreamResult(error="deadline_exceeded")
                    return await asyncio.wait_for(asyncio.shield(task), timeout=max(0.001, rem))
                return await task
            except asyncio.TimeoutError:
                self._cancel_task_once(task, track_cleanup=True)
                return StreamResult(error="deadline_exceeded")
            except asyncio.CancelledError:
                if task.cancelled():
                    cur = asyncio.current_task()
                    if cur is None or cur.cancelling() == 0:
                        return StreamResult(error="cancelled")
                raise
            except Exception as exc:
                return StreamResult(error=f"{type(exc).__name__}: {exc}")

        if not hedge:
            return await safe_run(1), False

        rem0 = self._remaining_budget(deadline_mono)
        if rem0 is not None and rem0 <= 0.0:
            return StreamResult(error="deadline_exceeded"), False

        t1 = asyncio.create_task(safe_run(1), name=f"mt-req1-row{row_id}")
        delay = self._hedge_delay()
        if rem0 is not None:
            delay = min(delay, max(0.0, rem0 * 0.5))
        timer = asyncio.create_task(asyncio.sleep(max(0.0, delay)), name=f"mt-hedge-timer-row{row_id}")
        t2: asyncio.Task | None = None
        try:
            wait_cap = self._remaining_budget(deadline_mono)
            await asyncio.wait(
                {t1, timer, winner},
                timeout=max(0.0, wait_cap) if wait_cap is not None else None,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not timer.done():
                timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)

            rem_after = self._remaining_budget(deadline_mono)
            if rem_after is not None and rem_after <= 0.0 and not t1.done():
                self._cancel_task_once(t1, track_cleanup=True)
                return StreamResult(error="deadline_exceeded"), False

            if t1.done() or winner.done():
                return await result_of(t1), False

            hedged_already = state is not None and (
                state.hedged_final_once if is_final else state.hedged_once
            )
            if hedged_already or (rem_after is not None and rem_after < self._MIN_ATTEMPT_BUDGET_S):
                return await result_of(t1), False

            if hedged_flag is not None:
                hedged_flag["used"] = True
            if state is not None:
                if is_final:
                    state.hedged_final_once = True
                else:
                    state.hedged_once = True

            t2 = asyncio.create_task(safe_run(2), name=f"mt-req2-row{row_id}")
            while not winner.done():
                if t1.done() and t2.done():
                    break
                rem_loop = self._remaining_budget(deadline_mono)
                if rem_loop is not None and rem_loop <= 0.0:
                    self._cancel_task_once(t1, track_cleanup=True)
                    self._cancel_task_once(t2, track_cleanup=True)
                    return StreamResult(error="deadline_exceeded"), True
                pending = {winner}
                if not t1.done():
                    pending.add(t1)
                if not t2.done():
                    pending.add(t2)
                await asyncio.wait(
                    pending,
                    timeout=max(0.0, rem_loop) if rem_loop is not None else None,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            if winner.done():
                try:
                    slot = winner.result()
                except Exception:
                    slot = 1
                if hedged_flag is not None:
                    hedged_flag["winner_slot"] = slot
                    if slot == 2:
                        hedged_flag["won"] = True
                win_t = t1 if slot == 1 else t2
                lose_t = t2 if slot == 1 else t1
                # 败方单次取消并异步登记清理（在 drain/close 汇合），不阻塞合格获胜者
                self._cancel_task_once(lose_t, track_cleanup=True)
                return await result_of(win_t), True

            r1 = await result_of(t1)
            r2 = await result_of(t2)
            if _result_is_complete(r1):
                if hedged_flag is not None:
                    hedged_flag["winner_slot"] = 1
                return r1, True
            if _result_is_complete(r2):
                if hedged_flag is not None:
                    hedged_flag["winner_slot"] = 2
                    hedged_flag["won"] = True
                return r2, True
            if r1.error and not r2.error and hedged_flag is not None:
                hedged_flag["winner_slot"] = 2
                hedged_flag["won"] = True
            return (r1 if not r1.error else r2), True
        except asyncio.CancelledError:
            if not timer.done():
                timer.cancel()
            await asyncio.gather(timer, return_exceptions=True)
            self._cancel_task_once(t1, track_cleanup=True)
            if t2 is not None:
                self._cancel_task_once(t2, track_cleanup=True)
            raise

    # ------------------------------------------------------------------ L0 本地极速草稿

    async def _run_l0(self, state: FastRowState, source_text: str, t_recv: float) -> None:
        """WP-7 / R7 本地 L0 极速增压：只铺灰字草稿，云端首字到达即被取消接管，附完整阶段埋点。

        严禁写 ``state.committed_target`` / ``state.live_tail_target`` /
        ``state.prev_tail_hypothesis`` / ``self._completed_tail`` /
        ``state.max_cloud_draft_text`` / ``client.history``。
        """
        row_id = state.row_id
        t_start = self._clock()
        self._note_row_stage(row_id, "t_l0_req", t_start)
        painted = {"text": "", "blocked": "", "late": False}

        def on_delta(cumulative: str) -> None:
            if (
                self._closed
                or state.sealed
                or state.final_received
                or state.committed_target
                or state.cloud_first_painted
                or (state.first_painted and not state.l0_active)
            ):
                if state.cloud_first_painted and not painted["text"]:
                    painted["late"] = True
                return
            clean = sanitize_stream_tail("", cumulative, self._target_lang)
            if not clean:
                return
            # 草稿可见前防编造：禁止 L0 展示无源数字、无源实体、无源否定或未完句脑补
            fact_err = check_factual_integrity(source_text, clean, is_final=False)
            if fact_err:
                painted["blocked"] = fact_err
                return
            t_valid = self._clock()
            self._note_row_stage(row_id, "t_l0_first_valid", t_valid)
            state.l0_active = True
            state.first_painted = True
            painted["text"] = clean
            with self._delivery_lock:
                stage_snap = dict(self._l0_row_ts.get(row_id, {}))
            stage_snap["t_l0_publish"] = t_valid
            self._publish_row(
                state,
                text=clean,
                draft=True,
                urgent=True,
                source_text=source_text,
                final=False,
                route="local_l0",
                reason="local_l0",
                committed_len=0,
                wait_ms=(t_start - t_recv) * 1000.0,
                call_ms=(t_valid - t_start) * 1000.0,
                stage_ts=stage_snap,
            )
            self._note_row_stage(row_id, "t_l0_publish", t_valid)

        try:
            res = await self._l0_client.stream_draft(
                source_text=source_text,
                target_lang=self._target_lang,
                on_delta=on_delta,
            )
            slot_wait_ms = getattr(res, "slot_wait_ms", None) if res is not None else None
            if slot_wait_ms is not None:
                self._note_row_stage(row_id, "l0_slot_wait_ms", float(slot_wait_ms))
            if (
                res is not None
                and not getattr(res, "error", "")
                and getattr(res, "text", "")
                and not painted["text"]
            ):
                on_delta(res.text)
            if painted["text"]:
                self._note_l0_reason(row_id, "published_first")
            elif painted["blocked"]:
                self._note_l0_reason(row_id, "blocked_by_fact_guard", fact_reason=painted["blocked"])
            elif painted["late"] or state.cloud_first_painted:
                self._note_l0_reason(row_id, "slower_than_cloud")
            elif res is not None and getattr(res, "error", ""):
                err = str(res.error)
                if err in ("busy", "superseded", "not_ready"):
                    self._note_l0_reason(row_id, err)
                else:
                    self._note_l0_reason(row_id, "error", detail=err)
        except asyncio.CancelledError:
            if not painted["text"]:
                if state.cloud_first_painted:
                    self._note_l0_reason(row_id, "slower_than_cloud")
                else:
                    self._note_l0_reason(row_id, "preempted_or_cancelled")
            raise
        except Exception as exc:
            self._note_l0_reason(row_id, "error", detail=f"{type(exc).__name__}: {exc}")
            return

    def _maybe_trigger_l0_recovery(self) -> bool:
        """D5：L0 未就绪时非阻塞调用 maybe_recover() 触发 C 的半开恢复探测。"""
        if self._l0_client is None or self._closed:
            return False
        if bool(getattr(self._l0_client, "ready", False)):
            return True
        recover_fn = getattr(self._l0_client, "maybe_recover", None)
        if callable(recover_fn):
            try:
                ret = recover_fn()
                if asyncio.iscoroutine(ret):
                    task = asyncio.create_task(ret, name="mt-l0-recover")
                    self._register_bg_task(task)
            except Exception:
                pass
        return bool(getattr(self._l0_client, "ready", False))

    # ------------------------------------------------------------------ Interim

    def _on_interim_async(
        self,
        row_id: int,
        seg_id: int,
        raw_text: str,
        rev: int,
        vid: int,
        t_recv: float,
        first_partial_mono: float | None = None,
        history_pairs: tuple[tuple[str, str], ...] | None = None,
    ) -> None:
        if self._closed or self._draining:
            return
        state = self._rows.get(row_id)
        if state is None:
            fp_mono = first_partial_mono if first_partial_mono is not None else t_recv
            state = FastRowState(
                row_id=row_id,
                seg_id=seg_id,
                onset_at=fp_mono,
                first_partial_mono=fp_mono,
            )
            self._rows[row_id] = state
            self._prune_sealed_rows()
        else:
            if state.first_partial_mono is None:
                state.first_partial_mono = (
                    first_partial_mono if first_partial_mono is not None else t_recv
                )
        if state.sealed:
            return
        if rev > 0 and state.latest_rev > 0 and rev < state.latest_rev:
            return
        if raw_text == state.latest_raw_source:
            return

        old_src = state.latest_raw_source
        state.seg_id = seg_id
        state.latest_raw_source = raw_text
        state.latest_rev = max(state.latest_rev, rev)
        state.latest_vid = vid

        # 说话人改口/识别改数统一走普通原文修订或无归属预览撤销，绝不跳过前缀锁原位改写旧译文数字。
        if old_src and delta(old_src, raw_text) is None:
            revoked = self._check_and_revoke_unowned_prefix(
                state, raw_text, rev, reason="unowned_draft_prefix_revoked"
            )
            if not revoked:
                self._cancel_specs(row_id)
                self._active_gen[row_id] = self._active_gen.get(row_id, 0) + 1
                self._invalidate_row_drafts(state)
        elif state.committed_source:
            self._check_and_revoke_unowned_prefix(
                state, raw_text, rev, reason="unowned_draft_prefix_revoked"
            )

        self._note_row_stage(row_id, "t_first_packet", t_recv)
        # WP-7 / D5 / R7 本地 L0 极速增压：单槽、最新有效行优先、按版本取消过时任务，云端独立派发。
        if (
            self._l0_client is not None
            and not state.first_painted
            and not state.committed_target
            and not state.final_received
            and row_id not in self._l0_tasks
            and len(raw_text) <= 80
        ):
            if should_dispatch_l0(raw_text):
                self._note_row_stage(row_id, "t_first_admitted", t_recv)
                if self._maybe_trigger_l0_recovery():
                    self._note_row_stage(row_id, "t_l0_ready", self._clock())
                    # 单槽最新有效行优先：取消更早行号的在途 L0 任务
                    for old_rid in list(self._l0_tasks.keys()):
                        if old_rid < row_id:
                            self._note_l0_reason(old_rid, "preempted_by_newer_row", by_row=row_id)
                            self._cancel_l0(old_rid)
                    l0_task = asyncio.create_task(
                        self._run_l0(state, raw_text, t_recv),
                        name=f"mt-l0-row{row_id}",
                    )
                    self._l0_tasks[row_id] = l0_task
                    l0_task.add_done_callback(
                        lambda t, rid=row_id: self._on_l0_done(rid, t)
                    )
                else:
                    self._note_l0_reason(row_id, "not_started_not_ready")
            else:
                self._note_l0_reason(row_id, "not_started_below_threshold")

        plan = should_dispatch(state, raw_text, t_recv, is_final=False)
        if plan is None:
            return

        commit_entry = self._commit_tasks.get(row_id)
        if commit_entry is not None and not commit_entry[1].done():
            return

        new_src_sig = delta(state.committed_source, raw_text)
        if new_src_sig is None:
            new_src_sig = unspoken_tail(state.committed_source, raw_text) or raw_text
        spec_hints = self._prepare_terms(raw_text)
        spec_tags = ("NEG",) if source_negative(new_src_sig) else ()
        spec_req_sig = self._build_request_sig(
            row_id,
            plan.committed_target,
            spec_hints,
            spec_tags,
            history_sig=history_pairs,
        )

        # 合并同行同输入的在途预译；输入已变时立即取消确已无用的旧预译（保留已被终译领养的任务）。
        lst = self._spec_tasks.get(row_id)
        if lst:
            alive = [(g, s, c, t) for (g, s, c, t) in lst if not t.done()]
            for _g, s_src, s_comm, s_task in alive:
                if s_task in self._revoked_tasks:
                    continue
                s_meta = self._spec_meta.get(s_task) or {}
                s_sig = s_meta.get("request_sig")
                if (
                    (s_src == raw_text or punct_equivalent(s_src, raw_text))
                    and s_comm == plan.committed_target
                    and (not s_sig or s_sig == spec_req_sig)
                ):
                    self._spec_tasks[row_id] = alive
                    return
            keep_adopted: list[tuple[int, str, str, asyncio.Task]] = []
            for entry in alive:
                _g, _s, _c, old_task = entry
                if old_task in self._adopted_specs:
                    keep_adopted.append(entry)
                else:
                    self._cancel_task_once(old_task, track_cleanup=True)
            if keep_adopted:
                self._spec_tasks[row_id] = keep_adopted
            else:
                self._spec_tasks.pop(row_id, None)

        self._gen += 1
        gen = self._gen
        state.last_dispatch_at = t_recv
        state.last_dispatched_source = raw_text

        hedge = (
            bool(self._hedge_enabled)
            and not state.hedged_once
            and not state.cloud_first_painted
        )

        # D1 共享截止时间：草稿阶段受 stage_budget_s 约束；首云前同时受行首时钟约束。
        deadline_mono = t_recv + self._stage_budget_s
        if (
            not state.cloud_first_painted
            and state.first_partial_mono is not None
            and state.first_partial_mono <= t_recv
            and (t_recv - state.first_partial_mono) < (self._stage_budget_s - self._MIN_ATTEMPT_BUDGET_S)
        ):
            deadline_mono = min(deadline_mono, state.first_partial_mono + self._stage_budget_s)

        logical_id = self._next_logical_id("spec", row_id, state.latest_rev)
        task = asyncio.create_task(
            self._run_spec(
                state,
                gen,
                plan,
                raw_text,
                t_recv,
                hedge,
                src_rev=state.latest_rev,
                deadline_mono=deadline_mono,
                logical_id=logical_id,
                request_sig=spec_req_sig,
                precomputed_hints=spec_hints,
                precomputed_tags=spec_tags,
                history=history_pairs,
            ),
            name=f"mt-spec-row{row_id}-g{gen}",
        )
        with self._count_lock:
            self._pending_spec += 1
            self._idle.clear()
        self._spec_tasks.setdefault(row_id, []).append(
            (gen, raw_text, plan.committed_target, task)
        )
        self._spec_meta[task] = {
            "gen": gen,
            "src_rev": state.latest_rev,
            "source_text": raw_text,
            "committed_target": plan.committed_target,
            "logical_id": logical_id,
            "request_sig": spec_req_sig,
        }
        task.add_done_callback(
            lambda t, rid=row_id: self._on_spec_done(rid, t)
        )

    async def _run_spec(
        self,
        state: FastRowState,
        gen: int,
        plan,
        source_text: str,
        t_recv: float,
        hedge: bool,
        *,
        src_rev: int = 0,
        deadline_mono: float | None = None,
        logical_id: str = "",
        request_sig: tuple = (),
        precomputed_hints=None,
        precomputed_tags=None,
        history: tuple[tuple[str, str], ...] | None = None,
    ) -> tuple[StreamResult, bool] | None:
        row_id = state.row_id
        cur_task = asyncio.current_task()
        hedged_flag = {"used": False, "won": False}
        t_task_start = self._clock()
        t_send = t_task_start
        t_done = t_task_start
        predicted_route = self._default_route(bool(plan.committed_target))
        route = predicted_route
        try:
            new_src = delta(state.committed_source, source_text)
            if new_src is None:
                new_src = unspoken_tail(state.committed_source, source_text) or source_text
            hints = list(precomputed_hints) if precomputed_hints is not None else self._prepare_terms(source_text)
            tags = tuple(precomputed_tags) if precomputed_tags is not None else (("NEG",) if source_negative(new_src) else ())
            eff_req_sig = request_sig or self._build_request_sig(row_id, plan.committed_target, hints, tags)

            first = {"ok": False, "t": None}
            last_pub = [self._last_publish_at.get(row_id, float("-inf"))]
            req_max_len = [0]

            def relay(slot: int, cumulative: str) -> bool:
                if self._closed or (cur_task is not None and cur_task in self._revoked_tasks):
                    return False
                adopted = cur_task is not None and cur_task in self._adopted_specs
                if not adopted and gen < self._active_gen.get(row_id, 0):
                    return False
                if state.sealed:
                    return False
                if state.final_received and not adopted:
                    return False
                if state.committed_target != plan.committed_target:
                    return False
                visible = sanitize_stream_tail(
                    plan.committed_target, cumulative, self._target_lang
                )
                if not visible:
                    return False
                text = join(state.committed_target, visible)
                if not first["ok"]:
                    first["ok"] = True
                    first["t"] = self._clock()
                    l0_task = self._l0_tasks.pop(row_id, None)
                    if l0_task is not None and not l0_task.done():
                        self._cancel_task_once(l0_task, track_cleanup=True)
                    if not adopted:
                        if gen > self._active_gen.get(row_id, 0):
                            self._active_gen[row_id] = gen
                        self._cancel_older_specs(row_id, gen)
                # 防抖仅压住“同一请求内回缩”或“同源继续变长时新流的前缀闪缩”，
                # 绝不压住更短的新原文、被改写的新版译文或完整终译。
                if len(text) <= req_max_len[0]:
                    return True
                shown = self._last_published_text.get(row_id, "")
                shown_src = self._last_published_source.get(row_id, "")
                if (
                    shown
                    and shown_src
                    and delta(shown_src, source_text) is not None
                    and len(text) <= len(shown)
                ):
                    return True
                req_max_len[0] = len(text)
                urgent = (not state.cloud_first_painted) or state.l0_active
                if state.l0_active:
                    state.l0_active = False
                state.cloud_first_painted = True
                state.first_painted = True
                now = self._clock()
                if urgent or (now - last_pub[0] >= 0.04):
                    self._publish_row(
                        state,
                        text=text,
                        draft=True,
                        urgent=urgent,
                        source_text=source_text,
                        final=False,
                        hedged=bool(hedged_flag["used"]),
                        route=route,
                        reason="final_stream" if adopted else "speculative",
                        committed_len=len(state.committed_target),
                        rev=src_rev,
                        generation=0,
                        logical_id=logical_id,
                    )
                    last_pub[0] = now
                    self._last_publish_at[row_id] = now
                if not adopted:
                    state.live_tail_target = visible
                    state.live_tail_source = source_text
                    state.live_tail_committed = state.committed_target
                return True

            t_send = self._clock()
            res, used_hedge = await self._call_model(
                source_text=source_text,
                committed_target=plan.committed_target,
                hints=hints,
                tags=tags,
                relay=relay,
                hedge=hedge,
                state=state,
                hedged_flag=hedged_flag,
                deadline_mono=deadline_mono,
                logical_id=logical_id,
                row_id=row_id,
                seg_id=state.seg_id,
                rev=src_rev,
                gen=gen,
                history=history,
            )
            t_done = self._clock()
            if res.ttft_ms is not None:
                self._ttft_window.append(res.ttft_ms)
            route = res.route or predicted_route
            actual_model = str(getattr(res, "actual_model", "") or "")
            finish_reason = str(getattr(res, "finish_reason", "") or "")
            complete = _result_is_complete(res)
            attempt_id = str(getattr(res, "attempt_id", "") or "")
            wait_ms = (t_send - t_recv) * 1000.0
            call_ms = (t_done - t_send) * 1000.0
            total_ms = (t_done - t_recv) * 1000.0

            if cur_task is not None and cur_task in self._adopted_specs:
                return res, used_hedge
            if self._closed or (cur_task is not None and cur_task in self._revoked_tasks):
                return None

            if res.error or not complete:
                # 流失败/截断/不完整：立即清除可复用资格，保留仍匹配的界面预览但绝不转正提交。
                self._drop_completed_tail(row_id)
                err_msg = res.error or f"incomplete_stream:{finish_reason or 'truncated'}"
                self._audit_mt(
                    row_id=row_id,
                    seg_id=state.seg_id,
                    rev=src_rev,
                    draft=True,
                    source_text=source_text,
                    out_text="",
                    ok=False,
                    wait_ms=wait_ms,
                    call_ms=call_ms,
                    total_ms=total_ms,
                    dispatch_ms=wait_ms,
                    ttft_ms=res.ttft_ms,
                    decode_ms=res.decode_ms,
                    prompt_tokens=res.prompt_tokens,
                    cache_hit_tokens=res.cache_hit_tokens,
                    http_version=res.http_version,
                    route=route,
                    predicted_route=predicted_route,
                    actual_model=actual_model,
                    finish_reason=finish_reason,
                    complete=complete,
                    logical_id=logical_id,
                    attempt_id=attempt_id,
                    hedged=used_hedge,
                    hedge_won=bool(hedged_flag.get("won")),
                    client_truncated=bool(getattr(res, "client_truncated", False)),
                    error=err_msg,
                    first_partial_mono=state.first_partial_mono,
                )
                return None

            visible_end = sanitize_stream_tail(
                plan.committed_target,
                res.text,
                self._target_lang,
                is_stream_end=True,
            )
            if (
                gen < self._active_gen.get(row_id, 0)
                or state.sealed
                or state.final_received
                or state.committed_target != plan.committed_target
            ):
                self._audit_mt(
                    row_id=row_id,
                    seg_id=state.seg_id,
                    rev=src_rev,
                    draft=True,
                    source_text=source_text,
                    out_text=join(state.committed_target, visible_end),
                    ok=True,
                    wait_ms=wait_ms,
                    call_ms=call_ms,
                    total_ms=total_ms,
                    dispatch_ms=wait_ms,
                    ttft_ms=res.ttft_ms,
                    decode_ms=res.decode_ms,
                    prompt_tokens=res.prompt_tokens,
                    cache_hit_tokens=res.cache_hit_tokens,
                    http_version=res.http_version,
                    route=route,
                    predicted_route=predicted_route,
                    actual_model=actual_model,
                    finish_reason=finish_reason,
                    complete=complete,
                    logical_id=logical_id,
                    attempt_id=attempt_id,
                    hedged=used_hedge,
                    first_partial_mono=state.first_partial_mono,
                )
                return res, used_hedge

            if visible_end and gen > self._active_gen.get(row_id, 0):
                self._active_gen[row_id] = gen
                self._cancel_older_specs(row_id, gen)

            outcome = try_commit_prefix(
                state, source_text, visible_end, hints, is_final=False
            )
            if state.committed_target:
                self._record_prefix_provenance(
                    state,
                    full_source=source_text,
                    rev=src_rev,
                    generation=gen,
                )
                if complete and (state.committed_source == source_text or punct_equivalent(state.committed_source, source_text)):
                    state.committed_complete = True
                    state.committed_finish_reason = finish_reason
                    state.committed_request_sig = eff_req_sig
                else:
                    state.committed_complete = False
                    state.committed_finish_reason = ""
                    state.committed_request_sig = ()
            draft_rev_override, draft_cap_rev = self._resolve_revision_auth(
                row_id, src_rev, gen
            )
            draft_row_gen = self._row_revision_gen(draft_cap_rev)
            if outcome.should_publish:
                if state.l0_active:
                    state.l0_active = False
                text = join(state.committed_target, state.live_tail_target)
                state.cloud_first_painted = True
                state.first_painted = True
                if state.live_tail_target:
                    state.live_tail_source = source_text
                    self._store_completed_tail(
                        row_id,
                        gen,
                        source_text,
                        state.committed_target,
                        state.live_tail_target,
                        src_rev=src_rev,
                        complete=complete,
                        route=route,
                        finish_reason=finish_reason,
                        request_sig=eff_req_sig,
                    )
                else:
                    self._drop_completed_tail(row_id, gen)
                self._publish_row(
                    state,
                    text=text,
                    draft=True,
                    urgent=True,
                    source_text=source_text,
                    final=False,
                    hedged=used_hedge,
                    route=route,
                    reason=outcome.reason,
                    committed_len=len(state.committed_target),
                    dispatch_ms=wait_ms,
                    ttft_ms=res.ttft_ms,
                    decode_ms=res.decode_ms,
                    prompt_tokens=res.prompt_tokens,
                    cache_hit_tokens=res.cache_hit_tokens,
                    http_version=res.http_version,
                    wait_ms=(t_task_start - t_recv) * 1000.0,
                    call_ms=call_ms,
                    rev=src_rev,
                    generation=draft_row_gen,
                    logical_id=logical_id,
                    attempt_id=attempt_id,
                    draft_complete=complete,
                    revision_override=draft_rev_override,
                    caption_revision=draft_cap_rev,
                )
                self._last_publish_at[row_id] = self._clock()
            elif visible_end:
                state.live_tail_target = visible_end
                state.live_tail_source = source_text
                state.live_tail_committed = state.committed_target
                self._store_completed_tail(
                    row_id,
                    gen,
                    source_text,
                    state.committed_target,
                    visible_end,
                    src_rev=src_rev,
                    complete=complete,
                    route=route,
                    finish_reason=finish_reason,
                    request_sig=eff_req_sig,
                )
                final_display = join(state.committed_target, visible_end).strip()
                was_l0 = state.l0_active
                if was_l0:
                    state.l0_active = False
                if final_display and (
                    was_l0 or final_display != self._last_published_text.get(row_id, "")
                ):
                    urgent = (not state.cloud_first_painted) or was_l0
                    state.cloud_first_painted = True
                    state.first_painted = True
                    self._publish_row(
                        state,
                        text=final_display,
                        draft=True,
                        urgent=urgent,
                        source_text=source_text,
                        final=False,
                        hedged=used_hedge,
                        route=route,
                        reason="speculative",
                        committed_len=len(state.committed_target),
                        dispatch_ms=wait_ms,
                        ttft_ms=res.ttft_ms,
                        decode_ms=res.decode_ms,
                        prompt_tokens=res.prompt_tokens,
                        cache_hit_tokens=res.cache_hit_tokens,
                        http_version=res.http_version,
                        wait_ms=(t_task_start - t_recv) * 1000.0,
                        call_ms=call_ms,
                        rev=src_rev,
                        generation=draft_row_gen,
                        logical_id=logical_id,
                        attempt_id=attempt_id,
                        draft_complete=complete,
                        revision_override=draft_rev_override,
                        caption_revision=draft_cap_rev,
                    )
                    self._last_publish_at[row_id] = self._clock()
            self._audit_mt(
                row_id=row_id,
                seg_id=state.seg_id,
                rev=src_rev,
                draft=True,
                source_text=source_text,
                out_text=join(state.committed_target, state.live_tail_target),
                ok=True,
                wait_ms=wait_ms,
                call_ms=call_ms,
                total_ms=total_ms,
                dispatch_ms=wait_ms,
                ttft_ms=res.ttft_ms,
                decode_ms=res.decode_ms,
                prompt_tokens=res.prompt_tokens,
                cache_hit_tokens=res.cache_hit_tokens,
                http_version=res.http_version,
                route=route,
                predicted_route=predicted_route,
                actual_model=actual_model,
                finish_reason=finish_reason,
                complete=complete,
                logical_id=logical_id,
                attempt_id=attempt_id,
                hedged=used_hedge,
                hedge_won=bool(hedged_flag.get("won")),
                client_truncated=bool(getattr(res, "client_truncated", False)),
                first_partial_mono=state.first_partial_mono,
            )
            return res, used_hedge
        except asyncio.CancelledError:
            return None
        except Exception:
            try:
                self._audit_mt(
                    row_id=row_id,
                    seg_id=state.seg_id,
                    rev=src_rev,
                    draft=True,
                    source_text=source_text,
                    out_text="",
                    ok=False,
                    wait_ms=(t_send - t_recv) * 1000.0,
                    call_ms=(t_done - t_send) * 1000.0,
                    total_ms=(t_done - t_recv) * 1000.0,
                    dispatch_ms=(t_send - t_recv) * 1000.0,
                    route=route,
                    predicted_route=predicted_route,
                    logical_id=logical_id,
                    hedged=bool(hedged_flag["used"]),
                    first_partial_mono=state.first_partial_mono,
                )
            except Exception:
                pass
            return None

    # ------------------------------------------------------------------ Final

    def _on_final_async(
        self,
        row_id: int,
        seg_id: int,
        text: str,
        rev: int,
        context_snap,
        t_recv: float,
        first_partial_mono: float | None = None,
        caption_revision: dict | None = None,
    ) -> None:
        if self._closed:
            self._release_final()
            return
        state = self._rows.get(row_id)
        if state is None:
            # 无 partial 行按首个有效 final 起计（或使用调用方传入的 first_partial_mono）
            onset = first_partial_mono if first_partial_mono is not None else t_recv
            state = FastRowState(
                row_id=row_id,
                seg_id=seg_id,
                onset_at=onset,
                first_partial_mono=first_partial_mono,
                first_final_mono=t_recv,
                final_rev_mono=t_recv,
            )
            self._rows[row_id] = state
            self._prune_sealed_rows()
        else:
            if first_partial_mono is not None and state.first_partial_mono is None:
                state.first_partial_mono = first_partial_mono
            if state.first_final_mono is None:
                state.first_final_mono = t_recv

        # 迟到旧版 rev 拒收：绝不覆盖、绝不封口、绝不写入历史
        prev_final_rev = self._final_rev.get(row_id, 0)
        if prev_final_rev > 0 and rev < prev_final_rev:
            self._call(
                self._on_audit,
                "mt_stale_rev",
                {
                    "run": self._run_no,
                    "row": row_id,
                    "rev": rev,
                    "current_rev": prev_final_rev,
                    "reason": "late_revision",
                },
            )
            self._release_final()
            return

        # 定稿到达：无条件取消本地 L0 草稿并解除灰字占位状态。
        self._cancel_l0(row_id)
        state.l0_active = False

        if state.sealed and state.committed_source == text and state.final_received:
            self._call(
                self._on_audit,
                "mt_dup",
                {"run": self._run_no, "row": row_id, "rev": rev, "reason": "duplicate_final"},
            )
            self._release_final()
            return

        prev_commit = self._commit_tasks.get(row_id)
        if prev_commit is not None:
            old_rev, old_task = prev_commit
            if not old_task.done():
                self._cancel_task_once(old_task, track_cleanup=True)
                self._call(
                    self._on_audit,
                    "mt_superseded",
                    {"run": self._run_no, "row": row_id, "rev": old_rev, "by_rev": rev},
                )
            self._commit_tasks.pop(row_id, None)

        # 仅真实源文发生实质修订时开新版本计时；重复/纯标点 final 保留原计时起点。
        prev_final_src = self._final_src.get(row_id, "")
        if state.final_rev_mono is None or (
            prev_final_src and prev_final_src != text and not punct_equivalent(prev_final_src, text)
        ):
            state.final_rev_mono = t_recv
        self._final_rev[row_id] = max(prev_final_rev, rev)
        self._final_src[row_id] = text

        old_raw_src = state.latest_raw_source
        if old_raw_src and delta(old_raw_src, text) is None and not punct_equivalent(old_raw_src, text):
            self._invalidate_row_drafts(state)

        cap_copy = dict(caption_revision) if isinstance(caption_revision, dict) else None
        if cap_copy is not None:
            cap_gen_hint = 0
            if cap_copy.get("generation") is not None:
                try:
                    cap_gen_hint = int(cap_copy["generation"])
                except (TypeError, ValueError):
                    cap_gen_hint = 0
            self._register_revision_auth(
                row_id,
                rev,
                cap_gen_hint,
                cap_copy,
                reason=str(cap_copy.get("reason") or "fact_revision"),
                allow_for_later_rev=False,
            )
            if int(cap_copy.get("keep_target_len", 0) or 0) == 0 and (
                state.committed_source or state.committed_target
            ):
                self._check_and_revoke_unowned_prefix(
                    state,
                    text,
                    rev,
                    force=True,
                    reason=str(cap_copy.get("reason") or "fact_revision"),
                )
        elif state.committed_source or state.committed_target:
            # 源文数字改口或删旧尾均走普通无归属前缀撤回，按真实来源重译完整片段，不再原位改数。
            if not self._is_committed_prefix_owned(state, text):
                self._check_and_revoke_unowned_prefix(
                    state,
                    text,
                    rev,
                    reason="unowned_prefix_revoked",
                )

        state.seg_id = seg_id
        state.final_received = True
        state.latest_raw_source = text
        state.latest_rev = max(state.latest_rev, rev)

        hints = self._prepare_terms(text)
        final_new_src = delta(state.committed_source, text)
        if final_new_src is None:
            final_new_src = unspoken_tail(state.committed_source, text) or text
        final_tags = ("NEG",) if source_negative(final_new_src) else ()
        final_history = self._extract_history_pairs(context_snap) if not isinstance(context_snap, tuple) else context_snap
        final_req_sig = self._build_request_sig(
            row_id,
            state.committed_target,
            hints,
            final_tags,
            history_sig=final_history,
        )

        # 仅当在途 spec_task 的“同一输入”（原文/原样定稿、归属、语向、术语、历史、已确认前缀、请求方式）
        # 完全匹配时才直接接管原任务，不取消重发；其他已无用的旧任务立即取消。
        reuse_spec: asyncio.Task | None = None
        reuse_src = ""
        spec_list = self._spec_tasks.get(row_id)
        if spec_list:
            remaining: list[tuple[int, str, str, asyncio.Task]] = []
            for entry in spec_list:
                s_gen, s_src, s_comm, s_task = entry
                s_meta = self._spec_meta.get(s_task) or {}
                s_sig = s_meta.get("request_sig")
                same_input = (
                    (s_src == text or punct_equivalent(s_src, text))
                    and s_comm == state.committed_target
                    and (not s_sig or s_sig == final_req_sig)
                )
                if (
                    reuse_spec is None
                    and not s_task.done()
                    and s_task not in self._revoked_tasks
                    and same_input
                ):
                    reuse_spec = s_task
                    reuse_src = s_src
                    self._adopted_specs.add(s_task)
                else:
                    remaining.append(entry)
            if remaining:
                self._spec_tasks[row_id] = remaining
            else:
                self._spec_tasks.pop(row_id, None)

        self._cancel_specs(row_id)
        self._gen += 1
        commit_gen = self._gen
        self._active_gen[row_id] = commit_gen
        self._commit_gen[row_id] = commit_gen
        logical_id = self._next_logical_id("final", row_id, rev)
        stage_start = state.final_rev_mono if state.final_rev_mono is not None else t_recv
        deadline_mono = stage_start + self._stage_budget_s
        self._register_delivery(row_id, rev, commit_gen, logical_id, t_recv, deadline_mono)
        use_rev_override, resolved_cap_rev = self._resolve_revision_auth(
            row_id, rev, commit_gen, cap_copy
        )
        pub_gen = self._row_revision_gen(resolved_cap_rev)

        plan = should_dispatch(state, text, t_recv, is_final=True)
        # 仅当已确认前缀来自真实完整成功且同一输入的请求时，才允许 zero_promote，绝不伪造 finish_reason="stop"。
        zero_promote_eligible = (
            plan.kind == "zero_promote"
            and bool(state.committed_complete)
            and (
                not state.committed_request_sig
                or state.committed_request_sig[:6] == final_req_sig[:6]
            )
        )
        if zero_promote_eligible:
            val = self._validate_final(
                state,
                text,
                "",
                hints,
                stream_complete=bool(state.committed_complete),
                finish_reason=state.committed_finish_reason,
            )
            if val.ok:
                if reuse_spec is not None and not reuse_spec.done():
                    self._adopted_specs.discard(reuse_spec)
                    self._cancel_task_once(reuse_spec, track_cleanup=True)
                try:
                    prev_committed_src = state.committed_source
                    cand_state = copy.deepcopy(state)
                    outcome = try_commit_prefix(cand_state, text, "", hints, is_final=True, validated=val)
                    if not outcome.sealed:
                        raise RuntimeError(outcome.reject_reason or "zero_promote_not_sealed")
                    pub = self._publish_row(
                        cand_state,
                        text=cand_state.committed_target,
                        draft=False,
                        urgent=True,
                        source_text=text,
                        final=True,
                        hedged=False,
                        route="zero_promote",
                        reason="zero_promote",
                        committed_len=len(cand_state.committed_target),
                        wait_ms=0.0,
                        call_ms=0.0,
                        rev=rev,
                        seg_id=seg_id,
                        accepted=True,
                        allow_history=True,
                        generation=pub_gen,
                        logical_id=logical_id,
                        revision_override=use_rev_override,
                        caption_revision=resolved_cap_rev,
                    )
                    engine_ok = bool(pub is not None and getattr(pub, "_engine_accepted", False))
                    cb_err = getattr(pub, "_cb_error", None) if pub is not None else None
                    t_done = self._clock()
                    if not engine_ok:
                        err_reason = f"publish_exception:{cb_err}" if cb_err else "rejected_by_engine"
                        self._settle_delivery(row_id, rev, commit_gen, "rejected_by_engine", err_reason)
                        self._audit_mt(
                            row_id=row_id,
                            seg_id=seg_id,
                            rev=rev,
                            draft=False,
                            source_text=text,
                            out_text="",
                            ok=False,
                            wait_ms=0.0,
                            call_ms=0.0,
                            total_ms=(t_done - t_recv) * 1000.0,
                            dispatch_ms=0.0,
                            route="zero_promote",
                            logical_id=logical_id,
                            error=err_reason,
                            accepted=False,
                            reject_reason=err_reason,
                            rejected_candidate_raw=cand_state.committed_target,
                            first_partial_mono=state.first_partial_mono,
                        )
                        if cb_err is not None and not self._is_generation_superseded(row_id, commit_gen):
                            self._emit_error(row_id, err_reason, rev=rev, generation=pub_gen)
                        return
                    state.__dict__.update(cand_state.__dict__)
                    self._record_prefix_provenance(
                        state, full_source=text, rev=rev, generation=pub_gen
                    )
                    self._consume_revision_auth(row_id, rev, commit_gen)
                    self._drop_completed_tail(row_id)
                    self._settle_delivery(row_id, rev, commit_gen, "delivered", "zero_promote")
                    self._add_client_turn(row_id, rev, text, state.committed_target)
                    self._audit_mt(
                        row_id=row_id,
                        seg_id=seg_id,
                        rev=rev,
                        draft=False,
                        source_text=text,
                        out_text=state.committed_target,
                        ok=True,
                        wait_ms=0.0,
                        call_ms=0.0,
                        total_ms=(t_done - t_recv) * 1000.0,
                        dispatch_ms=0.0,
                        ttft_ms=None,
                        decode_ms=None,
                        prompt_tokens=0,
                        cache_hit_tokens=0,
                        http_version="",
                        route="zero_promote",
                        hedged=False,
                        logical_id=logical_id,
                        accepted=True,
                        first_partial_mono=state.first_partial_mono,
                    )
                    self._prune_sealed_rows()
                except Exception as exc:
                    self._settle_delivery(row_id, rev, commit_gen, "error", str(exc))
                    if not self._is_generation_superseded(row_id, commit_gen):
                        self._emit_error(row_id, str(exc), rev=rev, generation=pub_gen)
                finally:
                    self._release_final()
                return
            else:
                self._audit_mt(
                    row_id=row_id,
                    seg_id=seg_id,
                    rev=rev,
                    draft=False,
                    source_text=text,
                    out_text="",
                    ok=False,
                    wait_ms=0.0,
                    call_ms=0.0,
                    total_ms=0.0,
                    dispatch_ms=0.0,
                    route="zero_promote",
                    logical_id=logical_id,
                    error=val.reject_reason or "validation_failed",
                    accepted=False,
                    reject_reason=val.reject_reason or "validation_failed",
                    rejected_candidate_raw=state.committed_target,
                    repaired_candidate=val.full_target if val.full_target != state.committed_target else "",
                    first_partial_mono=state.first_partial_mono,
                )

        # 仅复用真实完整结束且“同一输入”仍适用的已完成结果；
        # 彻底移除 live_tail 凭句号提前转正和 max_cloud_draft 假转正捷径！
        candidates: list[tuple[str, str, bool, str]] = []
        cached_tail = self._completed_tail.get(row_id)
        cached_meta = self._completed_tail_meta.get(row_id)
        cached_meta_ok = False
        if cached_meta is not None and cached_tail is not None:
            sig_ok = (not cached_meta.request_sig) or (cached_meta.request_sig == final_req_sig)
            cached_meta_ok = (
                cached_meta.run == self._run_no
                and cached_meta.row_id == row_id
                and cached_meta.complete is True
                and cached_meta.src_rev <= rev
                and cached_meta.committed_target == state.committed_target
                and cached_meta.source_text == cached_tail[0]
                and cached_meta.route != "local_l0"
                and sig_ok
            )
        if (
            cached_tail is not None
            and cached_meta is not None
            and cached_meta_ok
            and (cached_tail[0] == text or punct_equivalent(cached_tail[0], text))
            and cached_tail[1] == state.committed_target
            and cached_tail[2]
        ):
            candidates.append((cached_tail[0], cached_tail[2], True, cached_meta.finish_reason))

        for cand_src, cand_tail, cand_complete, cand_fr in candidates:
            tail_target = cand_tail
            val = self._validate_final(
                state,
                text,
                tail_target,
                hints,
                stream_complete=bool(cand_complete),
                finish_reason=cand_fr,
            )
            if not val.ok:
                raw_cand_full = join(state.committed_target, tail_target)
                self._audit_mt(
                    row_id=row_id,
                    seg_id=seg_id,
                    rev=rev,
                    draft=False,
                    source_text=text,
                    out_text="",
                    ok=False,
                    wait_ms=0.0,
                    call_ms=0.0,
                    total_ms=0.0,
                    dispatch_ms=0.0,
                    route="spec_promote",
                    logical_id=logical_id,
                    error=val.reject_reason or "validation_failed",
                    accepted=False,
                    reject_reason=val.reject_reason or "validation_failed",
                    rejected_candidate_raw=raw_cand_full,
                    repaired_candidate=val.full_target if val.full_target and val.full_target != raw_cand_full else "",
                    first_partial_mono=state.first_partial_mono,
                )
                continue
            cand_state = copy.deepcopy(state)
            try:
                outcome = try_commit_prefix(
                    cand_state, text, val.verified_tail, hints, is_final=True, validated=val
                )
            except Exception:
                continue
            if not outcome.sealed:
                continue
            if reuse_spec is not None:
                self._adopted_specs.discard(reuse_spec)
                self._cancel_task_once(reuse_spec, track_cleanup=True)
                reuse_spec = None
            try:
                pub = self._publish_row(
                    cand_state,
                    text=cand_state.committed_target,
                    draft=False,
                    urgent=True,
                    source_text=text,
                    final=True,
                    hedged=False,
                    route="spec_promote",
                    reason="spec_promote",
                    committed_len=len(cand_state.committed_target),
                    wait_ms=0.0,
                    call_ms=0.0,
                    rev=rev,
                    seg_id=seg_id,
                    accepted=True,
                    allow_history=True,
                    generation=pub_gen,
                    logical_id=logical_id,
                    revision_override=use_rev_override,
                    caption_revision=resolved_cap_rev,
                )
                engine_ok = bool(pub is not None and getattr(pub, "_engine_accepted", False))
                cb_err = getattr(pub, "_cb_error", None) if pub is not None else None
                t_done = self._clock()
                if not engine_ok:
                    err_reason = f"publish_exception:{cb_err}" if cb_err else "rejected_by_engine"
                    self._settle_delivery(row_id, rev, commit_gen, "rejected_by_engine", err_reason)
                    self._audit_mt(
                        row_id=row_id,
                        seg_id=seg_id,
                        rev=rev,
                        draft=False,
                        source_text=text,
                        out_text="",
                        ok=False,
                        wait_ms=0.0,
                        call_ms=0.0,
                        total_ms=(t_done - t_recv) * 1000.0,
                        dispatch_ms=0.0,
                        route="spec_promote",
                        logical_id=logical_id,
                        error=err_reason,
                        accepted=False,
                        reject_reason=err_reason,
                        rejected_candidate_raw=cand_state.committed_target,
                        first_partial_mono=state.first_partial_mono,
                    )
                    if cb_err is not None and not self._is_generation_superseded(row_id, commit_gen):
                        self._emit_error(row_id, err_reason, rev=rev, generation=pub_gen)
                    return
                state.__dict__.update(cand_state.__dict__)
                self._record_prefix_provenance(
                    state, full_source=text, rev=rev, generation=pub_gen
                )
                self._consume_revision_auth(row_id, rev, commit_gen)
                self._drop_completed_tail(row_id)
                self._settle_delivery(row_id, rev, commit_gen, "delivered", "spec_promote")
                self._add_client_turn(
                    row_id,
                    rev,
                    state.committed_heard or text,
                    state.committed_target,
                )
                self._audit_mt(
                    row_id=row_id,
                    seg_id=seg_id,
                    rev=rev,
                    draft=False,
                    source_text=text,
                    out_text=state.committed_target,
                    ok=True,
                    wait_ms=0.0,
                    call_ms=0.0,
                    total_ms=(t_done - t_recv) * 1000.0,
                    dispatch_ms=0.0,
                    ttft_ms=None,
                    decode_ms=None,
                    prompt_tokens=0,
                    cache_hit_tokens=0,
                    http_version="",
                    route="spec_promote",
                    hedged=False,
                    logical_id=logical_id,
                    accepted=True,
                    first_partial_mono=state.first_partial_mono,
                )
                self._prune_sealed_rows()
            except Exception as exc:
                self._settle_delivery(row_id, rev, commit_gen, "error", str(exc))
                if not self._is_generation_superseded(row_id, commit_gen):
                    self._emit_error(row_id, str(exc), rev=rev, generation=pub_gen)
            finally:
                self._release_final()
            return

        # D1 共享截止时间：终译版本从该版入队时间起计 stage_budget_s（默认 2800ms）。
        try:
            task = asyncio.create_task(
                self._run_final(
                    state,
                    plan,
                    text,
                    rev,
                    seg_id,
                    t_recv,
                    reuse_spec=reuse_spec,
                    reuse_src=reuse_src,
                    commit_gen=commit_gen,
                    deadline_mono=deadline_mono,
                    logical_id=logical_id,
                    caption_revision=resolved_cap_rev,
                    revision_override=use_rev_override,
                    pub_gen=pub_gen,
                    history=final_history,
                ),
                name=f"mt-final-row{row_id}-rev{rev}",
            )
        except Exception as exc:
            if reuse_spec is not None and not reuse_spec.done():
                self._adopted_specs.discard(reuse_spec)
                self._cancel_task_once(reuse_spec, track_cleanup=True)
            self._settle_delivery(row_id, rev, commit_gen, "error", str(exc))
            if not self._is_generation_superseded(row_id, commit_gen):
                self._emit_error(row_id, str(exc), rev=rev, generation=pub_gen)
            self._release_final()
            return
        self._commit_tasks[row_id] = (rev, task)

    async def _run_final(
        self,
        state: FastRowState,
        plan,
        text: str,
        rev: int,
        seg_id: int,
        t_recv: float,
        *,
        reuse_spec: asyncio.Task | None = None,
        reuse_src: str = "",
        commit_gen: int = 0,
        deadline_mono: float | None = None,
        logical_id: str = "",
        caption_revision: dict | None = None,
        revision_override: bool = False,
        pub_gen: int | None = None,
        history: tuple[tuple[str, str], ...] | None = None,
    ) -> None:
        row_id = state.row_id
        eff_pub_gen = int(pub_gen) if pub_gen is not None else self._row_revision_gen(caption_revision)
        err_gen: int | None = eff_pub_gen if eff_pub_gen > 0 else None
        t_task_start = self._clock()
        t_first_send: float | None = None
        t_send = t_task_start
        t_done = t_task_start
        res = StreamResult()
        predicted_route = self._default_route(bool(plan.committed_target))
        route = predicted_route
        hedged_used = False
        reused = False
        if deadline_mono is None:
            deadline_mono = t_recv + self._stage_budget_s

        # 统一错误通知仅传行级修订号（None 表示未修订行，绝不传内部调度号）
        def _emit_final_error(err_reason: str) -> None:
            if not self._is_generation_superseded(row_id, commit_gen):
                self._emit_error(row_id, err_reason, rev=rev, generation=err_gen)

        def _row_wait_ms(now: float) -> float:
            origin = (
                state.first_partial_mono
                if state.first_partial_mono is not None
                else (state.first_final_mono if state.first_final_mono is not None else t_recv)
            )
            return max(0.0, (now - origin) * 1000.0)

        def _is_current_gen() -> bool:
            if self._closed or state.sealed:
                return False
            if commit_gen and self._commit_gen.get(row_id) != commit_gen:
                return False
            return True

        try:
            new_src = delta(state.committed_source, text)
            if new_src is None:
                new_src = unspoken_tail(state.committed_source, text) or text
            hints = self._prepare_terms(text)
            neg_tag = ("NEG",) if source_negative(new_src) else ()
            base_committed = plan.committed_target
            hedged_flag = {"used": False, "won": False}
            validate_total_ms = 0.0

            def make_relay(committed: str, *, stream_preview: bool = True):
                last_pub = [self._last_publish_at.get(row_id, float("-inf"))]
                req_max_len = [0]

                def relay(_slot: int, cumulative: str) -> bool:
                    if not _is_current_gen():
                        return False
                    visible = sanitize_stream_tail(
                        committed, cumulative, self._target_lang
                    )
                    if not visible:
                        return False
                    preview_text = join(committed, visible)
                    if stream_preview and not state.sealed:
                        if len(preview_text) <= req_max_len[0]:
                            return True
                        shown = self._last_published_text.get(row_id, "")
                        shown_src = self._last_published_source.get(row_id, "")
                        if (
                            shown
                            and shown_src
                            and delta(shown_src, text) is not None
                            and len(preview_text) <= len(shown)
                        ):
                            return True
                        req_max_len[0] = len(preview_text)
                        urgent = (not state.cloud_first_painted) or state.l0_active
                        if state.l0_active:
                            state.l0_active = False
                        now = self._clock()
                        if urgent or (now - last_pub[0] >= 0.04):
                            state.cloud_first_painted = True
                            state.first_painted = True
                            self._publish_row(
                                state,
                                text=preview_text,
                                draft=True,
                                urgent=urgent,
                                source_text=text,
                                final=False,
                                hedged=bool(hedged_flag["used"]),
                                route=route,
                                reason="final_stream",
                                committed_len=len(committed),
                                rev=rev,
                                seg_id=seg_id,
                                generation=eff_pub_gen,
                                logical_id=logical_id,
                                revision_override=revision_override,
                                caption_revision=caption_revision,
                            )
                            last_pub[0] = now
                            self._last_publish_at[row_id] = now
                    return True

                return relay

            async def attempt(
                committed: str, tags, hedge: bool, *, stream_preview: bool = True
            ):
                nonlocal t_first_send
                start = self._clock()
                if t_first_send is None:
                    t_first_send = start
                result, used = await self._call_model(
                    source_text=text,
                    committed_target=committed,
                    hints=hints,
                    tags=tags,
                    relay=make_relay(committed, stream_preview=stream_preview),
                    hedge=hedge,
                    state=state,
                    hedged_flag=hedged_flag,
                    is_final=True,
                    deadline_mono=deadline_mono,
                    logical_id=logical_id,
                    row_id=row_id,
                    seg_id=seg_id,
                    rev=rev,
                    gen=commit_gen,
                    history=history,
                )
                end = self._clock()
                if result.ttft_ms is not None:
                    self._ttft_window.append(result.ttft_ms)
                return result, used, start, end

            # 1) 相同输入仍在传：直接接管原任务，继续画预译，共用现有截止时间（为挂死流留出恢复预算）。
            if reuse_spec is not None:
                t_first_send = self._clock()
                t_send = t_first_send
                rem_total = deadline_mono - self._clock()
                adopt_timeout = min(rem_total, rem_total - self._ADOPT_REMEDY_RESERVE_S)
                got = None
                if adopt_timeout <= 0.0:
                    self._adopted_specs.discard(reuse_spec)
                    self._cancel_task_once(reuse_spec, track_cleanup=True)
                    self._call(
                        self._on_audit,
                        "mt_adopt_timeout",
                        {
                            "run": self._run_no,
                            "row": row_id,
                            "rev": rev,
                            "logical_id": logical_id,
                            "timeout_ms": 0.0,
                            "remaining_ms": 0.0,
                        },
                    )
                else:
                    try:
                        got = await asyncio.wait_for(
                            asyncio.shield(reuse_spec), timeout=adopt_timeout
                        )
                    except asyncio.TimeoutError:
                        self._adopted_specs.discard(reuse_spec)
                        self._cancel_task_once(reuse_spec, track_cleanup=True)
                        self._call(
                            self._on_audit,
                            "mt_adopt_timeout",
                            {
                                "run": self._run_no,
                                "row": row_id,
                                "rev": rev,
                                "logical_id": logical_id,
                                "timeout_ms": round(adopt_timeout * 1000.0, 1),
                                "remaining_ms": round(max(0.0, deadline_mono - self._clock()) * 1000.0, 1),
                            },
                        )
                        got = None
                    except asyncio.CancelledError:
                        cur = asyncio.current_task()
                        if cur is not None and cur.cancelling() > 0:
                            self._cancel_task_once(reuse_spec, track_cleanup=True)
                            raise
                        got = None
                    except Exception:
                        got = None
                    finally:
                        self._adopted_specs.discard(reuse_spec)
                t_done = self._clock()
                if got is not None:
                    r_spec, u_spec = got
                    if r_spec is not None and not r_spec.error:
                        if not _result_is_complete(r_spec):
                            self._drop_completed_tail(row_id)
                        res = r_spec
                        hedged_used = bool(u_spec)
                        reused = True

            # 2) 未领养成功则发起独立 final 请求
            if not reused:
                hedge_first = bool(self._hedge_enabled) and not state.hedged_final_once
                res, used, t_send, t_done = await attempt(
                    base_committed, neg_tag, hedge_first, stream_preview=True
                )
                hedged_used = used

            # 3) 网络错误：在预算允许时最多重试 1 次（不对冲）
            if res.error:
                self._audit_mt(
                    row_id=row_id,
                    seg_id=seg_id,
                    rev=rev,
                    draft=False,
                    source_text=text,
                    out_text="",
                    ok=False,
                    wait_ms=(t_send - t_recv) * 1000.0,
                    call_ms=(t_done - t_send) * 1000.0,
                    total_ms=(t_done - t_recv) * 1000.0,
                    dispatch_ms=(t_send - t_recv) * 1000.0,
                    ttft_ms=res.ttft_ms,
                    decode_ms=res.decode_ms,
                    prompt_tokens=res.prompt_tokens,
                    cache_hit_tokens=res.cache_hit_tokens,
                    http_version=res.http_version,
                    route=res.route or route,
                    predicted_route=predicted_route,
                    actual_model=str(getattr(res, "actual_model", "") or ""),
                    finish_reason=str(getattr(res, "finish_reason", "") or ""),
                    complete=False,
                    logical_id=logical_id,
                    attempt_id=str(getattr(res, "attempt_id", "") or ""),
                    hedged=hedged_used,
                    adopted=reused,
                    error=res.error,
                    accepted=False,
                    reject_reason=res.error,
                    first_partial_mono=state.first_partial_mono,
                    row_wait_ms=_row_wait_ms(t_done),
                )
                rem_retry = deadline_mono - self._clock()
                if res.error == "deadline_exceeded" or rem_retry < self._MIN_ATTEMPT_BUDGET_S:
                    term_st = "timeout" if res.error == "deadline_exceeded" else "error"
                    self._settle_delivery(row_id, rev, commit_gen, term_st, res.error)
                    if not self._is_generation_superseded(row_id, commit_gen):
                        self._emit_error(row_id, res.error, rev=rev, generation=err_gen)
                    return
                reused = False
                res, _used2, t_send, t_done = await attempt(
                    base_committed, neg_tag, False, stream_preview=True
                )
                if res.error:
                    self._audit_mt(
                        row_id=row_id,
                        seg_id=seg_id,
                        rev=rev,
                        draft=False,
                        source_text=text,
                        out_text="",
                        ok=False,
                        wait_ms=(t_send - t_recv) * 1000.0,
                        call_ms=(t_done - t_send) * 1000.0,
                        total_ms=(t_done - t_recv) * 1000.0,
                        dispatch_ms=(t_send - t_recv) * 1000.0,
                        ttft_ms=res.ttft_ms,
                        decode_ms=res.decode_ms,
                        prompt_tokens=res.prompt_tokens,
                        cache_hit_tokens=res.cache_hit_tokens,
                        http_version=res.http_version,
                        route=res.route or route,
                        predicted_route=predicted_route,
                        actual_model=str(getattr(res, "actual_model", "") or ""),
                        finish_reason=str(getattr(res, "finish_reason", "") or ""),
                        complete=False,
                        logical_id=logical_id,
                        attempt_id=str(getattr(res, "attempt_id", "") or ""),
                        hedged=False,
                        adopted=reused,
                        error=res.error,
                        accepted=False,
                        reject_reason=res.error,
                        first_partial_mono=state.first_partial_mono,
                        row_wait_ms=_row_wait_ms(t_done),
                    )
                    term_st = "timeout" if res.error == "deadline_exceeded" else "error"
                    self._settle_delivery(row_id, rev, commit_gen, term_st, res.error)
                    if not self._is_generation_superseded(row_id, commit_gen):
                        self._emit_error(row_id, res.error, rev=rev, generation=err_gen)
                    return

            route = res.route or route
            raw_tail = sanitize_stream_tail(
                base_committed, res.text, self._target_lang, is_stream_end=True
            )

            # 4) 统一纯校验 + 有界单轮纠错重试（每类限 1 次，绝不延长 deadline_mono）
            t_val0 = self._clock()
            val = self._validate_final(state, text, raw_tail, hints, res=res)
            validate_total_ms += max(0.0, (self._clock() - t_val0) * 1000.0)
            last_raw_candidate = join(base_committed, raw_tail) or str(res.text or "").strip()
            last_repaired_candidate = val.full_target if val.full_target and val.full_target != last_raw_candidate else ""
            tried_complete = False
            tried_neg = False
            tried_terms = False
            tried_fact = False
            corrections = 0

            while not val.ok and corrections < 2:
                if not _is_current_gen():
                    return
                if val.reject_reason in _FACT_CONFLICT_REASONS and val.action in ("reject", "retry_complete"):
                    if tried_fact:
                        break
                    tried_fact = True
                    retry_tags = (*neg_tag, "FACT_FIX", f"FIX:{val.reject_reason}", "COMPLETE_TAIL")
                    preview = False
                elif val.action == "reject":
                    break
                elif val.action == "retry_complete":
                    if tried_complete or tried_neg or tried_terms:
                        break
                    tried_complete = True
                    retry_tags = (*neg_tag, "COMPLETE_TAIL")
                    preview = True
                elif val.action == "retry_neg":
                    if tried_neg:
                        break
                    tried_neg = True
                    retry_tags = ("NEG", "RETRY_NEG", f"FIX:{val.reject_reason}")
                    preview = False
                elif val.action == "retry_terms":
                    if tried_terms:
                        break
                    tried_terms = True
                    retry_tags = ("RETRY_TERMS", *tuple(val.retry_terms))
                    preview = False
                else:
                    break

                if (deadline_mono - self._clock()) < self._MIN_ATTEMPT_BUDGET_S:
                    val = FinalValidationResult(
                        ok=False,
                        action="reject",
                        reject_reason="deadline_exceeded",
                        new_src=val.new_src,
                        verified_tail=val.verified_tail,
                        full_target=val.full_target,
                    )
                    break

                corrections += 1
                reused = False
                r_retry, _u_r, s_r, d_r = await attempt(
                    base_committed, retry_tags, False, stream_preview=preview
                )
                if r_retry.error:
                    self._audit_mt(
                        row_id=row_id,
                        seg_id=seg_id,
                        rev=rev,
                        draft=False,
                        source_text=text,
                        out_text="",
                        ok=False,
                        wait_ms=(s_r - t_recv) * 1000.0,
                        call_ms=(d_r - s_r) * 1000.0,
                        total_ms=(d_r - t_recv) * 1000.0,
                        dispatch_ms=(s_r - t_recv) * 1000.0,
                        ttft_ms=r_retry.ttft_ms,
                        decode_ms=r_retry.decode_ms,
                        prompt_tokens=r_retry.prompt_tokens,
                        cache_hit_tokens=r_retry.cache_hit_tokens,
                        http_version=r_retry.http_version,
                        route=r_retry.route or route,
                        predicted_route=predicted_route,
                        actual_model=str(getattr(r_retry, "actual_model", "") or ""),
                        finish_reason=str(getattr(r_retry, "finish_reason", "") or ""),
                        complete=False,
                        logical_id=logical_id,
                        attempt_id=str(getattr(r_retry, "attempt_id", "") or ""),
                        hedged=False,
                        adopted=reused,
                        error=r_retry.error,
                        accepted=False,
                        reject_reason=r_retry.error,
                        rejected_candidate_raw=last_raw_candidate,
                        repaired_candidate=last_repaired_candidate,
                        first_partial_mono=state.first_partial_mono,
                        row_wait_ms=_row_wait_ms(d_r),
                    )
                    term_st = "timeout" if r_retry.error == "deadline_exceeded" else "error"
                    self._settle_delivery(row_id, rev, commit_gen, term_st, r_retry.error)
                    if not self._is_generation_superseded(row_id, commit_gen):
                        self._emit_error(row_id, r_retry.error, rev=rev, generation=err_gen)
                    return

                res = r_retry
                route = res.route or route
                t_send, t_done = s_r, d_r
                raw_tail = sanitize_stream_tail(
                    base_committed, res.text, self._target_lang, is_stream_end=True
                )
                t_val_r = self._clock()
                val = self._validate_final(state, text, raw_tail, hints, res=res)
                validate_total_ms += max(0.0, (self._clock() - t_val_r) * 1000.0)
                last_raw_candidate = join(base_committed, raw_tail) or str(res.text or "").strip()
                last_repaired_candidate = val.full_target if val.full_target and val.full_target != last_raw_candidate else ""

            # 5) §2.4 强制术语连错两次：先尝试确定性未锁尾修正并重验；仍无法满足则发诊断候选但不封口不入历史
            if not val.ok and val.action == "retry_terms" and tried_terms:
                repaired_tail, did_repair = try_deterministic_term_repair(
                    val.verified_tail, hints
                )
                if did_repair:
                    last_repaired_candidate = join(base_committed, repaired_tail)
                    val2 = self._validate_final(state, text, repaired_tail, hints, res=res)
                    if val2.ok:
                        val = val2

            if not val.ok and val.action == "retry_terms" and tried_terms:
                if not _is_current_gen():
                    return
                first_send = t_first_send if t_first_send is not None else t_send
                dispatch_ms = (first_send - t_recv) * 1000.0
                wait_ms = (t_task_start - t_recv) * 1000.0
                call_ms = (t_done - first_send) * 1000.0
                total_ms = (t_done - t_recv) * 1000.0
                actual_model = str(getattr(res, "actual_model", "") or "")
                finish_reason = str(getattr(res, "finish_reason", "") or "")
                attempt_id = str(getattr(res, "attempt_id", "") or "")
                # 严禁修改 committed_target、严禁 sealed=True、严禁写入 add_turn 历史！
                self._publish_row(
                    state,
                    text=val.full_target,
                    draft=False,
                    urgent=True,
                    source_text=text,
                    final=True,
                    hedged=hedged_used,
                    route=route,
                    reason="forced_accept",
                    committed_len=len(state.committed_target),
                    dispatch_ms=dispatch_ms,
                    ttft_ms=res.ttft_ms,
                    decode_ms=res.decode_ms,
                    prompt_tokens=res.prompt_tokens,
                    cache_hit_tokens=res.cache_hit_tokens,
                    http_version=res.http_version,
                    wait_ms=wait_ms,
                    call_ms=call_ms,
                    rev=rev,
                    seg_id=seg_id,
                    accepted=False,
                    allow_history=False,
                    reject_reason="missing_mandatory_terms",
                    generation=eff_pub_gen,
                    logical_id=logical_id,
                    attempt_id=attempt_id,
                )
                self._audit_mt(
                    row_id=row_id,
                    seg_id=seg_id,
                    rev=rev,
                    draft=False,
                    source_text=text,
                    out_text="",
                    ok=False,
                    wait_ms=wait_ms,
                    call_ms=call_ms,
                    total_ms=total_ms,
                    dispatch_ms=dispatch_ms,
                    ttft_ms=res.ttft_ms,
                    decode_ms=res.decode_ms,
                    prompt_tokens=res.prompt_tokens,
                    cache_hit_tokens=res.cache_hit_tokens,
                    http_version=res.http_version,
                    route=route,
                    predicted_route=predicted_route,
                    actual_model=actual_model,
                    finish_reason=finish_reason,
                    complete=_result_is_complete(res),
                    logical_id=logical_id,
                    attempt_id=attempt_id,
                    hedged=hedged_used,
                    adopted=reused,
                    error="missing_mandatory_terms",
                    accepted=False,
                    reject_reason="missing_mandatory_terms",
                    rejected_candidate_raw=last_raw_candidate,
                    repaired_candidate=last_repaired_candidate,
                    first_partial_mono=state.first_partial_mono,
                    row_wait_ms=_row_wait_ms(t_done),
                )
                self._settle_delivery(row_id, rev, commit_gen, "validation_failed", "missing_mandatory_terms")
                if not self._is_generation_superseded(row_id, commit_gen):
                    self._emit_error(row_id, "missing_mandatory_terms", rev=rev, generation=err_gen)
                return

            # 6) 其他任意校验失败（含双重否定错、双空尾、孤标点、length、截断、事实错误、超预算）：一律 fail-closed！
            if not val.ok:
                if val.source_retracted:
                    state.source_retracted = True
                err_code = val.reject_reason or "validation_failed"
                first_send = t_first_send if t_first_send is not None else t_send
                dispatch_ms = (first_send - t_recv) * 1000.0
                wait_ms = (t_task_start - t_recv) * 1000.0
                call_ms = (t_done - first_send) * 1000.0
                total_ms = (t_done - t_recv) * 1000.0
                self._audit_mt(
                    row_id=row_id,
                    seg_id=seg_id,
                    rev=rev,
                    draft=False,
                    source_text=text,
                    out_text="",
                    ok=False,
                    wait_ms=wait_ms,
                    call_ms=call_ms,
                    total_ms=total_ms,
                    dispatch_ms=dispatch_ms,
                    ttft_ms=res.ttft_ms,
                    decode_ms=res.decode_ms,
                    prompt_tokens=res.prompt_tokens,
                    cache_hit_tokens=res.cache_hit_tokens,
                    http_version=res.http_version,
                    route=route,
                    predicted_route=predicted_route,
                    actual_model=str(getattr(res, "actual_model", "") or ""),
                    finish_reason=str(getattr(res, "finish_reason", "") or ""),
                    complete=_result_is_complete(res),
                    logical_id=logical_id,
                    attempt_id=str(getattr(res, "attempt_id", "") or ""),
                    hedged=hedged_used,
                    hedge_won=bool(hedged_flag.get("won")),
                    adopted=reused,
                    validate_ms=validate_total_ms,
                    client_truncated=bool(getattr(res, "client_truncated", False)),
                    error=err_code,
                    accepted=False,
                    reject_reason=err_code,
                    rejected_candidate_raw=last_raw_candidate,
                    repaired_candidate=last_repaired_candidate,
                    first_partial_mono=state.first_partial_mono,
                    row_wait_ms=_row_wait_ms(t_done),
                )
                term_st = "timeout" if err_code == "deadline_exceeded" else "validation_failed"
                self._settle_delivery(row_id, rev, commit_gen, term_st, err_code)
                if not self._is_generation_superseded(row_id, commit_gen):
                    self._emit_error(row_id, err_code, rev=rev, generation=err_gen)
                return

            # 7) 发布前复核当前代号：先在候选副本上生成提交状态，引擎受理后才落地 state / add_turn / ok 审计
            if not _is_current_gen():
                self._settle_delivery(row_id, rev, commit_gen, "superseded", "superseded_before_publish")
                return
            cand_state = copy.deepcopy(state)
            outcome = try_commit_prefix(cand_state, text, val.verified_tail, hints, is_final=True, validated=val)
            if not (outcome.sealed and cand_state.committed_target.strip()):
                fail_r = outcome.reject_reason or "final_not_sealed"
                self._audit_mt(
                    row_id=row_id,
                    seg_id=seg_id,
                    rev=rev,
                    draft=False,
                    source_text=text,
                    out_text="",
                    ok=False,
                    wait_ms=(t_send - t_recv) * 1000.0,
                    call_ms=(t_done - t_send) * 1000.0,
                    total_ms=(t_done - t_recv) * 1000.0,
                    dispatch_ms=(t_send - t_recv) * 1000.0,
                    ttft_ms=res.ttft_ms,
                    decode_ms=res.decode_ms,
                    prompt_tokens=res.prompt_tokens,
                    cache_hit_tokens=res.cache_hit_tokens,
                    http_version=res.http_version,
                    route=route,
                    predicted_route=predicted_route,
                    actual_model=str(getattr(res, "actual_model", "") or ""),
                    finish_reason=str(getattr(res, "finish_reason", "") or ""),
                    complete=_result_is_complete(res),
                    logical_id=logical_id,
                    attempt_id=str(getattr(res, "attempt_id", "") or ""),
                    hedged=hedged_used,
                    adopted=reused,
                    error=fail_r,
                    accepted=False,
                    reject_reason=fail_r,
                    rejected_candidate_raw=last_raw_candidate,
                    repaired_candidate=last_repaired_candidate,
                    first_partial_mono=state.first_partial_mono,
                    row_wait_ms=_row_wait_ms(t_done),
                )
                self._settle_delivery(row_id, rev, commit_gen, "validation_failed", fail_r)
                if not self._is_generation_superseded(row_id, commit_gen):
                    self._emit_error(row_id, fail_r, rev=rev, generation=err_gen)
                return

            first_send = t_first_send if t_first_send is not None else t_send
            dispatch_ms = (first_send - t_recv) * 1000.0
            wait_ms = (t_task_start - t_recv) * 1000.0
            call_ms = (t_done - first_send) * 1000.0
            total_ms = (t_done - t_recv) * 1000.0
            actual_model = str(getattr(res, "actual_model", "") or "")
            finish_reason = str(getattr(res, "finish_reason", "") or "")
            attempt_id = str(getattr(res, "attempt_id", "") or "")
            reason = outcome.reason or "sealed"
            use_rev_override, resolved_cap_rev = self._resolve_revision_auth(
                row_id, rev, commit_gen, caption_revision
            )
            use_rev_override = bool(use_rev_override or revision_override)
            pub = self._publish_row(
                cand_state,
                text=cand_state.committed_target,
                draft=False,
                urgent=True,
                source_text=text,
                final=True,
                hedged=hedged_used,
                route=route,
                reason=reason,
                committed_len=len(cand_state.committed_target),
                dispatch_ms=dispatch_ms,
                ttft_ms=res.ttft_ms,
                decode_ms=res.decode_ms,
                prompt_tokens=res.prompt_tokens,
                cache_hit_tokens=res.cache_hit_tokens,
                http_version=res.http_version,
                wait_ms=wait_ms,
                call_ms=call_ms,
                rev=rev,
                seg_id=seg_id,
                accepted=True,
                allow_history=True,
                generation=eff_pub_gen,
                logical_id=logical_id,
                attempt_id=attempt_id,
                revision_override=use_rev_override,
                caption_revision=resolved_cap_rev,
            )
            engine_ok = bool(pub is not None and getattr(pub, "_engine_accepted", False))
            cb_err = getattr(pub, "_cb_error", None) if pub is not None else None
            if not engine_ok:
                err_reason = f"publish_exception:{cb_err}" if cb_err else "rejected_by_engine"
                self._settle_delivery(row_id, rev, commit_gen, "rejected_by_engine", err_reason)
                self._audit_mt(
                    row_id=row_id,
                    seg_id=seg_id,
                    rev=rev,
                    draft=False,
                    source_text=text,
                    out_text="",
                    ok=False,
                    wait_ms=wait_ms,
                    call_ms=call_ms,
                    total_ms=total_ms,
                    dispatch_ms=dispatch_ms,
                    ttft_ms=res.ttft_ms,
                    decode_ms=res.decode_ms,
                    prompt_tokens=res.prompt_tokens,
                    cache_hit_tokens=res.cache_hit_tokens,
                    http_version=res.http_version,
                    route=route,
                    predicted_route=predicted_route,
                    actual_model=actual_model,
                    finish_reason=finish_reason,
                    complete=_result_is_complete(res),
                    logical_id=logical_id,
                    attempt_id=attempt_id,
                    hedged=hedged_used,
                    adopted=reused,
                    error=err_reason,
                    accepted=False,
                    reject_reason=err_reason,
                    rejected_candidate_raw=cand_state.committed_target,
                    first_partial_mono=state.first_partial_mono,
                    row_wait_ms=_row_wait_ms(t_done),
                )
                if cb_err is not None and not self._is_generation_superseded(row_id, commit_gen):
                    self._emit_error(row_id, err_reason, rev=rev, generation=err_gen)
                return

            state.__dict__.update(cand_state.__dict__)
            self._record_prefix_provenance(
                state, full_source=text, rev=rev, generation=eff_pub_gen
            )
            self._consume_revision_auth(row_id, rev, commit_gen)
            self._drop_completed_tail(row_id)
            self._settle_delivery(row_id, rev, commit_gen, "delivered", reason)
            self._add_client_turn(
                row_id,
                rev,
                state.committed_heard or text,
                state.committed_target,
            )
            self._audit_mt(
                row_id=row_id,
                seg_id=seg_id,
                rev=rev,
                draft=False,
                source_text=text,
                out_text=state.committed_target,
                ok=True,
                wait_ms=wait_ms,
                call_ms=call_ms,
                total_ms=total_ms,
                dispatch_ms=dispatch_ms,
                ttft_ms=res.ttft_ms,
                decode_ms=res.decode_ms,
                prompt_tokens=res.prompt_tokens,
                cache_hit_tokens=res.cache_hit_tokens,
                http_version=res.http_version,
                route=route,
                predicted_route=predicted_route,
                actual_model=actual_model,
                finish_reason=finish_reason,
                complete=_result_is_complete(res),
                logical_id=logical_id,
                attempt_id=attempt_id,
                hedged=hedged_used,
                hedge_won=bool(hedged_flag.get("won")),
                adopted=reused,
                validate_ms=validate_total_ms,
                client_truncated=bool(getattr(res, "client_truncated", False)),
                accepted=True,
                first_partial_mono=state.first_partial_mono,
                row_wait_ms=_row_wait_ms(t_done),
            )
            self._prune_sealed_rows()
        except asyncio.CancelledError:
            if reuse_spec is not None and not reuse_spec.done():
                self._adopted_specs.discard(reuse_spec)
                self._cancel_task_once(reuse_spec, track_cleanup=True)
            t_cancel = self._clock()
            # 区分被更新版本替代 vs 停机/排空取消：停机取消绝不得静默吞掉！
            with self._delivery_lock:
                latest_gen = self._latest_final_gen.get(row_id, 0)
            if latest_gen > commit_gen:
                self._settle_delivery(row_id, rev, commit_gen, "superseded", "superseded_cancelled")
            elif self._settle_delivery(row_id, rev, commit_gen, "shutdown_cancelled", "shutdown_cancelled"):
                self._audit_mt(
                    row_id=row_id,
                    seg_id=seg_id,
                    rev=rev,
                    draft=False,
                    source_text=text,
                    out_text="",
                    ok=False,
                    wait_ms=(t_send - t_recv) * 1000.0,
                    call_ms=(t_cancel - t_send) * 1000.0,
                    total_ms=(t_cancel - t_recv) * 1000.0,
                    dispatch_ms=(t_send - t_recv) * 1000.0,
                    route=route,
                    predicted_route=predicted_route,
                    logical_id=logical_id,
                    hedged=hedged_used,
                    adopted=reused,
                    error="shutdown_cancelled",
                    accepted=False,
                    reject_reason="shutdown_cancelled",
                    first_partial_mono=state.first_partial_mono,
                    row_wait_ms=_row_wait_ms(t_cancel),
                )
                if not self._is_generation_superseded(row_id, commit_gen):
                    self._emit_error(row_id, "shutdown_cancelled", rev=rev, generation=err_gen)
            return
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"
            self._settle_delivery(row_id, rev, commit_gen, "error", err_msg)
            try:
                self._audit_mt(
                    row_id=row_id,
                    seg_id=seg_id,
                    rev=rev,
                    draft=False,
                    source_text=text,
                    out_text="",
                    ok=False,
                    wait_ms=(t_send - t_recv) * 1000.0,
                    call_ms=(t_done - t_send) * 1000.0,
                    total_ms=(t_done - t_recv) * 1000.0,
                    dispatch_ms=(t_send - t_recv) * 1000.0,
                    route=route,
                    predicted_route=predicted_route,
                    logical_id=logical_id,
                    hedged=hedged_used,
                    adopted=reused,
                    error=err_msg,
                    accepted=False,
                    reject_reason=err_msg,
                    first_partial_mono=state.first_partial_mono,
                )
            except Exception:
                pass
            if not self._is_generation_superseded(row_id, commit_gen):
                self._emit_error(row_id, err_msg, rev=rev, generation=err_gen)
        finally:
            try:
                cur = asyncio.current_task()
                entry = self._commit_tasks.get(row_id)
                if entry is not None and entry[1] is cur:
                    self._commit_tasks.pop(row_id, None)
            except Exception:
                pass
            self._release_final()
