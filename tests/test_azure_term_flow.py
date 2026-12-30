"""Offline Azure speech-translation term delivery, including same-source corrections."""
import json
import time

import pytest

from echobridge.config import AppConfig
from echobridge.engine import Engine, _Segment
from echobridge.term_watch import TermWatcher


def _cfg(lang="en"):
    c = AppConfig()
    c.mode, c.asr.provider, c.mt.provider = "interp", "azure_translate", "passthrough"
    c.mt.source_lang, c.mt.target_lang = lang, "zh" if lang == "en" else "en"
    c.terms.source_mode, c.terms.display_mode = "ai", "panel"
    c.terms.ai_provider, c.terms.ai_api_key = "deepseek", "offline"
    return c


class _Azure:
    name = "azure_translate"
    provides_translation = uses_server_turns = True

    def __init__(self, pair):
        self.pair = pair

    def bind_final_sink(self, fn):
        self.submit = fn

    def take_final(self, sid):
        return self.pair

    def reset(self):
        pass


def _publish(engine, pair):
    a = engine._asr = _Azure(pair)
    engine._bind_asr_final(engine._run_no)
    now = time.perf_counter()
    engine._take_and_publish(_Segment(id=1, t_onset=now-1, t_last_audio=now), now,
                             keep_vad=False, cut=False)
    return a


def _complete(w, terms=()):
    sent = []

    def fake(provider, messages):
        sent.append(json.loads(messages[-1]["content"]))
        return json.dumps({"terms": list(terms)})

    w._call_ai = fake
    w._process_job(w._q.popleft())
    return sent[0]


@pytest.mark.parametrize("lang,src,dst", [
    ("zh", "量化宽松。", "Quantitative easing."),
    ("en", "Liquidity.", "流动性。"),
])
@pytest.mark.parametrize("timing", ["together", "both_late", "target_late"])
def test_azure_final_short_pair_queued_only_once(lang, src, dst, timing):
    log = []
    e = Engine(_cfg(lang), log.append)
    w = e._term_watch
    a = _publish(e, {"together": (src, dst), "both_late": None, "target_late": (src, "")}[timing])
    if timing != "together":
        assert not w._q
        a.submit(1, src, dst)
    a.submit(1, src, dst)
    assert [v.text for v in log if v.kind == "final"] == [src]
    assert [v.text for v in log if v.kind == "translation"][-1] == dst
    assert len(w._q) == 1
    assert _complete(w)["target"] == dst
    a.submit(1, src, dst)
    assert not w._q


def test_azure_late_target_upgrades_pending_long_job_never_reissues():
    e = Engine(_cfg(), lambda _: None)
    w = e._term_watch
    src = "We discussed market liquidity."
    a = _publish(e, (src, ""))
    assert len(w._q) == 1
    a.submit(1, src, "讨论了市场流动性。")
    assert _complete(w)["target"] == "讨论了市场流动性。"
    a.submit(1, src, "我们讨论了市场流动性。")
    assert not w._q


def test_azure_late_target_checks_source_and_revision():
    e = Engine(_cfg(), lambda _: None)
    w = e._term_watch
    a = _publish(e, ("Liquidity.", ""))
    a.submit(1, "Inflation.", "")
    assert not e._publish_translation_ex(1, "流动性。", by="asr", source_text="Liquidity.")[0]
    w.submit_translation(1, "无来源的旧译。")
    assert not w._q
    a.submit(1, "Inflation.", "通胀。")
    assert [(j["rev"], j["text"]) for j in w._q] == [(2, "Inflation.")]
    assert _complete(w)["target"] == "通胀。"


def test_azure_short_discourse_fillers_and_open_fragments_stay_out():
    w = TermWatcher(_cfg("zh"), lambda *_: None)
    for row, s in enumerate(("啊，那么。", "嗯，好的。", "呃。", "量化宽松"), 1):
        w.submit_final(row, s, 1, paired_target="Well.")
    assert not w._q
    w.submit_final(5, "港股。", 1, paired_target="Hong Kong stocks.")
    assert len(w._q) == 1


def test_azure_multi_sentence_budget_keeps_one_call_and_per_sentence_cap():
    c = _cfg()
    c.terms.ai_max_terms_per_sentence = 2
    src = "GPU, CPU and NPU. SSD and HDD."
    items = [dict(src=s, dst=s, category="acronym") for s in ("GPU", "CPU", "NPU", "SSD", "HDD")]
    for provider in ("azure_translate", "gemini_transcribe", "qwen_cloud_asr"):
        c.asr.provider = provider
        got = []
        w = TermWatcher(c, lambda row, m, mode: got.extend(i["source"] for i in m["items"]))
        w.submit_final(1, src, 1, paired_target="芯片和存储设备。")
        payload = _complete(w, items)
        assert not w._q
        if provider == "azure_translate":
            assert payload["max_terms"] == 4
            assert got == ["GPU", "CPU", "SSD", "HDD"]
        else:
            assert payload["max_terms"] == 2
            assert got == ["GPU", "CPU"]


def test_azure_single_sentence_and_draft_keep_user_budget():
    c = _cfg()
    c.terms.ai_max_terms_per_sentence = 2
    w = TermWatcher(c, lambda *_: None)
    w.submit_partial(1, "GPU and CPU. SSD and HDD.", paired_target="草稿。")
    assert _complete(w)["max_terms"] == 2
    w.submit_final(1, "GPU and CPU cost $1.25 each.", 1, paired_target="价钱。")
    assert _complete(w)["max_terms"] == 2


def test_azure_local_glossary_allocates_per_sentence_only_for_finals(tmp_path):
    codes = ["GPU", "CPU", "NPU", "FPGA", "ASIC", "DRAM", "SRAM", "HBM", "SSD", "HDD"]
    path = tmp_path / "words.csv"
    path.write_text("source,target\n" + "".join(f"{k},{k}\n" for k in codes), encoding="utf-8")
    c = _cfg()
    c.terms.source_mode, c.terms.glossary_path = "glossary", str(path)
    got = []
    def collect(row, m, mode):
        got.append(len(m["items"]))

    w = TermWatcher(c, collect)
    src = "GPU, CPU, NPU, FPGA, ASIC. DRAM, SRAM, HBM, SSD, HDD."
    w.submit_partial(1, src)
    w.submit_final(1, src, 1, paired_target="")
    # 单句使用空会话，避免上一行已确认的词条由缓存复提。
    fresh = TermWatcher(c, collect)
    fresh.submit_final(2, src.replace("ASIC.", "ASIC,"), 1, paired_target="")
    assert got == [8, 10, 8]
    assert not w._q and not fresh._q
    # Azure 连接降级后的本机原文没有配对标记，仍按通用词表上限处理。
    TermWatcher(c, collect).submit_final(3, src, 1)
    assert got[-1] == 8


def test_azure_fallback_uses_actual_source_for_prompt_and_still_accepts_old_callback():
    class Local:
        name = "rumble2_flash"
        provides_translation = False

    e = Engine(_cfg(), lambda _: None)
    e._asr = Local()
    w = e._term_watch
    prompts = []

    def collect(provider, messages):
        prompts.append("逐句扫描原文" in messages[0]["content"])
        return '{"terms":[]}'

    w._call_ai = collect
    w.submit_partial(1, "We discussed GPU pricing.")
    w._process_job(w._q.popleft())
    for row, recognizer in ((1, e._asr), (2, _Azure(None))):
        now = time.perf_counter()
        seg = _Segment(id=row, t_onset=now-1, t_last_audio=now)
        e._publish_final_one(seg, "We discussed GPU pricing." if row == 1 else "We reviewed CPU supply.",
                             now, now, False, False, row, independent=True, source_asr=recognizer)
        w._process_job(w._q.popleft())
    assert prompts == [False, False, True]


def test_azure_only_uses_accepted_matching_target_if_it_arrived_first():
    w = TermWatcher(_cfg(), lambda *_: None)
    w.submit_translation(1, "流动性。", azure_ref=(1, "Liquidity."))
    w.submit_final(1, "Liquidity.", 1, paired_target="")
    assert _complete(w)["target"] == "流动性。"
    w.submit_final(1, "Inflation.", 2, paired_target="")
    w.submit_translation(1, "流动性。", azure_ref=(1, "Liquidity."))
    assert not w._q
