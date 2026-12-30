"""Term draining, session isolation, and final snapshots. No microphone or API."""
import json
import threading
import time

import pytest

from echobridge.config import AppConfig
from echobridge.engine import Engine, _Segment
from echobridge.mt.base import PassthroughTranslator
from echobridge.term_watch import TermWatcher, _validate_term_item


def _cfg(provider="azure_translate", mode="ai"):
    c = AppConfig()
    c.mode, c.asr.provider = "interp", provider
    c.mt.provider, c.mt.source_lang, c.mt.target_lang = "passthrough", "en", "zh"
    c.terms.source_mode, c.terms.display_mode = mode, "panel"
    c.terms.ai_provider, c.terms.ai_api_key = "deepseek", "offline"
    return c


def _reply(w, *pairs):
    sent = []

    def respond(provider, messages):
        sent.append(json.loads(messages[-1]["content"]))
        return json.dumps({"terms": [dict(src=s, dst=t, category="acronym") for s,t in pairs]})

    w._call_ai = respond
    w._process_job(w._q.popleft())
    return sent[0]


@pytest.mark.parametrize("source", ["glossary", "ai"])
def test_engine_receives_terms_on_close_and_clears_on_restart(tmp_path, source):
    class Azure:
        name = "azure_translate"
        provides_translation = uses_server_turns = True

        def bind_final_sink(self, fn):
            self.fn = fn

        def take_final(self, sid):
            self.sid = sid
            return None

        def reset(self):
            pass

        def close(self):
            self.fn(self.sid, "Liquidity.", "流动性。")

    c = _cfg(mode=source)
    path = tmp_path / "local.csv"
    path.write_text("source,target\nLiquidity,流动性\n", encoding="utf-8")
    c.terms.glossary_path = str(path)
    events = []
    eng = Engine(c, events.append)
    eng._term_watch._call_ai = lambda *_: '{"terms":[{"src":"Liquidity","dst":"流动性"}]}'
    for run in (1, 2):
        eng._asr, eng._mt = Azure(), PassthroughTranslator()
        eng.start(capture=False)
        try:
            assert not eng._term_watch._row_seen
            now = time.perf_counter()
            eng._take_and_publish(_Segment(id=eng._new_seg_id(), t_onset=now-1, t_last_audio=now), now,
                                  keep_vad=False, cut=False)
        finally:
            eng.stop()
        terms = [ev for ev in events if ev.kind == "terms"]
        assert [ev.meta["run"] for ev in terms] == [run]
        assert terms[0].meta["items"][0]["target"] == "流动性"
        assert [ev.text for ev in events if ev.kind == "translation"] == ["流动性。"]
        assert events[-1].kind == "status" and events[-1].text == "stopped"
        assert not eng._term_watch.active
        events.clear()


@pytest.mark.parametrize("status", [401, 503, 200])
def test_previous_session_result_does_not_touch_new_session(status):
    w = TermWatcher(_cfg(), lambda *_: None)
    arrived, release = threading.Event(), threading.Event()

    class OldFailure(Exception):
        status_code = status

    def reply(*_):
        arrived.set()
        assert release.wait(5)
        if status != 200:
            raise OldFailure("previous session")
        return '{"terms":[{"src":"GPU","dst":"图形处理器"}]}'

    w._call_ai = reply
    w.start(1)
    old = list(w._threads)
    try:
        w.submit_final(1, "We discussed GPU production.", 1)
        assert arrived.wait(3)
        w.stop()
        w.start(2)
        w._failures = 1
        release.set()
        for t in old:
            t.join(2)
            assert not t.is_alive()
        assert w._failures == 1
        assert w._backoff_until == 0.0
        assert not w._row_seen and not w._session_cache
    finally:
        release.set()
        w.stop()


def test_draining_skips_drafts_and_obeys_time_budget():
    w = TermWatcher(_cfg(), lambda *_: None)
    arrived, release = threading.Event(), threading.Event()

    def slow(*_):
        arrived.set()
        release.wait(4)
        return '{"terms":[]}'

    w._call_ai = slow
    w.start(1)
    try:
        w.begin_drain()
        w.submit_partial(1, "We discussed GPU pricing.")
        assert not w._partial_state
        w.submit_final(1, "We discussed GPU pricing.", 1)
        assert arrived.wait(2)
        start = time.monotonic()
        w.stop(deadline=start + 0.01)
        assert time.monotonic() - start < 0.25
        assert not w.active
    finally:
        release.set()
        w.stop()


@pytest.mark.parametrize("provider", ["azure_translate", "gemini_transcribe", "qwen_cloud_asr"])
def test_source_revision_removes_provisional_term_before_final_ai(provider):
    events = []
    w = TermWatcher(_cfg(provider), lambda _, m, mode: events.append(m))
    w.submit_partial(1, "We discussed GPU supply.")
    _reply(w, ("GPU", "图形处理器"))
    assert events[-1]["rev"] == 0
    w.submit_final(1, "We discussed CPU supply.", 1)
    assert events[-1]["items"] == [] and events[-1]["rev"] == 1 and not events[-1]["merge"]
    sent = _reply(w, ("CPU", "中央处理器"))
    assert "gpu" not in sent["session_known"]
    assert list(w._session_cache) == ["cpu"]
    assert [v["source"] for v in events[-1]["items"]] == ["CPU"]
    w.submit_final(1, "We discussed logistics.", 2)
    assert events[-1]["items"] == []
    assert not w._session_cache
    n = len(events)
    w.submit_final(1, "We discussed GPU supply.", 1)
    assert len(events) == n


def test_glossary_revision_uses_current_alias_and_preserves_priority(tmp_path):
    f = tmp_path / "alias.csv"
    f.write_text("source,target,aliases\ncentral processing unit,中央处理器,CPU|processor\n", encoding="utf-8")
    c = _cfg(mode="hybrid")
    c.terms.glossary_path = str(f)
    events = []
    w = TermWatcher(c, lambda _, m, mode: events.append(m))
    w.submit_partial(1, "We discussed CPU supply.")
    w.submit_final(1, "We discussed processor supply.", 1)
    _reply(w, ("processor", "处理程序"))
    assert [(i["src_surfaces"], i["target"]) for i in events[-1]["items"]] == [(["processor"], "中央处理器")]
    w.submit_final(1, "We discussed other issues.", 2)
    assert events[-1]["items"] == []


def test_authoritative_term_can_correct_provisional_sense_and_spelling():
    events = []
    w = TermWatcher(_cfg(), lambda _, m, mode: events.append(m))
    w.submit_partial(1, "The cad story changed.")
    _reply(w, ("cad", "计算机辅助设计"))
    w.submit_final(1, "The CAD patient had chest pain.", 1, paired_target="冠心病患者出现胸痛。")
    payload = _reply(w, ("CAD", "冠心病"))
    assert "cad" not in payload["session_known"]
    assert [(i["source"], i["target"]) for i in events[-1]["items"]] == [("CAD", "冠心病")]
    assert w._session_cache["cad"].target == "冠心病"


def test_cache_retains_confirmed_draft_when_no_new_terms():
    events = []
    w = TermWatcher(_cfg(), lambda _, m, mode: events.append(m))
    w.submit_partial(1, "Robotics is expanding rapidly.")
    _reply(w, ("Robotics", "机器人技术"))
    w.submit_final(1, "Robotics is expanding rapidly.", 1)
    _reply(w)
    w.submit_final(2, "Robotics.", 1)
    assert events[-1]["items"][0]["repeated"]


def test_full_mixed_queue_evicts_draft_before_final():
    w = TermWatcher(_cfg(), lambda *_: None)
    w.submit_final(1, "We discussed GPU production.", 1)
    for i in range(2, 9):
        w.submit_partial(i, "We discussed GPU production.")
    w.submit_final(9, "We discussed CPU production.", 1)
    assert len(w._q) == 8
    assert [j["row_id"] for j in w._q if not j["provisional"]] == [1, 9]


@pytest.mark.parametrize("src,dst", [
    ("跟踪误差", "tracking error"), ("标准误差", "standard error"),
    ("均方误差", "mean squared error"), ("绝对误差", "absolute error"),
])
def test_valid_error_metrics_have_a_source_and_a_noun_phrase(src, dst):
    assert _validate_term_item(src, dst, "en", text=f"计算{src}。") is None


@pytest.mark.parametrize("dst", [
    "error", "Internal Server Error", "request error", "API error", "unknown error",
    "Authentication error", "timeout error", "error 503", "HTTP 403", "sorry",
    "standard error: failed to fetch", "tracking error\nretry",
])
def test_error_responses_still_filtered_for_measurements(dst):
    assert _validate_term_item("跟踪误差", dst, "en") in ("error_text", "bad_format", "too_long")
