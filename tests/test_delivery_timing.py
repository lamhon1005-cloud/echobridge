"""固定同一批 ASR 消息，改变取件时机。无需密钥、网络或机器时序假设。"""
import time
from types import SimpleNamespace

import pytest

from echobridge.asr.factory import build_asr
from echobridge.config import AppConfig
from echobridge.engine import Engine


def _engine(provider, lang="en"):
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = provider
    cfg.asr.language = cfg.mt.source_lang = lang
    cfg.mt.target_lang = "zh" if lang == "en" else "en"
    cfg.mt.provider = "deepseek"
    cfg.dashscope.api_key = cfg.deepseek.api_key = cfg.gemini_transcribe.api_key = "fixture"
    cfg.gemini_transcribe.mode = "VERBATIM"
    events = []
    engine = Engine(cfg, events.append)
    engine._run_no = 1
    engine.running = engine._translate = engine._accept_finals = True
    engine._mt = SimpleNamespace(name="deepseek", incremental=True, supports_context=True)
    engine._vad = SimpleNamespace(in_speech=False, reset=lambda: None)
    asr = engine._asr = build_asr(cfg)
    if provider == "gemini_transcribe":
        asr._ws = object()
        asr._alive = asr._opened = True
        asr.set_run(1)
    engine._bind_asr_final(1)

    def send(text, final=False):
        if provider == "gemini_transcribe":
            key = "inputTranscription" if final else "interimInputTranscription"
            asr._handle({"serverContent": {key: {"text": text}}})
        else:
            sentence = dict(sentence_id=1, text=text, sentence_end=final)
            asr._handle(dict(header=dict(event="result-generated", task_id=asr._task_id),
                             payload=dict(output=dict(sentence=sentence))))

    def take():
        while asr.take_sentence_flag():
            t = time.perf_counter()
            engine._finalize_async(engine._begin(t, t), t, False)

    return engine, asr, events, send, take


_TAIL = " The public announcement will be made after the meeting. We will publish the details tomorrow."


@pytest.mark.parametrize("provider", ["gemini_transcribe", "qwen_cloud_asr"])
@pytest.mark.parametrize("when", ["queued", "taking", "published"])
@pytest.mark.parametrize("old,new", [
    ("The original budget is 42 million dollars." + _TAIL,
     "The original budget is 48 million dollars." + _TAIL),
    ("The board has approved the new policy." + _TAIL,
     "The board has not approved the new policy."),
    ("The board has approved the new policy." + _TAIL,
     "The board has approved the new policy." + _TAIL),
])
def test_first_delivery_is_independent_of_take_order(provider, when, old, new, monkeypatch):
    e, q, events, send, take = _engine(provider)
    send(old)
    send(old)
    assert q.take_sentence_flag()
    if when == "published":
        take()
    if when == "taking":
        original = q.take_final_with_meta

        def interleave(*args, **kwargs):
            result = original(*args, **kwargs)
            monkeypatch.setattr(q, "take_final_with_meta", original)
            send(new, True)
            return result

        monkeypatch.setattr(q, "take_final_with_meta", interleave)
    else:
        send(new, True)
    take()
    rows = e._book.snapshot_lines()
    assert " ".join(r["source"] for r in rows) == new
    assert all(r["source_confirmed"] for r in rows)
    assert not getattr(e, "_taking_deliveries", {})
    if when == "queued":
        assert [ev.text for ev in events if ev.kind == "final"] == [r["source"] for r in rows]


@pytest.mark.parametrize("provider", ["gemini_transcribe", "qwen_cloud_asr"])
def test_revised_prefix_updates_existing_rows_and_adds_tail_once(provider):
    """用历史改口样本验证同回合的四行原位修订，两句新话只追加一次。"""
    engine, _, events, send, take = _engine(provider, "zh")
    original = [
        "啊，我们都知道就是说A股它有每年都有很多交易的机会。",
        "啊，所以呢我们说呃这个呃A股3800左右呢，我们会呃看到一个比较好的监察机会。",
        "那这个这个主要还是讲的是交易交易型的机会吧。",
        "呃呃主要这个时候就说这个整个情绪非常低迷，对吧？",
    ]
    revised = original.copy()
    revised[1] = revised[1].replace("监察机会", "建仓的机会")
    tail = "那我们之前有了一波从4300到3800的这么一个回调，大概500点左右。对，500点左右。"

    # 逐步追加未完的第五句，让前四行在同回合正式稿到来前先交付。
    for end in range(3, 19, 3):
        send("".join(original) + tail[:end])
        take()
    before = engine._book.snapshot_lines()
    assert [r["source"] for r in before] == original
    old_ids = [r["row_id"] for r in before]

    events.clear()
    send("".join(revised) + tail, final=True)
    take()
    rows = engine._book.snapshot_lines()
    assert [r["row_id"] for r in rows[:4]] == old_ids
    assert [r["source"] for r in rows[:4]] == revised
    assert "".join(r["source"] for r in rows[4:]) == tail
    assert all(r["source_confirmed"] for r in rows)
    assert "".join(ev.text for ev in events if ev.kind == "final" and ev.seg_id not in old_ids) == tail


@pytest.mark.parametrize("op", ["is_revision", "is_confirm", "is_retract"])
def test_wrong_turn_cannot_change_an_existing_row(op):
    e, q, events, send, take = _engine("gemini_transcribe")
    t = time.perf_counter()
    seg = e._begin(t, t)
    meta = dict(run=1, link_epoch=1, turn_id=3, delivery_id=7, origin="soft_cut")
    e._handle_delivery_with_meta(seg, "We agree.", t, t, meta=meta)
    before = e._book.snapshot_lines()
    meta.update(turn_id=4, delivery_id=8, parent_delivery_id=7, origin="server_final",
                is_true_server_final=True, **{op: True})
    e._handle_delivery_with_meta(seg, "We disagree.", t, t, meta=meta)
    assert e._book.snapshot_lines() == before
    assert not e._retired_rows


@pytest.mark.parametrize("mode", ["before", "grace", "late", "unconfirmed", "more", "repeat", "next_open"])
def test_only_the_covered_stop_preview_is_removed(mode):
    e, q, events, send, take = _engine("gemini_transcribe", "zh")
    head = "所以如何挽救更多的人, 就是那会儿我一直在思"
    tail = "考这个问题。"
    final = head + tail
    extra = "后来医院又安排了三次培训。"
    send(" " + head + "。")
    with q._final_lock:
        for _ in range(3):
            q._soft_cut_interim_locked(tick=True)
    assert q.take_sentence_flag()
    take()
    interim = " " + head.replace("那会儿", "那时候")
    send(interim + tail[:3])
    t = time.perf_counter()
    seg = e._begin(t, t)
    send(interim + tail)
    seg.text = q._current_text()
    assert seg.text == tail
    if mode == "before":
        send(final, True)
    e._stop.set()

    def grace(_):
        if mode in ("grace", "repeat", "more", "next_open"):
            send(final + (extra if mode == "more" else ""), True)
        if mode == "next_open":
            send(extra)

    e._tail_grace = grace
    e._flush_on_stop(t)
    if mode == "late":
        send(final, True)
    if mode == "repeat":
        send(tail, True)
        take()
    rows = e._book.snapshot_lines()
    if mode == "unconfirmed":
        assert rows[-1]["source"] == tail and not rows[-1]["source_confirmed"]
        return
    assert [r["source"] for r in rows] == [final] + {
        "more": [extra], "repeat": [tail], "next_open": [extra]
    }.get(mode, [])
    if mode == "next_open":
        assert not rows[-1]["source_confirmed"]
    if mode != "more":
        assert [ev.seg_id for ev in events if ev.kind == "retract"] == [seg.id]
        assert seg.id not in e._awaiting
        assert all(sid != seg.id for sid, _ in q._awaiting)
        if mode != "late":
            assert not any(ev.kind == "final" and ev.seg_id == seg.id for ev in events)
