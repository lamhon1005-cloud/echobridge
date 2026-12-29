"""Item 1 rework tests: source attribution, multi-soft-cut reconciliation,
unconfirmed soft_cut / open_unconfirmed isolation, genuine repeat preservation,
overlapping span patch, and MeetingRecording / MeetingHistory status fidelity.
"""
from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace

import numpy as np
import pytest

from echobridge.asr import gemini_soft_cut as sc
from echobridge.asr.factory import build_asr
from echobridge.asr.qwen_cloud_asr import QwenCloudAsr
from echobridge.audio.frame import Frame
from echobridge.config import AppConfig
from echobridge.engine import Engine
from echobridge.events import Event
from echobridge.meeting import MeetingRecording


def _make_engine(provider: str = "gemini_transcribe", src_lang: str = "zh", dst_lang: str = "en"):
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = provider
    cfg.asr.language = src_lang
    cfg.mt.provider = "deepseek"
    cfg.mt.source_lang = src_lang
    cfg.mt.target_lang = dst_lang
    cfg.gemini_transcribe.api_key = "test-key"
    cfg.gemini_transcribe.mode = "VERBATIM"
    cfg.dashscope.api_key = "test-key"
    cfg.deepseek.api_key = "test-key"
    cfg.deepseek.fast_pipeline = True
    events: list[Event] = []
    eng = Engine(cfg, events.append)
    eng._run_no = 1
    eng._accept_finals = True
    eng._translate = True
    eng.running = True
    eng._mt = SimpleNamespace(name="deepseek", incremental=True, supports_context=True)
    return cfg, eng, events


def _seed_gemini_soft_cut(eng: Engine, asr, text: str, turn_id: int, span: tuple[int, int], now: float):
    with asr._final_lock:
        asr._turn_id = turn_id
        asr._packet_id += 1
        meta = asr._next_delivery_meta_locked(
            origin="soft_cut",
            packet_id=asr._packet_id,
            source_span=span,
            is_true_server_final=False,
            turn_id=turn_id,
        )
        rec = asr._register_delivery_locked(text, meta)
        asr._turn_deliveries.append(rec)
        asr._enqueue_turn_locked(text, meta)
        asr._soft_consumed = span[1]
        cjk = sc._is_cjk_dominant(text)
        asr._soft_anchor = sc._alnum_skeleton(text)[0][-(10 if cjk else 16):]
    seg = eng._begin(now, now)
    eng._finalize_async(seg, now, False)
    return seg, meta


def test_gemini_multi_soft_cut_retracts_vanished_first_and_excludes_from_history():
    """Reproduces g-zh row 8 / g-en row 15 pattern with paraphrased content:
    earlier soft_cut absent from turn's authoritative final is retracted, never sealed,
    and excluded from MT context_entries().
    """
    cfg, eng, events = _make_engine("gemini_transcribe", "zh", "en")
    asr = build_asr(cfg)
    asr._ws = object()
    asr._alive = asr._opened = True
    asr.set_run(1)
    eng._asr = asr
    eng._bind_asr_final(1)

    now = time.perf_counter()
    old_ghost = "各位来宾大家好，欢迎来到年度峰会现场。"
    kept_part = "第三季度毛利率达到了百分之二十八，比去年同期明显改善。"
    tail_part = "接下来我们看看研发投入。"
    s1, _ = _seed_gemini_soft_cut(eng, asr, old_ghost, 7, (0, len(old_ghost)), now)
    s2, _ = _seed_gemini_soft_cut(eng, asr, kept_part, 7, (0, len(kept_part)), now + 2.0)

    # Unconfirmed soft_cut rows cannot be sealed or leak into MT context history
    eng._seal(s1.id)
    eng._seal(s2.id)
    assert eng._book.get(s1.id).sealed is False
    assert eng._book.get(s2.id).sealed is False
    assert eng._book.get(s1.id).try_accept_translation("Welcome everyone.", 1, draft=False)[0]
    ctx_rows = eng._book.context_entries()
    assert all(r[5] is True for r in ctx_rows if r[0] in (s1.id, s2.id)), "unconfirmed soft_cut must stay draft=True in context_entries"

    # Authoritative whole-turn final omits old_ghost, adjusts number 28 -> 31, adds tail
    revised_kept = "第三季度毛利率达到了百分之三十一，比去年同期明显改善。"
    asr._handle({"serverContent": {"inputTranscription": {"text": revised_kept + tail_part}}})
    while asr.take_sentence_flag():
        eng._finalize_async(eng._begin(now + 4.0, now + 4.0), now + 4.0, False)

    assert s1.id in eng._retired_rows
    assert eng._book.find(s1.id) is None
    assert any(e.kind == "retract" and e.seg_id == s1.id for e in events)
    assert eng._book.get(s2.id).source == revised_kept
    assert eng._book.get(s2.id).source_confirmed is True
    active = {s["row_id"]: s for s in eng._book.snapshot_lines()}
    assert any(s["source"] == tail_part and s["source_confirmed"] for s in active.values())


def test_overlapping_span_patch_revises_without_conflict_while_ungrounded_stays_blocked():
    """Fixes g-zh-default row 2 overlapping span patch (1,37)->(0,28) while keeping
    no-evidence conflict protection intact.
    """
    _, eng, events = _make_engine("gemini_transcribe", "zh", "en")
    eng._asr = SimpleNamespace(
        continuous_audio=True, uses_server_turns=True, provides_translation=False,
        reset=lambda: None, set_segment=lambda _sid: None,
    )
    seg1 = eng._begin(0.0, 0.0)
    old_src = "上一段残余。我们部门计划在十月启动新系统升级。"
    eng._handle_delivery_with_meta(
        seg1, old_src, 1.0, 1.0,
        meta={
            "run": 1, "link_epoch": 1, "turn_id": 3, "delivery_id": 2,
            "parent_delivery_id": None, "origin": "soft_cut",
            "is_revision": False, "is_true_server_final": False, "source_span": [1, 24],
        },
    )
    eng._seal(seg1.id)
    assert eng._book.get(seg1.id).sealed is False

    # Force-seal to verify overlapping span patch works even if sealed
    eng._book.get(seg1.id).source_confirmed = True
    eng._book.get(seg1.id).seal()
    new_src = "我们部门计划在十一月启动新系统升级。"
    eng._handle_delivery_with_meta(
        seg1, new_src, 2.0, 2.0,
        meta={
            "run": 1, "link_epoch": 1, "turn_id": 3, "delivery_id": 3,
            "parent_delivery_id": 2, "origin": "server_final",
            "is_revision": True, "is_true_server_final": True,
            "previous_text": old_src, "prev_source_span": [1, 24], "new_source_span": [0, 18],
            "source_span": [0, 18],
        },
    )
    assert eng._book.get(seg1.id).source == new_src
    assert not eng._revision_conflicts

    # Wrong parent_delivery_id / cross-run must still be ignored
    eng._handle_delivery_with_meta(
        seg1, "跨场伪造修订。", 3.0, 3.0,
        meta={
            "run": 2, "link_epoch": 1, "turn_id": 3, "delivery_id": 4,
            "parent_delivery_id": 2, "origin": "server_final",
            "is_revision": True, "is_true_server_final": True,
        },
    )
    assert eng._book.get(seg1.id).source == new_src


@pytest.mark.parametrize(
    "case_name,old_head,new_head,tail,expect_rev,expect_confirm",
    [
        ("equal_len_number", "Revenue reached 36 million euros. The audit is complete.", "Revenue reached 54 million euros. The audit is complete.", "Full notes arrive Friday.", True, False),
        ("insert_negation", "The committee approved the draft. We will notify all teams.", "The committee has not approved the draft. We will notify all teams.", "Details follow tomorrow morning.", True, False),
        ("unchanged_confirm", "The committee approved the draft. We will notify all teams.", "The committee approved the draft. We will notify all teams.", "Details follow tomorrow morning.", False, True),
        ("shrink_only", "The committee approved the draft. We will notify all teams.", "The committee has not approved the draft.", "", True, False),
    ],
)
def test_qwen_reconciles_equal_length_negation_stable_and_shrink(
    case_name, old_head, new_head, tail, expect_rev, expect_confirm
):
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "qwen_cloud_asr"
    cfg.dashscope.api_key = "k"
    cfg.mt.provider = "deepseek"
    cfg.mt.source_lang, cfg.mt.target_lang = "en", "zh"
    q = QwenCloudAsr(cfg)
    revs, cfms = [], []
    q.set_final_meta_callback(lambda sid, t, l, m: revs.append((sid, t, dict(m))))
    q.set_final_confirm_callback(lambda sid, t, l, m: cfms.append((sid, t, dict(m))))

    def rx(txt, fin=False):
        q._handle({
            "header": {"event": "result-generated", "task_id": q._task_id},
            "payload": {"output": {"sentence": {"sentence_id": 1, "text": txt, "sentence_end": fin}}},
        })

    first = f"{old_head} {tail or 'Details follow tomorrow morning.'}".strip()
    rx(first, False)
    rx(first, False)
    g1, m1 = q.take_final_with_meta(1)
    assert g1 is not None and m1 is not None and m1["is_true_server_final"] is False
    rx(f"{new_head} {tail}".strip(), True)

    if expect_rev:
        assert len(revs) == 1, f"{case_name}: expected revision, got {revs}"
        assert revs[0][0] == 1 and revs[0][1] == new_head
        assert revs[0][2]["is_revision"] is True and revs[0][2]["is_true_server_final"] is True
        assert revs[0][2]["parent_delivery_id"] == m1["delivery_id"]
    else:
        assert revs == []
    if expect_confirm:
        assert len(cfms) == 1 and cfms[0][0] == 1 and cfms[0][2]["is_confirm"] is True
    else:
        assert cfms == []

    rem = [q.take_final_with_meta(2)[0][0]] if q._turns else []
    assert rem == ([tail] if tail else [])


def test_genuine_repeat_across_turns_kept_twice():
    cfg, eng, events = _make_engine("gemini_transcribe", "en", "zh")
    asr = build_asr(cfg)
    asr._ws = object()
    asr._alive = asr._opened = True
    asr.set_run(1)
    eng._asr = asr
    eng._bind_asr_final(1)

    now = time.perf_counter()
    utt = "Please check the emergency valve immediately."
    asr._voiced_bytes += 32000
    asr._handle({"serverContent": {"inputTranscription": {"text": utt}, "turnComplete": True}})
    while asr.take_sentence_flag():
        eng._finalize_async(eng._begin(now, now), now, False)
    # Advance new voiced audio and speak exact same sentence in a distinct turn
    asr._voiced_bytes += 64000
    asr._handle({"serverContent": {"inputTranscription": {"text": utt}, "turnComplete": True}})
    while asr.take_sentence_flag():
        eng._finalize_async(eng._begin(now + 3.0, now + 3.0), now + 3.0, False)

    finals = [e for e in events if e.kind == "final" and e.meta.get("is_true_server_final")]
    assert len(finals) == 2 and finals[0].seg_id != finals[1].seg_id
    assert finals[0].text == utt and finals[1].text == utt


def test_meeting_keeps_open_unconfirmed_readable_and_not_confirmed(tmp_path):
    done: list[str] = []
    rec = MeetingRecording(tmp_path, 16000, "en → zh", done.append)
    t0 = time.perf_counter()
    rec.feed(Frame(1, t0 + 1.0, np.full(16000, 0.05, dtype=np.float32)))
    rec.consume_event(
        Event(
            "final", 1, "The revised proposal is still pending",
            t=t0 + 0.1,
            meta={"run": 1, "rev": 1, "origin": "open_unconfirmed", "is_true_server_final": False, "truncated": True, "t_onset": t0 + 0.1},
        ),
        run_no=1,
    )
    rec.consume_event(
        Event(
            "translation", 1, "修订方案仍在待定中",
            t=t0 + 0.2,
            meta={"run": 1, "rev": 1, "src_rev": 1, "attach_rev": 1},
        ),
        run_no=1,
    )
    rec.finish()
    rec.worker.join(4.0)
    data = json.loads(next(tmp_path.glob("*/record.json")).read_text(encoding="utf-8"))
    row = data["rows"][0]
    assert row["status"] == "fragment"
    assert row["translation"] == ""
    assert row["preview_translation"] == "修订方案仍在待定中"
