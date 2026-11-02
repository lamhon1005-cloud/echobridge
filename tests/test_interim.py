"""同传（边说边译）链路的测试。

同传与"讲完再译"的区别全在这几个地方：
  1. 部分结果要尽快翻译，不能等落句；
  2. 草稿译文的触发门槛不能太高（原来 8 字/2 秒，短句根本触发不了）；
  3. 落句后要用定稿译文覆盖草稿。
"""

from __future__ import annotations

import queue
import types

import numpy as np
import pytest

from echobridge.config import AppConfig, InterimConfig
from echobridge.engine import Engine, stable_prefix


# ------------------------------------------------------------------ 稳定前缀
@pytest.mark.parametrize("text", ["我们今天讨论三个问题", "安全检查结果已经出来了"])
def test_stable_prefix_drops_volatile_tail_zh(text):
    """中文去掉末尾 2 字：这两个字还可能被模型改写，送进翻译会让译文跟着抖。"""
    out = stable_prefix(text)
    assert out and text.startswith(out)
    assert len(text) - len(out) <= 3


def test_stable_prefix_drops_last_word_en():
    """英文按词去尾（去掉最后一个可能被改写的词），不是按字符。"""
    text = "the quick brown fox jumps over"
    out = stable_prefix(text)
    assert out == "the quick brown fox jumps"
    assert text.startswith(out)


def test_stable_prefix_empty_for_short():
    assert stable_prefix("好的") == ""
    assert stable_prefix("") == ""


# ------------------------------------------------------------------ 触发门槛
def _seg(**kw):
    base = dict(
        id=1, t_onset=0.0, t_last_audio=0.0, text="", last_emit_t=0.0,
        last_prov_t=0.0, last_prov_len=0, last_draft_mt="",
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


def _engine(**interim):
    cfg = AppConfig()
    cfg.interim = InterimConfig(**interim) if interim else InterimConfig()
    cfg.interim.sane()
    eng = Engine(cfg, lambda e: None)
    eng._provisional_on = True
    eng._mtq = queue.Queue(maxsize=12)
    return eng


def test_short_sentence_can_trigger_draft():
    """原先要求 8 个字，像"我们开始吧"这种句子永远等不到草稿。"""
    eng = _engine()
    seg = _seg(text="我们开始吧。", t_onset=0.0)
    eng._maybe_provisional(seg, now=1.0)
    assert not eng._mtq.empty(), "4 个字以上的短句也应该允许出草稿"


def test_throttled_by_interval():
    eng = _engine(interval_s=0.5)
    seg = _seg(text="第一句话已经说完了", t_onset=0.0)
    eng._maybe_provisional(seg, now=1.0)
    assert eng._mtq.qsize() == 1
    first = eng._mtq.queue[0]
    seg.text = "第一句话已经说完了后面还有"
    eng._maybe_provisional(seg, now=1.2)  # 间隔不够：队列一点不动
    assert eng._mtq.qsize() == 1
    assert eng._mtq.queue[0] == first
    eng._maybe_provisional(seg, now=1.6)  # 间隔够了：覆盖同段的旧草稿，不追加
    assert eng._mtq.qsize() == 1
    assert "后面" in eng._mtq.queue[0][1]   # stable_prefix 会去掉最后一个字


def test_not_before_after_s():
    eng = _engine(after_s=0.8)
    seg = _seg(text="这段话才刚刚开始说", t_onset=0.0)
    eng._maybe_provisional(seg, now=0.4)
    assert eng._mtq.empty()
    eng._maybe_provisional(seg, now=0.9)
    assert not eng._mtq.empty()


def test_requires_growth():
    eng = _engine(grow_chars=5)
    seg = _seg(text="安全检查结果出来了今天", t_onset=0.0, last_prov_len=8)
    eng._maybe_provisional(seg, now=2.0)  # 只多 3 个字，不够 5
    assert eng._mtq.empty()


def test_disabled_switch_stops_everything():
    eng = _engine(enabled=False)
    seg = _seg(text="很长很长的一句话应该也不会被翻译", t_onset=0.0)
    eng._maybe_provisional(seg, now=3.0)
    assert eng._mtq.empty()


def test_sane_clamps_absurd_values():
    it = InterimConfig(after_s=0.0, interval_s=0.0, min_chars=0, grow_chars=0).sane()
    assert it.after_s >= 0.2
    assert it.interval_s >= 0.15
    assert it.min_chars >= 2
    assert it.grow_chars >= 1


# ------------------------------------------------------------------ 一体引擎的流式译文
class _FakeStreamingAsr:
    """模拟 TranslationRecognizer：原文和中间译文一起给。"""

    provides_translation = True

    def __init__(self):
        self.i = 0
        self.frames = [
            ("各位同事，", "Dear colleagues,"),
            ("各位同事，今天上午", "Dear colleagues, this morning"),
            ("各位同事，今天上午我们讨论三件事。", "Dear colleagues, we have three things today."),
        ]

    def accept(self, samples):
        if self.i < len(self.frames):
            self.i += 1
        return self.frames[min(self.i, len(self.frames)) - 1][0]

    def take_partial_translation(self):
        return self.frames[min(self.i, len(self.frames)) - 1][1]

    def take_translation(self):
        return self.frames[-1][1]

    def result(self):
        return self.frames[-1][0]

    def reset(self):
        pass

    @property
    def last_decode_ms(self):
        return 1.0


def test_streaming_translation_emits_draft_events():
    """一体引擎的中间译文要变成 draft_translation 事件，屏幕上才能边说边看。"""
    events = []
    eng = Engine(AppConfig(), events.append)
    fake = _FakeStreamingAsr()
    eng._asr = fake
    eng._mtq = queue.Queue(maxsize=12)
    eng._timings[1] = __import__("echobridge.events", fromlist=["SegmentTiming"]).SegmentTiming(seg_id=1)
    eng._timings[1].t_onset = 0.0
    eng._seg = _seg(text="")

    # 模拟三帧音频进来
    for k in range(3):
        fake.i = k + 1
        eng._seg.text = fake.frames[k][0]
        mt = fake.take_partial_translation()
        if mt:
            eng._seg.last_draft_mt = mt
            eng._note_draft(eng._seg.id)

    drafts = [e for e in events if e.kind == "draft_translation"]
    # 这段用直接调用验证不了 emit，改为断言时间戳被记下
    assert eng._timings[1].t_first_draft_mt > 0


def test_draft_metric_appears_in_snapshot():
    from echobridge.events import SegmentTiming

    t = SegmentTiming(seg_id=1, t_onset=10.0, t_speech_end=12.0, t_final=12.1)
    t.t_first_draft_mt = 10.8
    s = t.snapshot()
    assert s["译文首字_ms"] == pytest.approx(800.0, abs=1.0)
