"""Batch 4 regression & acceptance tests (Issue 6):
- Repeated punctuation-less interim packets (e.g. g-en 4/5 'not patient') keep previewing
  without prematurely cutting half-sentences into permanent rows.
- No source-character estimation from target LCP length ratios (q-en 9/10): A+B preview
  releases cleanly when official boundary splits A and B into two rows, and reuses A only
  when an independent complete A request exists.
- No double punctuation post-processing (g-zh 4: 'He was 48 years old,' stays verbatim,
  never mutated to 'old,.').
- RowAssembler preserves genuine emphatic repeats as two rows and reconciles changed spans
  while keeping untouched confirmed rows intact.
- QwenCloudAsr distinguishes server_final vs soft_cut vs unconfirmed open tail and emits
  revision metadata when server_final shrinks an earlier soft_cut.
"""
from __future__ import annotations

import time

from echobridge.asr.factory import build_asr
from echobridge.asr.qwen_cloud_asr import QwenCloudAsr
from echobridge.config import AppConfig
from echobridge.mt.deepseek_async import StreamResult
from echobridge.mt.fast_interpreting import FastRowState, try_commit_prefix
from echobridge.mt.fast_pipeline import FastMtPipeline
from echobridge.subtitle import RowAssembler


def test_g_en_4_5_unpunctuated_repeat_does_not_split_not_patient_enough():
    """复现 g-en 第 4、5 行：无标点临时包重复两次不再提前切出 'not patient'，完整保留单句问句。"""
    cfg = AppConfig()
    cfg.asr.provider = "gemini_transcribe"
    cfg.asr.language = "en"
    cfg.mt.source_lang, cfg.mt.target_lang = "en", "zh"
    cfg.gemini_transcribe.api_key = "test-key"
    cfg.gemini_transcribe.mode = "VERBATIM"
    asr = build_asr(cfg)

    p1 = "Are global investors simply not patient"
    asr._handle({"serverContent": {"interimInputTranscription": {"text": p1}}})
    asr._handle({"serverContent": {"interimInputTranscription": {"text": p1}}})
    assert asr.take_sentence_flag() is False
    assert asr._current_text() == p1

    # 222ms later full question arrives
    full = "Are global investors simply not patient enough?"
    asr._handle({"serverContent": {"inputTranscription": {"text": full}}})
    res, meta = asr.take_final_with_meta(1)
    assert res is not None and res[0] == full
    assert meta["is_true_server_final"] is True
    assert asr.take_final_with_meta(2) == (None, None)


def test_no_ratio_based_source_estimation_and_clean_ab_split():
    """复现 q-en 第 9、10 行与方案 A+B 归属例：
    临时原文包含 A+B 且只有一份 A+B 译文时，不按长度比例截前串锁死；
    正式边界拆成行 A 与行 B 后，分别按正式范围翻译 A 和 B，绝不跨行重复或截半。
    """
    st = FastRowState()
    st.prev_raw_source = "Right here in Hong Kong, people are very optimistic about growth"
    st.prev_tail_hypothesis = "就在香港，人们对增长非常乐观"
    # Partial LCP (only first clause matches while rest rephrases) must NOT estimate a sliced source prefix by ratio
    out = try_commit_prefix(
        st,
        "Right here in Hong Kong, people are very optimistic about growth today",
        "就在香港，大家对前景十分看好而且持续加仓",
        [],
        is_final=False,
    )
    assert out.should_publish is False
    assert st.committed_target == ""
    assert st.committed_source == ""

    # End-to-end A+B preview split into official row A and row B:
    calls: list[str] = []

    class _Client:
        async def stream_translate(self, *, source_text="", on_delta=None, **kw):
            calls.append(source_text)
            if "very optimistic" in source_text and "Hong Kong" in source_text:
                txt = "就在香港，人们非常乐观。"
            elif source_text.strip() == "Right here in Hong Kong,":
                txt = "就在香港，"
            else:
                txt = "投资者情绪非常乐观。"
            if on_delta:
                on_delta(txt)
            return StreamResult(text=txt, complete=True, finish_reason="stop")

        def add_turn(self, *a, **kw):
            pass

        async def aclose(self):
            pass

    pubs = []
    pipe = FastMtPipeline(
        _Client(),
        on_publish=lambda r: (pubs.append(r), True)[1],
        source_lang="en",
        target_lang="zh",
        run_no=1,
        auto_warmup=False,
        hedge_enabled=False,
    )
    try:
        # Preview had A + B together
        pipe.submit_interim(9, 9, "Right here in Hong Kong, people are very optimistic", 0, 1)
        time.sleep(0.08)
        # Official boundary splits A to row 9 and B to row 10
        pipe.submit_final(9, 9, "Right here in Hong Kong,", 1)
        pipe.submit_final(10, 10, "Investor sentiment is very optimistic.", 1)
        assert pipe.drain(timeout=2.0) is True
        f9 = [p.text for p in pubs if p.row_id == 9 and p.final and p.accepted]
        f10 = [p.text for p in pubs if p.row_id == 10 and p.final and p.accepted]
        assert f9 == ["就在香港，"] and "乐观" not in f9[0]
        assert f10 == ["投资者情绪非常乐观。"]
    finally:
        pipe.close()


def test_g_zh_4_no_double_punctuation_mutation():
    """复现 g-zh 第 4 行：模型返回 'He was 48 years old,' 原样保留，绝不追加 '.' 变成 'old,.'。"""
    class _Client:
        async def stream_translate(self, *, source_text="", on_delta=None, **kw):
            out = "He was 48 years old,"
            if on_delta:
                on_delta(out)
            return StreamResult(text=out, complete=True, finish_reason="stop")

        def add_turn(self, *a, **kw):
            pass

        async def aclose(self):
            pass

    pubs = []
    pipe = FastMtPipeline(
        _Client(),
        on_publish=lambda r: (pubs.append(r), True)[1],
        source_lang="zh",
        target_lang="en",
        run_no=1,
        auto_warmup=False,
        hedge_enabled=False,
    )
    try:
        pipe.submit_interim(4, 4, "他当时 48 岁", 0, 1)
        time.sleep(0.08)
        pipe.submit_final(4, 4, "他当时 48 岁。", 1)
        assert pipe.drain(timeout=2.0) is True
        finals = [p.text for p in pubs if p.final and p.accepted]
        assert finals == ["He was 48 years old,"]
        assert ",." not in finals[0]
    finally:
        pipe.close()


def test_row_assembler_preserves_genuine_repeat_and_engine_reconciles_spans():
    from types import SimpleNamespace
    from echobridge.engine import Engine
    from echobridge.events import Event

    ra = RowAssembler(cjk=True)
    # 1) Confirmed sentence 1 + genuine emphatic repeat on a new audio segment must stay as two rows
    r1, t1, c1 = ra.commit(1, "请再确认一次。", confirmed=True)
    assert c1 is True
    r2, t2, c2 = ra.commit(2, "请再确认一次。", confirmed=True)
    assert r2 != r1 and t2 == "请再确认一次。"

    # 2) Real Engine + LineBook path: speculative soft_cut retracted when authoritative server_final omits it
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "gemini_transcribe"
    cfg.mt.provider = "deepseek"
    cfg.mt.source_lang, cfg.mt.target_lang = "zh", "en"
    events: list[Event] = []
    eng = Engine(cfg, events.append)
    eng._run_no = 1
    eng._accept_finals = True
    eng._translate = True
    eng.running = True
    eng._mt = SimpleNamespace(name="deepseek", incremental=True, supports_context=True)
    eng._asr = SimpleNamespace(
        continuous_audio=True, uses_server_turns=True, provides_translation=False,
        reset=lambda: None, set_segment=lambda _sid: None,
    )
    seg1 = eng._begin(0.0, 0.0)
    eng._handle_delivery_with_meta(
        seg1, "未确认临时片段", 0.5, 0.5,
        meta={
            "run": 1, "link_epoch": 1, "turn_id": 1, "delivery_id": 1,
            "parent_delivery_id": None, "origin": "soft_cut",
            "is_revision": False, "is_true_server_final": False, "source_span": [0, 7],
        },
    )
    assert eng._book.get(seg1.id).source_confirmed is False
    eng._handle_delivery_with_meta(
        seg1, "", 1.0, 1.0,
        meta={
            "run": 1, "link_epoch": 1, "turn_id": 1, "delivery_id": 2,
            "parent_delivery_id": 1, "origin": "server_final",
            "is_revision": False, "is_retract": True, "is_true_server_final": True,
        },
    )
    assert seg1.id in eng._retired_rows
    assert eng._book.find(seg1.id) is None
    assert any(e.kind == "retract" and e.seg_id == seg1.id for e in events)


def test_qwen_cloud_asr_marks_soft_cut_unconfirmed_and_emits_shrink_revision():
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "qwen_cloud_asr"
    cfg.dashscope.api_key = "test-key"
    cfg.mt.provider = "deepseek"
    cfg.mt.source_lang, cfg.mt.target_lang = "en", "zh"

    asr = QwenCloudAsr(cfg)
    revisions: list[tuple] = []
    asr.set_final_meta_callback(lambda seg_id, text, lang, meta: revisions.append((seg_id, text, dict(meta))))

    def rx(sid, text, final=False):
        return {
            "header": {"task_id": asr._task_id, "event": "result-generated"},
            "payload": {"output": {"sentence": {"sentence_id": sid, "text": text, "sentence_end": final}}},
        }

    s1 = "China has been innovating across robotics very quickly."
    s2 = "We have built a strong partnership over twenty years."
    tail = "Now let's look at the battery supply chain in detail."
    asr._handle(rx(1, f"{s1} {s2} {tail}", final=False))
    asr._handle(rx(1, f"{s1} {s2} {tail}", final=False))
    got, meta = asr.take_final_with_meta(1)
    assert got is not None and meta is not None
    assert meta["origin"] == "soft_cut" and meta["is_true_server_final"] is False

    # Server final shrinks back to shorter authoritative text -> emits revision for seg 1
    asr._handle(rx(1, s1, final=True))
    assert len(revisions) == 1
    assert revisions[0][0] == 1 and revisions[0][1] == s1
    assert revisions[0][2]["is_revision"] is True
    assert revisions[0][2]["parent_delivery_id"] == meta["delivery_id"]

    # Unconfirmed open sentence taken without sentence_end -> explicitly marked truncated & not server_final
    asr._handle(rx(2, "Still speaking without end", final=False))
    open_got, open_meta = asr.take_final_with_meta(2)
    assert open_got is not None and open_meta is not None
    assert open_meta["is_true_server_final"] is False
    assert open_meta["truncated"] is True
