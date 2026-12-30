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


def test_azure_term_job_uses_the_matching_translation_and_only_returns_grounded_terms():
    calls = []
    cfg = _cfg(mode="interp", source_mode="ai")
    cfg.asr.provider = "azure_translate"
    cfg.mt.source_lang, cfg.mt.target_lang = "zh", "en"
    got = []
    payload = json.dumps({"terms": [
        {"src": "量化宽松", "dst": "quantitative easing", "category": "term"},
        {"src": "通胀目标", "dst": "inflation target", "category": "term"},
    ]})
    watcher = TermWatcher(cfg, lambda row, meta, mode: got.extend(meta["items"]),
                          client_factory=lambda **_: _FakeClient([payload], calls=calls))
    watcher.submit_translation(1, "A preceding translation.")
    watcher.submit_final(1, "量化宽松。", 2, paired_target="Quantitative easing.")
    watcher.submit_translation(1, "An unrelated later translation.")
    watcher._process_job(watcher._q.popleft())

    messages = calls[0][1]["messages"]
    assert "逐句扫描原文" in messages[0]["content"]
    assert json.loads(messages[1]["content"])["target"] == "Quantitative easing."
    assert [(item["source"], item["target"]) for item in got] == [("量化宽松", "quantitative easing")]


def test_azure_short_final_gate_respects_provider_mode_and_missing_pair():
    cfg = _cfg(mode="interp", source_mode="ai")
    cfg.asr.provider = "azure_translate"
    watcher = TermWatcher(cfg, lambda *_: None)
    watcher.submit_partial(1, "港股。")
    watcher.submit_final(2, "港股。", 1, paired_target="")
    watcher.submit_final(3, "嗯嗯。", 1, paired_target="Mm-hmm.")
    watcher.submit_final(4, "Liquidity", 1, paired_target="流动性")
    assert not watcher._q
    watcher.submit_final(5, "Liquidity.", 1, paired_target="流动性。")
    assert watcher._q.popleft()["paired_target"] == "流动性。"

    cfg.asr.provider = "azure_speech"
    watcher.submit_final(6, "港股。", 1, paired_target="Hong Kong equities.")
    assert not watcher._q
    assert "逐句扫描原文" not in watcher._messages("港股。", "", [])[0]["content"]

    cfg.asr.provider = "azure_translate"
    cfg.terms.source_mode = "glossary"
    watcher.submit_final(7, "港股。", 1, paired_target="Hong Kong equities.")
    assert not watcher._q


def test_engine_delivers_azure_term_context_on_queued_and_late_finals():
    from echobridge.engine import Engine, _Segment

    class Azure:
        name = "azure_translate"
        provides_translation = uses_server_turns = True

        def take_final(self, seg_id):
            return "量化宽松。", "Quantitative easing."

        def reset(self):
            pass

    cfg = _cfg(mode="interp", source_mode="ai")
    cfg.asr.provider = "azure_translate"
    cfg.mt.source_lang, cfg.mt.target_lang, cfg.mt.provider = "zh", "en", "passthrough"
    event_log = []
    engine = Engine(cfg, event_log.append)
    engine._asr = Azure()

    engine._take_and_publish(_Segment(id=1, t_onset=1.0, t_last_audio=2.0), 2.0, keep_vad=False, cut=False)
    watcher = engine._term_watch
    first_job = watcher._q.popleft()
    assert (first_job["row_id"], first_job["text"], first_job["paired_target"]) == (
        1, "量化宽松。", "Quantitative easing."
    )
    engine._on_asr_final(1, "量化宽松。流动性。", "Quantitative easing. Liquidity.")
    late_job = watcher._q.popleft()
    assert (late_job["row_id"], late_job["text"], late_job["paired_target"]) == (
        1, "量化宽松。流动性。", "Quantitative easing. Liquidity."
    )
    assert [(ev.kind, ev.text) for ev in event_log if ev.kind == "translation"] == [
        ("translation", "Quantitative easing."),
        ("translation", "Quantitative easing. Liquidity."),
    ]


def test_engine_only_pairs_azure_term_drafts_with_the_matching_source_snapshot():
    import numpy as np

    from echobridge.engine import Engine, _Segment

    source = "市场流动性和长期资本配置都受影响。"
    target = "Market liquidity and long-term capital allocation are both affected."

    class Azure:
        name = "azure_translate"
        provides_translation = uses_server_turns = True
        snapshot_reads = 0
        coverage = source

        def accept(self, block):
            return source

        def take_aligned_partial(self):
            self.snapshot_reads += 1
            return self.coverage, target

        def take_partial_translation(self):
            return target

    cfg = _cfg(mode="interp", source_mode="ai")
    cfg.asr.provider = "azure_translate"
    cfg.mt.source_lang, cfg.mt.target_lang, cfg.mt.provider = "zh", "en", "passthrough"
    engine = Engine(cfg, lambda _: None)
    asr = engine._asr = Azure()
    block = np.zeros(320, dtype=np.float32)

    engine._seg = _Segment(id=1, t_onset=1.0, t_last_audio=1.0)
    engine._feed(block, 0.0, 1.02)
    assert engine._term_watch._q.popleft()["paired_target"] == target
    assert asr.snapshot_reads == 1

    engine._seg = _Segment(id=2, t_onset=2.0, t_last_audio=2.0)
    asr.coverage = "另一版原文。"
    engine._feed(block, 0.0, 2.02)
    assert engine._term_watch._q.popleft()["paired_target"] == ""
    assert asr.snapshot_reads == 2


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
    assert got and got[0][1]["merge"] is False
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


def test_three_failures_backoff_30s(tmp_path):
    """分级退避：2 次→3s、4 次→10s、6 次→25s（单独失败每次正常计数）。"""
    now = [100.0]
    cfg = _cfg(source_mode="ai")
    cfg.terms.ai_min_words_latin = 1
    w = TermWatcher(
        cfg, lambda *_: None, clock=lambda: now[0], audit_dir=tmp_path
    )
    try:
        exc = RuntimeError("ReadTimeout: request timed out")
        w._record_ai_error(exc, row_id=1, rev=0, provisional=True)
        assert w._failures == 1 and w._backoff_until == 0.0
        now[0] += 2.0
        w._record_ai_error(exc, row_id=2, rev=1)
        assert w._failures == 2
        assert w._backoff_until == now[0] + 3.0
        now[0] += 4.0
        w._record_ai_error(exc, row_id=3, rev=1)
        assert w._failures == 3
        assert w._backoff_until == now[0] + 3.0
        now[0] += 4.0
        w._record_ai_error(exc, row_id=4, rev=1)
        assert w._failures == 4
        assert w._backoff_until == now[0] + 10.0
        now[0] += 11.0
        w._record_ai_error(exc, row_id=5, rev=1)
        assert w._failures == 5
        assert w._backoff_until == now[0] + 10.0
        now[0] += 11.0
        w._record_ai_error(exc, row_id=6, rev=1)
        assert w._failures == 6
        assert w._backoff_until == now[0] + 25.0
        # 日志完整且不含敏感词
        files = list(tmp_path.glob("terms-audit-*.jsonl"))
        assert files
        rows = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
        errs = [r for r in rows if r["kind"] == "term_call_err"]
        assert len(errs) == 6
        assert all(r["err_type"] for r in errs)
        assert all("backoff_s" in r and "failures" in r for r in errs)
        assert [r["backoff_s"] for r in errs] == [0.0, 3.0, 3.0, 10.0, 10.0, 25.0]
        assert (tmp_path / "app.log").exists()
    finally:
        w.stop()


def test_concurrent_worker_failures_coalesce_into_one_wave():
    cfg = _cfg(source_mode="ai")
    cfg.terms.ai_min_words_latin = 1
    lock = threading.Lock()
    entered = 0
    barrier = threading.Barrier(4)

    class _BurstClient:
        def post(self, url: str, json: dict) -> _Resp:
            nonlocal entered
            with lock:
                entered += 1
            try:
                barrier.wait(timeout=2.0)
            except Exception:
                pass
            raise RuntimeError("ReadTimeout: all workers timed out")

        def close(self) -> None:
            return None

    shared = _BurstClient()
    w = TermWatcher(cfg, lambda *_: None, client_factory=lambda **_: shared)
    w.start(1)
    try:
        for i in range(4):
            w.submit_final(i + 1, "GPU latency analysis today.", i + 1)
        deadline = time.time() + 2.0
        while time.time() < deadline and (
            entered < 4 or w._inflight_ai > 0 or entered == 0
        ):
            time.sleep(0.01)
        time.sleep(0.15)
        # 同批 4 个并发超时合并为 1 次失败，不触发退避停摆
        assert w._failures == 1
        assert w._backoff_until == 0.0
    finally:
        w.stop()


def test_hard_auth_error_fuses_and_records_audit_without_secret(tmp_path):
    cfg = _cfg(source_mode="ai")
    cfg.terms.ai_min_words_latin = 1
    calls: list = []
    got: list = []

    class _AuthError(Exception):
        def __init__(self) -> None:
            super().__init__(
                "Client error '401 Unauthorized' for url https://api.deepseek.com/v1/chat/completions "
                "Authorization: Bearer sk-terms-secret-key"
            )
            self.response = type("Resp", (), {"status_code": 401})()

    class _AuthClient(_FakeClient):
        def post(self, url: str, json: dict) -> _Resp:
            calls.append(url)
            raise _AuthError()

    w = TermWatcher(
        cfg,
        lambda seg, meta, mode: got.append((seg, meta, mode)),
        client_factory=lambda **_: _AuthClient([]),
        audit_dir=tmp_path,
    )
    w.start(1)
    try:
        w.submit_final(1, "GPU latency analysis today.", 1)
        deadline = time.time() + 2.0
        while time.time() < deadline and w._backoff_until != float("inf"):
            time.sleep(0.01)
        assert w._backoff_until == float("inf")
        # 鉴权硬错直接熔断本场：后续句子不再发请求，也不向 UI 发任何报错文本
        w.submit_final(2, "GPU latency analysis today again.", 2)
        time.sleep(0.15)
        assert len(calls) == 1
        assert got == []
        files = list(tmp_path.glob("terms-audit-*.jsonl"))
        assert files
        rows = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
        assert rows[0]["kind"] == "term_session"
        assert rows[0]["run"] == 1 and rows[0]["max_terms"] == 8
        errs = [r for r in rows if r["kind"] == "term_call_err"]
        assert errs and errs[0]["status_code"] == 401
        assert errs[0]["failures"] == 0
        assert "sk-terms-secret-key" not in json.dumps(rows, ensure_ascii=False)
        log_text = (tmp_path / "app.log").read_text(encoding="utf-8")
        assert "sk-terms-secret-key" not in log_text
        assert "401" in log_text
        # 新一场重置熔断
        w.start(2)
        assert w._backoff_until == 0.0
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


def test_prompt_precise_first_standard_terms_and_bilingual_examples():
    cfg = _cfg(source_mode="ai")
    w = TermWatcher(cfg, lambda *_: None)
    msgs = w._messages("This can cause chest pain and shortness of breath.", "", [])
    system = msgs[0]["content"]
    assert "识别要全" in system
    assert "尽量找全" in system
    assert "宁准勿滥" not in system
    assert "chest pain" in system and "shortness of breath" in system
    assert "常见词" in system
    # 召回优先：专业概念 + 专有名词示例，不再用大段严禁清单压住模型
    assert "心肌梗死" in system and "室颤" in system and "住院死亡率" in system
    assert "鲁迅" in system and "安贞医院" in system and "The Beatles" in system
    # 全行业适用：不限于医学，金融/科技/工程/法律/体育等示例齐备
    assert "各行各业" in system and "不限于医学" in system and "行业不设限" in system
    assert "quantitative easing" in system and "可转债" in system and "久期" in system
    assert "vector database" in system and "光刻机" in system and "federated learning" in system
    assert "force majeure" in system and "竞业限制" in system and "注塑成型" in system
    assert "世界人工智能大会" in system and "欧冠联赛" in system and "Paris" not in system
    # 标准词典译法 + 禁止时态/动词变形碎片
    assert "sudden death" in system and "occlusion" in system and "resuscitation" in system
    assert "died suddenly" in system and "strikes" in system
    # session_known 只有短词时仍须提取更完整复合词
    assert "session_known" in system and "复合词" in system
    # 中译英示例（双语锚定）
    assert "myocardial infarction" in system and "心肌梗死" in system
    assert "sudden cardiac death" in system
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
        elif meta.get("rev") == 3 and any(it["source"] == "heart attack" for it in meta["items"]):
            final_ev.set()

    w = TermWatcher(cfg, on_terms, client_factory=factory)
    w.start(1)
    try:
        w.submit_partial(1, "Coronary artery disease is a condition that affects your heart.")
        assert partial_ev.wait(2.0)
        first = got[-1][1]
        assert first["rev"] == 0 and first["merge"] is False
        assert [it["source"] for it in first["items"]] == ["Coronary artery disease"]
        # 定稿到达：统一整行全量快照（merge=False），含草稿已出词 + 定稿新词
        w.submit_final(1, "Coronary artery disease can cause a heart attack.", 3)
        assert final_ev.wait(2.0)
        final_items = got[-1][1]["items"]
        assert got[-1][1]["merge"] is False
        assert {it["source"] for it in final_items} == {"Coronary artery disease", "heart attack"}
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


# ======================================================================
# 术语输出报错与前缀重复修复（2026-12-15）回归
# ======================================================================
class _FnClient:
    """按请求正文动态返回的假 AI 客户端，便于覆盖多轮草稿/定稿交互。"""

    def __init__(self, fn) -> None:
        self.fn = fn
        self.calls: list[dict] = []

    def post(self, url: str, json: dict) -> _Resp:
        self.calls.append(json)
        payload = __import__("json").loads(json["messages"][-1]["content"])
        body = self.fn(payload["source"], payload)
        return _Resp(body if isinstance(body, str) else _json_terms(body))

    def close(self) -> None:
        return None


def _json_terms(items: list[dict]) -> str:
    return json.dumps({"terms": items}, ensure_ascii=False)


def _term(src: str, dst: str, category: str = "term") -> dict:
    return {"src": src, "dst": dst, "category": category, "explain": ""}


def test_partial_text_never_splits_compound_and_defers_near_open_tail():
    from echobridge.term_watch import _near_open_tail, _partial_text

    out = _partial_text("一个是中国的一个心肌梗死")
    assert "心肌" not in out and "梗死" not in out
    assert len(out) <= len("一个是中国的一个心肌梗死") - 4
    assert _partial_text("一个是中国的一个心肌梗死。") == "一个是中国的一个心肌梗死。"
    # 保留末尾 2 个完整英文单词
    assert _partial_text("myocardial infarction is a") == "myocardial infarction"
    assert _near_open_tail("一个是中国的一个心肌", "心肌") is True
    assert _near_open_tail("一个是中国的一个心肌梗死可能会", "心肌梗死") is False
    assert _near_open_tail("心肌梗死，", "心肌梗死") is False

    cfg = _cfg(source_mode="ai")
    cfg.mt.target_lang = "en"
    cfg.mt.source_lang = "zh"
    cfg.terms.ai_min_chars_cjk = 1
    got: list[tuple[int, dict]] = []
    final_ev = threading.Event()

    def on_terms(seg: int, meta: dict, _mode: str) -> None:
        got.append((seg, meta))
        if meta.get("rev") == 2 and any(
            it["source"] == "心肌梗死" for it in meta["items"]
        ):
            final_ev.set()

    def respond(source: str, _payload: dict):
        if "。" in source:
            return [
                _term("心肌", "myocardium"),
                _term("心肌梗死", "myocardial infarction"),
                _term("注册研究", "registry study"),
            ]
        return [_term("心肌", "myocardium")]

    client = _FnClient(respond)
    w = TermWatcher(cfg, on_terms, client_factory=lambda **_: client)
    w.start(1)
    try:
        # 草稿早段命中紧贴句尾的短词「心肌」：暂缓发射，0 输出
        w.submit_partial(1, "一个是中国的一个心肌梗死啊啊")
        time.sleep(0.25)
        assert got == []
        # 定稿后只保留完整长词，短词被吞并
        w.submit_final(1, "一个是中国的一个心肌梗死注册研究。", 2)
        assert final_ev.wait(2.0)
        last = got[-1][1]
        assert last["merge"] is False
        assert [it["source"] for it in last["items"]] == ["心肌梗死", "注册研究"]
        # 草稿结果绝不写会话缓存
        assert "心肌" not in w._session_cache
        assert "心肌梗死" in w._session_cache
    finally:
        w.stop()


def test_dedupe_subsumed_long_term_swallows_short_and_keeps_independent_terms():
    from echobridge.term_watch import TermItem, _dedupe_subsumed

    def ti(src: str, origin: str = "ai") -> TermItem:
        return TermItem(key=src.casefold(), source=src, target="x", origin=origin)

    kept, evicted = _dedupe_subsumed(
        [ti("心肌"), ti("心肌梗死"), ti("梗死"), ti("注册研究")],
        "一个是中国的一个心肌梗死注册研究",
    )
    assert [it.source for it in kept] == ["心肌梗死", "注册研究"]
    assert set(evicted) == {"心肌", "梗死"}

    kept, evicted = _dedupe_subsumed(
        [ti("心肌"), ti("心肌梗死"), ti("坏死")],
        "心肌是心脏的肌肉，心肌梗死会导致心肌坏死",
    )
    assert [it.source for it in kept] == ["心肌", "心肌梗死", "坏死"]
    assert evicted == []

    kept, evicted = _dedupe_subsumed(
        [ti("猝死"), ti("心脏猝死")], "为什么人会心脏猝死"
    )
    assert [it.source for it in kept] == ["心脏猝死"]
    assert evicted == ["猝死"]

    kept, evicted = _dedupe_subsumed(
        [ti("心肌梗死患者"), ti("心肌梗死")],
        "中国半数心肌梗死患者在发作时",
    )
    assert [it.source for it in kept] == ["心肌梗死患者"]
    assert evicted == ["心肌梗死"]


def test_row_snapshot_evicts_short_term_and_emits_full_snapshot():
    cfg = _cfg(source_mode="ai")
    cfg.mt.target_lang, cfg.mt.source_lang = "en", "zh"
    cfg.terms.ai_min_chars_cjk = 1
    got: list[dict] = []
    done = threading.Event()

    def on_terms(_seg: int, meta: dict, _mode: str) -> None:
        got.append(meta)
        if any(it["source"] == "心肌梗死" for it in meta["items"]):
            done.set()

    def respond(source: str, _payload: dict):
        if "梗死" in source:
            return [_term("心肌", "myocardium"), _term("心肌梗死", "myocardial infarction")]
        return [_term("心肌", "myocardium")]

    w = TermWatcher(cfg, on_terms, client_factory=lambda **_: _FnClient(respond))
    w.start(1)
    try:
        # 草稿中「心肌」后面还有多个汉字（非句尾），正常提前抽取并上屏
        w.submit_partial(1, "我们讨论心肌的问题，然后继续说别的内容")
        deadline = time.time() + 2.0
        while time.time() < deadline and not got:
            time.sleep(0.01)
        assert got and [it["source"] for it in got[-1]["items"]] == ["心肌"]
        assert got[-1]["merge"] is False
        assert "心肌" not in w._session_cache  # 草稿不写缓存
        # 定稿出现完整词「心肌梗死」：整行快照只剩长词（短词被吞并）
        w.submit_final(1, "我们讨论心肌梗死的问题。", 2)
        assert done.wait(2.0)
        deadline = time.time() + 2.0
        while time.time() < deadline and [
            it["source"] for it in got[-1]["items"]
        ] != ["心肌梗死"]:
            time.sleep(0.01)
        last = got[-1]
        assert last["merge"] is False
        assert [it["source"] for it in last["items"]] == ["心肌梗死"]
        assert "心肌梗死" in w._session_cache
    finally:
        w.stop()


def test_cache_hits_longest_non_overlapping(tmp_path):
    from echobridge.term_watch import TermItem

    cfg = _cfg(source_mode="ai")
    w = TermWatcher(cfg, lambda *_: None)

    def cached(src: str, dst: str) -> TermItem:
        return TermItem(
            key=src.casefold(), source=src, target=dst,
            src_surfaces=[src], dst_surfaces=[dst],
        )

    try:
        w._session_cache["心肌"] = cached("心肌", "myocardium")
        w._session_cache["梗死"] = cached("梗死", "infarction")
        w._session_cache["心肌梗死"] = cached("心肌梗死", "myocardial infarction")
        hits = w._cache_hits_locked("中国心肌梗死的住院死亡率", set(), set())
        assert [h.source for h in hits] == ["心肌梗死"]
        assert all(h.repeated is True for h in hits)
        # 独立出现的「心肌」仍可命中
        hits = w._cache_hits_locked("他的心肌里面有问题", set(), set())
        assert [h.source for h in hits] == ["心肌"]
        # 独立出现两者时都保留
        hits = w._cache_hits_locked("缺血会导致心肌梗死并损伤心肌", set(), set())
        assert {h.source for h in hits} == {"心肌梗死", "心肌"}
    finally:
        w.stop()


def test_validate_term_item_quality_and_parse_gates():
    from echobridge.term_watch import _parse_json_terms, _validate_term_item

    assert _validate_term_item("心肌梗死", "myocardial infarction", "en") is None
    assert _validate_term_item("KV Cache", "键值缓存", "zh") is None
    assert _validate_term_item("GPU", "GPU", "zh", "acronym") is None
    # 空 dst 不得静默回退原词
    assert _validate_term_item("心肌", "心肌", "en") == "same_as_src"
    assert _validate_term_item("心肌梗死", "", "en") == "empty_dst"
    # 目标语种校验
    assert _validate_term_item("心肌梗死", "心肌梗死", "en") == "same_as_src"
    assert _validate_term_item("心肌梗死", "heart attack 心梗", "en") == "bad_lang"
    assert _validate_term_item("Hypertension", "high blood pressure", "zh") == "bad_lang"
    # 同语言方向保留原词合法（英文术语在英译英 / 中文术语在中文目标）
    assert _validate_term_item("acute myocardial infarction", "acute myocardial infarction", "en") is None
    assert _validate_term_item("心肌梗死", "心肌梗死", "zh") is None
    # 长度/格式/异常报错文本
    assert _validate_term_item("心", "heart", "en") == "bad_length"
    assert _validate_term_item("这是一个非常非常长的句子超过十六个汉字限制", "x", "zh") == "bad_length"
    assert _validate_term_item(" hypertension " * 10, "高血压", "zh") == "bad_length"
    assert _validate_term_item("心肌梗死", "myocardial\ninfarction", "en") == "bad_format"
    assert _validate_term_item("心肌梗死", '{"error": "timeout"}', "en") in ("error_text", "bad_format")
    assert _validate_term_item("心肌梗死", "timeout", "en") == "error_text"
    assert _validate_term_item("心肌梗死", "error rate", "en") is None
    assert _validate_term_item("心肌梗死", "无法翻译", "en") in ("error_text", "bad_lang")
    # 泛词与残词
    assert _validate_term_item("门槛", "threshold", "en") == "stopword"
    assert _validate_term_item("发作", "strikes", "en") == "stopword"
    assert _validate_term_item("生活方式", "lifestyle", "en") == "stopword"
    assert _validate_term_item("心肌梗", "myocardial infarction", "en", text="不知道自己是心肌梗") == "stopword"
    # 异常 JSON 不被误捞
    assert _parse_json_terms('{"error":{"message":"rate limit","src":"x"}}') == []
    assert _parse_json_terms('Sorry, {"error":{"message":"timeout","dst":"y"}}') == []
    assert _parse_json_terms("this is not json at all") == []


def test_audit_ok_emit_and_rejected_reasons(tmp_path):
    cfg = _cfg(source_mode="ai")
    cfg.mt.target_lang, cfg.mt.source_lang = "en", "zh"
    cfg.terms.ai_min_chars_cjk = 1
    got: list[dict] = []
    ev = threading.Event()

    def respond(_source: str, _payload: dict):
        return [
            _term("心肌梗死", "myocardial infarction"),
            _term("发作", "strikes"),            # stopword（原文含「发作」）
            _term("室颤", "室颤"),               # not_in_source
            _term("心", "heart"),                # bad_length
        ]

    def on_terms(_seg: int, meta: dict, _mode: str) -> None:
        got.append(meta)
        ev.set()

    client = _FnClient(respond)
    w = TermWatcher(cfg, on_terms, client_factory=lambda **_: client, audit_dir=tmp_path)
    w.start(1)
    try:
        w.submit_final(1, "中国半数心肌梗死患者在发作时不知道自己是心肌梗死。", 1)
        assert ev.wait(2.0)
        assert [it["source"] for it in got[-1]["items"]] == ["心肌梗死"]
        files = list(tmp_path.glob("terms-audit-*.jsonl"))
        assert files
        rows = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
        kinds = [r["kind"] for r in rows]
        assert "term_session" in kinds and "term_call_ok" in kinds and "term_emit" in kinds
        ok = [r for r in rows if r["kind"] == "term_call_ok"][0]
        assert ok["row_id"] == 1 and ok["provisional"] is False
        assert ok["in_chars"] == len("中国半数心肌梗死患者在发作时不知道自己是心肌梗死。")
        assert ok["raw_count"] == 4 and ok["kept_count"] == 1
        assert ok["rejected_reasons"].get("stopword") == 1
        assert ok["rejected_reasons"].get("not_in_source") == 1
        assert ok["rejected_reasons"].get("bad_length") == 1
        emit = [r for r in rows if r["kind"] == "term_emit"][-1]
        assert emit["merge"] is False and emit["items"] == [["心肌梗死", "myocardial infarction", "ai", False]]
        assert "sk-terms-test" not in json.dumps(rows, ensure_ascii=False)
    finally:
        w.stop()
