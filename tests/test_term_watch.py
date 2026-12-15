"""专业术语旁路识别：L1 同步、L2 后台、防幻觉、L1 优先、会话缓存、退避与停机。"""

from __future__ import annotations

import json
import threading
import time

from echobridge.config import AppConfig
from echobridge.term_watch import TermWatcher, ai_available


class _Resp:
    def __init__(self, content: str) -> None:
        self._content = content

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return {"choices": [{"message": {"content": self._content}}]}


class _FakeClient:
    def __init__(self, payloads, fail: bool = False, calls: list | None = None) -> None:
        self.payloads = list(payloads)
        self.fail = fail
        self.calls = calls if calls is not None else []
        self.text = ""

    def post(self, url: str, json: dict) -> _Resp:
        self.calls.append((url, json))
        if self.fail:
            raise RuntimeError("network down")
        body = self.payloads.pop(0) if self.payloads else '{"terms": []}'
        return _Resp(body)

    def close(self) -> None:
        return None


def _cfg(mode: str = "terms", source_mode: str = "hybrid") -> AppConfig:
    cfg = AppConfig()
    cfg.mode = mode
    cfg.terms.source_mode = source_mode
    cfg.terms.display_mode = "all"
    cfg.terms.ai_provider = "deepseek"
    cfg.terms.ai_api_key = "sk-terms-test"
    cfg.deepseek.api_key = "sk-translation-test"
    cfg.mt.target_lang = "zh"
    cfg.mt.source_lang = "auto"
    return cfg


def test_l1_glossary_sync_alias_and_boundary(tmp_path):
    path = tmp_path / "terms.csv"
    path.write_text(
        "source,target,src_lang,dst_lang,domain,mandatory,aliases,note\n"
        "Transformer,变换器,en,zh,,false,,核心模型\n"
        "Series B,B轮融资,en,zh,,true,B 轮|B轮|B round,融资轮次\n",
        encoding="utf-8-sig",
    )
    cfg = _cfg(source_mode="glossary")
    cfg.terms.glossary_path = str(path)
    got: list = []
    w = TermWatcher(cfg, lambda seg, meta, mode: got.append((seg, meta, mode)))
    # 同步命中：submit_final 返回前 events 已在列表里
    w.submit_final(1, "Series B closed; the B轮 is here.", 3)
    assert got and got[0][1]["merge"] is True
    items = got[0][1]["items"]
    keys = [it["key"] for it in items]
    assert "series b" in keys
    assert all(it["origin"] == "glossary" for it in items)
    # 英文词边界：transformers 不应命中 Transformer
    got.clear()
    w.submit_final(2, "Transformers are useful.", 4)
    assert got == []
    # 别名命中会把别名写入本行，L2 返回别名时按 L1 优先
    assert "series b" in w._row_seen.get(1, {})
    assert any("b 轮" in k or "b轮" in k or "b round" in k for k in w._row_seen.get(1, {}))
    w.stop()


def test_l2_ai_extracts_and_filters(tmp_path):
    calls: list = []
    body = json.dumps({"terms": [
        {"src": "KV Cache", "dst": "KV 缓存", "category": "term", "explain": "注意力缓存"},
        {"src": "GPT-5", "dst": "GPT-5", "category": "acronym", "explain": ""},
    ]}, ensure_ascii=False)
    cfg = _cfg(source_mode="ai")
    got: list = []
    ev = threading.Event()

    def on_terms(seg, meta, mode):
        got.append((seg, meta, mode))
        ev.set()

    def factory(**kw):
        return _FakeClient([body], calls=calls)

    w = TermWatcher(cfg, on_terms, client_factory=factory)
    w.start(7)
    w.submit_final(3, "The KV Cache latency matters.", 2)
    assert ev.wait(2.0)
    items = got[-1][1]["items"]
    assert [it["source"] for it in items] == ["KV Cache"]
    assert items[0]["target"] == "KV 缓存"
    assert items[0]["origin"] == "ai"
    assert calls and "chat/completions" in calls[0][0]
    payload = json.loads(calls[0][1]["messages"][-1]["content"])
    assert payload["source"] == "The KV Cache latency matters."
    assert "max_terms" in payload
    w.stop()


def test_l1_priority_over_ai_keeps_glossary_translation(tmp_path):
    path = tmp_path / "terms.csv"
    path.write_text(
        "source,target,src_lang,dst_lang,domain,mandatory,aliases,note\n"
        "Transformer,变换器,en,zh,,false,,\n",
        encoding="utf-8-sig",
    )
    cfg = _cfg(source_mode="hybrid")
    cfg.terms.glossary_path = str(path)
    body = json.dumps({"terms": [
        {"src": "Transformer", "dst": "变形金刚", "category": "term", "explain": "架构"},
        {"src": "KV Cache", "dst": "KV 缓存", "category": "term", "explain": ""},
    ]}, ensure_ascii=False)

    def factory(**kw):
        return _FakeClient([body])

    got: list = []
    w = TermWatcher(cfg, lambda seg, meta, mode: got.append(meta), client_factory=factory)
    w.start(1)
    w.submit_final(1, "Transformer uses KV Cache.", 1)
    deadline = time.time() + 2.0
    while time.time() < deadline and not any(
        any(it["source"] == "KV Cache" for it in m["items"]) for m in got
    ):
        time.sleep(0.01)
    all_items = [it for m in got for it in m["items"]]
    tr = [it for it in all_items if it["source"] == "Transformer"]
    assert tr
    assert all(it["target"] == "变换器" for it in tr)
    assert any(it["source"] == "KV Cache" for it in all_items)
    w.stop()


def test_short_sentence_exemption_and_hallucination_drop(tmp_path):
    cfg = _cfg(source_mode="ai")
    cfg.terms.ai_min_words_latin = 10
    w = TermWatcher(cfg, lambda *_: None)
    assert w._should_ai("hi") is False
    assert w._should_ai("GPU") is True
    assert w._should_ai("Transformer") is False  # 句首普通大写词不触发
    assert w._should_ai("We use Transformer") is True
    assert w._should_ai("《专名》") is True

    body = json.dumps({"terms": [
        {"src": "GPT-5", "dst": "GPT-5", "category": "acronym", "explain": ""},
    ]})

    def factory(**kw):
        return _FakeClient([body])

    got: list = []
    ev = threading.Event()
    w2 = TermWatcher(cfg, lambda seg, meta, mode: (got.append(meta), ev.set()), client_factory=factory)
    w2.start(1)
    # GPU 触发短句豁免并进入 AI；模型返回的 GPT-5 不在原文中，必须被丢弃
    w2.submit_final(1, "GPU cache latency matters here today.", 1)
    assert ev.wait(0.3) is False  # 幻觉词被丢弃，不应发事件
    w2.stop()


def test_session_cache_repeats_at_zero_ms(tmp_path):
    body = json.dumps({"terms": [
        {"src": "KV Cache", "dst": "KV 缓存", "category": "term", "explain": ""},
    ]}, ensure_ascii=False)

    def factory(**kw):
        return _FakeClient([body])

    cfg = _cfg(source_mode="ai")
    cfg.terms.ai_min_words_latin = 50  # 第二句太短，不会走 AI
    got: list = []
    emitted = threading.Event()
    w = TermWatcher(cfg, lambda seg, meta, mode: (got.append(meta), emitted.set()), client_factory=factory)
    w.start(1)
    w.submit_final(1, "The KV Cache latency matters in production today.", 1)
    assert emitted.wait(2.0)
    got.clear()
    w.submit_final(2, "KV Cache", 2)
    # 缓存命中在 submit_final 内同步发事件
    assert got and got[-1]["items"][0]["source"] == "KV Cache"
    assert got[-1]["items"][0]["repeated"] is True
    assert got[-1]["rev"] == 2
    w.stop()


def test_queue_bounded_drops_oldest():
    cfg = _cfg(source_mode="ai")
    w = TermWatcher(cfg, lambda *_: None)
    assert w._q.maxlen == 8
    for i in range(12):
        w.submit_final(i, f"Session {i}: GPU latency analysis with many words today.", i)
    assert len(w._q) == 8
    assert w._q[0]["row_id"] == 4
    assert w._q[-1]["row_id"] == 11


def test_three_failures_backoff_30s():
    now = [100.0]
    cfg = _cfg(source_mode="ai")
    cfg.terms.ai_min_words_latin = 1
    calls: list = []
    w = TermWatcher(cfg, lambda *_: None, client_factory=lambda **_: _FakeClient([], fail=True, calls=calls), clock=lambda: now[0])
    w.start(1)
    try:
        for i in range(3):
            w.submit_final(i, "GPU latency analysis test sentence.", i)
        deadline = time.time() + 2.0
        while time.time() < deadline and w._backoff_until == 0.0:
            time.sleep(0.005)
        assert len(calls) == 3
        assert w._backoff_until == now[0] + 30.0
        # 退避期内直接丢弃，不调 AI
        w.submit_final(9, "GPU latency analysis test sentence.", 9)
        time.sleep(0.1)
        assert len(calls) == 3
        # 30 秒后恢复
        now[0] += 31.0
        w.submit_final(10, "GPU latency analysis test sentence.", 10)
        deadline = time.time() + 1.0
        while time.time() < deadline and len(calls) < 4:
            time.sleep(0.005)
        assert len(calls) == 4
    finally:
        w.stop()


def test_deepseek_ai_uses_independent_key():
    cfg = _cfg(source_mode="ai")
    cfg.terms.ai_provider = "deepseek"
    cfg.terms.ai_api_key = "sk-terms-only"
    cfg.deepseek.api_key = "sk-translation-only"
    w = TermWatcher(cfg, lambda *_: None)
    provider = w._provider()
    assert provider is not None
    assert provider["api_key"] == "sk-terms-only"
    assert provider["base_url"] == "https://api.deepseek.com/v1"
    assert provider["model"] == "deepseek-flash"
    assert provider.get("thinking_disabled") is True
    assert ai_available(cfg) is True
    # 没有术语专用 key 时不得回退到翻译链路的 DeepSeek key
    cfg.terms.ai_api_key = ""
    assert ai_available(cfg) is False
    assert w._provider() is None
    w.stop()


def test_ai_requests_run_in_parallel():
    cfg = _cfg(source_mode="ai")
    cfg.terms.ai_min_words_latin = 1
    lock = threading.Lock()
    entered: list[str] = []
    both = threading.Event()
    gate = threading.Event()
    body = '{"terms": []}'

    class _Blocking(_FakeClient):
        def post(self, url: str, json: dict) -> _Resp:
            with lock:
                entered.append(url)
                if len(entered) >= 2:
                    both.set()
            gate.wait(2.0)
            return _Resp(body)

    w = TermWatcher(cfg, lambda *_: None, client_factory=lambda **_: _Blocking([]))
    w.start(1)
    try:
        w.submit_final(1, "GPU latency analysis test sentence.", 1)
        w.submit_final(2, "NVLink bandwidth analysis test sentence.", 2)
        assert both.wait(1.5), f"only {len(entered)} request(s) ran concurrently"
    finally:
        gate.set()
        w.stop()


def test_interp_l2_does_not_wait_for_translation():
    cfg = _cfg(mode="interp", source_mode="ai")
    cfg.terms.ai_min_words_latin = 1
    got: list = []
    ev = threading.Event()
    body = json.dumps({"terms": [{"src": "GPU", "dst": "GPU", "category": "acronym", "explain": ""}]})

    def factory(**kw):
        return _FakeClient([body])

    w = TermWatcher(cfg, lambda seg, meta, mode: (got.append(meta), ev.set()), client_factory=factory)
    w.start(1)
    t0 = time.time()
    w.submit_final(1, "GPU latency analysis today.", 1)
    assert ev.wait(0.5)
    assert time.time() - t0 < 0.5
    w.stop()


def test_terms_mode_l2_skips_translation_wait():
    cfg = _cfg(mode="terms", source_mode="ai")
    got: list = []
    ev = threading.Event()
    body = json.dumps({"terms": [{"src": "GPU", "dst": "GPU", "category": "acronym", "explain": ""}]})

    def factory(**kw):
        return _FakeClient([body])

    w = TermWatcher(cfg, lambda seg, meta, mode: (got.append(meta), ev.set()), client_factory=factory)
    w.start(1)
    t0 = time.time()
    w.submit_final(1, "GPU latency analysis today.", 1)
    assert ev.wait(0.5)
    assert time.time() - t0 < 1.0
    w.stop()


def test_stop_returns_quickly_even_when_ai_hangs():
    cfg = _cfg(mode="terms", source_mode="ai")
    cfg.terms.ai_min_words_latin = 1
    gate = threading.Event()

    class _Slow(_FakeClient):
        def post(self, url, json):
            gate.wait(0.2)
            return _Resp('{"terms": []}')

    w = TermWatcher(cfg, lambda *_: None, client_factory=lambda **_: _Slow([]))
    w.start(1)
    w.submit_final(1, "GPU latency analysis today.", 1)
    t0 = time.monotonic()
    w.stop()
    assert time.monotonic() - t0 < 0.12
    gate.set()


def test_prompt_prioritizes_completeness_and_common_word_terms():
    cfg = _cfg(source_mode="ai")
    w = TermWatcher(cfg, lambda *_: None)
    msgs = w._messages("This can cause chest pain and shortness of breath.", "", [])
    system = msgs[0]["content"]
    assert "宁缺毋滥" not in system
    assert "尽量找全" in system
    assert "chest pain" in system and "shortness of breath" in system
    assert "常见词" in system
    payload = json.loads(msgs[1]["content"])
    assert payload["max_terms"] == cfg.terms.ai_max_terms_per_sentence
    assert cfg.terms.ai_max_terms_per_sentence == 8
    w.stop()


def test_partial_extracts_before_final_and_final_merges():
    cfg = _cfg(source_mode="ai")
    cfg.terms.ai_min_words_latin = 1
    calls: list = []
    bodies = [
        json.dumps({"terms": [
            {"src": "Coronary artery disease", "dst": "冠状动脉疾病", "category": "term", "explain": ""},
        ]}, ensure_ascii=False),
        json.dumps({"terms": [
            {"src": "heart attack", "dst": "心脏病发作", "category": "term", "explain": ""},
        ]}, ensure_ascii=False),
    ]

    def factory(**kw):
        return shared

    shared = _FakeClient(bodies, calls=calls)
    got: list = []
    partial_ev = threading.Event()
    final_ev = threading.Event()

    def on_terms(seg, meta, mode):
        got.append((seg, meta))
        if meta.get("rev") == 0:
            partial_ev.set()
        elif meta.get("rev") == 3:
            final_ev.set()

    w = TermWatcher(cfg, on_terms, client_factory=factory)
    w.start(1)
    try:
        w.submit_partial(1, "Coronary artery disease is a condition that affects your heart.")
        assert partial_ev.wait(2.0)
        first = got[-1][1]
        assert first["rev"] == 0 and first["merge"] is True
        assert [it["source"] for it in first["items"]] == ["Coronary artery disease"]
        # 定稿到达：只补新词条，已由草稿抽出的词不重复请求/重复发射
        w.submit_final(1, "Coronary artery disease can cause a heart attack.", 3)
        assert final_ev.wait(2.0)
        final_items = got[-1][1]["items"]
        assert [it["source"] for it in final_items] == ["heart attack"]
        payload = json.loads(calls[1][1]["messages"][-1]["content"])
        assert "coronary artery disease" in payload["session_known"]
        assert len(calls) == 2
    finally:
        w.stop()


def test_provisional_result_after_final_is_discarded():
    cfg = _cfg(source_mode="ai")
    cfg.terms.ai_min_words_latin = 1
    gate = threading.Event()
    entered = threading.Event()
    calls: list = []

    class _Gated(_FakeClient):
        def post(self, url: str, json: dict) -> _Resp:
            calls.append((url, json))
            idx = len(calls)
            if idx == 1:
                entered.set()
                gate.wait(2.0)
                return _Resp('{"terms":[{"src":"GPU","dst":"GPU","category":"acronym","explain":""}]}')
            return _Resp('{"terms":[{"src":"NVLink","dst":"NVLink","category":"acronym","explain":""}]}')

    got: list = []
    final_ev = threading.Event()

    def on_terms(seg, meta, mode):
        got.append(meta)
        if meta.get("rev") == 2:
            final_ev.set()

    w = TermWatcher(cfg, on_terms, client_factory=lambda **_: _Gated([]))
    w.start(1)
    try:
        w.submit_partial(1, "GPU latency analysis matters today.")
        assert entered.wait(1.5)
        w.submit_final(1, "GPU latency analysis matters today with NVLink.", 2)
        assert final_ev.wait(1.5)
        gate.set()
        time.sleep(0.15)
        # 迟到的草稿结果不得在定稿之后覆盖/追加
        assert all(m.get("rev") == 2 for m in got)
        assert any(it["source"] == "NVLink" for it in got[-1]["items"])
    finally:
        gate.set()
        w.stop()


def test_partial_jobs_never_displace_finals_in_queue():
    cfg = _cfg(source_mode="ai")
    w = TermWatcher(cfg, lambda *_: None)
    for i in range(8):
        w._enqueue_job({"provisional": False, "row_id": i, "seq": 0})
    # 队列已满：草稿任务直接放弃，不挤掉任何定稿
    w._enqueue_job({"provisional": True, "row_id": 99, "seq": 1})
    assert len(w._q) == 8
    assert all(not job["provisional"] for job in w._q)
    # 定稿入队会清掉同行的待办草稿
    w._q[0] = {"provisional": True, "row_id": 5, "seq": 1}
    w._enqueue_job({"provisional": False, "row_id": 5, "seq": 0})
    assert all(not (job["provisional"] and job["row_id"] == 5) for job in w._q)
    # 同行新草稿覆盖旧草稿
    w._q.clear()
    w._enqueue_job({"provisional": True, "row_id": 7, "seq": 1})
    w._enqueue_job({"provisional": True, "row_id": 7, "seq": 2})
    assert len(w._q) == 1 and w._q[0]["seq"] == 2
    w.stop()


def test_partial_l1_glossary_emits_synchronously(tmp_path):
    path = tmp_path / "terms.csv"
    path.write_text(
        "source,target,src_lang,dst_lang,domain,mandatory,aliases,note\n"
        "Coronary artery disease,冠心病,en,zh,,false,,\n",
        encoding="utf-8-sig",
    )
    cfg = _cfg(source_mode="glossary")
    cfg.terms.glossary_path = str(path)
    got: list = []
    w = TermWatcher(cfg, lambda seg, meta, mode: got.append(meta))
    w.submit_partial(1, "Coronary artery disease is a condition")
    assert got and got[-1]["rev"] == 0
    assert got[-1]["items"][0]["source"] == "Coronary artery disease"
    n = len(got)
    # 同一前缀重复到达不重复发事件
    w.submit_partial(1, "Coronary artery disease is a condition")
    assert len(got) == n
    w.stop()


def test_surface_resolution_accepts_plural_inflection_and_rejects_hallucination():
    from echobridge.term_watch import _resolve_surface

    assert _resolve_surface("Cholesterol deposits or plaques are to blame.", "plaque") == "plaques"
    assert _resolve_surface("These narrow your arteries.", "artery") == "arteries"
    assert _resolve_surface("Coronary artery disease, also called CAD.", "Coronary artery disease") == "Coronary artery disease"
    assert _resolve_surface("The KV Cache latency matters.", "KV Cache") == "KV Cache"
    assert _resolve_surface("GPU cache latency matters.", "GPT-5") is None


def test_parse_json_terms_salvages_truncated_objects():
    from echobridge.term_watch import _parse_json_terms

    raw = '{"terms":[{"src":"CAD","dst":"冠心病","category":"acronym","explain":""},{"src":"LDL","dst":"低密'
    items = _parse_json_terms(raw)
    assert [it["src"] for it in items] == ["CAD"]


def test_ai_client_is_reused_and_closed_on_stop(monkeypatch):
    import echobridge.term_watch as tw

    created: list = []

    class _Client:
        def __init__(self, **kw):
            self.kw = kw
            self.closed = False
            self.posts = 0
            created.append(self)

        def post(self, url, json=None):
            self.posts += 1
            return _Resp('{"terms":[]}')

        def close(self):
            self.closed = True

    monkeypatch.setattr(tw.httpx, "Client", _Client)
    cfg = _cfg(source_mode="ai")
    w = TermWatcher(cfg, lambda *_: None)
    provider = w._provider()
    msgs = w._messages("GPU latency analysis today.", "", [])
    w._call_ai(provider, msgs)
    w._call_ai(provider, msgs)
    assert len(created) == 1 and created[0].posts == 2 and not created[0].closed
    assert created[0].kw["limits"].max_keepalive_connections >= 4
    w.stop()
    assert created[0].closed
