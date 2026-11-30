"""本地翻译：HY-MT3 走 llama.cpp（`llama-server` + GGUF），流式出译文。

和 Ollama 那条路的区别只在传输：请求体是 OpenAI 兼容的
`POST /v1/chat/completions`（`stream: true`），响应是 SSE 的 `data: {...}`。
提示词、上下文、术语注入、`_clean` 收尾全部沿用 `mt/llm.py` 那一套——
换运行时不该顺手改翻译行为。

进程由 `llama_runtime` 按模型复用：界面预热和真正开跑拿到的是同一个
`llama-server`，不会因为"预热完就 close"白白冷启两次。
"""
from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
import httpx

from .. import llama_runtime
from ..config import AppConfig
from ..llama_runtime import ServerSpec
from ..local_inference import inference_slot
from .base import TranslationError
from .glossary import TermHint
from .llm import LANG_NAMES, _as_ctx_pairs, _as_hint, _clean


class LlamaTranslator:
    name = "llamacpp"
    streaming = True
    supports_context = True
    glossary_mode = "prompt"

    def __init__(self, cfg: AppConfig) -> None:
        self.tag = (cfg.local_mt.model or "").strip()
        if not self.tag:
            raise TranslationError("请选择本地翻译模型（LOCAL_MT_MODELS 里的标签）。")
        self.model_path = self._resolve(cfg)
        self.params = cfg.local_mt.parameters(self.tag)
        self._target = LANG_NAMES.get(cfg.mt.target_lang, cfg.mt.target_lang)
        # 本地链路用自己的上文轮数：预填充是 CPU 上的硬成本（7–14 ms/token），
        # 云端那几家多送 100 token 几乎不要钱，本地多送就是多半秒。
        self._context_turns = int(getattr(cfg.local_mt, "context_turns", 0) or 0)
        self._parallel = cfg.local_inference.parallel
        self._timeout_s = float(cfg.local_mt.timeout_s)
        self.spec = ServerSpec(
            bin=llama_runtime.server_bin(cfg), model=self.model_path,
            ctx=int(self.params.ctx or 8192), threads=int(self.params.threads or 0),
            port=int(getattr(cfg.local_mt, "port", 0) or 0),
            idle_s=900.0,   # 和原来 Ollama 的 keep_alive="10m" 对齐
        )
        self._server = None
        self.last_error = ""
        # 识别与翻译是两个进程；有人把两边端口都写死成同一个时，第二个必然起不来，
        # 与其等 llama-server 报"端口占用"，不如在这里说清楚。
        asr_port = int(getattr(cfg.local_inference, "llama_port", 0) or 0)
        if asr_port and asr_port == self.spec.port:
            raise TranslationError("本地识别与本地翻译不能共用同一个 llama-server 端口，请把其中一个改成 0（自动）。")
        # 一条长连接反复用：字幕翻译每秒都在请求，每次新建 TLS/连接池没必要。
        # trust_env=False：本机回环不能被系统代理接管。
        self._client = httpx.Client(timeout=httpx.Timeout(self._timeout_s, connect=3.0), trust_env=False)

    # ---- 模型定位 ----
    def _resolve(self, cfg: AppConfig) -> Path:
        files = getattr(cfg.local_mt, "files", {}) or {}
        entry = str(files.get(self.tag, "") or "").strip()
        if not entry:
            raise TranslationError(
                f"本地翻译模型 {self.tag} 没有对应的 GGUF 文件。"
                "请在设置 → 本地翻译里补一行「标签 → GGUF 路径」。"
            )
        path = Path(entry)
        if not path.is_absolute():
            path = Path(cfg.asr.local_model_root) / path
        return path

    # ---- 生命周期 ----
    def warmup(self) -> bool:
        """起服务（或接回刚预热过的那个），不做一次空翻译。"""
        if self._server is not None and self._server.alive():
            return True
        try:
            self._server = llama_runtime.acquire(self.spec)
            self.last_error = ""
            return True
        except Exception as exc:
            # 留着给 translate_stream 用：界面只看到"未就绪"时，
            # 真正原因（缺 GGUF、端口被占、日志路径）不能丢。
            self.last_error = str(exc)
            self._server = None
            return False

    def is_loaded(self) -> bool:
        """只看有没有活着的 llama-server，不启动、不延长闲置回收。"""
        return llama_runtime.peek(self.spec) is not None

    def close(self) -> None:
        server, self._server = self._server, None
        self._client.close()
        llama_runtime.release(server)

    # ---- 请求 ----
    def _prompt(self, text: str, context, terms) -> str:
        parts = []
        if context and self._context_turns > 0:
            history = _as_ctx_pairs(context)[-self._context_turns:]
            lines = [f"{source} → {target}" if target else source for source, target in history]
            if lines:
                parts.append("参考上文（只用于理解语境）：\n" + "\n".join(lines))
        if terms:
            hints = [_as_hint(term).prompt_line() for term in terms]
            parts.append("参考术语译法：\n" + "\n".join(hints))
        parts.append(
            f"译成{self._target}，只输出译文。保留数字、单位和否定，不补全半句。\n\n{text}"
        )
        return "\n\n".join(parts)

    def chat_payload(self, text: str, context=None, terms=None) -> dict:
        payload = {
            "model": self.tag,
            "messages": [{"role": "user", "content": self._prompt(text, context, terms)}],
            "stream": True,
            "max_tokens": int(self.params.num_predict),
            # 只传有效值：0/负数在 llama.cpp 里不是"默认"，是真的把采样关掉。
            "temperature": float(self.params.temperature),
        }
        if self.params.top_p > 0:
            payload["top_p"] = float(self.params.top_p)
        if self.params.top_k > 0:
            payload["top_k"] = int(self.params.top_k)
        if self.params.repeat_penalty > 0:
            payload["repeat_penalty"] = float(self.params.repeat_penalty)
        return payload

    def translate(self, text: str, context=None, *, terms: list[TermHint] | None = None) -> str:
        return self.translate_stream(text, context, terms=terms)

    def translate_stream(
        self,
        text: str,
        context=None,
        *,
        terms: list[TermHint] | None = None,
        on_progress: Callable[[str], None] | None = None,
        read_timeout_s: float | None = None,
    ) -> str:
        if not text.strip():
            return ""
        if self._server is None or not self._server.alive():
            if not self.warmup():
                detail = self.last_error or "请检查 llama.cpp 与 GGUF 路径"
                raise TranslationError(f"本地翻译模型 {self.tag} 启动失败：{detail}")
        timeout = self._timeout_s if read_timeout_s is None else float(read_timeout_s)
        result = ""
        finished = False
        try:
            with inference_slot(self._parallel), self._client.stream(
                "POST", f"{self._server.base}/v1/chat/completions",
                json=self.chat_payload(text, context, terms),
                timeout=httpx.Timeout(timeout, connect=3.0),
            ) as response:
                response.raise_for_status()
                for line in response.iter_lines():
                    line = line.strip()
                    if not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if raw == "[DONE]":
                        finished = True
                        break
                    packet = json.loads(raw)
                    if packet.get("error"):
                        raise TranslationError(f"本地翻译失败：{packet['error']}")
                    choices = packet.get("choices") or [{}]
                    delta = (choices[0].get("delta") or {}).get("content") or ""
                    if delta:
                        result += delta
                        if on_progress and (preview := _clean(result)):
                            on_progress(preview)
                    reason = choices[0].get("finish_reason")
                    if reason == "length":
                        raise TranslationError("本地译文达到长度上限，未完整生成。")
                    if reason:
                        finished = True
            if not finished:
                raise TranslationError("本地译文流提前结束。")
            if final := _clean(result):
                return final
            raise TranslationError("本地 llama.cpp 返回了空译文。")
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status == 404:
                raise TranslationError(f"llama-server 找不到模型 {self.tag}。") from exc
            raise TranslationError(f"本地翻译接口返回 HTTP {status}。") from exc
        except httpx.ConnectTimeout as exc:
            raise TranslationError("连接 llama-server 超时，请确认进程还在。") from exc
        except httpx.TimeoutException as exc:
            raise TranslationError(f"本地模型 {self.tag} 响应超时。") from exc
        except httpx.RequestError as exc:
            raise TranslationError("无法连接 llama-server，本地翻译进程可能已退出。") from exc
        except (ValueError, AttributeError, TypeError) as exc:
            raise TranslationError("llama-server 返回了无效的译文数据。") from exc


def build(cfg: AppConfig, on_error=None) -> LlamaTranslator:
    return LlamaTranslator(cfg)
