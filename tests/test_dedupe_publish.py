"""阶段 2 受控剥离：在 **Engine 发布路径**上做确定性验证（不联网、不跑 VAD）。

和 `test_dedupe_shadow.py` 的分工：
- 那边测纯函数 `dedupe.plan()` 的判据；
- 这边测"开关接进 `_diff_text` 之后，真正发出去的字幕行是什么样"——
  文本用例验证缺少回包证据时保留原文，协议用例注入阿里回包走实际发布链路。

红线两条：
1. **开关关着时，输出必须与今天逐字相同**（否则就不是"受控"了）。
2. **开关打开后只允许少发重复**，任何新句子（含数字、否定词、短句）都不能被删。
"""

from __future__ import annotations

import time
import types

import pytest

from echobridge import dedupe
from echobridge.asr.aliyun_nls import AliyunNlsAsr
from echobridge.config import AppConfig
from echobridge.engine import Engine, _Segment
from echobridge.usage import UsageTracker

P1 = "啊，我们都知道就是说A股它有每年都有很多交易的机会。"
P2 = "啊，所以呢我们说呃这个呃A股3800左右呢，我们会呃看到一个比较好的监察机会。"
P3 = "那这个这个主要还是讲的是交易交易型的机会吧。"
T1 = "那我们之前有了一波从4300到3800的这么一个回调，大概500点左右。"
T2 = "对，500点左右。"


def _engine(strip: bool | None, provider: str = "aliyun") -> tuple[Engine, list]:
    cfg = AppConfig()
    cfg.asr.provider = provider
    cfg.azure.language = "zh"          # 中文 → 短语模式，才会走 _diff_text
    cfg.mt.provider = "passthrough"
    cfg.mode = "interp"
    seen: list = []
    eng = Engine(cfg, seen.append)
    if provider == "aliyun":
        cfg.aliyun.app_key = cfg.aliyun.token = "offline-test"
        eng._asr = AliyunNlsAsr(cfg.asr, cfg.aliyun)
    eng._rows = eng._new_rows()
    if strip is not None:          # None = 保留构造时的判定（用来验"仅阿里"）
        eng._dedupe_strip = strip
    return eng, seen


def _say(eng: Engine, texts: list[str]) -> None:
    """按真实节奏逐步落句：每一步换一个新段号（VAD 就是这么给的）。"""
    for i, text in enumerate(texts, start=1):
        seg = _Segment(i, 0.0, 0.0)
        eng._publish_final_phrases(seg, text, float(i), float(i), False)


def _finals(seen: list) -> list[str]:
    return [e.text for e in seen if e.kind == "final"]


# 改写放在句子**中间**：末字不变 → 结束位置唯一 → 仍可切。
# 末字被换掉的那类会判"结尾同分歧义"并退回原路径（见 test_dedupe_shadow）。
REVISED = (
    P1
    + P2.replace("监察", "建仓的")
    + P3.replace("主要还是", "主要是")
)


def test_switch_off_reproduces_todays_duplicate():
    """关着 = 今天的行为：第二步把前三句原样重发一遍（3+4+1 = 8 条）。"""
    eng, seen = _engine(False)
    _say(eng, [P1 + P2 + P3, REVISED + T1, T2])
    texts = _finals(seen)
    assert len(texts) == 8, texts
    assert texts.count(P1) == 2


def test_switch_on_keeps_unproven_text_even_if_it_looks_repeated():
    """只有文本、没有回包证据，不能把相似前缀当成同一段音频。"""
    eng, seen = _engine(True)
    _say(eng, [P1 + P2 + P3, REVISED + T1, T2])
    texts = _finals(seen)
    assert len(texts) == 8, texts
    assert texts.count(P1) == 2
    assert T1 in texts and T2 in texts
    for p in (P1, P2, P3):
        assert any(p.startswith(x) or x.startswith(p) for x in texts), p


def test_numbers_negation_and_short_tail_survive_exactly():
    """数字 / 否定词 / 短句必须**逐字**留在新内容里，不能被切点吃掉一个字。"""
    tails = ["不是3800点，而是40%。", "没有。", "500点不是顶。", "对。"]
    for tail in tails:
        eng, seen = _engine(True)
        _say(eng, [P1 + P2 + P3, REVISED + tail])
        texts = _finals(seen)
        assert texts[-1] == tail, (tail, texts[-1])


def test_single_delivered_phrase_never_eats_a_new_sentence():
    """只交付过一句时，锚点必须就在开头：新句子 + 那一句，不许删新句子。"""
    new_sentence = "这是一句全新的话。"
    eng, seen = _engine(True)
    _say(eng, [P3, new_sentence + P3])
    texts = _finals(seen)
    assert new_sentence in texts, texts


def test_strip_is_aliyun_only():
    """开关是"仅阿里启用"：换火山时即便全局 STRIP=True 也不生效。"""
    from echobridge import dedupe

    old = dedupe.STRIP
    dedupe.STRIP = True
    try:
        eng, _ = _engine(None, provider="volc")
        assert eng._dedupe_strip is False
        eng2, _ = _engine(None, provider="aliyun")
        assert eng2._dedupe_strip is True
    finally:
        dedupe.STRIP = old


def test_repeat_within_new_content_is_kept():
    """新内容里连说几句时，每一句都要在——剥离只能少发前缀，不能吃掉后面的话。"""
    second = "这个位置很关键。"
    eng, seen = _engine(True)
    _say(eng, [P1 + P2 + P3, REVISED + T2 + second])
    texts = _finals(seen)
    assert T2 in texts and second in texts, texts


def test_unproven_prefix_keeps_new_content():
    """新内容整段保留（含否定词与数字）。"""
    anchor = "甲乙丙丁戊己庚辛"
    for new_text in ("不保证收益。", "9000万。", "不超过3800点。"):
        eng, seen = _engine(True)
        _say(eng, [anchor, anchor[:-1] + new_text])
        texts = _finals(seen)
        # 整段保留，新内容一个字不少
        assert texts[-1].endswith(new_text), (new_text, texts)
        assert new_text in texts[-1]


def _protocol_engine(monkeypatch, tmp_path, strip):
    cfg = AppConfig()
    cfg.asr.provider = "aliyun"
    cfg.mt.source_lang = cfg.azure.language = "zh"
    cfg.mt.provider = "passthrough"
    cfg.mode = "interp"
    cfg.aliyun.app_key = cfg.aliyun.token = "offline-test"
    asr = AliyunNlsAsr(cfg.asr, cfg.aliyun)
    asr._ws = object()
    monkeypatch.setattr(asr, "warmup", lambda: None)
    monkeypatch.setattr("echobridge.engine.build_asr", lambda *args, **kwargs: asr)
    monkeypatch.setattr("echobridge.engine.build_translator", lambda cfg: types.SimpleNamespace(
        name="test-mt", translate=lambda text, context: "T:" + text,
    ))
    monkeypatch.setattr(dedupe, "STRIP", strip)
    seen = []
    eng = Engine(cfg, seen.append)
    eng._usage = UsageTracker(path=tmp_path / "usage.json")
    eng.prepare()
    return eng, asr, seen


def _sentence(asr, text, index, begin, end):
    asr._handle({
        "header": {"name": "SentenceEnd", "task_id": asr._task_id},
        "payload": {"result": text, "index": index, "begin_time": begin, "time": end},
    })


def _open_segment(eng, asr, begin):
    seg = _Segment(eng._new_seg_id(), time.perf_counter(), time.perf_counter())
    asr._sent_ms = float(begin)
    asr.set_segment(seg.id)
    eng._seg = seg
    return seg


_BUDGET = "本次会议已经确定本季度的设备采购预算上限为五百万元。"
_ORDER = "请各部门按今天确认的采购计划执行。"


@pytest.mark.parametrize("strip", [False, True])
def test_new_aliyun_audio_with_revised_number_is_delivered(monkeypatch, tmp_path, strip):
    eng, asr, seen = _protocol_engine(monkeypatch, tmp_path, strip)
    first = _open_segment(eng, asr, 0)
    _sentence(asr, _BUDGET + _ORDER, 1, 0, 2000)
    eng._finalize_async(first, first.t_last_audio, keep_vad=True)
    next_seg = _open_segment(eng, asr, 3000)
    new_budget = _BUDGET.replace("五百", "九百")
    _sentence(asr, new_budget + _ORDER, 2, 3000, 5000)
    assert asr._owner_of(3000) == next_seg.id
    eng._finalize_async(next_seg, next_seg.t_last_audio, keep_vad=True)

    assert _finals(seen).count(new_budget) == 1
    assert _finals(seen).count(_ORDER) == 2
    assert any(it[1] == new_budget for it in eng._mt_inbox)


@pytest.mark.parametrize("strip", [False, True])
def test_fallback_does_not_use_aliyun_dedupe(monkeypatch, tmp_path, strip):
    eng, asr, seen = _protocol_engine(monkeypatch, tmp_path, strip)
    shadow = []
    eng._dedupe_shadow = types.SimpleNamespace(observe=lambda phrases, text, out: shadow.append(text))
    first = _open_segment(eng, asr, 0)
    _sentence(asr, _BUDGET + _ORDER, 1, 0, 2000)
    eng._finalize_async(first, first.t_last_audio, keep_vad=True)
    local_asr = types.SimpleNamespace(name="rumble2_flash")
    monkeypatch.setattr("echobridge.engine.build_asr", lambda *args, **kwargs: local_asr)
    eng.running = True
    eng._fallback_asr()
    assert eng.provider_name() == "rumble2_flash"
    assert eng._delivered == "" and eng._delivered_phrases == []
    late = "尚未确定其他预算。"
    _sentence(asr, late, 2, 2100, 2700)
    assert eng._delivered == "" and eng._delivered_phrases == []
    seg = _Segment(eng._new_seg_id(), 3.0, 5.0)
    new_budget = _BUDGET.replace("五百", "九百")
    eng._publish_final(seg, new_budget + _ORDER, 5.0, 5.0)

    assert _finals(seen).count(new_budget) == 1
    assert _finals(seen).count(late) == 1
    assert shadow == [_BUDGET + _ORDER]


def test_proven_cumulative_prefix_does_not_republish_interleaved_text(monkeypatch, tmp_path):
    eng, asr, seen = _protocol_engine(monkeypatch, tmp_path, True)
    first = _open_segment(eng, asr, 0)
    _sentence(asr, _BUDGET + P1, 1, 0, 1200)
    eng._finalize_async(first, first.t_last_audio, keep_vad=True)
    other = _open_segment(eng, asr, 3000)
    _sentence(asr, _ORDER, 3, 3000, 4500)
    eng._finalize_async(other, other.t_last_audio, keep_vad=True)
    late = "仍需确认的付款比例是百分之四十。"
    _sentence(asr, late, 2, 1400, 2600)

    assert _finals(seen) == [_BUDGET, P1, _ORDER, late]
    assert len({e.seg_id for e in seen if e.kind == "final"}) == 4
    assert [it[1] for it in eng._mt_inbox] == [_BUDGET, P1, _ORDER, late]
    late_row = seen[-1].seg_id
    eng._sweep_awaiting(time.perf_counter() + 2.0)
    assert [e.text for e in seen if e.kind == "sealed" and e.seg_id == late_row] == [late]


def test_proven_late_repeat_keeps_new_audio_and_does_not_touch_open_row(monkeypatch, tmp_path):
    eng, asr, seen = _protocol_engine(monkeypatch, tmp_path, True)
    first = _open_segment(eng, asr, 0)
    _sentence(asr, _BUDGET, 1, 0, 1200)
    eng._finalize_async(first, first.t_last_audio, keep_vad=True)
    other = _open_segment(eng, asr, 3000)
    row, partial = eng._rows.preview(other.id, "接下来还要讨论")

    # 同一 VAD 段里两个不重叠的云端句子恰好同文。迟到的第 2 句必须单独交付。
    _sentence(asr, _BUDGET, 2, 1400, 2700)
    assert _finals(seen) == [_BUDGET, _BUDGET]
    assert len({e.seg_id for e in seen if e.kind == "final"}) == 2
    assert eng._rows.current.id == row
    assert eng._rows.current.full == partial
    assert [it[1] for it in eng._mt_inbox] == [_BUDGET, _BUDGET]


@pytest.mark.parametrize("reconnect", [False, True])
def test_unproven_late_prefix_is_kept(monkeypatch, tmp_path, reconnect):
    eng, asr, seen = _protocol_engine(monkeypatch, tmp_path, True)
    first = _open_segment(eng, asr, 0)
    _sentence(asr, _BUDGET + P1, 1, 0, 1200)
    eng._finalize_async(first, first.t_last_audio, keep_vad=True)
    other = _open_segment(eng, asr, 3000)
    _sentence(asr, _ORDER, 3, 3000, 4500)
    eng._finalize_async(other, other.t_last_audio, keep_vad=True)
    late = "仍需确认的付款比例是百分之四十。"
    if reconnect:
        asr._ws = object()
    _sentence(asr, late, 2, 1400, 2600 if reconnect else None)

    assert _finals(seen).count(P1) == 2
    assert _finals(seen)[-1] == late


@pytest.mark.parametrize("strip", [False, True])
@pytest.mark.parametrize("tail_chars", [16, 740])
def test_aliyun_tail_and_translation_drain_before_stopped(monkeypatch, tmp_path, strip, tail_chars):
    eng, asr, seen = _protocol_engine(monkeypatch, tmp_path, strip)
    monkeypatch.setattr(eng, "_tail_grace", lambda seg: None)
    eng.start(capture=False)
    old = _open_segment(eng, asr, 0)
    _sentence(asr, "甲" * 360 + "。", 1, 0, 2000)
    eng._finalize_async(old, old.t_last_audio, keep_vad=True)
    _open_segment(eng, asr, 3000)
    tail = "乙" * tail_chars + "。"
    _sentence(asr, tail, 2, 3000, 5000)
    eng.stop()
    assert eng.wait_drained(time.monotonic() + 20.0)

    _assert_tail_drained(eng, seen, tail)


def test_aliyun_proven_tail_received_during_close_is_drained(monkeypatch, tmp_path):
    eng, asr, seen = _protocol_engine(monkeypatch, tmp_path, True)
    eng.start(capture=False)
    first = _open_segment(eng, asr, 0)
    _sentence(asr, _BUDGET, 1, 0, 1200)
    eng._finalize_async(first, first.t_last_audio, keep_vad=True)
    tail = "尾段的交付日期还需要确认。"
    monkeypatch.setattr(asr, "close", lambda: _sentence(asr, tail, 2, 1400, 2600))
    eng.stop()
    assert eng.wait_drained(time.monotonic() + 5.0)

    assert _finals(seen) == [_BUDGET, tail]
    _assert_tail_drained(eng, seen, tail)
    assert [e.text for e in seen if e.kind == "sealed" and e.text == tail] == [tail]
    assert seen[-1].text == "stopped"


def _assert_tail_drained(eng, seen, tail):
    stopped = next(i for i, e in enumerate(seen) if e.kind == "status" and e.text == "stopped")
    final = next(i for i, e in enumerate(seen) if e.kind == "final" and e.text == tail)
    translated = next(i for i, e in enumerate(seen) if e.kind == "translation" and e.text == "T:" + tail)
    assert final < translated < stopped
    assert seen[translated].meta["rev"] == seen[final].meta["rev"]
    assert eng.pending["queued_finals"] == 0
    assert not any(e.kind == "status" and e.meta.get("timeout") for e in seen)
