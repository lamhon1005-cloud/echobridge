import threading
from types import SimpleNamespace

import pytest

from echobridge.asr.azure_speech import AzureMaiSdkAsr, AzureSpeechAsr, mai_finish
from echobridge.config import AppConfig, AzureConfig, clear_credentials
from echobridge.engine import Engine, _Segment
from echobridge.subtitle import sentence_state, STRONG


def test_mai_sdk_credentials_stay_separate_and_sanitized():
    cfg = AppConfig()
    cfg.azure.api_key = "other-azure-key"
    cfg.azure_mai.sdk_region = "eastus2"
    cfg.azure_mai.api_key = "independent-mai-test-key"
    clone = AppConfig.from_dict(cfg.to_dict())
    assert clone.azure.api_key == "other-azure-key"
    assert clone.azure_mai.ready()
    assert clone.redacted()["azure_mai"]["api_key"] == "***"
    copy = cfg.to_dict()
    assert "azure_mai.api_key" in clear_credentials(copy)
    assert not copy["azure_mai"]["api_key"]


@pytest.mark.parametrize("sdk_region, expected", [("eastus2", "azure_mai_sdk"), ("", "rumble2_flash")])
def test_retired_foundry_config_migrates(sdk_region, expected):
    cfg = AppConfig.from_dict({
        "asr": {"provider": "azure_mai", "members": [
            {"provider": "azure_mai", "role": "draft"},
            {"provider": "google", "role": "final"},
        ]},
        "azure_mai": {"endpoint": "https://legacy.example", "deployment": "legacy",
                      "api_key": "test-key", "sdk_region": sdk_region},
    })
    assert cfg.asr.provider == expected
    assert cfg.asr.members == [{"provider": "google", "role": "final"}]
    assert cfg.to_dict()["azure_mai"] == {"api_key": "test-key", "sdk_region": sdk_region}


@pytest.fixture
def mai_sdk(monkeypatch):
    def fake_sdk(self, az, on_error=None, *, model=""):
        assert model == "mai-transcribe-2-streaming"
        self._sdk = SimpleNamespace(ResultReason=SimpleNamespace(RecognizedSpeech="final"))
        self._lock = threading.Lock()
        self._sent_ms = 0.0
        self._seg_marks = {}
        self._closed_segs = set()
        self._partial = ""
        self._sink = None

    monkeypatch.setattr(AzureSpeechAsr, "__init__", fake_sdk)
    return AzureMaiSdkAsr(AzureConfig())


def _sdk_result(text, start_ms, end_ms=0, reason="partial", result_id=""):
    return SimpleNamespace(result=SimpleNamespace(
        text=text, reason=reason, result_id=result_id, offset=start_ms * 10000,
        duration=(end_ms - start_ms) * 10000 if end_ms else 0,
    ))


def test_mai_sdk_hands_off_to_next_draft_at_native_audio_boundary(mai_sdk):
    mai_sdk.set_segment(1)
    mai_sdk._on_recognizing(_sdk_result("Goodbye.", 100))
    assert not mai_sdk.take_sentence_flag()
    mai_sdk._on_recognizing(_sdk_result("Good morning everyone", 100))
    assert mai_sdk._display_locked() == "Good morning everyone"

    mai_sdk._sent_ms = 2500
    mai_sdk._on_recognizing(_sdk_result("Good", 1100))
    mai_sdk._on_recognized(_sdk_result("Good morning everyone!", 100, 1000, "final"))
    assert mai_sdk.take_sentence_flag()
    assert mai_sdk.take_final(1) == ("Good morning everyone!", "")
    mai_sdk.set_segment(2)
    mai_sdk.reset()
    assert mai_sdk._display_locked() == "Good"
    mai_sdk._on_recognized(_sdk_result("Good morning everyone!", 1100, 2250, "final"))
    assert mai_sdk.take_final(2) == ("Good morning everyone!", "")


def test_mai_zero_offset_drafts_continue_across_native_turns(mai_sdk):
    mai_sdk.set_segment(1)
    mai_sdk._sent_ms = 4100
    mai_sdk._on_recognizing(_sdk_result("I'm Dr. Steven", 0, result_id="intro"))
    mai_sdk._on_recognized(_sdk_result("I'm Dr. Steven.", 640, 3776, "final", "intro"))
    assert mai_sdk.take_final(1) == ("I'm Dr. Steven.", "")
    mai_sdk.set_segment(2)
    mai_sdk._on_recognizing(_sdk_result("In this video", 0, result_id="topic"))
    assert mai_sdk._display_locked() == "In this video"
    assert not mai_sdk.take_sentence_flag()
    mai_sdk._on_recognizing(_sdk_result("I'm Dr.", 0, result_id="intro"))
    assert mai_sdk._display_locked() == "In this video"
    mai_sdk._on_recognizing(_sdk_result("In this video we'll cover", 0, result_id="topic"))
    assert mai_sdk._display_locked() == "In this video we'll cover"


def test_mai_sdk_reports_native_cancellation_without_service_details(mai_sdk):
    errors = []
    mai_sdk.az = AzureConfig(api_key="test-secret")
    mai_sdk._model = "mai-transcribe-2-streaming"
    mai_sdk._sdk.CancellationReason = SimpleNamespace(Error="error")
    mai_sdk.on_error = errors.append
    details = SimpleNamespace(reason="error", code="ServiceTimeout", error_details="test-secret")
    event = SimpleNamespace(cancellation_details=details)
    mai_sdk._on_canceled(event)
    details.reason = "end_of_stream"
    mai_sdk._on_canceled(event)
    assert errors == ["Azure MAI SDK 识别中断：ServiceTimeout"]


def test_mai_late_final_does_not_clear_another_zero_offset_draft(mai_sdk):
    mai_sdk.set_segment(1)
    mai_sdk._sent_ms = 2000
    mai_sdk._on_recognizing(_sdk_result("Good", 0, result_id="one"))
    assert mai_sdk.take_final(1) is None
    mai_sdk.set_segment(2)
    mai_sdk._sent_ms = 2100
    mai_sdk._on_recognizing(_sdk_result("Next", 0, result_id="two"))
    mai_sdk._on_recognized(_sdk_result("Good morning!", 100, 2150, "final", "one"))
    assert mai_sdk._display_locked() == "Next"


def test_mai_sdk_final_can_arrive_during_quiet_fallback(mai_sdk, monkeypatch):
    cfg = AppConfig()
    cfg.asr.provider = "azure_mai_sdk"
    events = []
    engine = Engine(cfg, events.append)
    engine._asr = mai_sdk
    mai_sdk.set_segment(1)
    mai_sdk.bind_final_sink(engine._on_asr_final)
    take_final = mai_sdk.take_final

    def finish_while_taking(seg_id):
        result = take_final(seg_id)
        assert result is None
        mai_sdk._on_recognized(_sdk_result("Good morning everyone!", 100, 1000, "final"))
        return result

    monkeypatch.setattr(mai_sdk, "take_final", finish_while_taking)
    segment = _Segment(id=1, t_onset=1.0, t_last_audio=2.0, text="Goodbye.")
    engine._finalize_async(segment, 2.0, keep_vad=True)
    assert [(ev.text, bool(ev.meta.get("placeholder"))) for ev in events if ev.kind == "final"] == [
        ("Good morning everyone!", False),
    ]


def test_mai_sdk_drains_all_confirmed_turns_on_stop(mai_sdk, monkeypatch):
    cfg = AppConfig()
    cfg.asr.provider = "azure_mai_sdk"
    events = []
    engine = Engine(cfg, events.append)
    engine._asr = mai_sdk
    engine._vad = SimpleNamespace(in_speech=False, reset=lambda: None)
    engine._begin(1.0, 1.0)
    monkeypatch.setattr(engine, "_tail_grace", lambda _: None)
    mai_sdk._on_recognized(_sdk_result("First sentence.", 100, 1000, "final"))
    mai_sdk._on_recognized(_sdk_result("Second sentence.", 1100, 2200, "final"))

    engine._flush_on_stop(4.0)

    assert [ev.text for ev in events if ev.kind == "final"] == ["First sentence.", "Second sentence."]


# ---------------------------------------------------------------- 中文标点
# MAI 中文 `recognized` 服务端不给标点（实测 8 类 SDK 开关全部无效），
# 英文给。下面这些用例锁住"中文补、英文不补"和"短碎片合并"。

def test_mai_finish_adds_chinese_period_only():
    assert mai_finish("我们讨论三件事") == "我们讨论三件事。"
    # 已有句末标点：原样返回，不能补出 "。。"
    assert mai_finish("我们讨论三件事。") == "我们讨论三件事。"
    assert mai_finish("真的吗？") == "真的吗？"
    # 停在逗号/顿号上：这句话没说完，补句号会变成 "各位同事，。"
    assert mai_finish("各位同事，") == "各位同事，"
    assert mai_finish("第一、") == "第一、"
    # 英文 MAI 自带标点，一个字都不动（补了就是 "everyone!."）
    assert mai_finish("Good morning everyone!") == "Good morning everyone!"
    assert mai_finish("Let me walk you through three things this morning") == (
        "Let me walk you through three things this morning"
    )
    # 中文+数字/英文结尾必须补中文句号，不能补英文句点 "."（否则会触发英文 open_tail）
    assert mai_finish("我们把目标定在3800") == "我们把目标定在3800。"
    assert mai_finish("这个词叫做the") == "这个词叫做the。"
    # 穿透尾部引号检查已有句末/停顿标点，不补出 "，”。" 或 "。”。"
    assert mai_finish("他说各位同事，”") == "他说各位同事，”"
    assert mai_finish("他说“好的。”") == "他说“好的。”"


def test_mai_chinese_final_gets_sentence_end(mai_sdk):
    """中文定稿交付时必须带句末标点，否则 `sentence_state` 恒为 NONE。"""
    mai_sdk.set_segment(1)
    text = "各位同事今天上午我们讨论三件事第一第三季度的安全检查结果"
    mai_sdk._on_recognized(_sdk_result(text, 100, 1000, "final"))
    assert mai_sdk.take_sentence_flag()
    got, _ = mai_sdk.take_final(1)
    assert got == text + "。"
    assert sentence_state(got) == STRONG


def test_mai_english_final_keeps_its_own_punctuation(mai_sdk):
    mai_sdk.set_segment(1)
    mai_sdk._on_recognized(_sdk_result("Good morning everyone!", 100, 1000, "final"))
    assert mai_sdk.take_final(1) == ("Good morning everyone!", "")


def test_mai_late_chinese_final_is_punctuated(mai_sdk):
    """迟到定稿走 sink 改写时同样要补标点。

    迟到的判据是 `start_ms` 早于上一条已交付句段的交接点（`_handoff_ms`）。
    """
    rewritten = []
    mai_sdk.set_segment(1)
    mai_sdk._on_recognized(_sdk_result("各位同事今天上午我们讨论三件事第一", 100, 1000, "final"))
    mai_sdk.take_final(1)
    mai_sdk.bind_final_sink(lambda seg, src, dst: rewritten.append((seg, src)))
    mai_sdk._on_recognized(_sdk_result("第三季度的安全检查结果第二隐患整改", 150, 900, "final"))
    assert rewritten == [(1, "各位同事今天上午我们讨论三件事第一第三季度的安全检查结果第二隐患整改。")]


def test_mai_short_chinese_fragments_merge_into_one_turn(mai_sdk):
    """实测 MAI 把中文切成 12/17 字的半句，合并后才是完整一句。"""
    mai_sdk.set_segment(1)
    mai_sdk._on_recognized(_sdk_result("所以我刚才我们也讲就是说", 100, 1000, "final"))
    # 碎片挂起：先不报句段，引擎继续等
    assert not mai_sdk.take_sentence_flag()
    mai_sdk._on_recognized(_sdk_result("我们在这个点我相信看这种市场评论的", 1100, 2200, "final"))
    # 合并后已超过碎片阈值：当场交付，不再等第三条
    assert mai_sdk.take_sentence_flag()
    assert mai_sdk.take_final(1) == (
        "所以我刚才我们也讲就是说我们在这个点我相信看这种市场评论的。",
        "",
    )


def test_mai_held_fragment_stays_on_screen(mai_sdk):
    """挂起期间已定稿的碎片必须继续上屏，不能凭空消失。"""
    mai_sdk.set_segment(1)
    mai_sdk._on_recognized(_sdk_result("所以我刚才我们也讲就是说", 100, 1000, "final"))
    mai_sdk._on_recognizing(_sdk_result("我们在这个点", 1100))
    assert mai_sdk._display_locked() == "所以我刚才我们也讲就是说我们在这个点"


def test_mai_long_chinese_turn_is_delivered_immediately(mai_sdk):
    """够长的中文句段不挂起，当场交付。"""
    mai_sdk.set_segment(1)
    text = "我们都知道就是说A股它有每年都有很多交易的机会所以我们说这个A股3800左右我们会看到一个比较好的建仓的机会"
    mai_sdk._on_recognized(_sdk_result(text, 100, 1000, "final"))
    assert mai_sdk.take_sentence_flag()
    assert mai_sdk.take_final(1) == (text + "。", "")


def test_mai_fragment_with_own_period_is_not_held(mai_sdk):
    """服务端自己给了句号的短句不挂起（"朋友他。" 那种）。"""
    mai_sdk.set_segment(1)
    mai_sdk._on_recognized(_sdk_result("朋友他。", 100, 1000, "final"))
    assert mai_sdk.take_sentence_flag()
    assert mai_sdk.take_final(1) == ("朋友他。", "")


def test_mai_held_fragment_is_flushed_on_take_final(mai_sdk):
    """落句/停机时挂起的碎片必须交出去，不能永远卡住。"""
    mai_sdk.set_segment(1)
    mai_sdk._on_recognized(_sdk_result("所以我刚才我们也讲就是说", 100, 1000, "final"))
    assert not mai_sdk.take_sentence_flag()
    assert mai_sdk.take_final(1) == ("所以我刚才我们也讲就是说。", "")


def test_mai_held_fragment_times_out(mai_sdk, monkeypatch):
    """下一条迟迟不来：到点自动放行，不无限等。"""
    clock = [1000.0]
    monkeypatch.setattr("echobridge.asr.azure_speech.time.perf_counter", lambda: clock[0])
    mai_sdk.set_segment(1)
    mai_sdk._on_recognized(_sdk_result("所以我刚才我们也讲就是说", 100, 1000, "final"))
    assert not mai_sdk.take_sentence_flag()
    clock[0] += 1.3          # 超过 MAI_FRAGMENT_HOLD_S
    assert mai_sdk.take_sentence_flag()
    assert mai_sdk.take_final(1) == ("所以我刚才我们也讲就是说。", "")


def test_mai_english_turns_never_merge(mai_sdk):
    """英文 MAI 句界可靠，短句也不合并。"""
    mai_sdk.set_segment(1)
    mai_sdk._on_recognized(_sdk_result("Good morning.", 100, 1000, "final"))
    mai_sdk._on_recognized(_sdk_result("Everyone!", 1100, 2200, "final"))
    assert mai_sdk.take_final(1) == ("Good morning.", "")
    assert mai_sdk.take_final(1) == ("Everyone!", "")


def test_mai_chinese_fragment_merges_before_english_turn(mai_sdk):
    """挂起的中文碎片遇到英文句段：先交中文，再交英文，不串在一起。"""
    mai_sdk.set_segment(1)
    mai_sdk._on_recognized(_sdk_result("所以我刚才我们也讲就是说", 100, 1000, "final"))
    mai_sdk._on_recognized(_sdk_result("Good morning everyone!", 1100, 2200, "final"))
    assert mai_sdk.take_final(1) == ("所以我刚才我们也讲就是说。", "")
    assert mai_sdk.take_final(1) == ("Good morning everyone!", "")


def test_mai_held_fragment_stays_visible_on_subsequent_segments(mai_sdk):
    """第 2 段起 `_draft_start_ms` 仍残留旧段时间戳时，挂起碎片不得被屏蔽成空串。"""
    mai_sdk.set_segment(1)
    mai_sdk._on_recognizing(_sdk_result("各位同事今天上午", 100))
    mai_sdk._on_recognized(_sdk_result("各位同事今天上午我们讨论三件事第一第三季度的安全检查结果", 100, 1000, "final"))
    assert mai_sdk.take_final(1)[0].endswith("。")

    mai_sdk.set_segment(2)
    mai_sdk._on_recognized(_sdk_result("所以我刚才我们也讲就是说", 1500, 500, "final"))
    with mai_sdk._lock:
        assert mai_sdk._display_locked() == "所以我刚才我们也讲就是说"


def test_mai_expired_held_fragment_does_not_merge_into_later_turn(mai_sdk, monkeypatch):
    """已超时的挂起碎片遇到相隔很久的新句时应先独立放行，不硬粘成一句。"""
    clock = [1000.0]
    monkeypatch.setattr("echobridge.asr.azure_speech.time.perf_counter", lambda: clock[0])
    mai_sdk.set_segment(1)
    mai_sdk._on_recognized(_sdk_result("好的谢谢大家", 100, 600, "final"))
    assert not mai_sdk.take_sentence_flag()

    clock[0] += 5.0
    mai_sdk._on_recognized(_sdk_result("下面我们进入下一个议题看看第三季度的安全检查结果", 6000, 2000, "final"))
    assert mai_sdk.take_final(1) == ("好的谢谢大家。", "")
    assert mai_sdk.take_final(2) == ("下面我们进入下一个议题看看第三季度的安全检查结果。", "")


def test_mai_chained_short_fragments_keep_original_hold_deadline(mai_sdk, monkeypatch):
    """连续短碎片合并时保留首次挂起时刻，总等待不超过 MAI_FRAGMENT_HOLD_S。"""
    clock = [1000.0]
    monkeypatch.setattr("echobridge.asr.azure_speech.time.perf_counter", lambda: clock[0])
    mai_sdk.set_segment(1)
    mai_sdk._on_recognized(_sdk_result("所以我们说", 100, 500, "final"))
    clock[0] += 0.8
    mai_sdk._on_recognized(_sdk_result("在这个点上", 900, 500, "final"))
    assert not mai_sdk.take_sentence_flag()
    # 距离首次挂起已满 1.3s（虽然距第二段仅 0.5s），应放行
    clock[0] += 0.5
    assert mai_sdk.take_sentence_flag()
    assert mai_sdk.take_final(1) == ("所以我们说在这个点上。", "")


def test_mai_take_final_does_not_force_flush_next_held_fragment(mai_sdk):
    """取走上一条完整句段时，不得把紧随其后刚挂起的新碎片一并强制刷出。"""
    mai_sdk.set_segment(1)
    long_turn = "各位同事今天上午我们讨论三件事第一第三季度的安全检查结果"
    mai_sdk._on_recognized(_sdk_result(long_turn, 100, 1000, "final"))
    mai_sdk._on_recognized(_sdk_result("所以我刚才我们也讲", 1200, 500, "final"))
    assert mai_sdk.take_final(1) == (long_turn + "。", "")
    # 第二条短碎片应仍保持挂起，等它的后半句，而不是立刻就绪
    assert not mai_sdk.take_sentence_flag()
    mai_sdk._on_recognized(_sdk_result("就是说我们在这个点我相信看这种市场评论的", 1800, 1000, "final"))
    assert mai_sdk.take_sentence_flag()
    assert mai_sdk.take_final(2) == ("所以我刚才我们也讲就是说我们在这个点我相信看这种市场评论的。", "")


# ---------------------------------------------------------------- 偏移归零 / 交接 / 断流自愈

def test_mai_offset_reset_after_sdk_reconnect_keeps_delivering_turns(mai_sdk):
    """80 秒后 SDK 底层重连导致 offset 归零，后续草稿与定稿仍应归属当前段而非被吞。"""
    rewritten = []
    mai_sdk.bind_final_sink(lambda seg, src, dst: rewritten.append((seg, src)))
    mai_sdk.set_segment(1)
    mai_sdk._sent_ms = 84000.0
    mai_sdk._on_recognized(_sdk_result("你只要仍然会愤怒仍然会嫉妒仍然想要不属于你的东西不能说谎", 75680, 83008, "final", "r1"))
    assert mai_sdk.take_final(1)[0].endswith("。")

    mai_sdk.set_segment(2)
    mai_sdk._sent_ms = 89000.0
    # 模拟底层重连后 offset 从头计数（500ms 远小于 seg 2 起点 83008ms）
    mai_sdk._on_recognizing(_sdk_result("再来对方说我们在讲犯罪", 500, 1500, "partial", "r2"))
    assert mai_sdk._display_locked() == "再来对方说我们在讲犯罪"

    mai_sdk._on_recognized(_sdk_result("再来对方说我们在讲犯罪啊你们在讲p图在讲小说不你知道我们在讲什么吗", 500, 5500, "final", "r2"))
    assert rewritten == [], "归零后的新定稿不得误判给已关闭的 seg 1"
    assert mai_sdk.take_sentence_flag()
    got, _ = mai_sdk.take_final(2)
    assert got.startswith("再来对方说我们在讲犯罪")
    assert got.endswith("。")


def test_mai_handoff_ahead_of_zero_offset_draft_does_not_lock_out_segment(mai_sdk):
    """下一句无偏移草稿若先于上一段落句到达且 handoff 略大，交接后草稿不得被反锁停滞。"""
    mai_sdk.set_segment(1)
    mai_sdk._sent_ms = 84500.0
    mai_sdk._on_recognized(_sdk_result("你只要仍然会愤怒仍然会嫉妒仍然想要不属于你的东西不能说谎", 75680, 84800, "final", "r1"))
    # 下一句草稿在 take_final(1) 前就到了，合成起点 84500 < seg 1 end_ms 84800
    mai_sdk._on_recognizing(_sdk_result("再来", 0, 0, "partial", "r2"))
    assert mai_sdk.take_final(1)[0].endswith("。")

    mai_sdk.set_segment(2)
    assert mai_sdk._display_locked() == "再来"
    # 即使某帧 offset=0 但 duration>0，同 result_id 仍能正常更新，不得被判成旧段拒收
    mai_sdk._on_recognizing(_sdk_result("再来对方说我们在讲犯罪", 0, 1200, "partial", "r2"))
    assert mai_sdk._display_locked() == "再来对方说我们在讲犯罪"


def test_mai_watchdog_triggers_reconnect_on_sustained_speech_stall_not_silence(mai_sdk, monkeypatch):
    """静音不触发停流重建；持续有声超过 10 秒无进展才触发，且受冷却节流；有新字即重置。"""
    import numpy as np

    clock = [100.0]
    monkeypatch.setattr("echobridge.asr.azure_speech.time.perf_counter", lambda: clock[0])
    written = []
    mai_sdk._stream = SimpleNamespace(write=written.append, close=lambda: None)
    reconnects = []
    monkeypatch.setattr(mai_sdk, "_start_reconnect", lambda reason: (
        reconnects.append(reason),
        setattr(mai_sdk, "_reconnecting", False),
    ))

    # 1. 15 秒静音不触发重建
    silence = np.zeros(16000, dtype=np.float32)  # 1 秒
    for _ in range(15):
        clock[0] += 1.0
        mai_sdk.accept(silence)
    assert reconnects == []

    # 2. 有声 6 秒后收到新草稿 → 停滞计数清零，再有声 6 秒仍不触发
    voice = np.full(16000, 0.1, dtype=np.float32)  # 1 秒有效语音
    for _ in range(6):
        clock[0] += 1.0
        mai_sdk.accept(voice)
    mai_sdk._on_recognizing(_sdk_result("正在正常输出", 0, 0, "partial", "r1"))
    for _ in range(6):
        clock[0] += 1.0
        mai_sdk.accept(voice)
    assert reconnects == []

    # 3. 继续有声满 10 秒无任何新进展 → 触发一次看门狗重建
    for _ in range(4):
        clock[0] += 1.0
        mai_sdk.accept(voice)
    assert len(reconnects) == 1
    assert "无识别输出" in reconnects[0]

    # 4. 8 秒冷却期内即便再遇到 session_stopped 也不立即二次重建
    mai_sdk._on_session_stopped(SimpleNamespace())
    clock[0] += 2.0
    mai_sdk.accept(voice)
    assert len(reconnects) == 1
    clock[0] += 7.0
    mai_sdk.accept(voice)
    assert len(reconnects) == 2


def test_mai_reconnect_worker_replays_buffered_audio_and_aligns_offset(mai_sdk, monkeypatch):
    """后台重建时：旧连接关闭、旧回调隔离、期间音频按序补发、新流偏移连续、401 不重连。"""
    import numpy as np

    mai_sdk.az = AzureConfig(api_key="test-key")
    mai_sdk._model = "mai-transcribe-2-streaming"
    mai_sdk._sdk.CancellationReason = SimpleNamespace(Error="error")
    mai_sdk.on_error = lambda _m: None

    # 401 硬错不标记重连
    mai_sdk._on_canceled(SimpleNamespace(
        cancellation_details=SimpleNamespace(reason="error", code="AuthenticationFailure", error_details="401 Unauthorized")
    ))
    assert not mai_sdk._need_reconnect

    # 瞬态超时标记重连
    mai_sdk._on_canceled(SimpleNamespace(
        cancellation_details=SimpleNamespace(reason="error", code="ServiceTimeout", error_details="timeout")
    ))
    assert mai_sdk._need_reconnect

    closed_old = []
    old_stream = SimpleNamespace(write=lambda b: None, close=lambda: closed_old.append("stream"))
    old_rec = SimpleNamespace(stop_continuous_recognition=lambda: closed_old.append("rec"))
    mai_sdk._stream = old_stream
    mai_sdk._rec = old_rec
    mai_sdk.set_segment(1)
    mai_sdk._sent_ms = 85000.0
    mai_sdk._seg_marks[1] = 83000.0

    replayed = []
    new_stream = SimpleNamespace(write=replayed.append, close=lambda: None)
    new_rec = SimpleNamespace(stop_continuous_recognition=lambda: None)
    opened_gens = []

    def fake_open(*, gen=None):
        opened_gens.append(gen)
        # 模拟重建期间主循环又推入 0.5 秒音频进缓冲
        chunk = np.full(8000, 0.1, dtype=np.float32)
        mai_sdk.accept(chunk)
        return new_stream, new_rec

    monkeypatch.setattr(mai_sdk, "_open_recognizer", fake_open)
    mai_sdk._reconnecting = True
    mai_sdk._need_reconnect = False
    mai_sdk._reconnect_worker("会话中断")

    assert closed_old == ["rec", "stream"]
    assert opened_gens == [1]
    assert mai_sdk._stream is new_stream
    assert mai_sdk._rec is new_rec
    assert not mai_sdk._reconnecting
    # 重建期间推入的 0.5s (16000 bytes) 音频被补发，基点对齐到 sent_ms - 500ms = 85000ms
    assert sum(len(b) for b in replayed) == 16000
    assert mai_sdk._offset_base == pytest.approx(85000.0)
    # 新连接上 offset=200..2200 换算为 85200..87200，正常归属当前 seg 1
    mai_sdk._on_recognized(_sdk_result("重连之后恢复正常识别输出的一句完整中文内容", 200, 2200, "final", "r_new"))
    assert mai_sdk.take_sentence_flag()
    assert mai_sdk.take_final(1) == ("重连之后恢复正常识别输出的一句完整中文内容。", "")
