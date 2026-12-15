"""专业术语 / 专有名词实时旁路识别（独立并行线程，不占主翻译链路）。

规则（见技术方案 v2.0 §6）：
- L1 本地术语表匹配在 `submit_final()` / `submit_partial()` 调用线程里同步完成，立即发 `terms` 事件；
- L2 AI 抽取放到独立后台线程池（4 并发），有界队列（满 8 丢最旧，草稿让路定稿），
  连续 3 次失败退避 30s；句中说出的稳定前缀也会按节流提前抽取，不等整句定稿；
- AI 抽取与主翻译并行发起，不等待主译文；DeepSeek 使用 `terms.ai_api_key` 独立密钥，
  不与翻译链路的 `deepseek.api_key` 共用；HTTP 连接复用 keep-alive 降低握手延迟；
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
from .subtitle import ends_with_sentence, stable_prefix

_AI_WORKERS = 4
_DEEPSEEK_BASE = "https://api.deepseek.com/v1"
_DEEPSEEK_MODEL = "deepseek-flash"
_PARTIAL_AI_INTERVAL_S = 0.75
_PARTIAL_L1_INTERVAL_S = 0.25

_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_ACRONYM_RES = (
    re.compile(r"\b[A-Z]{2,}[0-9]*\b"),
    re.compile(r"\b[A-Z]+[0-9]+[A-Za-z0-9-]*\b"),
)
_PROPER_CAP_RE = re.compile(r"(?<=\s)[A-Z][a-z]+")
_CN_QUOTE_RE = re.compile(r"《[^》]+》|「[^」]+」|“[^”]+”")
_LATIN_WORD_RE = re.compile(r"[A-Za-z0-9']+")

_SYSTEM_PROMPT = """你是实时会议的「专业术语与专有名词」抽取与翻译引擎。用户不会预先告知会议领域，你要根据句子语义自动判断领域并提取术语。

提取范围（按开关启用）：
- term（专业术语）：学科/行业的专业概念、疾病、症状、体征、解剖结构、检查检验、手术操作、药物、生物标志物、医疗器械、金融工具与指标、技术架构/算法/协议/模型、法律条款等。由常见词组成的固定专业表达同样属于术语，例如 chest pain（胸痛）、shortness of breath（气短）、blood flow（血流）、heart attack（心脏病发作）、side effects（副作用）、clinical trial（临床试验），绝不能因为每个单词都很常见就跳过。
- acronym（缩略词/代号）：大写字母缩写、字母数字混合代号（如 CAD、LDL、MRI、HbA1c、VX-118、GPT-5）。缩略词一律提取，并结合句子语境给出正确含义（例如心脏语境下 CAD = 冠心病/冠状动脉疾病，不是计算机辅助设计）。
- proper_noun（专有名词）：人名、公司/组织/机构、产品/品牌/药物商品名、指南/法规/标准、地名、重大事件等。

不要提取：纯功能词、代词、介词、连词、普通形容词/副词、泛指普通名词（people、thing、problem、information、answer、way、time 等）、裸数字/时间/单位（除非是术语的一部分）、普通日常动作（look for、give、know、develop 等），以及单个基础通用词（blood、oxygen、water、body、patient、doctor、hospital 等，除非组成固定专业短语如 blood flow、blood pressure、heart attack、chest pain）。判断标准是「在专业语境中是否表示一个专业概念」——常见词组成的专业概念仍必须提取。

完整性优先：
1. 逐句扫描，尽量找全本句所有符合条件的词条，不要只挑一两个，也不要因为词简单或句子短而自我设限；没有符合项时才返回 {{"terms":[]}}。
2. 最多返回 {max_terms} 个；超过时优先保留专业术语、缩略词和专有名词，按原文首次出现顺序排列。
3. 同一术语只输出一次；长术语包含短词时优先输出完整短语（如 coronary artery disease 优先于 artery）。

字段要求：
- src：必须是 source 中连续出现的原样子串，严格保留大小写、单复数、连字符和空格（原文是 plaques 就写 plaques，不要写成 plaque）。
- dst：若 target 非空且包含对应译法，优先原样摘取 target 中连续出现的译文片段；否则给出 {dst_lang_name} 最标准、最常用的译名。缩略词给通用译名（CAD → 冠心病）；无需翻译的产品/架构代号可保留原名或写「原名（类别）」。
- category：只能是 "term"、"acronym"、"proper_noun" 之一。
- explain：仅当 need_explain 为 true 时，用 {explain_lang_name} 写一句不超过 22 字的语境释义；否则返回空字符串 ""。

语境与去重：
- 结合整句语义判断领域与多义词（如 plaque 在动脉语境 = 斑块，dose = 剂量，arm = 试验组），不要脱离语境直译。
- 跳过 already_matched 与 session_known 中已有的词条；同一概念在 source 中换了新写法时仍按新写法提取。
- 仅输出合法 JSON，禁止 Markdown 代码块和任何额外文字。

示例：
source: "This can cause chest pain, shortness of breath, or even a heart attack."
target: ""
输出：{{"terms":[{{"src":"chest pain","dst":"胸痛","category":"term","explain":""}},{{"src":"shortness of breath","dst":"气短","category":"term","explain":""}},{{"src":"heart attack","dst":"心脏病发作","category":"term","explain":""}}]}}

输出格式：
{{"terms":[{{"src":"...","dst":"...","category":"term","explain":""}}]}}"""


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


def _partial_text(text: str) -> str:
    """句中草稿：取已稳定的前缀，避免把识别器尚未吐完的尾词送给 AI。"""
    raw = _collapse(text)
    if len(raw) <= 2:
        return ""
    if ends_with_sentence(raw):
        return raw
    return _collapse(stable_prefix(raw))


def _resolve_surface(text: str, src: str) -> str | None:
    """校验 AI 返回的 src 是否在原文中，返回原文里的实际写法（保留单复数/大小写）。

    先走术语表同款 `_contains`（大小写不敏感、拉丁词边界）；模型偶尔会把原文的
    复数写成单数（plaque / plaques），这里做一次保守的词形回退，命中就按原文写法
    上屏，避免术语因为一个 s 被整条丢弃。
    """
    n = _collapse(src)
    if not n:
        return None
    h = _collapse(text)
    if _glossary._contains(h, n):
        try:
            pat = re.compile(re.escape(n).replace(r"\ ", r"\s+"), re.I)
            m = pat.search(h)
            if m:
                return m.group(0)
        except re.error:
            pass
        return n
    tokens = n.split(" ")
    parts: list[str] = []
    for idx, tok in enumerate(tokens):
        esc = re.escape(tok)
        if idx == len(tokens) - 1 and re.match(r"^[A-Za-z][A-Za-z-]*$", tok):
            low = tok.lower()
            if low.endswith("y") and len(tok) > 1:
                esc = re.escape(tok[:-1]) + r"(?:y|ies)"
            elif low.endswith("f") and len(tok) > 1:
                esc = re.escape(tok[:-1]) + r"(?:f|ves)"
            elif low.endswith("is") and len(tok) > 2:
                esc = re.escape(tok[:-2]) + r"(?:is|es)"
            else:
                esc = esc + r"(?:s|es)?"
        parts.append(esc)
    body = r"\s+".join(parts)
    if re.match(r"[A-Za-z0-9]", n[0]):
        body = r"(?<![A-Za-z0-9])" + body
    if re.match(r"[A-Za-z0-9]", n[-1]):
        body = body + r"(?![A-Za-z0-9])"
    try:
        m = re.search(body, h, re.I)
    except re.error:
        return None
    return m.group(0) if m else None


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
    data: Any = None
    try:
        data = json.loads(text)
    except Exception:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            try:
                data = json.loads(m.group(0))
            except Exception:
                data = None
        if data is None:
            # 输出被 max_tokens 截断或夹带说明文字时，抢救已经完整的单个词条对象。
            salvaged: list[dict] = []
            for obj in re.findall(r"\{[^{}]*\}", text):
                try:
                    it = json.loads(obj)
                except Exception:
                    continue
                if isinstance(it, dict) and (it.get("src") or it.get("source")):
                    salvaged.append(it)
            return salvaged
    if isinstance(data, dict):
        items = data.get("terms")
        return [it for it in items if isinstance(it, dict)] if isinstance(items, list) else []
    if isinstance(data, list):
        return [it for it in data if isinstance(it, dict)]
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
        self._final_rows: set[int] = set()
        self._partial_seq: dict[int, int] = {}
        self._partial_state: dict[int, dict] = {}
        self._translations: dict[int, tuple[str, float]] = {}
        self._trans_cv = threading.Condition()
        self._failures = 0
        self._backoff_until = 0.0
        self._lock = threading.RLock()
        self._http_client: Any = None
        self._http_client_key: tuple[str, str, float] | None = None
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
                self._partial_state.clear()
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
            self._final_rows.clear()
            self._partial_seq.clear()
            self._partial_state.clear()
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
        self._close_http_client()

    def _close_http_client(self) -> None:
        with self._lock:
            client = self._http_client
            self._http_client = None
            self._http_client_key = None
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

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
    def _match_l1(self, text: str) -> tuple[list[TermItem], set[str], dict[str, list[str]]]:
        """L1 本地术语表匹配：返回条目、命中键（含别名）与别名表。"""
        items: list[TermItem] = []
        l1_keys: set[str] = set()
        l1_aliases: dict[str, list[str]] = {}
        if self.cfg.terms.source_mode not in ("glossary", "hybrid"):
            return items, l1_keys, l1_aliases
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
            items.append(TermItem(
                key=key,
                source=term.source,
                target=term.target,
                explain=term.note or "",
                category="term",
                origin="glossary",
                src_surfaces=surfaces,
                dst_surfaces=[x for x in (term.target, term.source) if x],
            ))
        return items, l1_keys, l1_aliases

    def _cache_hits_locked(
        self, text: str, l1_keys: set[str], skip_keys: set[str] | None = None
    ) -> list[TermItem]:
        """会话缓存：本场已经抽过的词在新句命中，立即复提（0ms）。调用方持锁。"""
        skip = skip_keys or set()
        hits: list[TermItem] = []
        for key, cached in self._session_cache.items():
            if key in l1_keys or key in skip:
                continue
            if not _glossary._contains(text, cached.source):
                continue
            hits.append(TermItem(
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
        return hits

    def _build_job(
        self,
        row_id: int,
        text: str,
        rev: int,
        l1_keys: set[str],
        cache_hits: list[TermItem],
        *,
        provisional: bool = False,
        seq: int = 0,
    ) -> dict:
        session_keys = sorted({c.key for c in cache_hits})
        return {
            "run": self._run,
            "row_id": row_id,
            "text": text,
            "rev": rev,
            "provisional": bool(provisional),
            "seq": int(seq),
            "already_matched": sorted(l1_keys),
            "session_known": session_keys,
            "known": sorted(set(l1_keys) | set(session_keys)),
            "l1_keys": sorted(l1_keys),
            "session_keys": session_keys,
        }

    def _enqueue_job(self, job: dict) -> None:
        """入队：草稿任务按行覆盖、队列满时给同句定稿让路；定稿永远优先于草稿。"""
        provisional = bool(job.get("provisional"))
        with self._cv:
            if provisional:
                for i in range(len(self._q) - 1, -1, -1):
                    old = self._q[i]
                    if old.get("provisional") and old.get("row_id") == job["row_id"]:
                        del self._q[i]
                        break
                maxlen = self._q.maxlen
                if maxlen is not None and len(self._q) >= maxlen:
                    return  # 队列被定稿占满时草稿直接放弃，不挤掉定稿
            else:
                for i in range(len(self._q) - 1, -1, -1):
                    old = self._q[i]
                    if old.get("provisional") and old.get("row_id") == job["row_id"]:
                        del self._q[i]
            self._q.append(job)
            self._cv.notify()

    def _drop_provisional_jobs(self, row_id: int) -> None:
        with self._cv:
            for i in range(len(self._q) - 1, -1, -1):
                old = self._q[i]
                if old.get("provisional") and old.get("row_id") == row_id:
                    del self._q[i]

    def submit_final(self, row_id: int, text: str, rev: int) -> None:
        if not self._active or not (text or "").strip():
            return
        text = text.strip()
        mode = self.cfg.mode
        if mode == "asr" and not self.cfg.terms.enable_in_asr_mode:
            return
        items, l1_keys, l1_aliases = self._match_l1(text)
        with self._lock:
            if rev > self._latest_rev.get(row_id, -1):
                self._latest_rev[row_id] = rev
            if len(self._latest_rev) > 400:
                for k in list(self._latest_rev)[:200]:
                    self._latest_rev.pop(k, None)
            self._final_rows.add(row_id)
            if len(self._final_rows) > 400:
                for k in list(self._final_rows)[:200]:
                    self._final_rows.discard(k)
            self._partial_state.pop(row_id, None)
            self._partial_seq.pop(row_id, None)
            seen_before = self._row_seen.get(row_id, {})
            cache_hits = self._cache_hits_locked(text, l1_keys, set(seen_before))
        all_items = items + cache_hits
        if all_items:
            with self._lock:
                seen = self._row_seen.setdefault(row_id, {})
                for item in all_items:
                    prev = seen.get(item.key)
                    if prev is None or (item.origin == "glossary" and prev.origin != "glossary"):
                        seen[item.key] = item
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
        # 定稿到达后，同句还没开跑的草稿任务直接作废，由定稿任务接管。
        self._drop_provisional_jobs(row_id)
        # L2 入队
        if self.cfg.terms.source_mode in ("ai", "hybrid"):
            if not self._should_ai(text):
                return
            with self._lock:
                if self._clock() < self._backoff_until:
                    return
                if rev < self._latest_rev.get(row_id, rev):
                    return
            job = self._build_job(row_id, text, rev, l1_keys, cache_hits)
            self._enqueue_job(job)

    def submit_partial(self, row_id: int, text: str) -> None:
        """句中说出的稳定前缀：L1/缓存同步出词，L2 节流提前抽取，不等整句定稿。"""
        if not self._active or not (text or "").strip():
            return
        if self.cfg.mode == "asr" and not self.cfg.terms.enable_in_asr_mode:
            return
        stable = _partial_text(text)
        if not stable:
            return
        now = self._clock()
        with self._lock:
            if row_id in self._final_rows:
                return
            state = self._partial_state.get(row_id)
            if state is None:
                state = {
                    "text": "",
                    "l1_text": "",
                    "l1_at": 0.0,
                    "l1_keys": set(),
                    "ai_text": "",
                    "ai_at": 0.0,
                }
                self._partial_state[row_id] = state
                if len(self._partial_state) > 400:
                    for k in list(self._partial_state)[:200]:
                        if k != row_id:
                            self._partial_state.pop(k, None)
                    state = self._partial_state[row_id]
            if state["text"] == stable:
                return
            state["text"] = stable
            run_l1 = (
                stable != state["l1_text"]
                and (
                    not state["l1_text"]
                    or now - float(state["l1_at"] or 0.0) >= _PARTIAL_L1_INTERVAL_S
                    or ends_with_sentence(stable)
                )
            )
        if run_l1:
            items, l1_keys, l1_aliases = self._match_l1(stable)
            new_items: list[TermItem] = []
            with self._lock:
                if row_id in self._final_rows:
                    return
                seen = self._row_seen.setdefault(row_id, {})
                upgraded: set[str] = set()
                for item in items:
                    prev = seen.get(item.key)
                    if prev is None:
                        new_items.append(item)
                    elif prev.origin != "glossary":
                        # L2 抢先返回了同名词条：L1 命中后按术语表译法升级并重发。
                        if item.key not in upgraded:
                            new_items.append(item)
                            upgraded.add(item.key)
                    seen[item.key] = item
                    if item.origin == "glossary":
                        for alias_key in l1_aliases.get(item.key, ()):
                            seen.setdefault(alias_key, item)
                    self._session_cache[item.key] = item
                hits = self._cache_hits_locked(stable, l1_keys, set(seen))
                for hit in hits:
                    seen.setdefault(hit.key, hit)
                    new_items.append(hit)
                if len(self._row_seen) > 400:
                    for k in list(self._row_seen)[:200]:
                        self._row_seen.pop(k, None)
                state = self._partial_state.get(row_id)
                if state is not None:
                    state["l1_text"] = stable
                    state["l1_at"] = now
                    state["l1_keys"] = set(l1_keys)
            if new_items:
                self._emit(row_id, 0, True, new_items)
        # L2 草稿抽取
        if self.cfg.terms.source_mode not in ("ai", "hybrid"):
            return
        if not self._should_ai(stable):
            return
        with self._lock:
            if row_id in self._final_rows:
                return
            state = self._partial_state.get(row_id)
            if state is None:
                return
            if now < self._backoff_until:
                return
            last_ai = str(state.get("ai_text") or "")
            if stable == last_ai:
                return
            boundary = ends_with_sentence(stable)
            if last_ai:
                if _CJK_RE.search(stable):
                    grown = len(_CJK_RE.findall(stable)) - len(_CJK_RE.findall(last_ai))
                    need = 4
                else:
                    grown = len(_LATIN_WORD_RE.findall(stable)) - len(_LATIN_WORD_RE.findall(last_ai))
                    need = 3
                if grown < (2 if boundary else need):
                    return
                if now - float(state.get("ai_at") or 0.0) < _PARTIAL_AI_INTERVAL_S:
                    return
            l1_keys = set(state.get("l1_keys") or ())
            cache_hits = self._cache_hits_locked(stable, l1_keys, set(self._row_seen.get(row_id, {})))
            self._partial_seq[row_id] = self._partial_seq.get(row_id, 0) + 1
            seq = self._partial_seq[row_id]
            if len(self._partial_seq) > 400:
                for k in list(self._partial_seq)[:200]:
                    if k != row_id:
                        self._partial_seq.pop(k, None)
            state["ai_text"] = stable
            state["ai_at"] = now
            job = self._build_job(
                row_id, stable, 0, l1_keys, cache_hits, provisional=True, seq=seq
            )
        self._enqueue_job(job)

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

    def _shared_client(self, provider: dict, headers: dict, timeout: float) -> Any:
        """按 (base_url, key, timeout) 复用 httpx.Client，避免每次调用重做 TCP+TLS 握手。"""
        key = (
            str(provider["base_url"]).rstrip("/"),
            str(provider["api_key"]),
            round(float(timeout), 2),
        )
        with self._lock:
            client = self._http_client
            if client is not None and self._http_client_key == key:
                return client
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass
            client = httpx.Client(
                base_url=key[0],
                timeout=httpx.Timeout(timeout, connect=min(3.0, timeout)),
                headers=headers,
                limits=httpx.Limits(max_keepalive_connections=8, keepalive_expiry=30.0),
            )
            self._http_client = client
            self._http_client_key = key
            return client

    def _call_ai(self, provider: dict, messages: list[dict]) -> str:
        timeout = float(self.cfg.terms.ai_timeout_s)
        headers = {
            "Authorization": f"Bearer {provider['api_key']}",
            "Content-Type": "application/json",
        }
        try:
            max_terms = int(self.cfg.terms.ai_max_terms_per_sentence)
        except (TypeError, ValueError):
            max_terms = 8
        body = {
            "model": provider["model"],
            "messages": messages,
            "temperature": 0.1,
            # 输出上限随每句术语上限放大，避免词条多时 JSON 被截断导致整条解析失败。
            "max_tokens": max(600, min(1600, 120 * max_terms + 120)),
            "stream": False,
        }
        if provider.get("thinking_disabled"):
            body["thinking"] = {"type": "disabled"}
        if self._client_factory is not None:
            client = self._client_factory(timeout=timeout, headers=headers)
            try:
                base = provider["base_url"].rstrip("/")
                r = client.post(base + "/chat/completions", json=body)
                r.raise_for_status()
                data = r.json()
                return str(data["choices"][0]["message"]["content"] or "")
            finally:
                try:
                    client.close()
                except Exception:
                    pass
        client = self._shared_client(provider, headers, timeout)
        r = client.post("/chat/completions", json=body)
        r.raise_for_status()
        data = r.json()
        return str(data["choices"][0]["message"]["content"] or "")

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
        provisional = bool(job.get("provisional"))
        if stop_evt.is_set():
            return

        def stale() -> bool:
            with self._lock:
                if provisional:
                    # 同一句的草稿结果只按「定稿是否已接管」判过期：较新的草稿任务
                    # 入队不应作废已在路上的旧草稿结果，否则每 0.75s 一次请求会互相
                    # 顶掉，术语反而要等定稿才出现。
                    return row_id in self._final_rows
                return rev < self._latest_rev.get(row_id, rev)

        if stale():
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
        if stale():
            return
        parsed = _parse_json_terms(raw)
        if not parsed:
            return
        terms_cfg = self.cfg.terms
        max_terms = int(terms_cfg.ai_max_terms_per_sentence)
        out: list[TermItem] = []
        out_keys: set[str] = set()
        with self._lock:
            if provisional:
                if row_id in self._final_rows:
                    return
            elif rev < self._latest_rev.get(row_id, rev):
                return
            seen_row = self._row_seen.setdefault(row_id, {})
            for raw_item in parsed:
                if len(out) >= max_terms:
                    break
                src = str(raw_item.get("src") or raw_item.get("source") or "").strip()
                dst = str(raw_item.get("dst") or raw_item.get("target") or "").strip() or src
                if not src:
                    continue
                resolved = _resolve_surface(text, src)
                if not resolved:
                    continue
                src = resolved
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
            self._emit(row_id, 0 if provisional else rev, True, out)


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
