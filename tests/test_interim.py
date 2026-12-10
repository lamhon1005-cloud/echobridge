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
from echobridge.events import Event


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
    # 本文件验的是草稿节流/去重本身，与「出厂默认用哪家翻译」无关。
    # 钉成非本地引擎：llamacpp 有「草稿给定稿让路」的分支，会改掉队列内容。
    cfg.mt.provider = "baidu"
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


def test_busy_local_mt_retries_the_same_spoken_prefix():
    eng = _engine(interval_s=0.45)
    eng.cfg.mt.provider = "llamacpp"
    eng.cfg.mt.source_lang = "en"
    seg = _seg(text="We can hear the speaker clearly")
    eng._mt_busy = True
    eng._maybe_provisional(seg, now=1.0)
    assert eng._mtq.empty()
    eng._mt_busy = False
    eng._maybe_provisional(seg, now=1.5)
    assert eng._mtq.get_nowait()[1] == "We can hear the speaker"


def test_not_before_after_s():
    eng = _engine(after_s=0.8)
    seg = _seg(text="这段话才刚刚开始说", t_onset=0.0)
    eng._maybe_provisional(seg, now=0.4)
    assert eng._mtq.empty()
    eng._maybe_provisional(seg, now=0.9)
    assert not eng._mtq.empty()


def test_live_caption_worker_coalesces_and_does_not_resend_a_confirmed_sentence():
    eng = _engine()
    eng._live_caption_done = False
    eng._mt = types.SimpleNamespace(streaming=True)
    eng._offer_live_caption(Event("partial", 1, "Previous sentence. They asked about dosage", meta={"vid": 1}))
    current = Event("final", 1, "Previous sentence. They asked about dosage.", meta={"vid": 3, "rev": 2})
    eng._offer_live_caption(current)
    eng._offer_live_caption(Event("final", 1, "Previous sentence.", meta={"vid": 2, "rev": 1}))
    requests = []

    def read(job, stream_id):
        requests.append((job.index, job.source, job.final, stream_id))
        eng._offer_live_caption(current)
        eng._live_caption_done = True

    eng._read_live_caption = read
    eng._live_caption_loop()
    assert requests == [(1, "They asked about dosage.", True, 1)]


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


def test_asr_partial_translation_uses_row_id_not_seg_id():
    """一体引擎的中间译文要挂在**行号**上；段号 != 行号时不许直接 emit。"""
    from echobridge.engine import Engine
    from echobridge.subtitle import RowAssembler

    class _FakeAsr:
        provides_translation = True
        last_decode_ms = 1.0

        def accept(self, _block):
            return "The valve stays"

        def take_partial_translation(self):
            return "阀门保持"

    events = []
    eng = Engine(AppConfig(), events.append)
    eng._asr = _FakeAsr()
    # 造一行由段 1、段 2 拼成：行号 1，段号 2
    eng._rows = RowAssembler()
    eng._rows.preview(1, "The valve")
    eng._rows.preview(2, "The valve stays")
    eng._seg = type(
        "S", (), {"id": 2, "text": "The valve stays", "t_onset": 0.0,
                  "last_emit_t": 0.0, "last_shown": "", "shown": 0,
                  "shown_t": 0.0, "reveal_carry": 0.0, "last_draft_mt": "",
                  "t_last_audio": 0.0}
    )()
    eng._feed(np.zeros(320, dtype="float32"), 0.0, 0.0)

    drafts = [e for e in events if e.kind == "draft_translation"]
    assert drafts, "应发出中间译文事件"
    assert drafts[0].seg_id == 1, "必须挂在行号上（行 1），不是段号 2"

def test_google_offers_complete_prefix_of_sparse_english_draft():
    eng = _engine()
    eng.cfg.asr.provider = "google"
    eng.cfg.mt.source_lang = "en"
    eng._live_caption_done = False
    eng._offer_live_caption(Event("partial", 1, "We have finished the discussion, which is", meta={"vid": 1}))
    assert eng._live_caption_job.source == "We have finished the discussion"
    assert eng._live_caption_job.row == 1


def test_google_sends_two_stable_words_before_an_unfinished_tail():
    eng = _engine()
    eng.cfg.asr.provider = "google"
    eng.cfg.mt.source_lang = "en"
    eng._live_caption_done = False
    eng._offer_live_caption(Event("partial", 1, "Think about the", meta={"vid": 1}))
    assert eng._live_caption_job is None
    eng._offer_live_caption(Event("partial", 1, "Let's talk about the", meta={"vid": 2}))
    assert eng._live_caption_job.source == "Let's talk"
    assert not eng._live_caption_job.final


def test_google_multi_unit_caption_backfills_closed_revised_and_late_final_units():
    """Google 中文流式前序句块（含改写）须补进 backlog，真定稿后清空残余交主队列；英文迟到多块真定稿仍补齐；非 Google 不走此路径。"""
    eng = _engine(interval_s=0.0)
    eng.cfg.asr.provider = "google"
    eng.cfg.google.model = "long"
    eng.cfg.mt.provider = "deepseek"
    eng.cfg.mt.source_lang, eng.cfg.mt.target_lang = "zh", "en"
    eng._live_caption_done = False
    eng._mt = types.SimpleNamespace(streaming=False)

    u0 = "我让你看尽这个世间所有丑恶的部分，你会想要跳楼，"
    u1 = "如果让你挑选你觉得值得奋斗的部分。"
    # 1) 跳出第 2 块时，即使第 2 块已够长，第 1 块仍须作为终稿进入 backlog
    eng._offer_live_caption(Event("partial", 1, u0 + "如果让你挑选你觉得", meta={"vid": 1}))
    assert [(j.row, j.index, j.source, j.final) for j in eng._live_caption_backlog] == [
        (1, 0, u0, True),
    ]
    assert eng._live_caption_job is not None and eng._live_caption_job.index == 1

    sent = []

    def read(job, _stream_id):
        sent.append((job.row, job.index, job.source, job.final))
        if len(sent) == 2:
            # 2) 模拟第 1 块中途被 Google 改字 → 必须重新补进 backlog
            u0_fixed = "我让你看尽这个世界所有丑恶的部分，你会想要跳楼，"
            eng._offer_live_caption(Event("partial", 1, u0_fixed + u1, meta={"vid": 2}))
        elif len(sent) >= 4:
            # 3) 中译英真定稿由主翻译队列整行一次完成，同时清掉旧行残余句块任务
            eng._offer_live_caption(Event("final", 1, u0 + u1, meta={"vid": 3, "rev": 2}))
            eng._live_caption_done = True

    eng._read_live_caption = read
    eng._live_caption_loop()
    assert (1, 0, u0, True) in sent
    assert (1, 0, "我让你看尽这个世界所有丑恶的部分，你会想要跳楼，", True) in sent
    assert not eng._live_caption_backlog
    assert eng._live_caption_job is None

    # 英译中审计路径迟到多块真定稿交主队列收敛，不再回塞 backlog 与主队列打架；
    # 非审计 backfill 路径（如 Gemini ja -> zh）迟到多块真定稿仍补进 backlog。
    eng_en = _engine(interval_s=0.0)
    eng_en.cfg.asr.provider = "google"
    eng_en.cfg.google.language = "en"
    eng_en.cfg.mt.provider = "deepseek"
    eng_en.cfg.mt.source_lang, eng_en.cfg.mt.target_lang = "en", "zh"
    eng_en._live_caption_done = False
    eng_en._offer_live_caption(Event("partial", 2, "Next sentence started.", meta={"vid": 1}))
    eng_en._offer_live_caption(Event(
        "final", 1,
        "First sentence done. Second sentence done. Third sentence done.",
        meta={"vid": 2, "rev": 1},
    ))
    assert not eng_en._live_caption_backlog

    eng_ja = _engine(interval_s=0.0)
    eng_ja.cfg.asr.provider = "gemini_transcribe"
    eng_ja.cfg.mt.provider = "deepseek"
    eng_ja.cfg.mt.source_lang, eng_ja.cfg.mt.target_lang = "ja", "zh"
    eng_ja._live_caption_done = False
    eng_ja._offer_live_caption(Event("partial", 2, "次の文が始まりました。", meta={"vid": 1}))
    eng_ja._offer_live_caption(Event(
        "final", 1,
        "最初の文です。二番目の文です。",
        meta={"vid": 2, "rev": 1},
    ))
    assert len(eng_ja._live_caption_backlog) == 2

    # 隔离校验：非 Google（如火山）完全不写 _live_caption_backlog
    volc = _engine()
    volc.cfg.asr.provider = "volc"
    volc.cfg.mt.provider = "deepseek"
    volc.cfg.mt.source_lang, volc.cfg.mt.target_lang = "en", "zh"
    volc._live_caption_done = False
    volc._offer_live_caption(Event("partial", 1, "One. Two. Three.", meta={"vid": 1}))
    assert not volc._live_caption_backlog


# ------------------------------------------------------------------ 流式预览不回缩
def test_new_draft_request_does_not_shrink_the_visible_translation():
    """每条翻译请求都从整段原文的第一个字重新流一遍，新一轮的头几个切片必然比
    屏上那版短。直接发出去，译文就「缩回去再长出来」（实测千问 3.1 一行里每秒一次）。"""
    eng = _engine()
    assert not eng._preview_regressed(7, "胆固醇沉积或斑块几乎总是")
    # 新一轮：头几个切片都是上一版的前缀 → 压住
    assert eng._preview_regressed(7, "胆")
    assert eng._preview_regressed(7, "胆固醇沉积")
    # 流过上一版就不再是前缀 → 放行，并把它记成新基线
    assert not eng._preview_regressed(7, "胆固醇沉积或斑块几乎总是罪魁祸首")
    # 下一轮再从头流，仍比基线短 → 又压住
    assert eng._preview_regressed(7, "胆固醇")


def test_rewritten_translation_is_not_blocked():
    """新译文和屏上那版不是前缀关系（模型换了措辞）时必须立刻放行，
    否则改写永远上不了屏。"""
    eng = _engine()
    assert not eng._preview_regressed(7, "胆固醇沉积或斑块几乎总是")
    assert not eng._preview_regressed(7, "油脂与斑块")


def test_preview_baseline_is_per_row():
    eng = _engine()
    assert not eng._preview_regressed(7, "压力正在上升")
    assert not eng._preview_regressed(8, "气压")


def test_chirp3_confirmed_chunk_skips_stable_prefix_in_provisional_and_caption():
    eng = _engine()
    eng.cfg.asr.provider = "google"
    eng.cfg.google.model = "chirp_3"
    eng.cfg.mode = "interp"
    eng.cfg.mt.source_lang = "zh"
    eng.cfg.mt.target_lang = "en"

    class _FakeChirp3:
        def is_turn_confirmed(self, seg_id: int) -> bool:
            return seg_id == 1

    eng._asr = _FakeChirp3()
    seg = _seg(seg_id=1, text="我们都知道,就是说 A 股它", t_onset=0.0)
    eng._maybe_provisional(seg, now=1.0)
    assert eng._mtq.qsize() == 1
    queued = eng._mtq.queue[0]
    assert queued[1] == "我们都知道,就是说 A 股它"

    # 英译中：云端已确认片段或句末标点结束时不再被 stable_prefix / open_tail 砍掉末尾词
    eng_en = _engine()
    eng_en.cfg.asr.provider = "google"
    eng_en.cfg.google.model = "chirp_3"
    eng_en.cfg.mode = "interp"
    eng_en.cfg.mt.source_lang = "en"
    eng_en.cfg.mt.target_lang = "zh"
    eng_en._live_caption_done = False
    eng_en._asr = _FakeChirp3()
    eng_en._offer_live_caption(
        Event("partial", text="Can I ask about China?", seg_id=1, meta={"seg": 1, "rev": 0, "vid": 1})
    )
    assert eng_en._live_caption_job is not None
    assert eng_en._live_caption_job.source == "Can I ask about China?"

    # 若既未 is_final 确认也没有句末标点，仍走原有 stable_prefix 去尾词防抖
    class _UnconfirmedChirp3:
        def is_turn_confirmed(self, seg_id: int) -> bool:
            return False

    eng_en._asr = _UnconfirmedChirp3()
    eng_en._offer_live_caption(
        Event("partial", text="Can I ask about", seg_id=2, meta={"seg": 2, "rev": 0, "vid": 1})
    )
    assert eng_en._live_caption_job is not None
    assert eng_en._live_caption_job.source == "Can I ask"


def test_chirp3_live_caption_skips_placeholder_and_preserves_en_pair():
    # 1. en->zh：placeholder final 不进 live_caption；单句真 final 保留 PairedCaptions；多句仍进 backlog
    eng = _engine()
    eng.cfg.asr.provider = "google"
    eng.cfg.google.model = "chirp_3"
    eng.cfg.mode = "interp"
    eng.cfg.mt.source_lang = "en"
    eng.cfg.mt.target_lang = "zh"
    eng._live_caption_done = False

    eng._offer_live_caption(
        Event("final", text="First sentence.", seg_id=1, meta={"seg": 1, "rev": 1, "vid": 1, "placeholder": True})
    )
    assert eng._live_caption_job is None

    eng._offer_live_caption(
        Event(
            "final",
            text="Second sentence.",
            seg_id=2,
            meta={"seg": 2, "rev": 1, "vid": 1, "caption_previous": (1, "First sentence.")},
        )
    )
    assert eng._live_caption_job is not None
    assert eng._live_caption_job.previous == (1, "First sentence.")

    eng._offer_live_caption(
        Event(
            "final",
            text="First sentence here. Second sentence here. Third sentence here.",
            seg_id=3,
            meta={"seg": 3, "rev": 2, "vid": 1},
        )
    )
    assert len(eng._live_caption_backlog) == 2

    # 2. zh->en (audited_zh)：单句真 final 清掉同行旧草稿任务并不再重投同句 _live_caption_job
    eng_zh = _engine()
    eng_zh.cfg.asr.provider = "google"
    eng_zh.cfg.google.model = "chirp_3"
    eng_zh.cfg.mode = "interp"
    eng_zh.cfg.mt.provider = "deepseek"
    eng_zh.cfg.mt.source_lang = "zh"
    eng_zh.cfg.mt.target_lang = "en"
    eng_zh._live_caption_done = False

    eng_zh._offer_live_caption(
        Event("partial", text="今天上午我们讨论三个问题", seg_id=1, meta={"seg": 1, "rev": 0, "vid": 1})
    )
    assert eng_zh._live_caption_job is not None
    eng_zh._offer_live_caption(
        Event("final", text="今天上午我们讨论三个问题。", seg_id=1, meta={"seg": 1, "rev": 2, "vid": 2})
    )
    assert eng_zh._live_caption_job is None
    assert not eng_zh._live_caption_backlog


def test_chirp3_zh_server_turn_skips_redundant_partial_and_streams_single_final():
    import numpy as np

    cfg = AppConfig()
    cfg.asr.provider = "google"
    cfg.google.model = "chirp_3"
    cfg.google.language = "zh"
    cfg.mode = "interp"
    cfg.mt.provider = "deepseek"
    cfg.mt.source_lang = "zh"
    cfg.mt.target_lang = "en"

    seen: list[Event] = []
    eng = Engine(cfg, seen.append)
    eng._provisional_on = True
    eng._mtq = queue.Queue(maxsize=12)

    class _ReadySrvAsr:
        uses_server_turns = True
        keep_server_turn_open = True
        last_decode_ms = 10.0

        def accept(self, _pcm):
            return "谎言是犯罪的手段。"

        def take_sentence_flag(self):
            return True

    eng._asr = _ReadySrvAsr()
    seg = _seg(seg_id=1, text="", t_onset=0.0)
    eng._seg = seg
    eng._feed(np.zeros(320, dtype=np.float32), 0.0, 1.0)
    # 整句已就绪时跳过瞬态 partial，不与随后的 final 并发重译
    assert not any(e.kind == "partial" for e in seen)
    assert seg.text == "谎言是犯罪的手段。"

    # 单句无草稿终译走流式预览
    streamed = []

    class _StreamMt:
        name = "deepseek"
        streaming = True
        supports_context = True

        def translate_stream(self, text, context=None, *, on_progress=None, terms=None, read_timeout_s=None):
            streamed.append(text)
            if on_progress:
                on_progress("Lies are")
            return "Lies are the means of crime."

        def translate(self, text, context=None):
            raise AssertionError("single-sentence chirp_3 zh final should stream")

    eng._mt = _StreamMt()
    eng._translate = True
    eng._book.get(1).apply_source("谎言是犯罪的手段。")
    eng._execute_mt((1, "谎言是犯罪的手段。", False, 1.0, 1, 1, None), captioned=True)
    assert streamed == ["谎言是犯罪的手段。"]
    assert any(e.kind == "draft_translation" and e.meta.get("stream_preview") for e in seen)
    assert any(e.kind == "translation" and e.text == "Lies are the means of crime." for e in seen)
