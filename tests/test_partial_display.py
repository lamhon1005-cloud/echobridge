"""长段朗读时字幕"闪现、到句尾才一起出现"的回归测试。

根因：Azure / Google 会把一段连续讲话在云端切成多个 utterance。每定稿一个，
引擎里的 `_partial` 就被清空；如果 `accept()` 只返回 `_partial`，屏幕上的字
就会从"整段"缩回"下一片的开头几个字"，直到这段结束才由 `result()` 一次性补全。

修法：`accept()` 返回**本段累积文本**（已定稿片段 + 当前临时结果）。
下面用不带网络的裸对象直接驱动各自的显示逻辑，断言"文本只会变长，不会缩回"。
"""

from __future__ import annotations

import threading

import pytest

from echobridge.asr.base import join_text


# ---------------------------------------------------------------- 拼接规则
def test_join_text_keeps_cjk_tight_and_spaces_latin():
    assert join_text(["各位同事，", "今天上午"]) == "各位同事，今天上午"
    assert join_text(["Good morning.", "Today we"]) == "Good morning. Today we"
    assert join_text(["", "  ", "abc"]) == "abc"
    assert join_text([]) == ""


# ---------------------------------------------------------------- Google
class _Alt:
    def __init__(self, text: str) -> None:
        self.transcript = text


class _Res:
    def __init__(self, text: str, final: bool) -> None:
        self.alternatives = [_Alt(text)]
        self.is_final = final


class _Resp:
    def __init__(self, *results: _Res) -> None:
        self.results = list(results)


def _bare_google():
    from echobridge.asr.google_grpc import GoogleGrpcAsr

    g = object.__new__(GoogleGrpcAsr)
    from echobridge.config import GoogleConfig
    g.cfg = GoogleConfig(model="long")
    g._init_turns()
    g.on_error = lambda m: None
    return g


def test_google_display_never_shrinks_when_cloud_splits_sentences():
    """一句长话被切成 3 个 final + 若干 partial，屏幕文本必须单调变长。"""
    import numpy as np

    g = _bare_google()
    steps = [
        _Resp(_Res("各位同事", False)),
        _Resp(_Res("各位同事，今天上午我们讨论三件事。", True)),
        _Resp(_Res("第", False)),                       # 第二句刚开口
        _Resp(_Res("第一，第三季度的安全检查结果。", True)),
        _Resp(_Res("第二", False)),
        _Resp(_Res("第二，隐患整改的完成率。", True)),
    ]
    seen = []
    for resp in steps:
        g._consume(resp)
        # 走 accept()：这才是引擎每 20ms 真正调用的接口
        seen.append(g.accept(np.zeros(320, dtype=np.float32)))

    # 关键断言：任何一步都不比上一步短（老的实现会从整段缩成"第"）
    assert all(len(b) >= len(a) for a, b in zip(seen, seen[1:])), seen
    assert seen[0] == "各位同事"
    assert seen[2].startswith("各位同事，今天上午我们讨论三件事。第")
    assert seen[-1].endswith("第二，隐患整改的完成率。")
    # 落句时不能丢掉最后一片还没定稿的 partial
    g._turn.partial = "第三"
    assert g.result().endswith("第三")


def test_google_reset_starts_a_clean_segment():
    """引擎切段时 reset：上一段的结果已经交付过，新段从空开始。"""
    g = _bare_google()
    g._consume(_Resp(_Res("各位同事", False)))
    assert g.accept(np_zero()) == "各位同事"

    g.reset()                      # 引擎在这里切段
    assert g.accept(np_zero()) == ""


def np_zero():
    import numpy as np

    return np.zeros(320, dtype=np.float32)


def test_google_result_keeps_trailing_partial():
    g = _bare_google()
    g._turn.confirmed = "Good morning everyone."
    g._turn.partial = "Today we will"
    assert g.result() == "Good morning everyone. Today we will"
    assert g.result() == "", "取过一次就清空，不会重复投递"


# ---------------------------------------------------------------- Azure 只识别
def _bare_azure_speech():
    from echobridge.asr.azure_speech import AzureSpeechAsr

    a = object.__new__(AzureSpeechAsr)
    a._lock = threading.Lock()
    a._finals = []
    a._partial = ""
    return a


def test_azure_speech_display_accumulates_finals_and_partial():
    a = _bare_azure_speech()
    seen = []
    for partial in ("各位同事", "各位同事，今天上午"):
        a._partial = partial
        seen.append(a._display_locked())
    # 云端定稿这一句
    a._finals.append("各位同事，今天上午我们讨论三件事。")
    a._partial = ""
    seen.append(a._display_locked())
    # 下一句开口：不能把整段顶掉
    a._partial = "第"
    seen.append(a._display_locked())

    assert all(len(b) >= len(a_) for a_, b in zip(seen, seen[1:])), seen
    assert seen[-1] == "各位同事，今天上午我们讨论三件事。第"


# ---------------------------------------------------------------- Azure 一体
def _bare_azure_translate():
    from types import SimpleNamespace
    from echobridge.asr.azure_translate import AzureTranslateAsr

    a = object.__new__(AzureTranslateAsr)
    a._lock = threading.Lock()
    a._finals = {}
    a._seg_id = 1
    a._claimed = set()
    a._partial = ""
    a._partial_mt = ""
    a._pause_boundary = None
    a._partial_off = -1.0
    a._partial_end_s = -1.0
    a._ends = {}
    a._drafts = {}
    a._handoff_s = None
    a._fed_s = 7.0
    a._seg_start_s = {1: 0.0}
    a._sink = None
    a._sdk = SimpleNamespace(ResultReason=SimpleNamespace(TranslatedSpeech=1, RecognizedSpeech=2))
    a.target, a.target_locale = "zh", "zh-Hans"
    a.on_error = lambda message: pytest.fail(message)
    return a


def _azure_result(text, offset, dst="", duration=1):
    from types import SimpleNamespace
    return SimpleNamespace(result=SimpleNamespace(
        text=text, offset=round(offset * 1e7), duration=round(duration * 1e7),
        translations={"zh-Hans": dst} if dst else {}, reason=1,
    ))


def test_azure_roll_preserves_the_next_paired_preview_after_a_late_final():
    a = _bare_azure_translate()
    a._on_recognizing(_azure_result("Please close the gate", 0.4, "请关闭大门"))
    a._on_recognizing(_azure_result("The inspection starts", 2.2, "检查开始"))
    a._on_recognized(_azure_result("Please close the gate.", 0.4))
    assert a.take_sentence_flag()
    assert a.take_final(1) == ("Please close the gate.", "请关闭大门。")
    a.set_segment(2)
    a.reset()
    assert a._pair_locked() == ("The inspection starts", "检查开始")
    a._on_recognized(_azure_result("The inspection starts.", 2.2))
    assert a.take_final(2) == ("The inspection starts.", "检查开始。")


def test_azure_unrelated_or_rewritten_preview_cannot_be_used_as_final():
    a = _bare_azure_translate()
    a._on_recognizing(_azure_result("The valve stays open", 0.4, "阀门保持开启。"))
    a._on_recognizing(_azure_result("The valve stays closed", 0.4))
    assert a._pair_locked() == ("The valve stays closed", "")
    assert a.take_final(1) is None
    received = []
    a.bind_final_sink(lambda *args: received.append(args))
    a._on_recognized(_azure_result("The valve stays closed.", 0.4))
    assert received == [(1, "The valve stays closed.", "")]
    a._on_recognized(_azure_result("The valve stays closed.", 0.4, "阀门保持关闭。"))
    assert received[-1] == (1, "The valve stays closed.", "阀门保持关闭。")
    assert len(a._finals[1]) == 1


def test_azure_late_earlier_start_offset_stays_after_the_previous_confirmed_end():
    a = _bare_azure_translate()
    a._fed_s = 345.3
    a._on_recognized(_azure_result("The previous debate is complete.", 314.54, "上一段辩论已结束。", 29.28))
    a._on_recognizing(_azure_result("The most", 345.04, "最"))
    assert a.take_final(1)[0] == "The previous debate is complete."
    a.set_segment(2)

    a._on_recognizing(_azure_result("The most typical case", 344.58, "最典型的情况"))
    assert a._pair_locked() == ("The most typical case", "最典型的情况")
    a._on_recognized(_azure_result("The most typical case is similar.", 344.54, "最典型的情况是类似的。", 29.96))
    assert a.take_sentence_flag()
    assert a.take_final(2) == ("The most typical case is similar.", "最典型的情况是类似的。")


def test_azure_continuous_speech_ignores_local_cut_and_publishes_a_paired_row():
    from types import SimpleNamespace

    import numpy as np

    from echobridge.audio.frame import Frame
    from echobridge.config import AppConfig
    from echobridge.engine import Engine

    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "azure_translate"
    seen = []
    engine = Engine(cfg, seen.append)
    azure = _bare_azure_translate()
    azure._seg_id, azure._fed_s, azure._sr, azure._decode_ms = 0, 0.0, 16000, 0.0
    azure._seg_start_s.clear()
    azure._stream = SimpleNamespace(write=lambda _pcm: None)
    engine._asr = azure
    engine.max_segment_s = 4.5
    engine._vad = SimpleNamespace(
        in_speech=True,
        process=lambda *_: SimpleNamespace(db=-18, ended=False),
    )
    engine._begin(100.0, 100.0)
    azure._on_recognizing(_azure_result("First we checked the equipment, then", 0.04, "我们先检查了设备，然后"))
    engine._process(Frame(1, 106.0, np.zeros(320, dtype=np.float32)), 106.0, 0.0)
    assert [ev.kind for ev in seen] == ["partial", "draft_translation"]
    assert seen[-1].meta["cover_text"] == seen[0].text
    azure._on_recognized(_azure_result("First we checked the equipment, then signed the report.", 0.04,
                                       "我们先检查了设备，然后签署了报告。", duration=5.6))
    engine._process(Frame(2, 106.1, np.zeros(320, dtype=np.float32)), 106.1, 0.0)
    assert [ev.kind for ev in seen[:4]] == ["partial", "draft_translation", "final", "translation"]
    finals = [ev for ev in seen if ev.kind in ("final", "translation")]
    assert [(ev.seg_id, ev.text) for ev in finals] == [
        (1, "First we checked the equipment, then signed the report."),
        (1, "我们先检查了设备，然后签署了报告。"),
    ]
    assert finals[-1].meta["cover_text"] == finals[0].text


def test_azure_requests_a_boundary_only_during_a_sustained_pause_in_a_long_phrase():
    import numpy as np
    from echobridge.asr.azure_translate import _PauseBoundary

    pause = _PauseBoundary()
    spoken = np.full(320, 0.20, dtype=np.float32)
    quiet = np.full(320, 0.02, dtype=np.float32)
    source = "我们已经完成了设备检查"
    target = "We have finished checking the equipment"

    pause.observe(spoken, 0.02)
    for _ in range(10):
        pause.observe(quiet, 0.02)
    assert not pause.ready(14.0, 0.0, 13.0, source, target)
    assert pause.pause_ms(0.02) == 200
    for _ in range(4):
        pause.observe(quiet, 0.02)
    assert pause.pause_ms(0.02) == 280
    assert pause.pause_ms(0.30) == 0
    assert not pause.ready(11.0, 0.0, 10.0, source, target)
    assert not pause.ready(14.0, 0.0, 12.5, source, target)
    assert not pause.ready(14.0, 0.0, 13.0, source + "但是", target)
    assert not pause.ready(14.0, 0.0, 13.0, source, "")
    assert pause.ready(14.0, 0.0, 13.0, source, target)
    pause.observe(np.zeros(320, dtype=np.float32), 0.02)
    assert not pause.ready(14.02, 0.0, 13.0, source, target)
    pause.requested(14.0)
    for _ in range(13):
        pause.observe(quiet, 0.02)
    assert not pause.ready(14.26, 0.0, 13.1, source, target)


def test_azure_english_pause_can_close_a_sentence_but_not_an_unfinished_phrase():
    import numpy as np
    from echobridge.asr.azure_translate import _PauseBoundary

    pause = _PauseBoundary("en")
    pause.observe(np.full(320, 0.20, dtype=np.float32), 0.02)
    for _ in range(14):
        pause.observe(np.full(320, 0.02, dtype=np.float32), 0.02)

    assert pause.ready(15.0, 0.0, 14.4, "Doctors make prescribing errors", "医生会开错处方")
    assert not pause.ready(15.0, 0.0, 14.4, "Now let's talk about", "现在来说说")
    assert not pause.ready(15.0, 0.0, 14.4, "We can't have names that", "名字不能")

    # 自然停顿先到，快语速下 Azure 的双语草稿晚一拍确认。
    source = "We can't have names that are similar to each other"
    target = "我们不能有彼此相似的名字"
    assert not pause.ready(19.0, 0.0, 17.2, source, target)
    for _ in range(3):
        pause.observe(np.full(320, 0.02, dtype=np.float32), 0.02)
    assert pause.ready(19.06, 0.0, 17.2, source, target)
    assert not pause.ready(19.24, 0.0, 17.2, source, target)
    pause.observe(np.full(320, 0.20, dtype=np.float32), 0.02)
    assert not pause.ready(19.08, 0.0, 17.2, source, target)


def test_azure_long_chinese_phrase_can_close_at_a_pause_with_background_sound():
    import numpy as np
    from echobridge.asr.azure_translate import _PauseBoundary

    pause = _PauseBoundary("zh")
    speech = np.full(320, 0.56, dtype=np.float32)
    pause.observe(speech, 0.02)
    pause.observe(np.full(320, 0.06, dtype=np.float32), 0.02)
    background = np.full(320, 0.15, dtype=np.float32)
    for _ in range(35):
        pause.observe(background, 0.02)

    source, target = "你不应该骗的人就是你自己", "The person you should not fool is yourself"
    assert not pause.ready(18.0, 0.0, 17.3, source, target)
    for _ in range(5):
        pause.observe(background, 0.02)

    assert pause.pause_ms(0.02) == 0
    assert not pause.ready(15.5, 0.0, 14.8, source, target)
    assert not pause.ready(18.1, 0.0, 16.8, source, target)
    assert not pause.ready(18.1, 0.0, 17.4, "你不应该骗的人就是", target)
    assert not pause.ready(18.1, 0.0, 17.4, source, "")
    assert pause.ready(18.1, 0.0, 17.4, source, target)
    pause.observe(speech, 0.02)
    assert not pause.ready(18.12, 0.0, 17.4, source, target)


# ---------------------------------------------------------------- 接缝拼接（2026-11-02）
def test_append_piece_puts_a_space_after_the_period():
    """句号后面接新片要补空格，否则界面认不出句末、整段成为一块。

    Google 的 final 自己不带前导空格，`record.` + `It is` 直接相加就是
    `record.It is`——`textflow._sentences` 的规则是"英文句点后面必须跟空白"，
    这一下就少切一句，屏幕上"最后索性不分了"。
    """
    from echobridge.asr.base import append_piece

    got = append_piece("But let me just set the record.", "It is a privilege.")
    assert got == "But let me just set the record. It is a privilege."


def test_append_piece_keeps_cjk_tight():
    from echobridge.asr.base import append_piece

    assert append_piece("各位同事。", "今天上午") == "各位同事。今天上午"


def test_append_piece_dedupes_real_overlap():
    from echobridge.asr.base import append_piece

    assert append_piece("set the record", "record straight.") == "set the record straight."
    assert append_piece("set the record.", "the record.") == "set the record."


def test_append_piece_does_not_drop_a_short_repeat():
    """短 partial 在前面出现过不算重复。

    `merge_overlap` 的 `tail in head` 判据在这里会误杀：
    "第三" 在 "第三季度" 里出现过，但它是这一句新长出来的两个字。
    """
    from echobridge.asr.base import append_piece

    got = append_piece("第一，第三季度的检查结果。", "第三")
    assert got == "第一，第三季度的检查结果。第三"


# ---------------------------------------------------------------- 百度交付水位（2026-11-02）
def _bare_baidu():
    import threading

    from echobridge.asr.baidu_stream import BaiduRealtimeAsr

    a = object.__new__(BaiduRealtimeAsr)
    a._state_lock = threading.Lock()
    a._all = ""
    a._delivered = ""
    a._head = ""
    a._pending_seg = None
    a._sunk_text = ""
    return a


def test_baidu_second_segment_only_delivers_the_new_part():
    """百度在同一个 utterance 里继续吐全文时，下一块只能拿到增量。

    这就是"同一句话每块都把前面重抄一遍"那条老病：水位（`_delivered`）
    必须随交付推进，否则第二段又从这句话的开头给起。
    """
    a = _bare_baidu()
    a.set_segment(1)
    a._all = "well let me just set the record"
    assert a.take_final(1) == ("well let me just set the record", "")

    a.set_segment(2)
    a._all = "well let me just set the record straight it is a privilege"
    assert a.take_final(2) == ("straight it is a privilege", "")


def test_baidu_punctuation_does_not_shift_the_watermark():
    """FIN 把标点补回来，不能因此把最后一个词当成新内容再发一遍。

    旧实现按"有效字符数"记水位，标点数量一变水位就落在词中间：
    下一块开头会冒出半个词（"ht"），或者整个词被推到下一块。
    按文本剥（忽略标点）就没这回事。
    """
    a = _bare_baidu()
    a.set_segment(1)
    a._all = "We need to talk about it"
    assert a.take_final(1) == ("We need to talk about it", "")
    a._all = "We need to talk about it."       # FIN 带标点回来
    assert a._window() == "", "标点不许当新内容"


def test_google_final_join_keeps_a_space_after_the_period():
    """两片 final 之间必须有空格，否则界面认不出句末、整段成一块。

    旧实现是 `self._final = self._final + text`：`record.` + `It is` 直接粘成
    `record.It is`。`textflow._sentences` 要求英文句点后面跟空白，
    这一下就少切一句——"最后索性不分了、多句话合到一起"。
    """
    g = _bare_google()
    g._consume(_Resp(_Res("set the record.", True)))
    g._consume(_Resp(_Res("It is a privilege.", True)))
    assert g.accept(np_zero()) == "set the record. It is a privilege."


def test_google_late_final_still_rewrites_the_published_row():
    """落句之后到达的 final 必须还能改写那一行。

    原来 Google 走同步 `result()`：交完就清空，最后一片（常晚 300–800ms）
    再也进不了屏幕——"最后一句永远少半截"。
    """
    g = _bare_google()
    got: list[tuple[int, str]] = []
    g.bind_final_sink(lambda seg, src, dst: got.append((seg, src)))
    g.set_segment(1)
    g._consume(_Resp(_Res("But let me just set the record.", True)))
    assert g.take_final(1) == ("But let me just set the record.", "")

    old = g._turn
    g.end_segment(1)
    g.set_segment(2)
    g._consume(_Resp(_Res("Next speaker", False)))
    g._consume(_Resp(_Res("It is a privilege.", True)), old)

    # 两条 RPC 有各自的输入、累积定稿和段号。
    from types import SimpleNamespace
    g._client = SimpleNamespace(streaming_recognize=lambda requests: iter(()))
    g._jobs.put(old)
    g._jobs.put(None)
    g._run()
    assert got == [(1, "But let me just set the record. It is a privilege.")]
    assert g.accept(np_zero()) == "Next speaker"



def test_google_preserves_consecutive_results_including_repeated_words():
    g = _bare_google()
    g._consume(_Resp(_Res("We know", False), _Res("how it works", False)))
    assert g.accept(np_zero()) == "We know how it works"
    g._consume(_Resp(_Res("We know how it works.", True), _Res("Very", False), _Res("very well", False)))
    assert g.accept(np_zero()) == "We know how it works. Very very well"
    g._consume(_Resp(_Res("Very very well!", True)))
    assert g.result() == "We know how it works. Very very well!"

def test_google_short_preserves_the_natural_turn_and_exact_audio():
    import time
    from types import SimpleNamespace
    import numpy as np

    g = _bare_google()
    g.cfg.model = "short"
    g._s2 = SimpleNamespace(StreamingRecognizeRequest=lambda **kw: kw)
    g._recognizer = "local-test"
    g._streaming_config = lambda: None
    g.set_segment(7)
    audio = np.linspace(-0.2, 0.2, 320 * 350, dtype=np.float32)
    for chunk in np.split(audio, 350):
        g.accept(chunk)
    g.take_final(7)
    g.end_segment(7)
    turn = g._jobs.get_nowait()
    assert g._jobs.empty() and turn.seg == 7
    sent = b"".join(req["audio"] for req in g._requests(turn, time.perf_counter() + 1) if "audio" in req)
    assert sent == turn.pcm == (audio * 32767).astype("<i2").tobytes()


def test_google_short_lost_hypothesis_remains_provisional_until_real_final():
    from datetime import timedelta
    g = _bare_google()
    g.cfg.model = "short"
    g.set_segment(9)

    def send(text, end, final=False):
        r = _Res(text, final)
        r.result_end_offset = timedelta(seconds=end)
        g._consume(_Resp(r))

    send("我们今天讨论", 4)
    send("这。", 5)
    send("这件事。", 5.5)
    assert g._turn.text() == "我们今天讨论这件事。"
    send("我们今天讨论了这件事。", 5.7, True)
    assert g._turn.text() == "我们今天讨论了这件事。"


def test_google_short_correction_requires_coverage_and_keeps_original_row():
    from echobridge.asr.google_grpc import _fills_short_gap
    assert not _fills_short_gap("讨论新方案", "天气预报说明天会一直下雨。")
    assert not _fills_short_gap("保留完整句子", "只给半句")
    assert _fills_short_gap("我们认为讨论新方案", "我们认为应该先一起讨论新的方案。")
    g = _bare_google()
    g.cfg.model = "short"
    g.set_segment(6)
    old = g._turn
    old.confirmed, old.closed, old.claimed, old.finished = "复核晚到的原句。", True, True, True
    g.set_segment(7)
    g._turn.partial = "另一句话"
    got = []
    g.bind_final_sink(lambda seg, text, dst: got.append((seg, text)))
    g._deliver(old)
    g._deliver(old)
    assert got == [(6, "复核晚到的原句。")]
    assert g._turn.text() == "另一句话"


def test_google_extra_audio_usage_is_taken_once():
    g = _bare_google()
    g._extra_audio_s = 6.5
    assert g.take_extra_audio_seconds() == 6.5
    assert g.take_extra_audio_seconds() == 0.0


@pytest.mark.parametrize("second_fails", [False, True])
def test_short_recheck_combines_both_halves_only_after_success(monkeypatch, second_fails):
    from types import SimpleNamespace
    import numpy as np
    from echobridge.asr import google_grpc as module

    g = _bare_google()
    g.cfg.model = "short"
    g.set_segment(4)
    turn = g._turn
    turn.pcm = bytearray(np.repeat(np.array([100, -100], dtype="<i2"), 8 * 16000).tobytes())
    turn.partial = "我们同意。可以开始。"
    errors = []
    g.on_error = errors.append
    g._recognizer = "test"
    g._streaming_config = lambda: SimpleNamespace(config=g.cfg)
    monkeypatch.setattr(module, "_ffmpeg_exe", lambda: "test")
    monkeypatch.setattr(module.subprocess, "run", lambda cmd, **kw: SimpleNamespace(stdout=kw["input"]))

    def recognize(**kw):
        assert kw["config"].model == "short" and kw["retry"] is None
        pcm = np.frombuffer(kw["content"][4800:-19200], dtype="<i2")
        if np.mean(pcm) > 0:
            return _Resp(_Res("我们都同意这次的安排。", True))
        if second_fails:
            raise TimeoutError
        return _Resp(_Res("现在可以开始讨论。", True))

    g._client = SimpleNamespace(recognize=recognize)
    g._recover_short_turn(turn)
    expected = "我们同意。可以开始。" if second_fails else "我们都同意这次的安排。现在可以开始讨论。"
    assert turn.text() == expected and bool(errors) == second_fails
    assert g.take_extra_audio_seconds() == pytest.approx(17.5)
