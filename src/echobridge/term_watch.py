"""专业术语 / 专有名词实时旁路识别（独立并行线程，不占主翻译链路）。

规则（见技术方案 v2.0 §6）：
- L1 本地术语表匹配在 `submit_final()` 调用线程里同步完成，立即发 `terms` 事件；
- L2 AI 抽取放到独立后台线程池（4 并发），有界队列（满 8 丢最旧），连续 3 次失败退避 30s；
- AI 抽取与主翻译并行发起，不等待主译文；DeepSeek 使用 `terms.ai_api_key` 独立密钥，
  不与翻译链路的 `deepseek.api_key` 共用；
- 同场（run）会话缓存记住已抽出的词条，后续句子再出现时 0ms 复提；
- `stop()` 必须立即返回，不阻塞主引擎停机收尾。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from .mt import glossary as _glossary
from .mt.llm import LANG_NAMES

_AI_WORKERS = 4
_DEEPSEEK_BASE = "https://api.deepseek.com/v1"
_DEEPSEEK_MODEL = "deepseek-flash"

_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_ACRONYM_RES = (
    re.compile(r"\b[A-Z]{2,}[0-9]*\b"),
    re.compile(r"\b[A-Z]+[0-9]+[A-Za-z0-9-]*\b"),
)
_PROPER_CAP_RE = re.compile(r"(?<=\s)[A-Z][a-z]+")
_CN_QUOTE_RE = re.compile(r"《[^》]+》|「[^」]+」|“[^”]+”")

_SYSTEM_PROMPT = """你是实时会议的「专有名词与专业术语」提取与翻译助手。用户不会预先告知当前会议的行业领域，你必须根据句子语义自动识别所属背景。

提取范围（按开关启用）：
- [专有名词 proper_noun]：人名、公司/组织/机构名、产品/芯片/模型/项目代号、协议/标准/法规名、特定地名、重大历史/行业事件、品牌名、药物/化学品/金融标的专名等。
- [专业术语 term / 缩略词 acronym]：具有专业门槛的学科术语、工程/金融/医疗/法律专有词汇与行业缩略词。

严格规则：
1. 宁缺毋滥：普通日常词汇、常规动作/形容词、普通时间/数量词、泛称（如"公司""系统""方案""people""system"）一律不提取。没有符合项时必须返回 {{"terms":[]}}。
2. 跳过 already_matched 中已由本地术语表命中的词，专注于提取本句中【其余的】专有名词与专业术语；同样跳过 session_known 中本句已本地缓存的词。
3. 最多返回 {max_terms} 个最重要的词条，按在原文中的出现先后顺序排列。
4. 原样对齐：
   - src 必须是 source 中原样连续出现的子串（保持原大小写）。
   - 若提供了 target（主译文），dst 优先摘取 target 中实际对应且原样连续出现的译文片段；若 target 为空，或 target 未译出准确含义，则给出最地道的 {dst_lang_name} 标准译名（若为无需音译的英文产品/架构代号，可写 "Blackwell（架构名）" 或规范译名）。
5. category 只能是 "proper_noun"、"term"、"acronym" 之一。
6. explain（可选）：若 need_explain 为 true，用 {explain_lang_name} 写一句 ≤22 字的极简语境释义；否则返回空字符串 ""。
7. 仅输出合法 JSON，禁止 Markdown 代码块与任何额外文字。

输出格式：
{{"terms":[{{"src":"...","dst":"...","category":"proper_noun","explain":"..."}}]}}"""


def watch_enabled(cfg: Any) -> bool:
    terms = cfg.terms
    mode = cfg.mode
    if mode == "terms":
        return True
    if mode == "interp":
        return terms.display_mode != "off"
    if mode == "asr":
        return terms.display_mode != "off" and bool(terms.enable_in_asr_mode)
    return False


def _terms_ai_key(terms: Any) -> str:
    """术语 AI 的独立密钥：只读 terms.ai_api_key / 专用环境变量，不复用翻译密钥。"""
    return str(
        getattr(terms, "ai_api_key", "") or os.environ.get("TERMS_AI_API_KEY", "") or ""
    ).strip()


def _llm_ready(cfg: Any) -> bool:
    mt = cfg.mt
    return bool(
        getattr(mt, "provider", "") == "llm"
        and str(getattr(mt, "api_key", "") or "").strip()
        and str(getattr(mt, "base_url", "") or "").strip()
        and str(getattr(mt, "model", "") or "").strip()
    )


def _deepseek_ready(cfg: Any) -> bool:
    return bool(_terms_ai_key(cfg.terms))


def ai_available(cfg: Any) -> bool:
    """术语 AI 抽取源是否已配置可用（不发起网络请求）。"""
    terms = cfg.terms
    choice = terms.ai_provider
    if choice == "auto":
        # auto 只自动选择「独立的 DeepSeek 密钥」；不静默复用翻译链路的 key。
        return _deepseek_ready(cfg)
    if choice == "deepseek":
        return _deepseek_ready(cfg)
    if choice == "llm":
        return _llm_ready(cfg)
    if choice == "custom":
        return bool(
            str(terms.ai_base_url or "").strip()
            and _terms_ai_key(terms)
            and str(terms.ai_model or "").strip()
        )
    return False


def terms_ready(cfg: Any) -> bool:
    """专业术语模式的就绪判定：按 source_mode 检查术语表 / AI 源。"""
    source = cfg.terms.source_mode
    try:
        from .config import resolved_glossary_path
        has_glossary = bool(resolved_glossary_path(cfg))
    except Exception:
        has_glossary = False
    has_ai = ai_available(cfg)
    if source == "glossary":
        return has_glossary
    if source == "ai":
        return has_ai
    return has_glossary or has_ai


def _collapse(text: str) -> str:
    return " ".join((text or "").split())


def _term_key(text: str) -> str:
    return _collapse(text).casefold()


def _lang_name(code: str) -> str:
    return LANG_NAMES.get((code or "").lower(), code or "目标语言")


@dataclass
class TermItem:
    key: str
    source: str
    target: str
    explain: str = ""
    category: str = "term"          # proper_noun | term | acronym
    origin: str = "ai"              # glossary | ai
    src_surfaces: list[str] = field(default_factory=list)
    dst_surfaces: list[str] = field(default_factory=list)
    repeated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "source": self.source,
            "target": self.target,
            "explain": self.explain,
            "category": self.category,
            "origin": self.origin,
            "src_surfaces": list(self.src_surfaces),
            "dst_surfaces": list(self.dst_surfaces),
            "repeated": self.repeated,
        }


def _parse_json_terms(raw: str) -> list[dict]:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            return []
        try:
            data = json.loads(m.group(0))
        except Exception:
            return []
    if isinstance(data, dict):
        items = data.get("terms")
        return [it for it in items if isinstance(it, dict)] if isinstance(items, list) else []
    return []


class TermWatcher:
    def __init__(
        self,
        cfg: Any,
        on_terms: Callable[[int, dict, str], None],
        *,
        client_factory: Callable[..., Any] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.cfg = cfg
        self._on_terms = on_terms
        self._client_factory = client_factory
        self._clock = clock or time.monotonic
        self._q: deque[dict] = deque(maxlen=8)
        self._cv = threading.Condition()
        self._stop_evt = threading.Event()
        self._thread: threading.Thread | None = None
        self._threads: list[threading.Thread] = []
        self._run = 0
        self._active = False
        self._running = False
        self._glossary: _glossary.Glossary | None = None
        self._glossary_sig: tuple[str, str] | None = None
        self._glossary_error = ""
        self._session_cache: dict[str, TermItem] = {}
        self._row_seen: dict[int, dict[str, TermItem]] = {}
        self._latest_rev: dict[int, int] = {}
        self._translations: dict[int, tuple[str, float]] = {}
        self._trans_cv = threading.Condition()
        self._failures = 0
        self._backoff_until = 0.0
        self._lock = threading.RLock()
        self.reload(cfg, reload_glossary=True)

    # ------------------------------------------------------------------ config
    def reload(self, cfg: Any = None, *, reload_glossary: bool = False) -> None:
        with self._lock:
            if cfg is not None:
                self.cfg = cfg
            self._active = watch_enabled(self.cfg)
            path = ""
            try:
                from .config import resolved_glossary_path
                path = resolved_glossary_path(self.cfg)
            except Exception:
                path = ""
            sig = (str(path or ""), str(self.cfg.terms.glossary_domain or ""))
            if reload_glossary or sig != self._glossary_sig:
                self._glossary_sig = sig
                self._glossary = None
                self._glossary_error = ""
                if path and self.cfg.terms.source_mode in ("glossary", "hybrid"):
                    try:
                        self._glossary = _glossary.Glossary.load(path)
                    except Exception as exc:
                        self._glossary_error = str(exc)
            # 运行中热开启/关闭 AI 抽取：没有活动线程就补起，关闭则让旧线程退出。
            if self._running:
                if self._active:
                    alive = (
                        any(t.is_alive() for t in self._threads)
                        and not self._stop_evt.is_set()
                    )
                    if not alive:
                        self._spawn_worker_locked()
                else:
                    self._stop_evt.set()
                    with self._cv:
                        self._q.clear()
                        self._cv.notify_all()

    def glossary_status(self) -> tuple[int, str]:
        with self._lock:
            if self._glossary is None:
                return 0, self._glossary_error
            return len(self._glossary.terms), ""

    # ------------------------------------------------------------------ lifecycle
    def start(self, run: int) -> None:
        with self._lock:
            self._run = run
            self._running = True
            self._session_cache.clear()
            self._row_seen.clear()
            self._latest_rev.clear()
            with self._cv:
                self._q.clear()
            with self._trans_cv:
                self._translations.clear()
            self._failures = 0
            self._backoff_until = 0.0
            self._active = watch_enabled(self.cfg)
            if not self._active:
                return
            self._spawn_worker_locked()

    def _spawn_worker_locked(self) -> None:
        """调用方持有 self._lock：起一组新的并行 worker 线程。"""
        with self._lock:
            old = self._stop_evt
            if old is not None:
                old.set()
            self._threads = [t for t in self._threads if t.is_alive()]
            with self._cv:
                self._cv.notify_all()
            self._stop_evt = threading.Event()
            evt = self._stop_evt
            new_threads: list[threading.Thread] = []
            for idx in range(max(1, _AI_WORKERS)):
                t = threading.Thread(
                    target=self._worker, args=(evt,), name=f"term-watch-{idx + 1}", daemon=True
                )
                new_threads.append(t)
            self._threads.extend(new_threads)
            self._thread = new_threads[0]
            for t in new_threads:
                t.start()

    def stop(self) -> None:
        with self._lock:
            self._active = False
            self._running = False
            self._stop_evt.set()
            threads = list(self._threads)
        with self._cv:
            self._q.clear()
            self._cv.notify_all()
        with self._trans_cv:
            self._translations.clear()
            self._trans_cv.notify_all()
        deadline = time.monotonic() + 0.05
        for t in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if t.is_alive():
                t.join(timeout=remaining)
        self._threads = [t for t in threads if t.is_alive()]
        self._thread = self._threads[0] if self._threads else None

    @property
    def active(self) -> bool:
        return self._active

    def invalidate(self) -> None:
        with self._lock:
            self._active = False
            self._running = False
            self._stop_evt.set()
        with self._cv:
            self._q.clear()
            self._cv.notify_all()
        with self._trans_cv:
            self._trans_cv.notify_all()

    # ------------------------------------------------------------------ inputs
    def submit_final(self, row_id: int, text: str, rev: int) -> None:
        if not self._active or not (text or "").strip():
            return
        text = text.strip()
        mode = self.cfg.mode
        if mode == "asr" and not self.cfg.terms.enable_in_asr_mode:
            return
        items: list[TermItem] = []
        l1_keys: set[str] = set()
        l1_aliases: dict[str, list[str]] = {}
        if self.cfg.terms.source_mode in ("glossary", "hybrid"):
            with self._lock:
                gl = self._glossary
                domain = self.cfg.terms.glossary_domain or None
                src_lang = self.cfg.mt.source_lang or "auto"
                dst_lang = self.cfg.mt.target_lang or "auto"
                if gl is not None:
                    try:
                        matched = gl.match(
                            text, src_lang=src_lang, dst_lang=dst_lang, domain=domain
                        )
                    except Exception:
                        matched = []
                else:
                    matched = []
            for term in matched[:8]:
                key = _term_key(term.source)
                if key in l1_keys:
                    continue
                l1_keys.add(key)
                aliases: list[str] = []
                for alias in getattr(term, "aliases", ()) or ():
                    if str(alias).strip():
                        l1_keys.add(_term_key(alias))
                        aliases.append(_term_key(alias))
                if aliases:
                    l1_aliases[key] = aliases
                surfaces = list(term.matched_surfaces(text)) or [term.source]
                item = TermItem(
                    key=key,
                    source=term.source,
                    target=term.target,
                    explain=term.note or "",
                    category="term",
                    origin="glossary",
                    src_surfaces=surfaces,
                    dst_surfaces=[x for x in (term.target, term.source) if x],
                )
                items.append(item)
        # 会话缓存：本场已经抽过的词在新句命中，立即复提（0ms）
        cache_hits: list[TermItem] = []
        with self._lock:
            if rev > self._latest_rev.get(row_id, -1):
                self._latest_rev[row_id] = rev
            if len(self._latest_rev) > 400:
                for k in list(self._latest_rev)[:200]:
                    self._latest_rev.pop(k, None)
            for key, cached in self._session_cache.items():
                if key in l1_keys:
                    continue
                if not _glossary._contains(text, cached.source):
                    continue
                cache_hits.append(TermItem(
                    key=cached.key,
                    source=cached.source,
                    target=cached.target,
                    explain=cached.explain,
                    category=cached.category,
                    origin=cached.origin,
                    src_surfaces=[cached.source],
                    dst_surfaces=list(cached.dst_surfaces) or [x for x in (cached.target, cached.source) if x],
                    repeated=True,
                ))
        all_items = items + cache_hits
        if all_items:
            with self._lock:
                seen = self._row_seen.setdefault(row_id, {})
                for item in all_items:
                    seen.setdefault(item.key, item)
                    if item.origin == "glossary":
                        # 别名也登记到本行，L2 返回别名写法时同样按 L1 优先合并
                        for alias_key in l1_aliases.get(item.key, ()):
                            seen.setdefault(alias_key, item)
                    if not item.repeated:
                        self._session_cache[item.key] = item
                # 行表有界
                if len(self._row_seen) > 400:
                    for k in list(self._row_seen)[:200]:
                        self._row_seen.pop(k, None)
            self._emit(row_id, rev, True, all_items)
        # L2 入队
        if self.cfg.terms.source_mode in ("ai", "hybrid"):
            if not self._should_ai(text):
                return
            with self._lock:
                if self._clock() < self._backoff_until:
                    return
                if rev < self._latest_rev.get(row_id, rev):
                    return
            job = {
                "run": self._run,
                "row_id": row_id,
                "text": text,
                "rev": rev,
                "already_matched": sorted(l1_keys),
                "session_known": sorted({c.key for c in cache_hits}),
                "known": sorted(l1_keys | {c.key for c in cache_hits}),
                "l1_keys": sorted(l1_keys),
                "session_keys": sorted({c.key for c in cache_hits}),
            }
            with self._cv:
                self._q.append(job)
                self._cv.notify()

    def submit_translation(self, row_id: int, text: str) -> None:
        if not self._active or not (text or "").strip():
            return
        with self._trans_cv:
            self._translations[row_id] = (text.strip(), self._clock())
            if len(self._translations) > 200:
                oldest = sorted(self._translations, key=lambda k: self._translations[k][1])[:100]
                for k in oldest:
                    self._translations.pop(k, None)
            self._trans_cv.notify_all()

    # ------------------------------------------------------------------ helpers
    def _should_ai(self, text: str) -> bool:
        cjk = bool(_CJK_RE.search(text))
        plain = re.sub(r"[\s\W_]+", "", text, flags=re.UNICODE)
        if cjk:
            if len(plain) >= int(self.cfg.terms.ai_min_chars_cjk):
                return True
        else:
            words = re.findall(r"[A-Za-z0-9']+", text)
            if len(words) >= int(self.cfg.terms.ai_min_words_latin):
                return True
        # 短句专名豁免
        if any(r.search(text) for r in _ACRONYM_RES):
            return True
        if _PROPER_CAP_RE.search(text):
            return True
        if _CN_QUOTE_RE.search(text):
            return True
        return False

    def _provider(self) -> dict[str, Any] | None:
        terms = self.cfg.terms
        choice = terms.ai_provider
        if choice == "auto":
            choice = "deepseek"
        if choice == "deepseek":
            key = _terms_ai_key(terms)
            if not key:
                return None
            return {
                "base_url": str(terms.ai_base_url or "").strip() or _DEEPSEEK_BASE,
                "api_key": key,
                "model": str(terms.ai_model or "").strip() or _DEEPSEEK_MODEL,
                "thinking_disabled": True,
            }
        if choice == "llm":
            if not _llm_ready(self.cfg):
                return None
            return {
                "base_url": str(self.cfg.mt.base_url or "").strip(),
                "api_key": str(self.cfg.mt.api_key or "").strip(),
                "model": str(self.cfg.mt.model or "").strip(),
            }
        if choice == "custom":
            base = str(terms.ai_base_url or "").strip()
            key = _terms_ai_key(terms)
            model = str(terms.ai_model or "").strip()
            if not base or not key or not model:
                return None
            return {
                "base_url": base,
                "api_key": key,
                "model": model,
            }
        return None

    def _messages(
        self, text: str, dst_text: str, known: list[str], session_known: list[str] | None = None
    ) -> list[dict]:
        terms = self.cfg.terms
        dst_lang = self.cfg.mt.target_lang or "zh"
        explain_lang = dst_lang if _lang_name(dst_lang) else "中文"
        max_terms = int(terms.ai_max_terms_per_sentence)
        proper = "启用" if terms.ai_extract_proper_nouns else "禁用"
        domain = "启用" if terms.ai_extract_domain_terms else "禁用"
        system = _SYSTEM_PROMPT.format(
            max_terms=max_terms,
            dst_lang_name=_lang_name(dst_lang),
            explain_lang_name=_lang_name(explain_lang),
        )
        system += f"\n\n当前开关：专有名词={proper}，专业术语/缩略词={domain}。"
        system += f"\n目标语言：{_lang_name(dst_lang)}。"
        system += f"\n需要简释：{'true' if terms.panel_show_explain else 'false'}。"
        payload = {
            "source": text,
            "target": dst_text or "",
            "already_matched": known[:20],
            "session_known": (known if session_known is None else session_known)[:20],
            "max_terms": max_terms,
        }
        return [
            {"role": "system", "content": system},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
        ]

    def _call_ai(self, provider: dict, messages: list[dict]) -> str:
        timeout = float(self.cfg.terms.ai_timeout_s)
        headers = {
            "Authorization": f"Bearer {provider['api_key']}",
            "Content-Type": "application/json",
        }
        body = {
            "model": provider["model"],
            "messages": messages,
            "temperature": 0.1,
            "max_tokens": 400,
            "stream": False,
        }
        if provider.get("thinking_disabled"):
            body["thinking"] = {"type": "disabled"}
        if self._client_factory is not None:
            client = self._client_factory(timeout=timeout, headers=headers)
            close = True
        else:
            client = httpx.Client(
                base_url=provider["base_url"].rstrip("/"),
                timeout=httpx.Timeout(timeout, connect=min(3.0, timeout)),
                headers=headers,
            )
            close = True
        try:
            url = "/chat/completions"
            if self._client_factory is not None:
                base = provider["base_url"].rstrip("/")
                url = base + url
            r = client.post(url, json=body)
            r.raise_for_status()
            data = r.json()
            return str(data["choices"][0]["message"]["content"] or "")
        finally:
            if close:
                try:
                    client.close()
                except Exception:
                    pass

    def _emit(self, row_id: int, rev: int, merge: bool, items: list[TermItem]) -> None:
        if not self._active:
            return
        meta = {
            "run": self._run,
            "rev": int(rev or 0),
            "merge": bool(merge),
            "items": [it.to_dict() for it in items],
        }
        try:
            self._on_terms(row_id, meta, self.cfg.mode)
        except Exception:
            pass

    def _current_translation(self, row_id: int) -> str:
        """只取已经到达的主译文；不等它，AI 与翻译并行跑。"""
        with self._trans_cv:
            item = self._translations.get(row_id)
        return item[0] if item else ""

    # ------------------------------------------------------------------ worker
    def _worker(self, stop_evt: threading.Event) -> None:
        while not stop_evt.is_set():
            with self._cv:
                while not self._q and not stop_evt.is_set():
                    self._cv.wait(timeout=0.2)
                if stop_evt.is_set():
                    return
                job = self._q.popleft()
            if job.get("run") != self._run or not self._active:
                continue
            try:
                self._process_job(job, stop_evt)
            except Exception:
                pass

    def _process_job(self, job: dict, stop_evt: threading.Event | None = None) -> None:
        if job.get("run") != self._run or not self._active:
            return
        if stop_evt is None:
            stop_evt = self._stop_evt
        text = job["text"]
        row_id = job["row_id"]
        rev = job["rev"]
        if stop_evt.is_set():
            return
        with self._lock:
            if rev < self._latest_rev.get(row_id, rev):
                return
        dst_text = self._current_translation(row_id)
        provider = self._provider()
        if provider is None:
            return
        with self._lock:
            if self._clock() < self._backoff_until:
                return
        known = list(job.get("l1_keys") or job.get("already_matched") or job.get("known") or [])
        session = list(job.get("session_keys") or job.get("session_known") or [])
        with self._lock:
            cached = [k for k, it in self._session_cache.items() if _glossary._contains(text, it.source)]
            for k in cached:
                if k not in session:
                    session.append(k)
        messages = self._messages(text, dst_text, known, session)
        try:
            raw = self._call_ai(provider, messages)
        except Exception:
            with self._lock:
                self._failures += 1
                if self._failures >= 3:
                    self._backoff_until = self._clock() + 30.0
                    self._failures = 0
            return
        with self._lock:
            self._failures = 0
        if stop_evt.is_set() or job.get("run") != self._run or not self._active:
            return
        with self._lock:
            if rev < self._latest_rev.get(row_id, rev):
                return
        parsed = _parse_json_terms(raw)
        if not parsed:
            return
        terms_cfg = self.cfg.terms
        max_terms = int(terms_cfg.ai_max_terms_per_sentence)
        out: list[TermItem] = []
        out_keys: set[str] = set()
        with self._lock:
            if rev < self._latest_rev.get(row_id, rev):
                return
            seen_row = self._row_seen.setdefault(row_id, {})
            for raw_item in parsed:
                if len(out) >= max_terms:
                    break
                src = str(raw_item.get("src") or "").strip()
                dst = str(raw_item.get("dst") or "").strip() or src
                if not src:
                    continue
                if not _glossary._contains(text, src):
                    continue
                category = str(raw_item.get("category") or "term").strip()
                if category not in ("proper_noun", "term", "acronym"):
                    category = "term"
                explain = str(raw_item.get("explain") or "").strip()[:24]
                key = _term_key(src)
                # L1 优先：同一 key 已由术语表命中时，保留 L1 译法
                l1_item = seen_row.get(key)
                if l1_item is not None and l1_item.origin == "glossary":
                    if not l1_item.explain and explain:
                        l1_item.explain = explain
                        if l1_item.key not in out_keys:
                            out.append(l1_item)
                            out_keys.add(l1_item.key)
                    continue
                if l1_item is not None:
                    # 已在会话缓存/本行出现过的词，不再重复发射。
                    continue
                if not terms_cfg.ai_extract_proper_nouns and category == "proper_noun":
                    continue
                if not terms_cfg.ai_extract_domain_terms and category in ("term", "acronym"):
                    continue
                dst_surfaces: list[str]
                if dst_text:
                    if _glossary._contains(dst_text, dst):
                        dst_surfaces = [dst]
                    elif _glossary._contains(dst_text, src):
                        dst_surfaces = [src]
                    else:
                        dst_surfaces = []
                else:
                    dst_surfaces = [x for x in (dst, src) if x]
                item = TermItem(
                    key=key,
                    source=src,
                    target=dst,
                    explain=explain,
                    category=category,
                    origin="ai",
                    src_surfaces=[src],
                    dst_surfaces=dst_surfaces,
                    repeated=False,
                )
                if key not in out_keys:
                    out.append(item)
                    out_keys.add(key)
                seen_row[key] = item
                self._session_cache[key] = item
            if len(self._row_seen) > 400:
                for k in list(self._row_seen)[:200]:
                    self._row_seen.pop(k, None)
        if out and not stop_evt.is_set() and job.get("run") == self._run and self._active:
            self._emit(row_id, rev, True, out)


def probe_ai(cfg, text: str = "We discussed the Transformer KV Cache latency.") -> list[dict]:
    """设置页「测试术语抽取」用：同步调一次 AI 并返回解析后的原始条目。"""
    watcher = TermWatcher(cfg, lambda *_: None)
    provider = watcher._provider()
    if provider is None:
        raise RuntimeError("AI 术语抽取未配置（请填写独立的 AI 密钥/地址/模型）")
    raw = watcher._call_ai(provider, watcher._messages(text, "", []))
    items = _parse_json_terms(raw)
    if isinstance(items, dict):
        items = items.get("terms") or []
    return items if isinstance(items, list) else []
