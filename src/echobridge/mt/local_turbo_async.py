"""WP-7 本地 L0 极速增压：Hy-MT3-1.8B-Q4 异步流式草稿客户端（契约 3）。

在云端首字（~200–600ms）到达之前，用本机已有的 `Hy-MT3-1.8B-Q4_K_M.gguf`
（热机固定短提示词实测 TTFT 61–96ms）先抢跑出一段灰色草稿字幕；云端一到，
由 `FastMtPipeline` 取消本条草稿并无缝接管。这里只负责"最快吐出草稿"：

  - **复用主翻译的 `ServerSpec`**（`idle_s=900.0`）：`llama_runtime.acquire(spec)`
    按 spec 复用进程，和 `LlamaTranslator` 拿到的是同一个 `llama-server`，
    `--parallel 1` 单槽位，绝不双开（1GB 权重翻倍加载、KV 抢占只会更慢）。
  - **字节级冻结极简提示词、不带历史、不传术语与 context**：任何动态内容都会
    冲掉 CPU 上的 KV 前缀缓存，TTFT 从 61ms 退回 300ms。请求体只有 5 个键。
  - **异步预热不阻塞事件循环**：`llama_runtime.acquire` 是同步阻塞的（进程启动
    1–2 秒），一律 `asyncio.to_thread` 放到线程里等。
  - **本机回环绕开系统代理**：`trust_env=False`。
  - **任何失败都静默降级**：缺 GGUF / 启动失败 / 超时 / 断流，一律只影响
    `ready` 或 `StreamResult.error`，绝不向主翻译管线抛未捕获异常；
    `asyncio.CancelledError` 例外——必须原样上抛。
  - **单槽互斥不堆积**：新的草稿请求到来先取消上一条在途 HTTP 流，旧调用者
    拿到 `StreamResult(error="superseded", route="local_l0")` 安静退出，不在
    单槽 CPU 进程上排队。
"""
from __future__ import annotations

import asyncio
import inspect
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path

import httpx

from .. import llama_runtime
from ..config import AppConfig
from ..llama_runtime import ServerSpec
from .deepseek_async import StreamResult  # 契约：严禁重新定义同名 dataclass
from .llm import LANG_NAMES, _clean

#: 优先档位：Q4_K_M（1.8B 里最快的一档，实测热机 TTFT 61–96ms）。
PREFERRED_TAG = "hy-mt3:1.8b-q4"

#: 单次草稿输出上限（请求体冻结值）。
TURBO_MAX_TOKENS = 48

#: 与 `LlamaTranslator` 保持同一个 `ServerSpec.key()`：常驻 15 分钟，主翻译直接复用。
TURBO_IDLE_S = 900.0

#: 热身请求的读超时下限：冷机首次预填要等权重加载/建 KV，不能被 3 秒草稿超时误杀。
WARMUP_TIMEOUT_FLOOR_S = 15.0

#: 连续有效失败次数阈值与熔断冷却时长（单调时钟）。
CIRCUIT_FAIL_THRESHOLD = 3
CIRCUIT_COOLDOWN_S = 30.0

#: 单槽抢占等待旧流退出的上限（60ms）。
PREEMPT_WAIT_S = 0.06

#: 明确状态机常量：区分关闭、资源缺失、未热、可用、熔断、半开探测。
STATE_DISABLED = "disabled"
STATE_CLOSED = "closed"
STATE_COLD = "cold"
STATE_READY = "ready"
STATE_OPEN = "open"
STATE_HALF_OPEN = "half_open"

#: 热身固定用一个极短输入（严禁换词，否则 KV 前缀对不上）。
#: 注意：热身请求的 content 必须是 `_turbo_prompt(WARMUP_TEXT, self._target_lang)`，
#: 与真实草稿的 `_turbo_prompt(source_text, target_lang)` 共享逐字节一致的冻结指令前缀，
#: 这样热身预填的 KV 才能被首条真实草稿直接复用（否则首条草稿还要重填整段指令）。
WARMUP_TEXT = "Hi"
WARMUP_MAX_TOKENS = 4


def _perf_now() -> float:
    fn = getattr(time, "perf_counter", None)
    return fn() if callable(fn) else time.monotonic()


def _accepts_owner_kw(fn) -> bool:
    """检查目标 acquire/release 是否接受 owner 关键字，兼容测试单参 stub。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
        if param.name == "owner" and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
    return False


def _turbo_prompt(source_text: str, target_lang: str) -> str:
    """字节级冻结的极简提示词：同一 `target_lang` 下前缀永远逐字节一致。"""
    target_name = LANG_NAMES.get((target_lang or "zh").strip().lower(), target_lang or "简体中文")
    return f"译成{target_name}，只输出译文。保留数字、单位和否定，不补全半句。\n\n{source_text.rstrip()}"


def resolve_turbo_spec(cfg: AppConfig) -> tuple[ServerSpec | None, str]:
    """与 `LlamaTranslator` 同一套 GGUF 路径解析（优先 q4，其次当前配置档位）。

    模块级公开入口：主界面预热与运行时 L0 必须共用它，保证拿到逐字段相同的
    ``ServerSpec``，绝不双开第二个 ``llama-server``。
    """
    if cfg is None:
        return None, ""
    files = getattr(cfg.local_mt, "files", None) or {}
    configured = str(getattr(cfg.local_mt, "model", "") or "").strip()
    candidates: list[str] = []
    for tag in (PREFERRED_TAG, configured):
        if tag and tag not in candidates:
            candidates.append(tag)
    fallback: tuple[ServerSpec, str] | None = None
    for tag in candidates:
        entry = str(files.get(tag, "") or "").strip()
        if not entry:
            continue
        path = Path(entry)
        if not path.is_absolute():
            path = Path(cfg.asr.local_model_root) / path
        params = cfg.local_mt.parameters(tag)
        spec = ServerSpec(
            bin=llama_runtime.server_bin(cfg),
            model=path,
            ctx=int(params.ctx or 8192),
            threads=int(params.threads or 0),
            port=int(getattr(cfg.local_mt, "port", 0) or 0),
            idle_s=TURBO_IDLE_S,  # 必须与 LlamaTranslator 一致，key() 才相同
        )
        if not spec.missing():
            return spec, tag
        if fallback is None:
            fallback = (spec, tag)
    return fallback if fallback is not None else (None, "")


class AsyncLocalTurboClient:
    """本地 L0 极速草稿客户端（契约 3）。"""

    def __init__(
        self,
        cfg: AppConfig,
        *,
        target_lang: str = "zh",
        timeout_s: float = 3.0,
        transport=None,
        base_url: str = "",
    ) -> None:
        self._cfg = cfg
        self._target_lang = (target_lang or "zh").strip().lower() or "zh"
        try:
            self._timeout_s = float(timeout_s)
        except (TypeError, ValueError):
            self._timeout_s = 3.0
        if self._timeout_s <= 0:
            self._timeout_s = 3.0
        self._transport = transport
        self._base_url = (base_url or "").rstrip("/")
        self._tag = ""
        self._spec: ServerSpec | None = None
        self._server = None
        self._disabled = True
        self._ready = False
        self._state = STATE_DISABLED
        self._last_error = ""
        self._warm_lock = asyncio.Lock()
        self._gen = 0
        self._lifecycle_gen = 0
        self._draft_task: asyncio.Task | None = None
        self._fail_streak = 0
        self._circuit_open_until = 0.0
        self._closed = False
        self._warm_task: asyncio.Task | None = None
        self._probe_task: asyncio.Task | None = None

        # 一条长连接反复用；trust_env=False：本机回环不能被系统代理接管。
        options: dict = dict(
            trust_env=False,
            http2=False,
            timeout=httpx.Timeout(self._timeout_s, connect=1.0),
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=2),
            transport=transport,
        )
        if self._base_url:
            options["base_url"] = self._base_url
        self._client = httpx.AsyncClient(**options)

        # 构造期绝不抛异常：缺 GGUF / 配置畸形都只是"本地增压不可用"。
        try:
            self._configure(cfg)
        except Exception as exc:
            self._last_error = f"{type(exc).__name__}: {exc}"
            self._disabled = True
            self._ready = False
            self._state = STATE_DISABLED

    # ------------------------------------------------------------------ 配置/模型解析

    def _configure(self, cfg: AppConfig) -> None:
        if cfg is None:
            self._last_error = "缺少配置"
            self._state = STATE_DISABLED
            return
        spec, tag = self._resolve_spec(cfg)
        if spec is None:
            self._state = STATE_DISABLED
            return
        self._spec = spec
        self._tag = tag
        # 与 LlamaTranslator 相同的保护：识别与翻译不能抢同一个写死的端口。
        asr_port = int(getattr(cfg.local_inference, "llama_port", 0) or 0)
        if asr_port and asr_port == int(spec.port):
            self._last_error = "本地识别与本地翻译不能共用同一个 llama-server 端口"
            self._state = STATE_DISABLED
            return
        missing = spec.missing()
        if missing:
            self._last_error = "找不到本地 L0 模型文件：" + "、".join(missing)
            self._state = STATE_DISABLED
            return
        self._disabled = False
        self._state = STATE_COLD

    @staticmethod
    def _resolve_spec(cfg: AppConfig) -> tuple[ServerSpec | None, str]:
        """委托模块级 :func:`resolve_turbo_spec`，保持旧调用方兼容。"""
        return resolve_turbo_spec(cfg)

    def _current_base(self) -> str:
        if self._base_url:
            return self._base_url
        server = self._server
        return str(getattr(server, "base", "") or "").rstrip("/") if server is not None else ""

    @staticmethod
    def _is_alive(server) -> bool:
        if server is None:
            return False
        if not hasattr(server, "alive"):
            return True
        try:
            return bool(server.alive())
        except Exception:
            return False

    def _server_alive(self) -> bool:
        if self._server is None:
            return True
        return self._is_alive(self._server)

    def _acquire_from_runtime(self):
        fn = llama_runtime.acquire
        if _accepts_owner_kw(fn):
            return fn(self._spec, owner=self)
        return fn(self._spec)

    def _release_one(self, server) -> None:
        if server is None:
            return
        fn = llama_runtime.release
        try:
            if _accepts_owner_kw(fn):
                fn(server, owner=self)
            else:
                fn(server)
        except Exception:
            pass

    def _release_server_handle(self) -> None:
        """原子摘除当前持有的 server 并归还给 llama_runtime；重复调用幂等。"""
        server, self._server = self._server, None
        if server is not None:
            self._release_one(server)

    def _record_failure(self, error: str) -> None:
        """连续 3 次网络/连接/5xx/进程死亡失败触发 30s 熔断，避免继续撞死端口。"""
        if self._closed or not error or error in ("not_ready", "empty", "superseded", "busy"):
            return
        alive = self._server_alive()
        if self._server is not None and not alive:
            # 进程死亡立即下线，允许后续通过 maybe_recover / warmup 重建
            self._ready = False
            if self._state == STATE_READY:
                self._state = STATE_COLD
        network_failure = (
            error.startswith(
                (
                    "ConnectError",
                    "ConnectTimeout",
                    "ReadTimeout",
                    "WriteTimeout",
                    "PoolTimeout",
                    "timeout:",
                    "http_5",
                )
            )
            or "ConnectError" in error
            or "Timeout" in error
        )
        if not (network_failure or not alive):
            return
        self._fail_streak += 1
        if self._fail_streak >= CIRCUIT_FAIL_THRESHOLD:
            self._circuit_open_until = time.monotonic() + CIRCUIT_COOLDOWN_S
            self._ready = False
            self._state = STATE_OPEN

    # ------------------------------------------------------------------ 状态与非阻塞恢复

    @property
    def state(self) -> str:
        """只读状态快照，不产生任何副作用。"""
        if self._closed:
            return STATE_CLOSED
        if self._disabled:
            return STATE_DISABLED
        if self._state == STATE_HALF_OPEN:
            return STATE_HALF_OPEN
        if self._state == STATE_OPEN:
            return STATE_OPEN
        if self._ready and self._server_alive():
            return STATE_READY
        return STATE_COLD

    @property
    def ready(self) -> bool:
        """热机就绪、进程存活且未熔断时为 True；只读、无阻塞、无启动副作用。"""
        if self._closed or self._disabled or not self._ready:
            return False
        if self._state in (STATE_OPEN, STATE_HALF_OPEN):
            return False
        if self._circuit_open_until > 0.0 and time.monotonic() < self._circuit_open_until:
            return False
        if not self._server_alive():
            return False
        return True

    @property
    def last_error(self) -> str:
        return self._last_error

    def _on_probe_done(self, task: asyncio.Task) -> None:
        if self._probe_task is task:
            self._probe_task = None
        if not task.cancelled():
            # 消费未取出的异常，避免事件循环报 "Task exception was never retrieved"
            try:
                task.exception()
            except Exception:
                pass

    def maybe_recover(self) -> bool:
        """非阻塞恢复触发入口：熔断到期或进程死亡后至多调度 1 个后台半开探测任务。

        - 已关闭、缺模型、冷却未到期或已有探测/预热在途：立即返回 False；
        - 已就绪：返回 True；
        - 满足恢复条件且原子切换进入半开探测：返回 True（其余并发调用立即返回 False）。
        """
        if self._closed or self._disabled or self._spec is None:
            return False
        if self.ready:
            return True
        if self._probe_task is not None and not self._probe_task.done():
            return False
        if self._warm_task is not None and not self._warm_task.done():
            return False
        now = time.monotonic()
        if self._circuit_open_until > 0.0 and now < self._circuit_open_until:
            return False
        dead_server = self._server is not None and not self._server_alive()
        circuit_expired = self._state == STATE_OPEN and now >= self._circuit_open_until
        if not (circuit_expired or dead_server):
            return False
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False
        prev_state = self._state
        self._state = STATE_HALF_OPEN
        try:
            task = loop.create_task(
                self._run_recovery_probe(),
                name="local-turbo-half-open-probe",
            )
        except Exception:
            self._state = prev_state
            return False
        self._probe_task = task
        task.add_done_callback(self._on_probe_done)
        return True

    async def _run_recovery_probe(self) -> bool:
        """唯一后台半开探测任务：成功清零失败并恢复可用，失败重新进入 30s 冷却。"""
        try:
            return await self._ensure_warm(force_probe=True, is_recovery_probe=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    # ------------------------------------------------------------------ 预热与所有权管理

    async def warmup(self) -> bool:
        """后台启动 llama-server（或接回已热进程）并做 1 次极短热身；失败只返回 False。"""
        if self._closed:
            self._ready = False
            return False
        if self._disabled or self._spec is None:
            self._ready = False
            return False
        if self.ready:
            return True
        # 单测初次冷启动注入 transport + base_url：不启动真实进程、不发热身请求，直接视为热机。
        if self._state == STATE_COLD and self._transport is not None and self._base_url:
            self._ready = True
            self._state = STATE_READY
            self._last_error = ""
            return True
        # 熔断后显式重入预热或已有句柄需验证：强制走热身探测路径
        force_probe = self._state in (STATE_OPEN, STATE_HALF_OPEN)
        return await self._ensure_warm(force_probe=force_probe, is_recovery_probe=False)

    async def _ensure_warm(self, *, force_probe: bool, is_recovery_probe: bool) -> bool:
        """在 _warm_lock 内统一管理获取、复用、热身与释放，严守所有权平衡。"""
        async with self._warm_lock:
            if self._closed:
                self._release_server_handle()
                self._ready = False
                self._state = STATE_CLOSED
                return False
            if self._disabled or self._spec is None:
                self._ready = False
                self._state = STATE_DISABLED
                return False
            if self.ready:
                return True
            if (
                not force_probe
                and self._state == STATE_COLD
                and self._transport is not None
                and self._base_url
            ):
                self._ready = True
                self._state = STATE_READY
                self._last_error = ""
                return True

            life_gen = self._lifecycle_gen
            cur_task = asyncio.current_task()
            if not is_recovery_probe:
                self._warm_task = cur_task
            try:
                need_server = not (self._transport is not None and self._base_url)
                if need_server:
                    existing = self._server
                    if existing is not None and not self._is_alive(existing):
                        # 废弃句柄先原子摘除再释放，绝不泄漏或双持
                        self._release_server_handle()
                        existing = None
                    if existing is None:
                        server = await self._acquire_server_async(life_gen)
                        if server is None:
                            self._ready = False
                            if not self._closed and (force_probe or is_recovery_probe):
                                self._circuit_open_until = time.monotonic() + CIRCUIT_COOLDOWN_S
                                self._state = STATE_OPEN
                            return False
                        if self._closed or life_gen != self._lifecycle_gen:
                            self._release_one(server)
                            self._ready = False
                            return False
                        if not self._is_alive(server):
                            self._release_one(server)
                            raise RuntimeError("llama-server 进程未存活")
                        if self._server is not None and self._server is not server:
                            self._release_server_handle()
                        self._server = server

                if self._closed or life_gen != self._lifecycle_gen:
                    self._release_server_handle()
                    self._ready = False
                    return False

                await self._send_warm_request()

                # 每个 await 返回后、置 _ready=True 前必须复核 _closed 和代号
                if self._closed or life_gen != self._lifecycle_gen:
                    self._release_server_handle()
                    self._ready = False
                    return False
                if need_server and not self._server_alive():
                    self._release_server_handle()
                    raise RuntimeError("llama-server 热身完成后进程已退出")
            except asyncio.CancelledError:
                self._ready = False
                self._release_server_handle()
                if not self._closed:
                    if force_probe or is_recovery_probe:
                        self._circuit_open_until = time.monotonic() + CIRCUIT_COOLDOWN_S
                        self._state = STATE_OPEN
                    else:
                        self._state = STATE_COLD
                raise
            except Exception as exc:
                self._last_error = f"{type(exc).__name__}: {exc}"
                self._ready = False
                self._release_server_handle()
                if not self._closed:
                    if force_probe or is_recovery_probe:
                        self._circuit_open_until = time.monotonic() + CIRCUIT_COOLDOWN_S
                        self._state = STATE_OPEN
                    else:
                        self._state = STATE_COLD
                return False
            finally:
                if not is_recovery_probe and self._warm_task is cur_task:
                    self._warm_task = None

            if self._closed or life_gen != self._lifecycle_gen:
                self._release_server_handle()
                self._ready = False
                return False
            self._fail_streak = 0
            self._circuit_open_until = 0.0
            self._ready = True
            self._state = STATE_READY
            self._last_error = ""
            return True

    async def _acquire_server_async(self, life_gen: int):
        """把同步阻塞的 `llama_runtime.acquire` 丢进线程；取消/关闭/晚归统一归还。"""
        guard = threading.Lock()
        state: dict = {"abandoned": False, "server": None}

        def _acquire():
            server = self._acquire_from_runtime()
            with guard:
                abandoned = bool(
                    state["abandoned"]
                    or self._closed
                    or life_gen != self._lifecycle_gen
                )
                if not abandoned:
                    state["server"] = server
            if abandoned:
                self._release_one(server)
                return None
            return server

        try:
            server = await asyncio.to_thread(_acquire)
        except asyncio.CancelledError:
            with guard:
                state["abandoned"] = True
                late, state["server"] = state["server"], None
            if late is not None:
                self._release_one(late)
            raise

        with guard:
            if self._closed or life_gen != self._lifecycle_gen:
                state["abandoned"] = True
                late, state["server"] = state["server"], None
            else:
                late = None
                state["server"] = None
        if late is not None:
            self._release_one(late)
            return None
        return server

    async def _send_warm_request(self) -> None:
        base = self._current_base()
        if not base:
            raise RuntimeError("llama-server 没有可用的基地址")
        # 必须与真实草稿同一冻结指令前缀（target_lang 取构造期值，与 stream_draft 空参回退
        # 到 self._target_lang 的结果一致），否则热身预填的 KV 对不上首条真实草稿。
        warm_prompt = _turbo_prompt(WARMUP_TEXT, self._target_lang)
        payload = {
            "model": self._tag,
            "messages": [{"role": "user", "content": warm_prompt}],
            "stream": True,
            "temperature": 0.0,
            "max_tokens": WARMUP_MAX_TOKENS,
        }
        timeout = httpx.Timeout(max(self._timeout_s, WARMUP_TIMEOUT_FLOOR_S), connect=1.0)
        async with self._client.stream(
            "POST", f"{base}/v1/chat/completions", json=payload, timeout=timeout
        ) as response:
            response.raise_for_status()
            # 必须把流读完：llama-server 在生成第一个 token 前才完成固定指令的预填充，
            # 中途断开等于没热身。
            async for _line in response.aiter_lines():
                pass

    # ------------------------------------------------------------------ 草稿流（单槽抢占）

    def _clear_draft_slot(self, task: asyncio.Task) -> None:
        if self._draft_task is task:
            self._draft_task = None

    async def stream_draft(
        self,
        *,
        source_text: str,
        target_lang: str = "",
        on_delta: Callable[[str], None] | None = None,
        timeout_s: float | None = None,
    ) -> StreamResult:
        """只译短前缀、永不带历史上下文；未就绪立即返回 `error='not_ready'`。

        单槽互斥：新请求立即登记最新代号并取消上一条在途流，保留旧任务句柄直到其
        真正退出（等待上限 60ms）。旧流超时未退出则放弃本次抢跑并记 `busy`，绝不让
        第二个流进入单槽；过时代绝不发包；外部取消永远优先上抛 `CancelledError`。
        """
        result = StreamResult(route="local_l0")
        if not self.ready or not self._current_base():
            if self._state == STATE_OPEN:
                self.maybe_recover()
            result.error = "not_ready"
            return result
        text = (source_text or "").strip()
        if not text:
            result.error = "empty"
            return result
        lang = (target_lang or "").strip().lower() or self._target_lang

        # 立即原子登记最新代号，并通知旧流取消（但保留旧句柄直到其真正 done）。
        self._gen += 1
        gen = self._gen
        prev = self._draft_task
        if prev is not None and not prev.done() and not prev.cancelling():
            prev.cancel()

        # 串行等待单槽退出：绝不在会阻塞旧任务 finally 的锁内 await。
        t_slot_enter = _perf_now()
        deadline = time.monotonic() + PREEMPT_WAIT_S
        while True:
            if self._closed or not self.ready:
                result.error = "not_ready"
                return result
            if gen != self._gen:
                result.error = "superseded"
                return result

            current = self._draft_task
            if current is None or current.done():
                if current is not None and current.done() and self._draft_task is current:
                    self._draft_task = None
                break

            if not current.cancelling():
                current.cancel()

            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                result.error = "busy"
                result.wait_ms = (_perf_now() - t_slot_enter) * 1000.0
                return result

            try:
                await asyncio.wait_for(asyncio.shield(current), timeout=remaining)
            except asyncio.TimeoutError:
                if gen != self._gen:
                    result.error = "superseded"
                    return result
                if not current.done():
                    result.error = "busy"
                    result.wait_ms = (_perf_now() - t_slot_enter) * 1000.0
                    return result
            except asyncio.CancelledError:
                cur = asyncio.current_task()
                if cur is not None and cur.cancelling() > 0:
                    raise
                # current 因被取消而结束，继续下一轮复核代号与槽位
            except BaseException:
                # current 异常结束，继续下一轮复核代号与槽位
                pass

        slot_wait_ms = (_perf_now() - t_slot_enter) * 1000.0
        result.slot_wait_ms = slot_wait_ms  # type: ignore[attr-defined]

        # 最终发包前无 await 间隙：原子复核代号、关闭与就绪状态后独占单槽。
        if self._closed or not self.ready:
            result.error = "not_ready"
            return result
        if gen != self._gen:
            result.error = "superseded"
            return result
        if self._draft_task is not None and not self._draft_task.done():
            result.error = "busy"
            return result

        task = asyncio.create_task(
            self._run_draft(
                gen,
                source_text=text,
                target_lang=lang,
                on_delta=on_delta,
                timeout_s=timeout_s,
                result=result,
            ),
            name=f"local-turbo-draft-{gen}",
        )
        self._draft_task = task
        task.add_done_callback(self._clear_draft_slot)
        try:
            return await task
        except asyncio.CancelledError:
            cur = asyncio.current_task()
            ext_cancelled = cur is not None and cur.cancelling() > 0
            if not task.done() and not task.cancelling():
                task.cancel()
            # 等子任务收尾（关闭 HTTP 流）再决定去向，保证不留挂起任务。
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    if cur is not None and cur.cancelling() > 0:
                        ext_cancelled = True
                        # 外部取消仍需让底层子任务完成清理
                        try:
                            await task
                        except BaseException:
                            pass
                        break
                    if task.done():
                        break
                except BaseException:
                    break
            if self._draft_task is task and task.done():
                self._draft_task = None
            if cur is not None and cur.cancelling() > 0:
                ext_cancelled = True
            if ext_cancelled:
                # 外部取消（云端接管 / 管线停机）永远原样上抛，绝不因 gen 变化吞掉。
                raise
            if gen != self._gen:
                # 被更新的 L0 请求抢占：安静返回给旧调用方，不抛取消。
                result.error = result.error or "superseded"
                return result
            raise
        finally:
            if self._draft_task is task and task.done():
                self._draft_task = None

    async def _run_draft(
        self,
        gen: int,
        *,
        source_text: str,
        target_lang: str,
        on_delta: Callable[[str], None] | None,
        timeout_s: float | None,
        result: StreamResult,
    ) -> StreamResult:
        if self._closed:
            result.error = "not_ready"
            return result
        if gen != self._gen:
            result.error = "superseded"
            return result
        base = self._current_base()
        if not base:
            result.error = "not_ready"
            return result
        # 兜底回退构造期 target_lang：保证与 warmup 的提示词前缀逐字节一致。
        prompt = _turbo_prompt(source_text, target_lang or self._target_lang)
        # 字节级冻结请求体：只有这 5 个键，严禁加 context / terms / system / 历史。
        payload = {
            "model": self._tag,
            "messages": [{"role": "user", "content": prompt}],
            "stream": True,
            "temperature": 0.0,
            "max_tokens": TURBO_MAX_TOKENS,
        }
        try:
            read_timeout = self._timeout_s if timeout_s is None else float(timeout_s)
        except (TypeError, ValueError):
            read_timeout = self._timeout_s
        if read_timeout <= 0:
            read_timeout = self._timeout_s
        timeout = httpx.Timeout(read_timeout, connect=1.0)

        parts: list[str] = []
        finish_reason = ""
        t_send = _perf_now()
        t_first: float | None = None
        try:
            async with self._client.stream(
                "POST", f"{base}/v1/chat/completions", json=payload, timeout=timeout
            ) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if self._closed or gen != self._gen:
                        break  # 已被新草稿抢占或关闭：尽快放手
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if not raw:
                        continue
                    if raw == "[DONE]":
                        break
                    packet = json.loads(raw)
                    if not isinstance(packet, dict):
                        raise ValueError("unexpected chunk")
                    if packet.get("error"):
                        result.error = f"stream_error: {packet['error']}"
                        break
                    choices = packet.get("choices") or [{}]
                    choice = choices[0] or {}
                    delta = (choice.get("delta") or {}).get("content") or ""
                    if delta:
                        if self._closed or gen != self._gen:
                            break
                        parts.append(delta)
                        now = _perf_now()
                        if t_first is None:
                            t_first = now
                            result.ttft_ms = (t_first - t_send) * 1000.0
                        cleaned = _clean("".join(parts))
                        # 发布增量前再次核对代号与关闭状态，防止旧流增量污染最新草稿。
                        if (
                            cleaned
                            and on_delta is not None
                            and gen == self._gen
                            and not self._closed
                        ):
                            try:
                                on_delta(cleaned)
                            except Exception:
                                pass  # 回调异常不影响草稿流
                    reason = choice.get("finish_reason")
                    if reason:
                        finish_reason = str(reason)
        except asyncio.CancelledError:
            # 取消必须原样上抛：绝不被 except Exception 吞掉。
            raise
        except httpx.HTTPStatusError as exc:
            result.error = f"http_{exc.response.status_code}"
        except httpx.TimeoutException as exc:
            result.error = f"timeout: {type(exc).__name__}"
        except httpx.RequestError as exc:
            result.error = f"{type(exc).__name__}: {exc}"
        except Exception as exc:
            result.error = f"{type(exc).__name__}: {exc}"
        finally:
            t_end = _perf_now()
            result.text = _clean("".join(parts)) if parts else ""
            if t_first is not None:
                result.decode_ms = (t_end - t_first) * 1000.0
            if finish_reason:
                result.finish_reason = finish_reason
            result.complete = bool(
                not result.error
                and finish_reason == "stop"
                and bool((result.text or "").strip())
            )
            if result.error:
                self._last_error = result.error
        if gen != self._gen and not result.error:
            result.error = "superseded"
            return result
        # 草稿被 48 token 截断（length）是正常现象，不算错误；其他异常收尾才记错。
        if finish_reason and finish_reason not in ("stop", "length") and not result.error:
            result.error = f"finish_reason:{finish_reason}"
        if result.error:
            self._record_failure(result.error)
        elif result.text:
            self._fail_streak = 0
            self._circuit_open_until = 0.0
        return result

    # ------------------------------------------------------------------ 收尾

    async def aclose(self) -> None:
        """先终止后台探测与草稿流、关闭 HTTP 连接池，再释放 llama-server 引用；可幂等多次调用。"""
        self._closed = True
        self._ready = False
        self._state = STATE_CLOSED
        self._lifecycle_gen += 1
        self._gen += 1  # 让在途草稿循环立即放手

        # 1) 内部后台半开探测任务：主动取消并等待彻底退出，绝不留悬空任务。
        probe = self._probe_task
        if probe is not None and probe is not asyncio.current_task() and not probe.done():
            probe.cancel()
            try:
                await asyncio.wait_for(
                    asyncio.gather(probe, return_exceptions=True), timeout=0.5
                )
            except BaseException:
                pass
        if self._probe_task is probe and (probe is None or probe.done()):
            self._probe_task = None

        # 2) 外部调用的 warmup() 任务：短等其自行感知 _closed 后归还句柄并返回 False。
        warm = self._warm_task
        if warm is not None and warm is not asyncio.current_task() and not warm.done():
            try:
                await asyncio.wait_for(asyncio.shield(warm), timeout=0.3)
            except BaseException:
                pass

        # 3) 单槽草稿任务：取消并等待彻底退出，保证关闭后无遗留任务。
        task = self._draft_task
        if task is not None and not task.done() and not task.cancelling():
            task.cancel()
            try:
                await asyncio.wait_for(
                    asyncio.gather(task, return_exceptions=True), timeout=0.5
                )
            except BaseException:
                pass

        try:
            await self._client.aclose()
        finally:
            # 若仍有慢清理草稿任务，关闭 HTTP 连接池后再给一次短等收尾。
            if task is not None and not task.done():
                try:
                    await asyncio.wait_for(
                        asyncio.gather(task, return_exceptions=True), timeout=0.5
                    )
                except BaseException:
                    pass
            if self._draft_task is task and (task is None or task.done()):
                self._draft_task = None
            self._release_server_handle()


__all__ = [
    "AsyncLocalTurboClient",
    "_turbo_prompt",
    "resolve_turbo_spec",
    "PREFERRED_TAG",
    "TURBO_MAX_TOKENS",
]
