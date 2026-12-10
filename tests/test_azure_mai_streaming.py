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


def test_mai_reconnect_worker_replays_buffered_audio_and_aligns_offset(mai_sdk, monkeypatch, capsys):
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

    mai_sdk._zh_reading_group = True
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
    with mai_sdk._lock:
        mai_sdk._flush_held_locked(force=True)
    assert mai_sdk.take_sentence_flag()
    assert mai_sdk.take_final(1) == ("重连之后恢复正常识别输出的一句完整中文内容。", "")
    diagnostic = capsys.readouterr().out
    assert "trigger_audio_ms=" in diagnostic and "last_confirmed_end_ms=" in diagnostic
    assert "coverage_end_ms=85500" in diagnostic and "buffer_dropped_ms=0" in diagnostic
    assert "recovered=final" in diagnostic


# ---------------------------------------------------------------- 阅读优先：长连说软切 / 自适应聚合 / 抗闪回

def test_mai_zh_long_unpunctuated_speech_soft_cuts_without_duplication_or_late_overwrite(mai_sdk):
    """复现 zh-jiebian 00:52 134 字无标点长连说：软切为 3 段，且最终 recognized 绝不覆写已关闭旧段。"""
    mai_sdk._zh_reading_group = True
    rewritten = []
    mai_sdk.bind_final_sink(lambda seg, src, dst: rewritten.append((seg, src)))
    mai_sdk.set_segment(1)
    mai_sdk._sent_ms = 40000.0
    mai_sdk._seg_marks[1] = 40000.0

    full_134 = (
        "那可是没有办法人要达成欲望，发泄仇恨，消弭嫉妒不能巧取那就豪夺"
        "我当然很难想象说哎呀都不能说谎了人还能怎么犯罪"
        "我们之所以不能想象是因为我们一直生活在一个有谎言的世界里"
        "所以更新的更不一样的犯罪形式我们现在本来就想象不出来"
        "可是我对人类非常有信心我认为罪恶永远会自行找到出路"
    )

    finals = []
    seg_id = 1
    for end in range(18, len(full_134) + 1, 10):
        mai_sdk._sent_ms += 1800.0
        mai_sdk._on_recognizing(_sdk_result(full_134[:end], 40000, result_id="r12"))
        while mai_sdk.take_sentence_flag():
            got = mai_sdk.take_final(seg_id)
            assert got is not None
            finals.append((seg_id, got[0]))
            seg_id += 1
            mai_sdk.set_segment(seg_id)
            mai_sdk.reset()

    # 最终 SDK recognized 带着整段起始 offset=40000ms（早于当前 seg_id），且含 1 处同音字修订（消弭→消灭）。
    revised_full = full_134.replace("消弭", "消灭")
    mai_sdk._sent_ms += 1500.0
    mai_sdk._on_recognized(_sdk_result(revised_full, 40000, 68000, "final", "r12"))
    while mai_sdk.take_sentence_flag():
        got = mai_sdk.take_final(seg_id)
        assert got is not None
        finals.append((seg_id, got[0]))
        seg_id += 1
        mai_sdk.set_segment(seg_id)

    assert rewritten == [], f"最终 recognized 不得把已软切的前置段覆写成整段：{rewritten}"
    assert 3 <= len(finals) <= 4, finals
    for _sid, text in finals:
        assert 20 <= len(text) <= 66, f"单段字数应落在舒适阅读区间：{len(text)} -> {text}"
        assert text.endswith("。")
    merged = "".join(t.rstrip("。") for _sid, t in finals)
    assert "罪恶永远会自行找到出路" in merged
    assert merged.count("我当然很难想象") == 1
    assert merged.count("我们之所以不能想象") == 1


def test_mai_zh_reading_group_adapts_by_length_and_sentence_count(monkeypatch):
    """阅读优先聚合：短句聚 3–5 句（含带句号的「巧取难。」）、中句 2–3 句、长句 1–2 句，且不中途抽行。"""
    def fake_sdk(self, az, on_error=None, *, model=""):
        self._sdk = SimpleNamespace(ResultReason=SimpleNamespace(RecognizedSpeech="final"))
        self._lock = threading.Lock()
        self._sent_ms = 0.0
        self._seg_marks = {}
        self._closed_segs = set()
        self._partial = ""
        self._sink = None

    monkeypatch.setattr(AzureSpeechAsr, "__init__", fake_sdk)
    clock = [1000.0]
    monkeypatch.setattr("echobridge.asr.azure_speech.time.perf_counter", lambda: clock[0])

    asr = AzureMaiSdkAsr(AzureConfig(language="zh"), zh_reading_group=True)
    asr.set_segment(1)

    # 1. 短句（含自带句号的 4 字「巧取难。」）先聚合不单独切出
    asr._on_recognized(_sdk_result("的确，我承认，在不能说谎了之后。", 100, 1500, "final", "s1"))
    assert not asr.take_sentence_flag()
    asr._on_recognized(_sdk_result("巧取难。", 1600, 2200, "final", "s2"))
    assert not asr.take_sentence_flag()
    # 下一句正在说（有活跃 partial）时，即便超过 1.6s 也不中途抽走 _held
    clock[0] += 2.0
    asr._on_recognizing(_sdk_result("那可是没有办法", 2300, result_id="s3"))
    assert not asr.take_sentence_flag()
    # 第 3 句到达使累计超过 38 字 → 立刻封段
    asr._on_recognized(_sdk_result("那可是没有办法，不能巧取那就豪夺。", 2300, 4200, "final", "s3"))
    assert asr.take_sentence_flag()
    got, _ = asr.take_final(1)
    assert got == "的确，我承认，在不能说谎了之后。巧取难。那可是没有办法，不能巧取那就豪夺。"

    # 2. 极短句最多攒 5 句即封段（即使不足 38 字）
    asr.set_segment(2)
    for idx, short in enumerate(("好的。", "明白。", "没错。", "同意。", "继续。"), start=1):
        clock[0] += 0.3
        asr._on_recognized(_sdk_result(short, 5000 + idx * 400, 5200 + idx * 400, "final", f"k{idx}"))
        if idx < 5:
            assert not asr.take_sentence_flag()
    assert asr.take_sentence_flag()
    got2, _ = asr.take_final(2)
    assert got2 == "好的。明白。没错。同意。继续。"

    # 3. 真正停顿 >1.6s（无活跃 partial）自动兜底封段
    asr.set_segment(3)
    clock[0] += 0.2
    asr._on_recognized(_sdk_result("没有谎言，恐怕就会没有犯罪。", 8000, 9500, "final", "p1"))
    assert not asr.take_sentence_flag()
    clock[0] += 1.7
    assert asr.take_sentence_flag()
    assert asr.take_final(3) == ("没有谎言，恐怕就会没有犯罪。", "")

    # 4. 英文始终不参与中文聚合
    asr.set_segment(4)
    asr._on_recognized(_sdk_result("Yes.", 10000, 10500, "final", "e1"))
    assert asr.take_sentence_flag()
    assert asr.take_final(4) == ("Yes.", "")


def test_build_mai_sdk_enables_reading_group_only_for_zh_interp(monkeypatch):
    from echobridge.asr.azure_speech import build_mai_sdk

    seen = []

    def fake_init(self, az, on_error=None, *, zh_reading_group=False):
        seen.append((az.language, zh_reading_group))

    monkeypatch.setattr(AzureMaiSdkAsr, "__init__", fake_init)

    cfg = AppConfig()
    cfg.azure_mai.api_key = "k"
    cfg.azure_mai.sdk_region = "eastus2"
    cfg.mode = "interp"
    cfg.azure.language = cfg.mt.source_lang = "zh"
    cfg.mt.target_lang = "en"
    build_mai_sdk(cfg)

    cfg.azure.language = cfg.mt.source_lang = "en"
    cfg.mt.target_lang = "zh"
    build_mai_sdk(cfg)

    cfg.mode = "asr"
    cfg.azure.language = cfg.mt.source_lang = "zh"
    build_mai_sdk(cfg)

    assert seen == [("zh", True), ("en", False), ("zh", False)]


def test_mai_zh_reading_first_engine_throttles_drafts_and_uses_atomic_mt():
    """MAI 中文阅读优先：首译 0.55s/7字快速跟上，续译 0.95s/8字稳步更新。"""
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "azure_mai_sdk"
    cfg.mt.provider = "deepseek"
    cfg.azure.language = cfg.mt.source_lang = "zh"
    cfg.mt.target_lang = "en"
    eng = Engine(cfg, lambda _ev: None)
    eng._asr = SimpleNamespace(uses_server_turns=True)
    eng._provisional_on = True
    queued = []
    eng._enqueue_draft = lambda row_id, text, seg_id: (queued.append((row_id, text)), True)[1]

    seg = _Segment(id=1, t_onset=10.0, t_last_audio=10.4, text="没有谎言恐")
    # 5 字（稳定前缀 3 字）且仅 0.4s：拦住过短首译
    eng._maybe_provisional(seg, 10.4)
    assert queued == []

    # 长到 10 字（稳定前缀 8 字 >= 7）且满 0.6s → 立即发出首版草稿，不再等到整段结束
    seg.text = "没有谎言恐怕就会没罪"
    eng._maybe_provisional(seg, 10.65)
    assert len(queued) == 1

    # 0.5s 后只长了 4 字 → 拦住不频繁重译
    seg.text += "可是请大"
    eng._maybe_provisional(seg, 11.15)
    assert len(queued) == 1

    # 间隔满 1.0s 且增长 >=8 字 → 稳步刷新第 2 版
    seg.text += "家了解一件事谎言是"
    eng._maybe_provisional(seg, 11.7)
    assert len(queued) == 2


def test_overlay_draft_color_matches_final_and_curtain_defaults():
    """悬浮字幕未定稿与终译统一字体颜色，幕帘默认柔和 720ms，首译两句草稿可立即流式上屏。"""
    from PySide6.QtWidgets import QApplication
    from echobridge.events import Event
    from echobridge.ui import theme
    from echobridge.ui.overlay import Overlay
    from echobridge.ui.panel import ControlPanel

    assert theme.OVERLAY_DRAFT == theme.OVERLAY_DST == "#ffffff"
    assert AppConfig().ui.motion == "soft"
    assert AppConfig().ui.motion_ms == 720

    qapp = QApplication.instance() or QApplication([])
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "azure_mai_sdk"
    cfg.mt.provider = "deepseek"
    cfg.azure.language = cfg.mt.source_lang = "zh"
    cfg.mt.target_lang = "en"

    panel = ControlPanel(cfg)
    panel.resize(780, 600)
    panel.show()
    overlay = Overlay(cfg)
    overlay.resize(980, 240)
    overlay.history = 1
    overlay.show()
    qapp.processEvents()
    try:
        # 1. MAI 中文两句草稿首译流式预览（空行时）立即上屏，不被单句限制拦截
        two_sent = "的确，我承认。巧取难。"
        ev_p = Event("partial", 1, two_sent, meta={"seg": 1, "vid": 1})
        ev_s = Event("draft_translation", 1, "Indeed, I admit.",
                     meta={"rev": 0, "cover_rev": 0, "attach_rev": 0, "seq": 1,
                           "cover_text": two_sent, "stream_preview": 1})
        for ev in (ev_p, ev_s):
            panel.apply_event(ev)
            overlay.apply_event(ev)
        panel._flush_dirty()
        overlay._flush_dirty()
        overlay._flush_layout()
        qapp.processEvents()
        assert overlay._blocks[1][0].caption[2] == "Indeed, I admit."
        assert "Indeed, I admit." in panel._blocks[1][0].dst.text()

        # 2. 新行进入触发柔和幕帘（720ms），且不在视口上下缘叠加黑框遮罩
        overlay.apply_event(Event("final", 2, "第二段完整中文测试内容。", meta={"rev": 1, "vid": 1}))
        overlay._flush_dirty()
        overlay._flush_layout()
        qapp.processEvents()
        assert overlay._wipe_busy
        assert overlay._wipe_anim.duration() == 720
        assert not hasattr(overlay, "_curtain_fade")
        animation = overlay._wipe_anim
        outgoing = [row.dst.text() for row in overlay._wipe_clones]
        target = "This is the next complete translation for the second row. " * 3
        overlay.apply_event(Event("translation", 2, target.strip(),
                                  meta=dict(seg=2, rev=1, seq=2, cover_text="第二段完整中文测试内容。")))
        entering = overlay._blocks[2][0]
        assert overlay._wipe_anim is animation
        assert [row.dst.text() for row in overlay._wipe_clones] == outgoing
        assert entering.dst.objectName() == "dstDraft"
        assert entering.dst.text() and target.startswith(entering.dst.text())
        overlay._complete_wipe()
        assert not overlay._wipe_busy
        assert entering.dst.objectName() == "dst"
        assert " ".join(entering.dst.text().split()) == target.strip()
    finally:
        panel.close()
        overlay.close()


def test_mai_zh_dual_views_never_flashback_on_punct_jitter_or_homophone_fix():
    """MAI 中译英双视图抗闪回：标点抖动不拆/缩块、句数不齐零兜底块、同音字改写零闪白成 `…`。"""
    from PySide6.QtWidgets import QApplication
    from echobridge.events import Event
    from echobridge.ui.overlay import Overlay
    from echobridge.ui.panel import ControlPanel

    qapp = QApplication.instance() or QApplication([])

    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "azure_mai_sdk"
    cfg.mt.provider = "deepseek"
    cfg.azure.language = cfg.mt.source_lang = "zh"
    cfg.mt.target_lang = "en"
    cfg.ui.motion = "off"

    panel = ControlPanel(cfg)
    panel.resize(780, 600)
    panel.show()
    overlay = Overlay(cfg)
    overlay.resize(980, 240)
    overlay.show()
    qapp.processEvents()

    def feed(ev: Event):
        panel.apply_event(ev)
        overlay.apply_event(ev)
        panel._flush_dirty()
        overlay._flush_dirty()
        overlay._flush_layout()
        qapp.processEvents()

    try:
        # 1. MAI 中间草稿带 2 个句号 → 两个视图都必须保持 1 块，绝不拆成 2 块
        s1 = "谎言是犯罪的手段。谎言不是犯罪的动机。"
        feed(Event("partial", 1, s1, meta={"seg": 1, "vid": 1}))
        feed(Event("draft_translation", 1, "Lies are the means of crime, not the motive.",
                   meta={"rev": 0, "cover_rev": 0, "attach_rev": 0, "seq": 1, "cover_text": s1}))
        assert len(overlay._blocks[1]) == 1
        assert len(panel._blocks[1]) == 1
        assert overlay._blocks[1][0].caption[2] == "Lies are the means of crime, not the motive."

        # 2. MAI 下一帧把中间句号吞掉（标点抖动）→ 块数仍为 1，译文稳定不闪回、不出现兜底块
        s2 = "谎言是犯罪的手段谎言不是犯罪的动机一个没有谎言的世界"
        feed(Event("partial", 1, s2, meta={"seg": 1, "vid": 2}))
        assert len(overlay._blocks[1]) == 1
        assert len(panel._blocks[1]) == 1
        assert overlay._blocks[1][0].caption[2] != "…"
        assert panel._blocks[1][0].dst.text().strip() != ""

        # 3. 定稿出现同音字改写（不是严格前缀）→ DraftHandoff 保留旧译文不闪成 `…`
        s3 = "慌言是犯罪的手段，谎言不是犯罪的动机。一个没有谎言的世界里，人跟人会不会有差距？"
        feed(Event("final", 1, s3, meta={"seg": 1, "rev": 1, "vid": 3, "closed": True}))
        assert len(overlay._blocks[1]) == 1
        assert overlay._blocks[1][0].caption[2] != "…"
        assert panel._blocks[1][0].dst.text().strip() != ""

        # 4. 终译（中英句数不对等：2 句中文译成 3 句英文）到达 → 原子替换，零无原文兜底块
        final_en = "Lies are the means of crime. They are not the motive. Would gaps remain?"
        feed(Event("translation", 1, final_en,
                   meta={"rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 2, "cover_text": s3}))
        assert len(overlay._blocks[1]) == 1
        assert len(panel._blocks[1]) == 1
        assert overlay._blocks[1][0].caption[2] == final_en
        assert "Would gaps remain?" in " ".join(panel._blocks[1][0].dst.text().split())
        assert all(row.caption[0] for row in overlay._flat)
    finally:
        panel.close()
        overlay.close()

def test_mai_prioritizes_accepted_finals_and_keeps_latest_visible_draft():
    from echobridge.events import Event

    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "azure_mai_sdk"
    cfg.mt.source_lang, cfg.mt.target_lang, cfg.mt.provider = "zh", "en", "deepseek"
    eng = Engine(cfg, lambda _ev: None)
    eng._mt = SimpleNamespace(name="probe")
    eng._emit(Event("partial", 1, "第一行"))
    assert eng._enqueue_draft(1, "第一行")
    eng._emit(Event("partial", 2, "第二行"))
    assert not eng._enqueue_draft(1, "旧的第一行")
    assert eng._enqueue_draft(2, "第二行")
    assert eng._enqueue_draft(2, "第二行更新")
    eng._enqueue_mt(1, "第一行定稿", rev=1)
    assert eng._take_mt(0)[:3] == (1, "第一行定稿", False)
    assert eng._take_mt(0)[:3] == (2, "第二行更新", True)
    assert eng._take_mt(0) is None
    assert eng._publish_translation_ex(1, "stale", draft=True)[0] is False


@pytest.mark.parametrize("provider,src,dst", [
    ("azure_mai_sdk", "en", "zh"), ("google", "zh", "en"),
    ("gemini_transcribe", "zh", "en"), ("volc", "zh", "en"),
])
def test_other_routes_keep_existing_mt_fifo(provider, src, dst):
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = provider
    cfg.mt.source_lang, cfg.mt.target_lang, cfg.mt.provider = src, dst, "deepseek"
    eng = Engine(cfg, lambda _ev: None)
    assert eng._enqueue_draft(1, "first")
    assert eng._enqueue_draft(2, "second")
    assert eng._take_mt(0)[:3] == (1, "first", True)


def test_mai_english_with_embedded_chinese_never_soft_cuts(mai_sdk):
    text = "Our example includes 中文 in an otherwise long English sentence. " * 3
    mai_sdk.set_segment(1)
    mai_sdk._on_recognizing(_sdk_result(text, 1000, result_id="en"))
    assert not mai_sdk.take_sentence_flag()
    assert mai_sdk._partial == text.strip()


def test_mai_weak_cut_preserves_chinese_words_and_parallel_clauses():
    from echobridge.asr.azure_speech import _pick_mai_zh_soft_cut

    prefix = "它好歹得是个漂亮的世界我们生活在今天你们现在坐在这个场上全世界每一刻都有偷窃性骚扰都有人在殴打"
    text = prefix + "老婆在这个霸凌同学没有人能够消除它的"
    cut = _pick_mai_zh_soft_cut(text, pause_marks=[len(prefix) + 1])
    assert 28 <= cut < len(text) and cut != len(prefix) + 1
    prefix = "我当然很难想象说哎呀都不能说谎了人还能怎么犯罪我们之所以不能想象"
    text = prefix + "是因为我们一直生活在一个有谎言的世界里所以更新的犯罪形式"
    assert _pick_mai_zh_soft_cut(text[:51]) == len(prefix)
    prefix = "可是我对人类非常有信心我认为罪恶永远会自行找到出路"
    text = prefix + "你只要仍然会愤怒，仍然会嫉妒，仍然想要不属于你的东西，不能说谎"
    assert _pick_mai_zh_soft_cut(text) == len(prefix)


def test_mai_deepseek_blocked_draft_does_not_hold_final_or_next_row(tmp_path):
    import json
    from echobridge.events import Event
    from echobridge.metrics import MtAudit
    from echobridge.usage import UsageTracker

    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider, cfg.mt.provider = "azure_mai_sdk", "deepseek"
    cfg.mt.source_lang, cfg.mt.target_lang = "zh", "en"
    entered, release, published = threading.Event(), threading.Event(), threading.Event()
    events, calls = [], []

    def translate(text, context):
        calls.append(text)
        if text == "第一行":
            entered.set()
            assert release.wait(5)
        return f"translated {text}"

    def receive(ev):
        events.append(ev)
        if ev.kind == "translation":
            published.set()

    eng = Engine(cfg, receive)
    eng._mt = SimpleNamespace(name="deepseek", translate=translate)
    eng._translate = True
    eng._mai_draft_enabled = True
    eng._usage = UsageTracker(path=tmp_path / "usage.json")
    audit = eng._mt_audit = MtAudit(tmp_path, "deepseek", 1)
    worker = threading.Thread(target=eng._mt_loop, daemon=True)
    worker.start()
    try:
        eng._emit(Event("partial", 1, "第一行"))
        assert eng._enqueue_draft(1, "第一行")
        assert entered.wait(2)
        eng._book.get(1).apply_source("第一行定稿")
        eng._enqueue_mt(1, "第一行定稿", rev=1)
        assert published.wait(2)
        assert eng.pending["inflight"] >= 1
        eng._emit(Event("partial", 2, "第二行更新"))
        assert eng._enqueue_draft(2, "第二行")
        assert eng._enqueue_draft(2, "第二行更新")
        assert eng.pending["queued"] == 1
        assert not eng._enqueue_draft(1, "第一行旧稿")
        release.set()
        import time
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and not any(e.kind == "draft_translation" for e in events):
            time.sleep(.01)
        assert calls == ["第一行", "第一行定稿", "第二行更新"]
        assert not any(e.kind == "draft_translation" and e.seg_id == 1 for e in events)
    finally:
        release.set()
        eng._stop.set()
        eng._mt_exit_ok.set()
        worker.join(4)
    assert not worker.is_alive()
    assert eng.pending["inflight"] == eng.pending["queued"] == 0
    audit.flush()
    records = [json.loads(s) for s in audit.path.read_text(encoding="utf-8").splitlines()]
    assert [(r["row"], r["rev"]) for r in records if r["kind"] == "mt_publish"] == [(1, 1)]
    assert not any(r["kind"] == "mt_fail" for r in records)
    assert not any("第一行" in str(r) for r in records)



def test_mai_soft_cut_next_native_turn_cannot_rewrite_earlier_row(mai_sdk):
    """复现先收到下一话轮草稿、随后 SDK 句尾落在本地软切 mark 之前。"""
    mai_sdk._zh_reading_group = True
    rewrites = []
    mai_sdk.bind_final_sink(lambda seg, src, dst: rewrites.append((seg, src)))
    mai_sdk.set_segment(24)
    mai_sdk._sent_ms = 12000
    prefix = "它好歹得是个漂亮的世界我们生活在今天你们现在坐在这个场上全世界每一刻都有偷窃性骚扰都有"
    tail = "人在殴打老婆在这个霸凌同学"
    next_turn = "没有人能够消除它的我不认为有了没有了谎言这些东西都会消失。"
    # 软切位置只代表已提交的文本。12000ms 是当时已送达 SDK 的音频量。
    mai_sdk._turns.append((1000, 12000, prefix))
    mai_sdk._soft_cut_rid = "first"
    mai_sdk._soft_cut_prefix = prefix
    mai_sdk._soft_cut_handoff_ms = 12000
    first = mai_sdk.take_final(24)[0]
    assert first.rstrip("。") == prefix
    mai_sdk.set_segment(25)
    mai_sdk._on_recognizing(_sdk_result(next_turn[:8], 0, result_id="next"))
    mai_sdk._on_recognized(_sdk_result(prefix + tail, 1000, 11000, "final", "first"))
    mai_sdk._on_recognized(_sdk_result(next_turn, 11100, 15000, "final", "next"))
    assert not rewrites
    combined = mai_sdk.take_final(25)[0]
    assert combined.startswith(tail)
    assert next_turn in combined
    assert prefix not in combined

    # Exercise the same two row IDs through the UI event contract. Use distinct
    # local translations so a stale reply or a swapped destination is observable.
    from PySide6.QtWidgets import QApplication
    from echobridge.events import Event
    from echobridge.ui.overlay import Overlay
    from echobridge.ui.panel import ControlPanel

    app = QApplication.instance() or QApplication([])
    cfg = AppConfig()
    cfg.mode, cfg.asr.provider, cfg.mt.provider = "interp", "azure_mai_sdk", "deepseek"
    cfg.azure.language = cfg.mt.source_lang = "zh"
    cfg.mt.target_lang, cfg.ui.motion = "en", "off"
    panel, overlay = ControlPanel(cfg), Overlay(cfg)
    translations = {24: "The world we live in today.", 25: "Violence and bullying persist."}
    try:
        for view in (panel, overlay):
            view.resize(1200, 600)
            view.show()
            for row_id, source in ((24, first), (25, combined)):
                view.apply_event(Event("final", row_id, source, meta=dict(seg=row_id, rev=1, vid=2)))
                view.apply_event(Event("translation", row_id, translations[row_id],
                                       meta=dict(seg=row_id, src_rev=1, seq=2, cover_text=source)))
            view.apply_event(Event("partial", 24, next_turn, meta=dict(seg=24, rev=0, vid=1)))
            view.apply_event(Event("draft_translation", 24, "Obsolete reply",
                                   meta=dict(seg=24, src_rev=0, seq=1, cover_text=next_turn)))
            view._flush_dirty()
        overlay._flush_layout()
        app.processEvents()
        for view in (panel, overlay):
            for row_id, source in ((24, first), (25, combined)):
                item, = view._blocks[row_id]
                assert item.src.text().replace("\n", "") == source
                assert " ".join(item.dst.text().split()) == translations[row_id]
                assert not item.dst.visibleRegion().isEmpty()
    finally:
        panel.close()
        overlay.close()
