"""Offline protocol/registration tests for the Qwen 3.1 streaming ASR."""
import json
import queue
import threading

import numpy as np
import pytest

from echobridge import capabilities as caps
from echobridge.asr.factory import build_asr
from echobridge.asr.qwen_cloud_asr import MODEL, QwenCloudAsr
from echobridge.config import AppConfig


def config(lang="en"):
    cfg = AppConfig()
    cfg.dashscope.api_key = "offline-test-key"
    cfg.asr.provider = "qwen_cloud_asr"
    cfg.mt.source_lang = lang
    return cfg


def test_registered_as_separate_recognition_engine():
    asr = build_asr(config())
    assert isinstance(asr, QwenCloudAsr)
    assert caps.ASR_CAPS[asr.name].streaming
    assert asr.name in {name for _, name in caps.engine_choices()}
    assert not caps.has_builtin_translation(asr.name)
    assert asr.start_frame()["payload"]["model"] == MODEL
    assert asr.start_frame()["payload"]["parameters"]["language_hints"] == ["en"]


def test_workspace_endpoint_and_language_safety():
    cfg = config("yue")
    cfg.dashscope.workspace_id = "ws-offline"
    cfg.dashscope.region = "beijing"
    cfg.dashscope.url = "wss://untrusted.example/translation-only"
    asr = QwenCloudAsr(cfg)
    assert asr.url() == "wss://ws-offline.cn-beijing.maas.aliyuncs.com/api-ws/v1/inference"
    params = asr.start_frame()["payload"]["parameters"]
    assert params["format"] == "pcm" and params["sample_rate"] == 16000
    assert params["keep_dialect"] and "language_hints" not in params
    cfg.dashscope.workspace_id = "example.com/path"
    with pytest.raises(RuntimeError, match="ID"):
        asr.url()


def test_server_vad_knobs_are_opt_in():
    """服务端 VAD 两个旋钮默认不传（实测两语种方向相反，差异在噪声内）。"""
    asr = QwenCloudAsr(config())
    params = asr.start_frame()["payload"]["parameters"]
    assert "vad_model" not in params and "max_sentence_silence" not in params
    asr.cfg.asr_vad_model = "near_meeting_16k"
    asr.cfg.asr_sentence_silence_ms = 500
    params = asr.start_frame()["payload"]["parameters"]
    assert params["vad_model"] == "near_meeting_16k"
    assert params["max_sentence_silence"] == 500
    asr.cfg.asr_vad_model = "nope"
    asr.cfg.asr_sentence_silence_ms = 99999
    params = asr.start_frame()["payload"]["parameters"]
    assert "vad_model" not in params and params["max_sentence_silence"] == 6000


def test_policy_is_isolated_from_aliyun():
    """千问必须有自己的字幕策略：共用实例等于「改一处、两家一起变」。"""
    qwen = caps.subtitle_policy("qwen_cloud_asr")
    assert qwen is not caps.subtitle_policy("aliyun")
    # 断句权在适配器（服务端 sentence_end），引擎别再按标点切一刀
    assert qwen.punct_end is False
    # 中文必须晚于服务端默认的 800ms 收口
    assert qwen.min_silence_ms_cjk == 900
    assert qwen.mt_accept_prefix


def test_uses_server_turns_contract():
    asr = QwenCloudAsr(config())
    assert asr.uses_server_turns and asr.keep_server_turn_open
    assert asr.server_turn_grace_s >= 2.0


def result(asr, i, text, *, final=False, begin=0, heartbeat=False):
    return {"header": {"task_id": asr._task_id, "event": "result-generated"},
            "payload": {"output": {"sentence": {"sentence_id": i, "text": text,
                                               "sentence_end": final, "begin_time": begin,
                                               "heartbeat": heartbeat}}}}


def test_partials_finals_heartbeat_and_duplicate_finals():
    asr = QwenCloudAsr(config())
    asr.set_segment(1)
    asr._handle(result(asr, 1, "Hello"))
    assert asr._current_text() == "Hello"
    asr._handle(result(asr, 0, "not a transcript", heartbeat=True))
    assert asr._current_text() == "Hello"
    assert not asr.take_sentence_flag()
    asr._handle(result(asr, 1, "Hello.", final=True))
    asr._handle(result(asr, 1, "Hello.", final=True))      # 同一定稿重复下发
    assert asr.take_sentence_flag()
    assert asr.take_final(1) == ("Hello.", "")
    assert asr.take_final(1) is None
    # 空句（服务端 VAD 在静音处空切）不交付
    asr._handle(result(asr, 2, "", final=True))
    assert asr.take_final(1) is None


def test_each_server_sentence_is_one_turn():
    asr = QwenCloudAsr(config())
    asr.set_segment(1)
    asr._handle(result(asr, 1, "First.", final=True))
    asr._handle(result(asr, 2, "Second.", final=True))
    assert asr.take_sentence_flag()
    assert asr.take_final(1) == ("First.", "")
    assert asr.take_sentence_flag()
    assert asr.take_final(2) == ("Second.", "")
    assert not asr.take_sentence_flag()


def test_begin_time_never_decides_ownership():
    """**丢句的回归护栏**：服务端 `begin_time` 总是早于本地段标记 480–1610ms，
    旧实现按 `owner_of(begin_time) == _cur_seg` 过滤，第 2 段起 partial 全被丢掉。"""
    asr = QwenCloudAsr(config())
    asr.set_segment(1)
    asr._handle(result(asr, 1, "First.", final=True, begin=400))
    assert asr.take_final(1) == ("First.", "")
    asr._sent_ms = 14820
    asr.set_segment(2)
    # 句起点 13210 < 段标记 14820：旧实现会判给已收口的段 1，整条丢掉
    asr._handle(result(asr, 2, "Whether", begin=13210))
    assert asr._current_text() == "Whether"
    asr._handle(result(asr, 2, "Whether you're looking", begin=13210))
    assert asr._current_text() == "Whether you're looking"
    asr._handle(result(asr, 2, "Whether you're looking for answers.", final=True, begin=13210))
    assert asr.take_final(2) == ("Whether you're looking for answers.", "")


def test_open_sentence_hands_out_only_the_undelivered_tail():
    """本地先判停时把当前这一截交出去；服务端随后把这一句说完整，
    剩下的部分作为下一个回合交出去——不丢字、不重复。"""
    asr = QwenCloudAsr(config())
    asr.set_segment(1)
    asr._handle(result(asr, 1, "One two"))
    assert asr.take_final(1) == ("One two", "")
    asr._handle(result(asr, 1, "One two three."))
    assert asr._current_text() == "three."
    asr._handle(result(asr, 1, "One two three.", final=True))
    assert asr.take_final(1) == ("three.", "")


def test_new_sentence_flushes_the_previous_tail():
    """服务端没给 sentence_end 就换了句号：上一句的尾巴不能跟着丢。"""
    asr = QwenCloudAsr(config())
    asr.set_segment(1)
    asr._handle(result(asr, 1, "One two"))
    asr._handle(result(asr, 2, "Three"))
    assert asr.take_final(1) == ("One two", "")
    assert asr.take_final(1) == ("Three", "")


def test_late_duplicate_of_an_old_sentence_is_dropped():
    asr = QwenCloudAsr(config())
    asr.set_segment(1)
    asr._handle(result(asr, 1, "First.", final=True))
    asr._handle(result(asr, 2, "Second.", final=True))
    asr.take_final(1)
    asr.take_final(1)
    asr._handle(result(asr, 1, "First.", final=True))      # 迟到重发
    assert asr.take_final(1) is None


def test_reconnect_forgets_old_turns():
    asr = QwenCloudAsr(config())
    asr.set_segment(1)
    asr._handle(result(asr, 1, "Hello.", final=True))
    asr.take_final(1)
    with asr._final_lock:
        asr._last_final = 0
        asr._turns.clear()
        asr._open_sid = 0
        asr._open_text = ""
        asr._consumed = 0
    asr.set_segment(2)
    asr._handle(result(asr, 1, "New link.", final=True))
    assert asr.take_final(2) == ("New link.", "")


def test_hard_cap_cuts_a_runaway_sentence():
    asr = QwenCloudAsr(config())
    asr.set_segment(1)
    asr._handle(result(asr, 1, "word " * 400))
    assert asr.take_sentence_flag()
    first = asr.take_final(1)
    assert first is not None and len(first[0]) > 100


def test_mock_websocket_waits_for_ack_streams_pcm_and_finishes(monkeypatch):
    import websocket

    class Socket:
        def __init__(self):
            self.events = queue.Queue()
            self.writes = []
            self.started = threading.Event()
            self.audio = threading.Event()
            self.closed = False

        def send(self, payload):
            frame = json.loads(payload)
            self.writes.append(frame["header"]["action"])
            self.task = frame["header"]["task_id"]
            if frame["header"]["action"] == "run-task":
                self.started.set()
            else:
                self.emit("task-finished")

        def emit(self, kind):
            self.events.put(json.dumps({"header": {"task_id": self.task, "event": kind}}))

        def recv(self):
            return self.events.get(timeout=3)

        def send_binary(self, payload):
            self.writes.append(payload)
            self.audio.set()

        def close(self):
            self.closed = True
            self.events.put("")

    sock = Socket()
    monkeypatch.setattr(websocket, "create_connection", lambda *_args, **_kwargs: sock)
    asr = QwenCloudAsr(config())
    try:
        asr.set_segment(1)
        asr.accept(np.full(160, 0.25, dtype=np.float32))
        assert sock.started.wait(2)
        assert sock.writes == ["run-task"]
        sock.emit("task-started")
        assert sock.audio.wait(2)
        assert isinstance(sock.writes[1], bytes) and len(sock.writes[1]) == 320
        # Join startup before asserting live-session finish semantics.
        for worker in threading.enumerate():
            if worker.name == "qwen-asr-connect":
                worker.join(2)
        asr.close()
        assert sock.writes[-1] == "finish-task" and sock.closed
    finally:
        asr.close()
