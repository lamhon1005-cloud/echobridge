"""阿里云百炼（DashScope）极速顺句翻译异步客户端：qwen-mt-flash / qwen-flash。

与 ``AsyncDeepSeekClient`` 保持逐字一致的鸭子接口，直接复用
``StreamResult`` 与 ``frozen_system``（绝不重新定义同名 dataclass）。

四条实测铁律（违反任一条都会报错或译文变复读机）：
  1. ``trust_env=False``：国内直连北京，绝不走本机海外代理（否则 120ms 变 600ms+）；
  2. ``qwen-mt-flash`` 严禁发 ``role="system"`` 消息（会 HTTP 400
     ``Role must be in [user, assistant]``），只能发单条 user + ``translation_options``；
  3. ``qwen-flash`` 的前缀续写字段叫 ``"partial": True``（不是 DeepSeek 的
     ``"prefix"``），关思考叫 ``"enable_thinking": False``；
  4. SSE 必须做累计前缀防御去重：``qwen-mt-plus`` 等模型会发累计全文，直接
     append 会拼成复读机。

双路由：
  - 无已锁亮字前缀（``committed_target`` 为空）→ ``qwen-mt-flash``（route
    ``"qwen_mt_flash"``）：首字 135–160ms、整句 210–268ms；
  - 有前缀 / RETRY_NEG / RETRY_TERMS / COMPLETE_TAIL / RETRY_COMPLETE 重试 /
    降级 → ``qwen-flash`` 原生前缀续写（route ``"qwen_flash_prefix"`` 或
    ``"qwen_flash"``）：首字 201–272ms。
  - ``qwen-mt-flash`` 返回 400/404 时当次无缝降级到 ``qwen-flash``；仅 404 或
    明确模型不存在/模型不支持才永久禁用。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Sequence
import json
import time

import httpx

from .deepseek_async import (
    MT_REQUEST_CTX,
    SUPPORTED_TARGET_LANGS,
    StreamResult,
    add_attempt_observer,
    build_attempt_event,
    emit_attempt_event,
    frozen_system,
    next_attempt_id,
    remove_attempt_observer,
    resolve_deadline,
    sanitize_attempt_record,
)
from .glossary import TermHint

BASE_URLS = {
    "beijing": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "singapore": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
}

# 专给 qwen-mt-flash 的 translation_options 用的语种英文名。
MT_LANG_NAMES = {
    "zh": "Chinese",
    "en": "English",
    "ja": "Japanese",
    "ko": "Korean",
    "yue": "Cantonese",
    "fr": "French",
    "de": "German",
    "es": "Spanish",
    "ru": "Russian",
    "auto": "auto",
}

# 统一补译与纠错标签（包含 COMPLETE_TAIL 与兼容别名 RETRY_COMPLETE）。
_PREFIX_MODEL_TAGS = frozenset(
    {"RETRY_NEG", "RETRY_TERMS", "COMPLETE_TAIL", "RETRY_COMPLETE"}
)


# ---------------------------------------------------------------------------
# 输出预算与失控扩写（runaway）防护
# ---------------------------------------------------------------------------

_MT_MAX_TOKENS_FLOOR = 96
_MT_MAX_TOKENS_CAP = 768
_PREFIX_MAX_TOKENS_FLOOR = 96
_PREFIX_MAX_TOKENS_CAP = 1024


def max_tokens_for(source_text: str, *, prefix_route: bool = True) -> int:
    """按源文长度给出 max_tokens 预算（下限保短句、上限防 runaway 失控）。"""
    n = len(source_text or "")
    if prefix_route:
        return max(_PREFIX_MAX_TOKENS_FLOOR, min(_PREFIX_MAX_TOKENS_CAP, n * 3 + 64))
    return max(_MT_MAX_TOKENS_FLOOR, min(_MT_MAX_TOKENS_CAP, n * 2 + 64))


def output_char_ceiling(source_text: str, target_lang: str = "zh") -> int:
    """单次流式输出的合理字符上限；越界视为 runaway（扩写/复读）。"""
    n = len(source_text or "")
    key = (target_lang or "").strip().lower()
    if key == "zh":
        # 实测 EN→ZH 正常最大 1.54×（138→91 字符），留足 >1.3× 余量。
        return max(160, n * 2 + 80)
    # ZH→EN（及其它目标语）存在解释型扩写：实测 17→253、50→327 字符。
    return max(320, n * 8 + 120)


def _is_permanent_mt_flash_error(status: int, raw_body: str) -> bool:
    """判断 qwen-mt-flash 的 400/404 是否应永久禁用该模型。

    规则：
      - 404 始终永久禁用；
      - 400 仅当明确指向模型不存在/未开通/模型不支持时永久禁用；
      - 内容审核（DataInspectionFailed）或带参数/选项/语言等非模型对象的
        宽泛 unsupported 报错仅当次降级，绝不永久禁用。
    """
    if status == 404:
        return True
    raw = (raw_body or "").strip()
    if not raw:
        return False
    err_code = ""
    err_msg = ""
    try:
        parsed = json.loads(raw)
    except Exception:
        parsed = None
    if isinstance(parsed, dict):
        err_obj = parsed.get("error")
        if isinstance(err_obj, dict):
            err_code = str(err_obj.get("code") or "").strip().lower()
            err_msg = str(err_obj.get("message") or "").strip().lower()
        if not err_code:
            err_code = str(parsed.get("code") or "").strip().lower()
        if not err_msg:
            err_msg = str(parsed.get("message") or "").strip().lower()
    else:
        err_msg = raw.lower()

    if err_code in (
        "model_not_found",
        "modelnotfound",
        "invalid_model",
        "invalidmodel",
        "model_not_supported",
        "modelnotsupported",
        "accessdenied",
        "access_denied",
        "forbidden",
    ):
        return True

    explicit_model_tokens = (
        "model_not_found",
        "invalid_model",
        "model_not_supported",
        "model does not exist",
        "model not found",
        "unsupported model",
        "model is not supported",
        "model not supported",
        "model does not support",
        "not support model",
        "model unavailable",
        "no access to model",
        "does not exist",
        "access denied",
        "not activated",
    )
    if any(tok in err_msg for tok in explicit_model_tokens):
        return True
    if "model" in err_msg and any(
        tok in err_msg for tok in ("unsupported", "not support", "unavailable", "not found")
    ):
        return True
    # 兼容仅返回裸 "unsupported"（未指明参数/字段/语言等非模型对象）的简洁响应。
    if err_msg == "unsupported":
        return True
    return False


class _MtFlashUnavailable(Exception):
    """qwen-mt-flash 返回 400/404：当次请求立即降级走 qwen-flash。"""

    def __init__(
        self,
        status: int,
        permanent: bool = False,
        *,
        attempt_id: str = "",
        attempt_record: dict | None = None,
    ) -> None:
        super().__init__(f"qwen-mt-flash unavailable: http_{status}")
        self.status = status
        self.permanent = bool(permanent)
        self.attempt_id = attempt_id
        self.attempt_record = attempt_record


class AsyncDashScopeClient:
    """异步阿里云百炼极速翻译客户端（qwen-mt-flash 直译 + qwen-flash 前缀续写）。"""

    def __init__(
        self,
        api_key: str,
        *,
        region: str = "beijing",
        mt_model: str = "qwen-mt-flash",
        prefix_model: str = "qwen-flash",
        timeout_s: float = 8.0,
        transport=None,
        max_turns: int = 12,
        compact_keep: int = 4,
    ) -> None:
        self._region = (region or "beijing").strip().lower()
        base_url = BASE_URLS.get(self._region, BASE_URLS["beijing"])
        self._mt_model = (mt_model or "").strip()
        self._prefix_model = (prefix_model or "").strip() or "qwen-flash"
        self._timeout_s = float(timeout_s)
        self._timeout = httpx.Timeout(timeout_s, connect=4.0)
        self._max_turns = int(max_turns)
        self._compact_keep = int(compact_keep)
        self._turns: list[tuple[str, str]] = []
        self._turn_meta: list[tuple[int | None, int | None]] = []
        # qwen-mt-flash 不可用（404 / 明确模型不支持）后永久走 qwen-flash。
        self._mt_flash_disabled = False
        self._next_warm_at = 0.0
        self._warm_result = True
        self._warm_lock = asyncio.Lock()

        self._client = httpx.AsyncClient(
            base_url=base_url,
            http2=True,
            trust_env=False,  # 铁律：国内直连，绝不走本机海外代理！
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            timeout=httpx.Timeout(timeout_s, connect=4.0),
            limits=httpx.Limits(
                max_connections=16,
                max_keepalive_connections=8,
                keepalive_expiry=180.0,
            ),
            transport=transport,
        )

    # ------------------------------------------------------------------ 会话历史

    @property
    def history(self) -> tuple[tuple[str, str], ...]:
        return tuple(self._turns)

    def _sync_turn_meta(self) -> None:
        diff = len(self._turns) - len(self._turn_meta)
        if diff > 0:
            self._turn_meta.extend([(None, None)] * diff)
        elif diff < 0:
            self._turn_meta = self._turn_meta[: len(self._turns)]

    def add_turn(
        self,
        heard: str,
        target: str,
        *,
        row_id: int | None = None,
        rev: int | None = None,
    ) -> None:
        """追加一轮 (原文, 译文)；支持按 row_id/rev 去重与防旧版回写，块级滑动保留。"""
        self._sync_turn_meta()
        rid = int(row_id) if row_id is not None else None
        rv = int(rev) if rev is not None else None
        if rid is not None:
            for idx in range(len(self._turn_meta) - 1, -1, -1):
                old_rid, old_rev = self._turn_meta[idx]
                if old_rid == rid:
                    if rv is not None and old_rev is not None and rv < old_rev:
                        return
                    del self._turns[idx]
                    del self._turn_meta[idx]
        self._turns.append((heard, target))
        self._turn_meta.append((rid, rv))
        if len(self._turns) > self._max_turns:
            if self._compact_keep > 0:
                self._turns = self._turns[-self._compact_keep:]
                self._turn_meta = self._turn_meta[-self._compact_keep:]
            else:
                self._turns = []
                self._turn_meta = []

    def revoke_row(self, row_id: int) -> bool:
        """按 row_id 撤销旧行上下文，避免已修订或已撤回的旧译继续污染后续请求。"""
        self._sync_turn_meta()
        rid = int(row_id)
        removed = False
        new_turns: list[tuple[str, str]] = []
        new_meta: list[tuple[int | None, int | None]] = []
        for turn, meta in zip(self._turns, self._turn_meta):
            if meta[0] == rid:
                removed = True
                continue
            new_turns.append(turn)
            new_meta.append(meta)
        if removed:
            self._turns = new_turns
            self._turn_meta = new_meta
        return removed

    def replace_turn(
        self,
        row_id: int,
        heard: str,
        target: str,
        *,
        rev: int | None = None,
    ) -> bool:
        """就地替换指定 row_id 的上下文；若不存在则追加（返回 False）。"""
        self._sync_turn_meta()
        rid = int(row_id)
        rv = int(rev) if rev is not None else None
        target_idx = -1
        for idx, (old_rid, _old_rev) in enumerate(self._turn_meta):
            if old_rid == rid:
                target_idx = idx
        if target_idx < 0:
            self.add_turn(heard, target, row_id=rid, rev=rv)
            return False
        old_rev = self._turn_meta[target_idx][1]
        if rv is not None and old_rev is not None and rv < old_rev:
            return False
        self._turns[target_idx] = (heard, target)
        self._turn_meta[target_idx] = (rid, rv if rv is not None else old_rev)
        for idx in range(target_idx - 1, -1, -1):
            if self._turn_meta[idx][0] == rid:
                del self._turns[idx]
                del self._turn_meta[idx]
        return True

    def clear_history(self) -> None:
        self._turns = []
        self._turn_meta = []

    # ------------------------------------------------------------------ 连接管理

    async def warmup(self) -> bool:
        """预热连接：只打 ``GET /models``，25s 节流（失败仅冷却 3s）；并发等待者只发一次。"""
        now = time.monotonic()
        if now < self._next_warm_at:
            return self._warm_result
        async with self._warm_lock:
            now = time.monotonic()
            if now < self._next_warm_at:
                return self._warm_result
            attempt_id = next_attempt_id("dashscope")
            model_name = self._mt_model if (self._mt_model and not self._mt_flash_disabled) else self._prefix_model
            emit_attempt_event(
                build_attempt_event(
                    stage="start",
                    provider="dashscope",
                    kind="warmup",
                    model=model_name,
                    route="warmup",
                    predicted_route="warmup",
                    attempt_id=attempt_id,
                )
            )
            ok = False
            status_code: int | None = None
            http_version = ""
            err_msg = ""
            try:
                budget = min(2.5, self._timeout_s)
                timeout = httpx.Timeout(
                    budget, connect=min(4.0, self._timeout_s)
                )
                async with asyncio.timeout(max(0.05, budget)):
                    response = await self._client.get("/models", timeout=timeout)
                status_code = response.status_code
                http_version = response.http_version
                emit_attempt_event(
                    build_attempt_event(
                        stage="headers",
                        provider="dashscope",
                        kind="warmup",
                        model=model_name,
                        route="warmup",
                        predicted_route="warmup",
                        attempt_id=attempt_id,
                        http_version=http_version,
                        status_code=status_code,
                    )
                )
                ok = 200 <= status_code < 300
                if not ok:
                    err_msg = f"http_{status_code}"
            except asyncio.CancelledError:
                emit_attempt_event(
                    build_attempt_event(
                        stage="cancelled",
                        provider="dashscope",
                        kind="warmup",
                        model=model_name,
                        route="warmup",
                        predicted_route="warmup",
                        attempt_id=attempt_id,
                        http_version=http_version,
                        status_code=status_code,
                        complete=False,
                        error="cancelled",
                    )
                )
                raise
            except Exception as exc:
                ok = False
                err_msg = f"{type(exc).__name__}: {exc}"
            emit_attempt_event(
                build_attempt_event(
                    stage="end" if ok else "error",
                    provider="dashscope",
                    kind="warmup",
                    model=model_name,
                    route="warmup",
                    predicted_route="warmup",
                    attempt_id=attempt_id,
                    http_version=http_version,
                    status_code=status_code,
                    complete=ok,
                    error=err_msg,
                )
            )
            self._warm_result = ok
            # 成功节流 25s；失败只冷却 3s，避免开机网络未就绪后 25s 都不再预热。
            self._next_warm_at = time.monotonic() + (25.0 if ok else 3.0)
            return ok

    def default_route(self, has_prefix: bool) -> str:
        """流式默认路由名（供 FastMtPipeline 使用，绝不冒充 DeepSeek 路由）。"""
        if has_prefix:
            return "qwen_flash_prefix"
        if self._mt_model and not self._mt_flash_disabled:
            return "qwen_mt_flash"
        return "qwen_flash"

    async def aclose(self) -> None:
        await self._client.aclose()

    # ------------------------------------------------------------------ 请求构造

    def build_messages(
        self,
        *,
        source_text: str,
        committed_target: str = "",
        terms: Iterable[TermHint] = (),
        target_lang: str = "zh",
        source_lang: str = "auto",
        tags: Iterable[str] = (),
        history: Sequence[tuple[str, str]] | None = None,
    ) -> tuple[list[dict], bool]:
        """组装 qwen-flash 的 messages 与 ``has_prefix``。

        system 恒等于 ``frozen_system(...)``；块级滑动历史展开为 user/assistant
        交替；user 末尾按 ``[REQ]`` / ``[PREF]`` / ``[TAG]`` 标注术语与标签，
        与 ``AsyncDeepSeekClient.build_messages`` 逐行一致；前缀续写用百炼的
        ``"partial": True``（不是 ``"prefix"``）。
        """
        turns = self._turns if history is None else list(history)
        messages: list[dict] = [
            {"role": "system", "content": frozen_system(target_lang, source_lang)}
        ]
        for heard, target in turns:
            messages.append({"role": "user", "content": heard})
            messages.append({"role": "assistant", "content": target})

        hints = list(terms or ())
        mandatory = [h for h in hints if h.mandatory]
        preferred = [h for h in hints if not h.mandatory]
        content = source_text.rstrip()
        if mandatory:
            content += "\n[REQ] " + "; ".join(f"{h.source}={h.target}" for h in mandatory)
        if preferred:
            content += "\n[PREF] " + "; ".join(f"{h.source}={h.target}" for h in preferred)
        tag_list = [str(t) for t in (tags or ()) if str(t)]
        if tag_list:
            content += "\n[TAG] " + " ".join(tag_list)
        messages.append({"role": "user", "content": content})

        has_prefix = bool(committed_target)
        if has_prefix:
            messages.append(
                {"role": "assistant", "content": committed_target, "partial": True}
            )
        return messages, has_prefix

    def build_payload(
        self,
        messages: list[dict],
        *,
        source_text: str = "",
    ) -> dict:
        return {
            "model": self._prefix_model,
            "messages": messages,
            "temperature": 0.0,
            "max_tokens": max_tokens_for(source_text, prefix_route=True),
            "stream": True,
            "stream_options": {"include_usage": True},
            "enable_thinking": False,
        }

    # ------------------------------------------------------------------ 流式翻译

    async def stream_translate(
        self,
        *,
        source_text: str,
        committed_target: str = "",
        terms: Iterable[TermHint] = (),
        target_lang: str = "zh",
        source_lang: str = "auto",
        tags: Iterable[str] = (),
        on_delta: Callable[[str], None] | None = None,
        timeout_s: float | None = None,
        history: Sequence[tuple[str, str]] | None = None,
    ) -> StreamResult:
        tag_list = [str(t) for t in (tags or ()) if str(t)]
        term_list = list(terms or ())
        tag_set = set(tag_list)
        retry_mode = bool(tag_set & _PREFIX_MODEL_TAGS)
        target_key = (target_lang or "").strip().lower()
        source_key = (source_lang or "auto").strip().lower()
        if target_key not in SUPPORTED_TARGET_LANGS:
            return StreamResult(
                error=f"unsupported_target_lang:{target_key or 'empty'}",
                complete=False,
            )
        dst_mt_lang = MT_LANG_NAMES.get(target_key, "")
        char_ceiling = output_char_ceiling(source_text, target_key)
        use_mt_flash = (
            bool(self._mt_model)
            and not self._mt_flash_disabled
            and not committed_target
            and not retry_mode
            and bool(dst_mt_lang)
            and dst_mt_lang != "auto"
        )
        predicted_route = (
            "qwen_mt_flash"
            if use_mt_flash
            else ("qwen_flash_prefix" if committed_target else "qwen_flash")
        )
        deadline = resolve_deadline(timeout_s, self._timeout_s)
        prior_attempts: list[dict] = []
        parent_id = ""
        attempt_kind = "stream"

        if use_mt_flash:
            try:
                res = await self._stream_mt_flash(
                    source_text=source_text,
                    terms=term_list,
                    source_lang=source_key,
                    dst_mt_lang=dst_mt_lang,
                    on_delta=on_delta,
                    deadline=deadline,
                    predicted_route=predicted_route,
                    char_ceiling=char_ceiling,
                )
                return res
            except _MtFlashUnavailable as exc:
                # 仅 404 / 明确模型不存在或模型不支持才永久禁用；内容审核与参数错误只当次降级。
                if exc.permanent:
                    self._mt_flash_disabled = True
                if exc.attempt_record is not None:
                    prior_attempts.append(exc.attempt_record)
                parent_id = exc.attempt_id
                attempt_kind = "fallback"
            except asyncio.CancelledError:
                raise

        res = await self._stream_prefix(
            source_text=source_text,
            committed_target=committed_target,
            terms=term_list,
            target_lang=target_key,
            source_lang=source_key,
            tags=tag_list,
            on_delta=on_delta,
            deadline=deadline,
            predicted_route=predicted_route,
            char_ceiling=char_ceiling,
            parent_id=parent_id,
            attempt_kind=attempt_kind,
            history=history,
        )
        if prior_attempts:
            res.attempts = tuple(prior_attempts) + res.attempts
        return res

    async def _stream_mt_flash(
        self,
        *,
        source_text: str,
        terms: Sequence[TermHint],
        source_lang: str,
        dst_mt_lang: str,
        on_delta: Callable[[str], None] | None,
        deadline: float,
        predicted_route: str,
        char_ceiling: int | None = None,
    ) -> StreamResult:
        src_mt_lang = MT_LANG_NAMES.get((source_lang or "auto").strip().lower(), "auto")
        trans_opts: dict = {"source_lang": src_mt_lang, "target_lang": dst_mt_lang}
        term_list: list[dict] = []
        for h in terms or ():
            src = getattr(h, "source", "")
            dst = getattr(h, "target", "")
            if src and dst:
                term_list.append({"source": src, "target": dst})
        term_list = term_list[:32]
        if term_list:
            trans_opts["terms"] = term_list
        payload = {
            "model": self._mt_model,
            "messages": [{"role": "user", "content": source_text.rstrip()}],
            "max_tokens": max_tokens_for(source_text, prefix_route=False),
            "stream": True,
            "stream_options": {"include_usage": True},
            "translation_options": trans_opts,
        }
        return await self._run_stream(
            payload,
            source_text=source_text,
            route="qwen_mt_flash",
            predicted_route=predicted_route,
            deadline=deadline,
            on_delta=on_delta,
            fallback_statuses=(400, 404),
            char_ceiling=char_ceiling,
            attempt_kind="stream",
        )

    async def _stream_prefix(
        self,
        *,
        source_text: str,
        committed_target: str,
        terms: Sequence[TermHint],
        target_lang: str,
        source_lang: str,
        tags: Sequence[str],
        on_delta: Callable[[str], None] | None,
        deadline: float,
        predicted_route: str,
        char_ceiling: int | None = None,
        parent_id: str = "",
        attempt_kind: str = "stream",
        history: Sequence[tuple[str, str]] | None = None,
    ) -> StreamResult:
        messages, has_prefix = self.build_messages(
            source_text=source_text,
            committed_target=committed_target,
            terms=terms,
            target_lang=target_lang,
            source_lang=source_lang,
            tags=tags,
            history=history,
        )
        payload = self.build_payload(messages, source_text=source_text)
        route = "qwen_flash_prefix" if has_prefix else "qwen_flash"
        return await self._run_stream(
            payload,
            source_text=source_text,
            route=route,
            predicted_route=predicted_route,
            deadline=deadline,
            on_delta=on_delta,
            char_ceiling=char_ceiling,
            parent_id=parent_id,
            attempt_kind=attempt_kind,
        )

    async def _run_stream(
        self,
        payload: dict,
        *,
        source_text: str,
        route: str,
        predicted_route: str,
        deadline: float,
        on_delta: Callable[[str], None] | None,
        fallback_statuses: tuple[int, ...] = (),
        char_ceiling: int | None = None,
        parent_id: str = "",
        attempt_kind: str = "stream",
    ) -> StreamResult:
        """发一条 SSE 流式请求并解析结果，全程受共享 deadline 与绝对超时约束。"""
        model_name = str(payload.get("model") or "")
        attempt_id = next_attempt_id("dashscope")
        t_send = time.perf_counter()
        remaining = deadline - t_send

        result = StreamResult(
            route=route,
            actual_model=model_name,
            predicted_route=predicted_route,
            attempt_id=attempt_id,
        )

        if remaining <= 0.0:
            result.error = "TimeoutError: deadline exceeded"
            result.complete = False
            rec = sanitize_attempt_record(
                {
                    "attempt_id": attempt_id,
                    "parent_id": parent_id,
                    "logical_id": str((MT_REQUEST_CTX.get() or {}).get("logical_id") or ""),
                    "provider": "dashscope",
                    "kind": attempt_kind,
                    "model": model_name,
                    "route": route,
                    "predicted_route": predicted_route,
                    "status_code": None,
                    "http_version": "",
                    "finish_reason": "",
                    "bytes_received": 0,
                    "delta_chunks": 0,
                    "ttft_ms": None,
                    "decode_ms": None,
                    "elapsed_ms": 0.0,
                    "complete": False,
                    "outcome": "error",
                    "error": result.error,
                    "stages": ("error",),
                    "t_start_mono": t_send,
                    "t_end_mono": t_send,
                }
            )
            emit_attempt_event(
                build_attempt_event(
                    stage="error",
                    provider="dashscope",
                    kind=attempt_kind,
                    model=model_name,
                    route=route,
                    predicted_route=predicted_route,
                    attempt_id=attempt_id,
                    parent_id=parent_id,
                    complete=False,
                    error=result.error,
                    t_mono=t_send,
                )
            )
            result.attempts = (rec,)
            return result

        rem = max(0.001, remaining)
        timeout = httpx.Timeout(
            rem,
            connect=min(4.0, rem),
            read=rem,
            write=min(4.0, rem),
            pool=min(4.0, rem),
        )

        error_body = ""
        joined = ""
        t_first: float | None = None
        prompt_tokens = 0
        cache_hit_tokens = 0
        finish_reason = ""
        runaway = False
        bytes_received = 0
        delta_chunks = 0
        saw_done = False
        status_code: int | None = None
        http_version = ""
        stages: list[str] = ["start"]

        emit_attempt_event(
            build_attempt_event(
                stage="start",
                provider="dashscope",
                kind=attempt_kind,
                model=model_name,
                route=route,
                predicted_route=predicted_route,
                attempt_id=attempt_id,
                parent_id=parent_id,
                t_mono=t_send,
            )
        )

        ctx = None
        try:
            try:
                async with asyncio.timeout(remaining):
                    ctx = self._client.stream(
                        "POST", "/chat/completions", json=payload, timeout=timeout
                    )
                    response = await ctx.__aenter__()
                    status_code = response.status_code
                    http_version = response.http_version
                    result.http_version = http_version
                    stages.append("headers")
                    emit_attempt_event(
                        build_attempt_event(
                            stage="headers",
                            provider="dashscope",
                            kind=attempt_kind,
                            model=model_name,
                            route=route,
                            predicted_route=predicted_route,
                            attempt_id=attempt_id,
                            parent_id=parent_id,
                            http_version=http_version,
                            status_code=status_code,
                        )
                    )
                    # raise_for_status 前先读回错误体：退出 stream 上下文后响应流已关闭，
                    # 无法再判断 400 是内容审核/参数错误（临时）还是模型不支持（永久）。
                    if response.status_code >= 400:
                        try:
                            raw_err = await response.aread()
                            bytes_received += len(raw_err or b"")
                            error_body = (response.text or "")[:600]
                        except Exception:
                            error_body = ""
                    response.raise_for_status()
                    async for line in response.aiter_lines():
                        if line:
                            bytes_received += len(line.encode("utf-8"))
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if not data:
                            continue
                        if data == "[DONE]":
                            saw_done = True
                            continue  # [DONE] 之后继续读完，让连接可复用。
                        event = json.loads(data)
                        if not isinstance(event, dict):
                            raise ValueError(f"unexpected chunk: {data[:80]}")
                        if event.get("error"):
                            result.error = result.error or f"stream_error: {event['error']}"
                        usage = event.get("usage")
                        if isinstance(usage, dict):
                            prompt_tokens = int(usage.get("prompt_tokens") or 0)
                            details = usage.get("prompt_tokens_details")
                            cached = (
                                int(details.get("cached_tokens") or 0)
                                if isinstance(details, dict)
                                else 0
                            )
                            cache_hit_tokens = cached or int(
                                usage.get("prompt_cache_hit_tokens") or 0
                            )
                        choices = event.get("choices") or []
                        if not choices:
                            continue
                        choice = choices[0] or {}
                        reason = choice.get("finish_reason")
                        if reason is not None:
                            finish_reason = str(reason)
                        delta = (choice.get("delta") or {}).get("content")
                        if isinstance(delta, str) and delta:
                            # 累计前缀防御去重：qwen-mt-plus 等会发累计全文
                            # （"我" → "我可以" → "我可以问"），直接 append 会变复读机。
                            if joined and delta.startswith(joined):
                                delta = delta[len(joined):]
                            if delta:
                                new_len = len(joined) + len(delta)
                                if char_ceiling is not None and new_len > char_ceiling:
                                    # 失控扩写/复读：停读并丢弃，不再把垃圾推给 on_delta。
                                    runaway = True
                                    if not finish_reason:
                                        finish_reason = "length"
                                    break
                                joined += delta
                                if t_first is None and joined.strip():
                                    now = time.perf_counter()
                                    t_first = now
                                    result.ttft_ms = (t_first - t_send) * 1000.0
                                    delta_chunks += 1
                                    stages.append("first_delta")
                                    emit_attempt_event(
                                        build_attempt_event(
                                            stage="first_delta",
                                            provider="dashscope",
                                            kind=attempt_kind,
                                            model=model_name,
                                            route=route,
                                            predicted_route=predicted_route,
                                            attempt_id=attempt_id,
                                            parent_id=parent_id,
                                            http_version=http_version,
                                            status_code=status_code,
                                            bytes_received=bytes_received,
                                            delta_chunks=delta_chunks,
                                            t_mono=now,
                                        )
                                    )
                                elif t_first is not None:
                                    delta_chunks += 1
                                if on_delta is not None and t_first is not None:
                                    try:
                                        on_delta(joined)
                                    except Exception:
                                        pass  # 回调异常不影响翻译流。
            finally:
                if ctx is not None:
                    try:
                        await ctx.__aexit__(None, None, None)
                    except Exception:
                        pass
        except asyncio.CancelledError:
            t_cancel = time.perf_counter()
            stages.append("cancelled")
            emit_attempt_event(
                build_attempt_event(
                    stage="cancelled",
                    provider="dashscope",
                    kind=attempt_kind,
                    model=model_name,
                    route=route,
                    predicted_route=predicted_route,
                    attempt_id=attempt_id,
                    parent_id=parent_id,
                    http_version=http_version,
                    status_code=status_code,
                    finish_reason=finish_reason,
                    bytes_received=bytes_received,
                    delta_chunks=delta_chunks,
                    complete=False,
                    error="cancelled",
                    t_mono=t_cancel,
                )
            )
            # 取消必须原样上抛：绝不被下面的 except Exception 吞掉。
            raise
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            status_code = status
            if status in fallback_statuses:
                body = error_body
                if not body:
                    try:
                        await exc.response.aread()
                        body = (exc.response.text or "")[:600]
                    except Exception:
                        body = ""
                permanent = _is_permanent_mt_flash_error(status, body)
                t_err = time.perf_counter()
                err_str = f"http_{status}"
                stages.append("error")
                emit_attempt_event(
                    build_attempt_event(
                        stage="error",
                        provider="dashscope",
                        kind=attempt_kind,
                        model=model_name,
                        route=route,
                        predicted_route=predicted_route,
                        attempt_id=attempt_id,
                        parent_id=parent_id,
                        http_version=http_version,
                        status_code=status_code,
                        bytes_received=bytes_received,
                        delta_chunks=delta_chunks,
                        complete=False,
                        error=err_str,
                        t_mono=t_err,
                    )
                )
                rec = sanitize_attempt_record(
                    {
                        "attempt_id": attempt_id,
                        "parent_id": parent_id,
                        "logical_id": str((MT_REQUEST_CTX.get() or {}).get("logical_id") or ""),
                        "provider": "dashscope",
                        "kind": attempt_kind,
                        "model": model_name,
                        "route": route,
                        "predicted_route": predicted_route,
                        "status_code": status_code,
                        "http_version": http_version,
                        "finish_reason": "",
                        "bytes_received": bytes_received,
                        "delta_chunks": delta_chunks,
                        "ttft_ms": None,
                        "decode_ms": None,
                        "elapsed_ms": (t_err - t_send) * 1000.0,
                        "complete": False,
                        "outcome": "fallback",
                        "error": err_str,
                        "stages": tuple(stages),
                        "t_start_mono": t_send,
                        "t_end_mono": t_err,
                    }
                )
                raise _MtFlashUnavailable(
                    status,
                    permanent=permanent,
                    attempt_id=attempt_id,
                    attempt_record=rec,
                ) from exc
            result.error = f"http_{status}"
        except TimeoutError as exc:
            result.error = result.error or f"TimeoutError: {exc or 'deadline exceeded'}"
        except Exception as exc:
            result.error = result.error or f"{type(exc).__name__}: {exc}"

        t_end = time.perf_counter()
        if t_first is not None:
            result.decode_ms = (t_end - t_first) * 1000.0
        if runaway:
            # 越界 runaway 绝不把截断到一半的几百字扩写垃圾留给调用方，同时标记程序主动截断以区分服务端 length。
            result.text = ""
            result.error = result.error or "finish_reason:length"
            result.complete = False
            result.client_truncated = True
            result.truncated_chars = len(joined)
        else:
            result.text = joined
        result.prompt_tokens = prompt_tokens
        result.cache_hit_tokens = cache_hit_tokens
        result.finish_reason = finish_reason
        result.bytes_received = bytes_received
        result.delta_chunks = delta_chunks

        has_real_text = bool(result.text.strip())
        if not has_real_text and not runaway:
            result.ttft_ms = None
            result.decode_ms = None
            result.delta_chunks = 0

        if finish_reason and finish_reason != "stop":
            # 保留 test_dashscope_async.py 旧契约：finish_reason=="length" 且非空非 runaway 时
            # 保留 text 且 error==""，但 complete 恒为 False（禁止下游当作合格终译封口/晋升）。
            salvageable = (
                finish_reason == "length" and has_real_text and not runaway
            )
            if not salvageable:
                result.error = result.error or f"finish_reason:{finish_reason}"

        if not result.error and not finish_reason and not saw_done:
            # 无合法结束标志且未见 [DONE] 的提前 EOF，绝不伪造 finish_reason="stop"。
            result.error = "premature_eof"

        if runaway or result.error:
            result.complete = False
        elif finish_reason == "stop":
            result.complete = has_real_text or not (source_text or "").strip()
        else:
            # 包含 finish_reason == "length" 的可展示片段及缺少 finish_reason 的流：均非完整终译。
            result.complete = False

        terminal_stage = "error" if result.error else "end"
        outcome = "error" if result.error else "ok"
        stages.append(terminal_stage)
        emit_attempt_event(
            build_attempt_event(
                stage=terminal_stage,
                provider="dashscope",
                kind=attempt_kind,
                model=model_name,
                route=route,
                predicted_route=predicted_route,
                attempt_id=attempt_id,
                parent_id=parent_id,
                http_version=http_version,
                status_code=status_code,
                finish_reason=finish_reason,
                bytes_received=bytes_received,
                delta_chunks=result.delta_chunks,
                complete=result.complete,
                error=result.error,
                t_mono=t_end,
            )
        )
        rec = sanitize_attempt_record(
            {
                "attempt_id": attempt_id,
                "parent_id": parent_id,
                "logical_id": str((MT_REQUEST_CTX.get() or {}).get("logical_id") or ""),
                "provider": "dashscope",
                "kind": attempt_kind,
                "model": model_name,
                "route": route,
                "predicted_route": predicted_route,
                "status_code": status_code,
                "http_version": http_version,
                "finish_reason": finish_reason,
                "bytes_received": bytes_received,
                "delta_chunks": result.delta_chunks,
                "ttft_ms": result.ttft_ms,
                "decode_ms": result.decode_ms,
                "elapsed_ms": (t_end - t_send) * 1000.0,
                "complete": result.complete,
                "outcome": outcome,
                "error": result.error,
                "stages": tuple(stages),
                "t_start_mono": t_send,
                "t_end_mono": t_end,
            }
        )
        result.attempts = (rec,)
        return result


__all__ = [
    "BASE_URLS",
    "MT_LANG_NAMES",
    "StreamResult",
    "MT_REQUEST_CTX",
    "add_attempt_observer",
    "remove_attempt_observer",
    "emit_attempt_event",
    "AsyncDashScopeClient",
]
