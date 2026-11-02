"""Qwen3.8-LiveTranslate 适配器的离线测试：只喂事件，不联网。

这一层的难点全在「事件怎么落到段上」，所以测试围绕三件事：
  1. 服务端句按 `audio_start_ms` 归到本地段（两套断句并存）
  2. 原文/译文是两条独立流，靠 item_id + previous_item_id 配对
  3. 落句取过之后再来全量结果，要走 sink 原地改写而不是丢
"""

from __future__ import annotations

import base64
import json

import numpy as np
import pytest

from echobridge.asr.qwen_livetranslate import QwenTranslateAsr
from echobridge.config import DashScopeConfig

MODEL = "qwen3.8-livetranslate-flash-realtime"


@pytest.fixture
def asr(monkeypatch) -> QwenTranslateAsr:
    # 不建真连接：accept() 里未就绪会踢一次建连，这里直接掐掉
    monkeypatch.setattr(QwenTranslateAsr, "_kick_connect", lambda self: None)
    return QwenTranslateAsr(DashScopeConfig(api_key="sk-test"), source="zh", target="en")


def feed(a: QwenTranslateAsr, ms: float) -> str:
    """喂 ms 毫秒静音，返回 accept() 给出的「本段到目前为止的完整文本」。"""
    n = max(1, int(16000 * ms / 1000))
    return a.accept(np.zeros(n, dtype=np.float32))


def started(a: QwenTranslateAsr, item_id: str, at_ms: float) -> None:
    a._on_event(
        {"type": "input_audio_buffer.speech_started", "item_id": item_id, "audio_start_ms": at_ms}
    )


def src_delta(a: QwenTranslateAsr, item_id: str, text: str) -> None:
    a._on_event(
        {
            "type": "conversation.item.input_audio_transcription.delta",
            "item_id": item_id,
            "delta": text,
        }
    )


def dst_delta(a: QwenTranslateAsr, item_id: str, text: str) -> None:
    a._on_event({"type": "response.text.delta", "item_id": item_id, "delta": text})


# ------------------------------------------------------------------ 会话配置
def test_session_is_text_only(asr: QwenTranslateAsr) -> None:
    s = asr.session_payload()["session"]
    assert s["output_modalities"] == ["text"]      # 没有播报链路，不要音频
    assert s["translation"]["language"] == "en"


def test_session_uses_server_side_segmentation(asr: QwenTranslateAsr) -> None:
    """3.8 不收客户端 commit，所以不能发 turn_detection: null（那是 3.5 的 manual）。"""
    s = asr.session_payload()["session"]
    assert "turn_detection" not in s
    assert s["audio"]["input"]["turn_detection"]["type"] == "server_vad"


def test_speaker_detection_is_switchable(asr: QwenTranslateAsr) -> None:
    """说话人分离是可选项：它只在换人时断句，独白会攒成一大段。"""
    asr.cfg.turn_detection = "speaker_detection"
    td = asr.session_payload()["session"]["audio"]["input"]["turn_detection"]
    assert td["type"] == "speaker_detection"


def test_voice_is_always_sent(asr: QwenTranslateAsr) -> None:
    """服务端默认音色是 Chelsie，模型不认它——不显式覆盖就每次 400。"""
    assert asr.session_payload()["session"]["voice"] == "Tina"
    asr.cfg.voice = "Serena"
    assert asr.session_payload()["session"]["voice"] == "Serena"


def test_session_vad_carries_silence(asr: QwenTranslateAsr) -> None:
    asr.cfg.turn_detection = "server_vad"
    asr.cfg.silence_ms = 800
    td = asr.session_payload()["session"]["audio"]["input"]["turn_detection"]
    assert td["type"] == "server_vad"
    assert td["silence_duration_ms"] == 800


def test_glossary_goes_into_corpus(asr: QwenTranslateAsr) -> None:
    asr._phrases = {"隐患": "hazard"}
    assert asr.session_payload()["session"]["translation"]["corpus"]["phrases"] == {
        "隐患": "hazard"
    }


# ------------------------------------------------------------------ 端点
def test_url_uses_workspace_domain() -> None:
    a = QwenTranslateAsr(
        DashScopeConfig(api_key="k", workspace_id="ws123", region="singapore")
    )
    assert a.url() == (
        "wss://ws123.ap-southeast-1.maas.aliyuncs.com/api-ws/v1/realtime?model=" + MODEL
    )


def test_url_falls_back_to_plain_domain() -> None:
    a = QwenTranslateAsr(DashScopeConfig(api_key="k", region="beijing"))
    assert a.url() == "wss://dashscope.aliyuncs.com/api-ws/v1/realtime?model=" + MODEL


def test_missing_key_raises() -> None:
    with pytest.raises(RuntimeError, match="API Key"):
        QwenTranslateAsr(DashScopeConfig())


# ------------------------------------------------------------------ 归属
def test_speech_is_owned_by_local_segment(asr: QwenTranslateAsr) -> None:
    asr.set_segment(1)
    feed(asr, 1000)
    started(asr, "i1", 100)

    asr.set_segment(2)
    feed(asr, 1000)
    started(asr, "i2", 1200)

    assert asr._items["i1"].seg == 1
    assert asr._items["i2"].seg == 2


def test_one_local_segment_can_hold_two_server_sentences(asr: QwenTranslateAsr) -> None:
    """本地段比服务端句长：一个段里包两句，落句时两句一起交。"""
    asr.set_segment(1)
    started(asr, "i1", 100)
    src_delta(asr, "i1", "第一句。")
    feed(asr, 600)
    started(asr, "i2", 700)
    src_delta(asr, "i2", "第二句。")
    feed(asr, 600)

    src, _ = asr.take_final(1)
    assert src == "第一句。第二句。"


def test_segment_marks_reset_on_reconnect(asr: QwenTranslateAsr) -> None:
    """重连后服务端时间轴从 0 重算，旧标记必须清掉，否则全归到第一段。"""
    asr.set_segment(1)
    feed(asr, 500)
    with asr._lock:
        asr._conn_base_ms = asr._sent_ms
        asr._seg_marks = {}
    asr.set_segment(2)
    started(asr, "i9", 50)
    assert asr._items["i9"].seg == 2


# ------------------------------------------------------------------ 两条流
def test_source_deltas_accumulate(asr: QwenTranslateAsr) -> None:
    asr.set_segment(1)
    started(asr, "i1", 0)
    src_delta(asr, "i1", "大家")
    src_delta(asr, "i1", "好")
    assert feed(asr, 20) == "大家好"


def test_completed_overrides_accumulated(asr: QwenTranslateAsr) -> None:
    """completed 给的是全量，要覆盖 delta 拼出来的版本（带标点）。"""
    asr.set_segment(1)
    started(asr, "i1", 0)
    src_delta(asr, "i1", "大家好")
    asr._on_event(
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "i1",
            "transcript": "大家好。",
        }
    )
    src, _ = asr.take_final(1)
    assert src == "大家好。"


def test_translation_joins_through_previous_item(asr: QwenTranslateAsr) -> None:
    asr.set_segment(1)
    started(asr, "i1", 0)
    src_delta(asr, "i1", "大家好")
    # 译文的 item 是 assistant，靠 previous_item_id 找回原文那一句
    asr._on_event(
        {
            "type": "conversation.item.created",
            "item": {"id": "a1", "role": "assistant", "previous_item_id": "i1"},
        }
    )
    dst_delta(asr, "a1", "Hello ")
    dst_delta(asr, "a1", "everyone")
    src, dst = asr.take_final(1)
    assert src == "大家好"
    assert dst == "Hello everyone"


def test_translation_before_source_still_pairs(asr: QwenTranslateAsr) -> None:
    """实测译文会在 speech_stopped 之前就开始吐：不能假设先有原文 final。"""
    asr.set_segment(1)
    started(asr, "i1", 0)
    asr._on_event(
        {
            "type": "conversation.item.created",
            "item": {"id": "a1", "role": "assistant", "previous_item_id": "i1"},
        }
    )
    dst_delta(asr, "a1", "Hello")
    src_delta(asr, "i1", "你好")
    assert asr.take_final(1) == ("你好", "Hello")


def test_response_done_fills_full_text(asr: QwenTranslateAsr) -> None:
    asr.set_segment(1)
    started(asr, "i1", 0)
    src_delta(asr, "i1", "你好")
    asr._on_event(
        {
            "type": "conversation.item.created",
            "item": {"id": "a1", "role": "assistant", "previous_item_id": "i1"},
        }
    )
    asr._on_event(
        {
            "type": "response.done",
            "response": {
                "id": "resp_1",
                "output": [
                    {"id": "a1", "content": [{"type": "text", "text": "Hello there."}]}
                ],
            },
        }
    )
    assert asr.take_final(1) == ("你好", "Hello there.")


# ------------------------------------------------------------------ 迟到改写
def test_late_source_rewrites_claimed_segment(asr: QwenTranslateAsr) -> None:
    calls: list[tuple[int, str, str]] = []
    asr.bind_final_sink(lambda seg, src, dst: calls.append((seg, src, dst)))

    asr.set_segment(1)
    started(asr, "i1", 0)
    src_delta(asr, "i1", "大家好")
    asr.take_final(1)          # 已上屏

    asr._on_event(
        {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "i1",
            "transcript": "大家好。",
        }
    )
    assert calls[-1][0] == 1
    assert calls[-1][1] == "大家好。"


def test_late_translation_rewrites_claimed_segment(asr: QwenTranslateAsr) -> None:
    calls: list[tuple[int, str, str]] = []
    asr.bind_final_sink(lambda seg, src, dst: calls.append((seg, src, dst)))

    asr.set_segment(1)
    started(asr, "i1", 0)
    src_delta(asr, "i1", "你好")
    asr._on_event(
        {
            "type": "conversation.item.created",
            "item": {"id": "a1", "role": "assistant", "previous_item_id": "i1"},
        }
    )
    dst_delta(asr, "a1", "Hel")
    asr.take_final(1)

    asr._on_event(
        {
            "type": "response.done",
            "response": {"output": [{"id": "a1", "content": [{"text": "Hello."}]}]},
        }
    )
    assert calls and calls[-1][2] == "Hello."


# ------------------------------------------------------------------ 其它契约
def test_take_final_is_non_blocking_when_empty(asr: QwenTranslateAsr) -> None:
    asr.set_segment(1)
    assert asr.take_final(1) is None


def test_error_event_reports(asr: QwenTranslateAsr) -> None:
    seen: list[str] = []
    asr.on_error = seen.append
    asr._on_event(
        {
            "type": "error",
            "error": {"code": "invalid_value", "message": "bad modalities", "param": "session.modalities"},
        }
    )
    assert "bad modalities" in seen[-1]


def test_server_finished_sets_event(asr: QwenTranslateAsr) -> None:
    asr._on_event({"type": "session.finished"})
    assert asr._finish_evt.is_set()


# ------------------------------------------------------------------ 上行
class _FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    def send(self, data: str) -> None:
        self.sent.append(json.loads(data))

    def ping(self) -> None:
        pass

    def close(self) -> None:
        pass


def attach(asr: QwenTranslateAsr, ws: _FakeWS) -> None:
    asr._ws = ws
    asr._alive = True
    asr._flushing = False


def test_append_sends_base64_pcm(asr: QwenTranslateAsr) -> None:
    ws = _FakeWS()
    attach(asr, ws)
    feed(asr, 20)
    msg = ws.sent[-1]
    assert msg["type"] == "input_audio_buffer.append"
    assert len(base64.b64decode(msg["audio"])) == 640      # 20ms @ 16k 单声道 16bit
    assert asr._sent_ms == pytest.approx(20.0)


def test_offline_audio_queues_but_keeps_clock(asr: QwenTranslateAsr) -> None:
    """没连上时音频进有界缓存，但时间轴照样走——否则段标记全挤在 0 上。"""
    feed(asr, 40)
    assert asr._pending.queued_ms == pytest.approx(40.0)
    assert asr._sent_ms == pytest.approx(40.0)


def test_custom_url_wins_over_region() -> None:
    a = QwenTranslateAsr(
        DashScopeConfig(api_key="k", region="singapore", url="wss://example.com/rt?model=x")
    )
    assert a.url() == "wss://example.com/rt?model=x"
