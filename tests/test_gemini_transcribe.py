"""Gemini Transcribe Live 1 离线协议、状态机、代理、引擎与 UI 回归测试。"""

from __future__ import annotations

import base64
import json
import os
import queue
import threading
from collections import deque
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from echobridge import capabilities as caps
from echobridge import credential_pack as cp
from echobridge import netprobe, providers
from echobridge.asr.factory import build_asr
from echobridge.asr.gemini_transcribe import (
    DEFAULT_URL,
    LOCALE,
    MODEL,
    PCM_CHUNK_BYTES,
    SESSION_HARD_ROTATE_S,
    GeminiTranscribeAsr,
    _parse_close_payload,
    _parse_duration_s,
    _sanitize_error,
    _SpeechProgress,
    _smart_delta,
)
from echobridge.audio.vad import VadResult
from echobridge.config import AppConfig, CREDENTIAL_FIELDS, clear_credentials
from echobridge.engine import Engine, Frame
from echobridge.events import Event
from echobridge.subtitle import live_caption_units


def _cfg(lang: str = "zh", *, key: str = "AIza-offline-test-key-12345") -> AppConfig:
    cfg = AppConfig()
    cfg.asr.provider = "gemini_transcribe"
    cfg.mt.source_lang = lang
    cfg.mt.target_lang = "en" if lang == "zh" else "zh"
    cfg.azure.language = lang
    cfg.gemini_transcribe.api_key = key
    return cfg


# ------------------------------------------------------------------ 注册表与策略
def test_registered_and_policy_isolated():
    asr = build_asr(_cfg("en"))
    assert isinstance(asr, GeminiTranscribeAsr)
    assert asr.name == "gemini_transcribe"
    assert MODEL == "gemini-transcribe-live-1"
    assert "gemini_transcribe" in providers.list_asr()
    assert "gemini_transcribe" in caps.ASR_CAPS
    assert caps.ASR_CAPS["gemini_transcribe"].short == "Gemini Transcribe Live 1"
    assert caps.label_of("gemini_transcribe") == "Gemini Transcribe Live 1"
    gemini_keys = [k for _, k in caps.engine_choices() if "gemini" in k]
    assert gemini_keys == ["gemini_transcribe"]
    assert not caps.has_builtin_translation("gemini_transcribe")

    pol = caps.subtitle_policy("gemini_transcribe")
    assert pol is caps.GEMINI_TRANSCRIBE_SENTENCE
    for other in ("volc", "aliyun", "google", "qwen_cloud_asr", "qwen_translate", "azure_mai_sdk"):
        assert pol is not caps.subtitle_policy(other)
    assert pol.punct_end is False
    assert pol.min_silence_ms_cjk == 650
    assert pol.max_segment_s == 20.0
    assert pol.tail_grace_ms >= 900
    assert pol.mt_accept_prefix is True
    assert asr.uses_server_turns and asr.keep_server_turn_open


# ------------------------------------------------------------------ 凭证与配置
def test_credentials_env_fallback_redaction_and_migration(tmp_path, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    cfg = _cfg(key="")
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        build_asr(cfg)

    monkeypatch.setenv("GEMINI_API_KEY", "AIza-from-gemini-env")
    assert cfg.gemini_transcribe.ready()
    assert cfg.gemini_transcribe.resolved_key() == "AIza-from-gemini-env"

    monkeypatch.delenv("GEMINI_API_KEY")
    monkeypatch.setenv("GOOGLE_API_KEY", "AIza-from-google-env")
    assert cfg.gemini_transcribe.resolved_key() == "AIza-from-google-env"

    cfg2 = _cfg(key="AIzaSySecretTokenValue987654")
    cfg2.gemini_transcribe.mode = "SMART"
    cfg2.gemini_transcribe.auto_language = True
    cfg2.gemini_transcribe.phrases = ["EchoBridge", "Gemini"]
    p = tmp_path / "cfg.json"
    cfg2.save(p)
    back = AppConfig.load(p)
    assert back.asr.provider == "gemini_transcribe"
    assert back.gemini_transcribe.api_key == "AIzaSySecretTokenValue987654"
    assert back.gemini_transcribe.mode == "SMART"
    assert back.gemini_transcribe.auto_language is True
    assert back.gemini_transcribe.phrases == ["EchoBridge", "Gemini"]

    red = back.redacted()
    assert red["gemini_transcribe"]["api_key"] != cfg2.gemini_transcribe.api_key
    assert "SecretToken" not in red["gemini_transcribe"]["api_key"]

    assert ("gemini_transcribe", "api_key") in CREDENTIAL_FIELDS
    raw = back.to_dict()
    cleared = clear_credentials(raw)
    assert "gemini_transcribe.api_key" in cleared
    assert raw["gemini_transcribe"]["api_key"] == ""

    # 凭证包导出导入往返
    dest = tmp_path / "pack.ebcred"
    summary = cp.export_pack(back.to_dict(), dest, "pass123", secrets_dir=tmp_path / "none")
    assert "gemini_transcribe.api_key" in summary.fields
    pack = cp.read_pack(dest, "pass123")
    assert pack.credentials["gemini_transcribe"]["api_key"] == "AIzaSySecretTokenValue987654"
    target = AppConfig()
    applied = cp.apply_pack(pack, target, secrets_dir=tmp_path / "out")
    assert "gemini_transcribe.api_key" in applied
    assert target.gemini_transcribe.api_key == "AIzaSySecretTokenValue987654"

    # 旧 "gemini" MT 节迁移必须保持不变
    migrated = AppConfig.from_dict({"mt": {"provider": "gemini"}, "gemini": {"api_key": "old"}})
    assert migrated.mt.provider == "passthrough"
    assert "gemini" not in migrated.to_dict()


def test_legacy_35_config_migrates_automatically_preserving_credentials_and_options(tmp_path):
    legacy_payload = {
        "mode": "interp",
        "asr": {"provider": "gemini_transcribe"},
        "mt": {"provider": "deepseek", "source_lang": "en", "target_lang": "zh"},
        "gemini_transcribe": {
            "api_key": "AIza-legacy-35-key-001",
            "model": "gemini-3.5-transcribe-live",
            "mode": "SMART",
            "auto_language": True,
            "phrases": ["EchoBridge", "Kubernetes"],
            "url": "wss://proxy.example.com/live",
        },
    }
    p = tmp_path / "legacy_35.json"
    p.write_text(json.dumps(legacy_payload, ensure_ascii=False), encoding="utf-8")

    loaded = AppConfig.load(p)
    assert loaded.asr.provider == "gemini_transcribe"
    assert loaded.gemini_transcribe.model == "gemini-transcribe-live-1"
    assert loaded.gemini_transcribe.api_key == "AIza-legacy-35-key-001"
    assert loaded.gemini_transcribe.mode == "SMART"
    assert loaded.gemini_transcribe.auto_language is True
    assert loaded.gemini_transcribe.phrases == ["EchoBridge", "Kubernetes"]
    assert loaded.gemini_transcribe.url == "wss://proxy.example.com/live"

    # 带 models/ 前缀或空模型的旧配置也自动迁移，自定义模型保留原值
    m_prefixed = AppConfig.from_dict({"gemini_transcribe": {"model": "models/gemini-3.5-transcribe-live"}})
    assert m_prefixed.gemini_transcribe.model == "gemini-transcribe-live-1"
    m_empty = AppConfig.from_dict({"gemini_transcribe": {"model": ""}})
    assert m_empty.gemini_transcribe.model == "gemini-transcribe-live-1"
    m_custom = AppConfig.from_dict({"gemini_transcribe": {"model": "gemini-transcribe-live-custom"}})
    assert m_custom.gemini_transcribe.model == "gemini-transcribe-live-custom"

    # 即使绕过 from_dict 直接传入旧模型名，setup_frame 也会落到 gemini-transcribe-live-1
    direct_cfg = _cfg("zh", key="AIza-direct-key")
    direct_cfg.gemini_transcribe.model = "gemini-3.5-transcribe-live"
    asr = build_asr(direct_cfg)
    assert asr.setup_frame()["setup"]["model"] == "models/gemini-transcribe-live-1"


# ------------------------------------------------------------------ 系统代理
def test_ws_proxy_options_reads_windows_proxy_and_respects_env(monkeypatch):
    monkeypatch.setattr(netprobe.sys, "platform", "win32")
    for env_name in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY"):
        monkeypatch.delenv(env_name, raising=False)
    monkeypatch.setattr(netprobe, "getproxies", lambda: {"https": "http://127.0.0.1:7890"})
    monkeypatch.setattr(netprobe, "proxy_bypass", lambda _host: False)

    assert netprobe.ws_proxy_options(DEFAULT_URL) == {
        "http_proxy_host": "127.0.0.1",
        "http_proxy_port": 7890,
        "proxy_type": "http",
    }

    monkeypatch.setattr(netprobe, "getproxies", lambda: {"https": "socks5h://u:p@127.0.0.1:1080"})
    assert netprobe.ws_proxy_options(DEFAULT_URL) == {
        "http_proxy_host": "127.0.0.1",
        "http_proxy_port": 1080,
        "proxy_type": "socks5h",
        "http_proxy_auth": ("u", "p"),
    }

    monkeypatch.setattr(netprobe, "proxy_bypass", lambda _host: True)
    assert netprobe.ws_proxy_options(DEFAULT_URL) == {}

    monkeypatch.setattr(netprobe, "proxy_bypass", lambda _host: False)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")
    assert netprobe.ws_proxy_options(DEFAULT_URL) == {}


# ------------------------------------------------------------------ 协议帧格式
@pytest.mark.parametrize("lang,expected", list(LOCALE.items()))
def test_setup_frame_language_mapping_and_options(lang: str, expected: str):
    cfg = _cfg(lang)
    cfg.gemini_transcribe.phrases = [f"term_{i}" for i in range(1200)]
    asr = build_asr(cfg)
    assert asr.url() == DEFAULT_URL
    assert asr.headers() == [f"x-goog-api-key: {cfg.gemini_transcribe.api_key}"]

    setup = asr.setup_frame()["setup"]
    assert setup["model"] == f"models/{MODEL}"
    assert setup["model"] == "models/gemini-transcribe-live-1"
    assert setup["generationConfig"] == {"responseModalities": ["TEXT"]}
    assert setup["sessionResumption"] == {}
    assert "realtimeInputConfig" not in setup
    tx = setup["inputAudioTranscription"]
    assert tx["languageCodes"] == [expected]
    assert tx["mode"] == "VERBATIM"
    assert len(tx["customVocabulary"]) == 1000

    cfg.gemini_transcribe.auto_language = True
    cfg.gemini_transcribe.mode = "smart"
    cfg.gemini_transcribe.url = "wss://proxy.example.com/live?key=override"
    asr2 = build_asr(cfg)
    assert asr2.headers() == []
    tx2 = asr2.setup_frame()["setup"]["inputAudioTranscription"]
    assert tx2["languageCodes"] == []
    assert tx2["mode"] == "SMART"


def test_audio_and_stream_end_frame_shapes():
    raw = b"\x01\x02\x03\x04"
    af = GeminiTranscribeAsr.audio_frame(raw)
    assert af == {
        "realtimeInput": {
            "audio": {
                "data": base64.b64encode(raw).decode("ascii"),
                "mimeType": "audio/pcm;rate=16000",
            }
        }
    }
    assert GeminiTranscribeAsr.stream_end_frame() == {"realtimeInput": {"audioStreamEnd": True}}


# ------------------------------------------------------------------ 状态机与模式
def test_verbatim_interim_final_and_late_sink():
    asr = build_asr(_cfg("en"))
    late: list[tuple[int, str, str]] = []
    asr.bind_final_sink(lambda seg, src, dst: late.append((seg, src, dst)))

    asr.set_segment(1)
    asr._handle({"serverContent": {"interimInputTranscription": {"text": "Hello wor"}}})
    assert asr._current_text() == "Hello wor"
    assert not asr.take_sentence_flag()

    # 本地先收口，取不到定稿返回 None 并挂起 awaiting
    assert asr.take_final(1) is None
    asr.set_segment(2)

    # 迟到定稿通过 sink 回填段 1
    asr._handle({
        "serverContent": {
            "inputTranscription": {"text": "Hello world."},
            "turnComplete": True,
        }
    })
    assert late == [(1, "Hello world.", "")]
    assert not asr.take_sentence_flag()

    # 下一句正常入 _turns
    asr._handle({
        "serverContent": {
            "inputTranscription": {"text": "Second sentence."},
            "generationComplete": True,
        }
    })
    assert asr.take_sentence_flag()
    assert asr.take_final(2) == ("Second sentence.", "")
    assert asr.take_final(2) is None


@pytest.mark.parametrize("mode", ["VERBATIM", "SMART"])
def test_zh_han_gaps_removed_before_preview_and_final_only(mode):
    cfg = _cfg("zh")
    cfg.gemini_transcribe.mode = mode
    cfg.gemini_transcribe.auto_language = True
    asr = build_asr(cfg)
    raw = "请大家了解一 件事, 对方很在 意的结  辩环 节。David C. Lee 在 2017 年发 表了 My Cure。"
    clean = "请大家了解一件事, 对方很在意的结辩环节。David C. Lee 在 2017 年发表了 My Cure。"
    asr._handle({"serverContent": {"interimInputTranscription": {"text": raw}}})
    assert asr._current_text() == clean
    asr._handle({"serverContent": {"inputTranscription": {"text": raw}}})
    assert asr.take_final(1) == (clean, "")
    second = "我 们 的数 据是 3.5 mg，B 轮融资。"
    asr._handle({"serverContent": {"inputTranscription": {
        "text": (clean if mode == "SMART" else "") + second,
    }}})
    assert asr.take_final(2) == ("我们的数据是 3.5 mg，B 轮融资。", "")
    en = build_asr(_cfg("en"))
    en._handle({"serverContent": {"inputTranscription": {"text": raw}}})
    assert en.take_final(1) == (raw, "")


def test_smart_mode_delta_and_reconnect_reset():
    assert _smart_delta("", "First sentence.") == "First sentence."
    assert _smart_delta("First sentence.", "First sentence. Second sentence.") == "Second sentence."
    assert _smart_delta("First sentence", "First sentence, second sentence.") == "second sentence."
    assert _smart_delta("First sentence. Second.", "First sentence.") == ""
    assert _smart_delta("Delete all", "") == ""

    cfg = _cfg("en")
    cfg.gemini_transcribe.mode = "SMART"
    asr = build_asr(cfg)
    asr.set_segment(1)
    asr._handle({"serverContent": {"inputTranscription": {"text": "First sentence."}}})
    asr._handle({"serverContent": {"inputTranscription": {"text": "First sentence. Second sentence."}}})
    assert asr.take_final(1) == ("First sentence.", "")
    assert asr.take_final(1) == ("Second sentence.", "")

    # 模拟新连接清空累计基准
    with asr._final_lock:
        asr._smart_prev = ""
    asr._handle({"serverContent": {"inputTranscription": {"text": "Fresh turn."}}})
    assert asr.take_final(2) == ("Fresh turn.", "")


@pytest.mark.parametrize("prev, revised, added", [
    ("首先由反方进行辩论。的确，在不能说谎了之后。",
     "首先由正方进行辩论。的确，在不能说谎了之后。", "“那怎么办？”"),
    ("会有差距吗？当然会有差距。侧个脸让女朋友看起来脸小一点。",
     "有差距。侧个脸让女朋友看起来脸小一点。", "这都是取景。"),
    ("你一定能够想到方法去得到。对方说我们在讲犯罪，你们在讲小说。我们在讲美。",
     "你一定能够想到方法去得到。对方说，是。", "拍照的时候取景其实也是撒谎。不同的取景就是对现实的某些挑选。"),
    ("The team will meat at the office tomorrow.",
     "The team will meet at the office tomorrow. ", "$5.50 per person!"),
    ("Hello world. How are you?", "Hello world. How are they? ", "“Ready?”"),
    ("今天是周二。", "今天是周三。", "我们开始吧。"),
    ("各位好，今天有会。", "大家好，今天有会。", "请进。"),
    ("公司收入为三百万。", "公司收入为四百万。", "明年呢？"),
], ids=["correction", "condensed", "rewritten", "currency", "quotes", "weekday", "greeting", "number"])
@pytest.mark.parametrize("resumed", [False, True])
def test_smart_history_edit_only_delivers_native_new_text(prev, revised, added, resumed):
    cfg = _cfg()
    cfg.gemini_transcribe.mode = "SMART"
    asr = build_asr(cfg)
    asr._handle({"serverContent": {"inputTranscription": {"text": prev}}})
    assert asr.take_final(1) == (prev, "")
    asr._just_resumed = resumed
    asr._handle({"serverContent": {"inputTranscription": {"text": revised + added}}})
    assert asr.take_final(2) == (added, "")
    assert not asr.take_sentence_flag()


def test_smart_rollback_or_edit_does_not_replay_delivered_text():
    cfg = _cfg()
    cfg.gemini_transcribe.mode = "SMART"
    asr = build_asr(cfg)
    for text in ("First.", "First. How are you?", "First.", "First. How are you?"):
        asr._handle({"serverContent": {"inputTranscription": {"text": text}}})
    asr._just_resumed = True
    asr._handle({"serverContent": {"inputTranscription": {"text": "First. How are they?"}}})
    asr._handle({"serverContent": {"inputTranscription": {"text": "First. How are they? Next!"}}})
    assert list(asr._turns) == ["First.", "How are you?", "Next!"]


def test_smart_short_correction_becomes_reference_without_emitting_a_turn():
    cfg = _cfg()
    cfg.gemini_transcribe.mode = "SMART"
    asr = build_asr(cfg)
    for text in ("小王。", "老王。", "老王。稍等！"):
        asr._handle({"serverContent": {"inputTranscription": {"text": text}}})
    assert list(asr._turns) == ["小王。", "稍等！"]
    assert _smart_delta("We arrived.", "It's $5.50. OK?", resumed=True) == "It's $5.50. OK?"
    assert _smart_delta("开会。", "开会。开会。") == "开会。"
    assert _smart_delta(
        "We agreed on this. In the end we agreed on this.",
        "We agreed on this. In the end we agreed on that. Next!",
    ) == "Next!"


@pytest.mark.parametrize("mode", ["VERBATIM", "SMART"])
def test_replayed_final_preserves_late_owner_and_live_draft(mode):
    cfg = _cfg()
    cfg.gemini_transcribe.mode = mode
    asr = build_asr(cfg)
    late = []
    asr.bind_final_sink(lambda *args: late.append(args))
    asr.set_segment(1)
    asr._handle({"serverContent": {"inputTranscription": {"text": "第一句。"}}})
    assert asr.take_final(1) == ("第一句。", "")
    asr.set_segment(2)
    asr._handle({"serverContent": {"interimInputTranscription": {"text": "第二"}}})
    assert asr.take_final(2) is None
    asr.set_segment(3)
    asr._handle({"serverContent": {"interimInputTranscription": {"text": "第三句还在说"}}})
    asr._just_resumed = True
    asr._resume_dedup_text = asr._last_emitted_final
    asr._handle({"serverContent": {"inputTranscription": {"text": ""}}})
    asr._handle({"serverContent": {"inputTranscription": {"text": "第一句。"},
                                   "interimInputTranscription": {"text": "第一句。"}}})
    assert asr._awaiting_seg == 2
    assert asr._current_text() == "第三句还在说"
    text = "第一句。第二句。" if mode == "SMART" else "第二句。"
    asr._handle({"serverContent": {"inputTranscription": {"text": text}}})
    assert late == [(2, "第二句。", "")]
    assert asr._current_text() == "第三句还在说"
    assert not asr.take_sentence_flag()


def test_close_payload_parsing_and_error_sanitization():
    key = "AIzaVerySecretApiKey123456"
    payload = (1008).to_bytes(2, "big") + f"Invalid key={key} in setup".encode("utf-8")
    code, reason = _parse_close_payload(payload)
    assert code == 1008
    assert key not in reason
    assert "key=***" in reason
    assert "SECRET" not in _sanitize_error("failed with SECRET token", "SECRET")


def test_notify_speech_end_skips_silence_and_flushes_voice_tail():
    sent: list[dict] = []

    class FakeWs:
        def send(self, text: str) -> None:
            sent.append(json.loads(text))

        def close(self) -> None:
            pass

    asr = build_asr(_cfg("zh"))
    asr._ws = FakeWs()
    asr._alive = True

    # 纯静音不触发 audioStreamEnd（避免保活/尾静音刷屏）
    asr.accept(np.zeros(320, dtype=np.float32))
    asr.notify_speech_end()
    assert sent == []

    # 有效语音先攒包，再在 notify_speech_end 刷出尾包 + audioStreamEnd
    asr.accept(np.full(320, 0.2, dtype=np.float32))
    assert sent == []  # 640B < 3200B，仍在攒包
    asr.notify_speech_end()
    assert len(sent) == 2
    assert "audio" in sent[0]["realtimeInput"]
    assert len(base64.b64decode(sent[0]["realtimeInput"]["audio"]["data"])) == 1280
    assert sent[1] == {"realtimeInput": {"audioStreamEnd": True}}

    # 再次调用不重复发送
    asr.notify_speech_end()
    assert len(sent) == 2


def test_goaway_triggers_rotation_and_flushes_pending_in_order(monkeypatch):
    import websocket

    sockets: list[object] = []

    class Socket:
        def __init__(self, idx: int) -> None:
            self.idx = idx
            self.events: queue.Queue = queue.Queue()
            self.sent: list[dict] = []
            self.closed = False
            self.ready_ev = threading.Event()

        def send(self, payload: str) -> None:
            obj = json.loads(payload)
            self.sent.append(obj)
            if "setup" in obj:
                self.events.put((2, json.dumps({"setupComplete": {}}).encode("utf-8")))
                self.ready_ev.set()

        def recv_data(self, control_frame: bool = True):
            return self.events.get(timeout=3)

        def close(self) -> None:
            self.closed = True
            self.events.put((8, (1000).to_bytes(2, "big")))

    def fake_connect(*_args, **_kwargs):
        s = Socket(len(sockets) + 1)
        sockets.append(s)
        return s

    monkeypatch.setattr(websocket, "create_connection", fake_connect)
    asr = build_asr(_cfg("en"))
    try:
        # 触发首次建连并等待完成
        asr.accept(np.full(1600, 0.2, dtype=np.float32))
        deadline = threading.Event()
        for _ in range(50):
            if sockets and sockets[0].ready_ev.is_set() and not asr._flushing:
                break
            deadline.wait(0.02)
        assert len(sockets) == 1

        # 清空 _audio_since_end 模拟处于回合边界，收到 goAway 后轮换到第二条连接
        asr._audio_since_end = False
        asr._backoff.ok()
        asr._handle({"goAway": {"timeLeft": "5s"}}, ws=sockets[0])
        assert sockets[0].closed
        # 等待新连接建立
        for _ in range(50):
            if len(sockets) >= 2 and sockets[1].ready_ev.is_set():
                break
            deadline.wait(0.02)
        assert len(sockets) == 2
        assert "setup" in sockets[1].sent[0]
    finally:
        asr.close()


# ------------------------------------------------------------------ Mock WebSocket E2E
@pytest.mark.parametrize("end_during_handshake", [False, True])
def test_mock_websocket_binary_setup_chunking_and_result(monkeypatch, end_during_handshake):
    import websocket

    class Socket:
        def __init__(self) -> None:
            self.events: queue.Queue = queue.Queue()
            self.sent: list[dict] = []
            self.closed = False
            self.got_audio = threading.Event()
            self.got_second_audio = threading.Event()
            self.received_first_final = threading.Event()
            self.final_in_flight = False
            self.got_end = threading.Event()
            self.may_open = threading.Event()

        def send(self, payload: str) -> None:
            obj = json.loads(payload)
            self.sent.append(obj)
            if "setup" in obj:
                assert self.may_open.wait(2.0)
                # 服务端返回二进制 UTF-8 JSON 帧
                self.events.put((2, json.dumps({"setupComplete": {}}).encode("utf-8")))
            elif "realtimeInput" in obj:
                ri = obj["realtimeInput"]
                if "audio" in ri:
                    if self.got_audio.is_set():
                        self.got_second_audio.set()
                    self.got_audio.set()
                if ri.get("audioStreamEnd"):
                    self.got_end.set()
                    self.events.put((
                        2,
                        json.dumps({
                            "serverContent": {
                                "inputTranscription": {"text": "各位同事上午好。"},
                                "turnComplete": True,
                            }
                        }).encode("utf-8"),
                    ))

        def recv_data(self, control_frame: bool = True):
            if self.final_in_flight:
                self.received_first_final.set()
            frame = self.events.get(timeout=3)
            self.final_in_flight = frame[0] == 2 and b"inputTranscription" in frame[1]
            return frame

        def settimeout(self, _t: float) -> None:
            pass

        def close(self) -> None:
            self.closed = True
            self.events.put((8, (1000).to_bytes(2, "big")))

    sock = Socket()
    captured_kwargs: dict = {}

    def fake_connect(*args, **kwargs):
        captured_kwargs["args"] = args
        captured_kwargs["kwargs"] = kwargs
        return sock

    monkeypatch.setattr(websocket, "create_connection", fake_connect)
    asr = build_asr(_cfg("zh"))
    try:
        if not end_during_handshake:
            sock.may_open.set()
        asr.warmup()
        # 喂入 5 帧 20ms 音频 = 1600 样本 = 3200 字节（恰好 1 个 100ms chunk）
        for _ in range(5):
            asr.accept(np.full(320, 0.25, dtype=np.float32))
        if end_during_handshake:
            asr.notify_speech_end()
            asr.accept(np.full(1600, 0.5, dtype=np.float32))
            sock.may_open.set()
            assert sock.got_end.wait(2.0)
            assert sock.got_second_audio.wait(2.0)
            assert sock.received_first_final.wait(2.0)
            assert asr.take_final(1) == ("各位同事上午好。", "")
        assert sock.got_audio.wait(2.0)
        audio_msgs = [m for m in sock.sent if "realtimeInput" in m and "audio" in m["realtimeInput"]]
        assert len(audio_msgs) == (2 if end_during_handshake else 1)
        assert len(base64.b64decode(audio_msgs[0]["realtimeInput"]["audio"]["data"])) == PCM_CHUNK_BYTES

        out = asr.result()
        assert sock.got_end.wait(2.0)
        if end_during_handshake:
            frames = [m["realtimeInput"] for m in sock.sent if "realtimeInput" in m]
            assert [next(iter(f)) for f in frames] == ["audio", "audioStreamEnd", "audio", "audioStreamEnd"]
        assert out == "各位同事上午好。"
        assert captured_kwargs["kwargs"]["header"] == [
            f"x-goog-api-key: {_cfg('zh').gemini_transcribe.api_key}"
        ]
    finally:
        sock.may_open.set()
        asr.close()
        assert sock.closed


# ------------------------------------------------------------------ Engine 集成
def test_server_final_during_speech_keeps_audio_stream_open(monkeypatch):
    import echobridge.engine as eng_mod

    cfg = _cfg("en")
    cfg.mode = "asr"
    cfg.mt.provider = "passthrough"
    sent = []
    asr = build_asr(cfg)
    asr._ws = SimpleNamespace(send=lambda raw: sent.append(json.loads(raw)))
    asr._alive = True
    monkeypatch.setattr(eng_mod, "build_asr", lambda *_a, **_k: asr)
    eng = Engine(cfg, lambda _ev: None)
    eng.prepare()
    eng._vad = SimpleNamespace(in_speech=True, reset=lambda: None,
                               process=lambda _pcm, _t: VadResult(speech=True, db=-20))
    eng._begin(0.0, 0.0)
    asr._handle({"serverContent": {"inputTranscription": {"text": "First sentence."}}})
    eng._process(Frame(1, 0.1, np.full(1600, 0.2, dtype=np.float32)), 0.1, 0.0)
    assert eng._seg.id == 2
    assert [list(frame["realtimeInput"]) for frame in sent] == [["audio"]]
    asr.notify_speech_end()
    assert sent[-1] == asr.stream_end_frame()


def test_engine_calls_notify_speech_end_on_vad_end_and_stop(monkeypatch):
    import echobridge.engine as eng_mod

    calls: list[str] = []

    class FakeGeminiAsr:
        name = "gemini_transcribe"
        uses_server_turns = True
        keep_server_turn_open = True
        server_turn_grace_s = 2.5
        preferred_max_segment_s = 20.0
        last_decode_ms = 5.0
        dropped_ms = 0.0

        def __init__(self) -> None:
            self._turns: deque[str] = deque()
            self._sink = None

        def warmup(self) -> float:
            return 0.0

        def bind_final_sink(self, cb) -> None:
            self._sink = cb

        def set_segment(self, _seg: int) -> None:
            pass

        def reset(self) -> None:
            pass

        def accept(self, _pcm) -> str:
            return "Hello"

        def notify_speech_end(self) -> None:
            calls.append("end")
            self._turns.append("Hello world.")

        def take_sentence_flag(self) -> bool:
            return bool(self._turns)

        def take_final(self, _seg: int):
            if self._turns:
                return (self._turns.popleft(), "")
            return None

        def end_segment(self, _seg: int) -> None:
            pass

        def close(self) -> None:
            calls.append("close")

    fake_asr = FakeGeminiAsr()
    monkeypatch.setattr(eng_mod, "build_asr", lambda *_a, **_k: fake_asr)

    events = []
    cfg = _cfg("en")
    cfg.mode = "asr"
    cfg.mt.provider = "passthrough"
    eng = Engine(cfg, events.append)
    eng.prepare()

    # 1) 测试 _process 在 uses_server_turns + res.ended 时调用 notify_speech_end()
    vad_results = iter([
        VadResult(speech=True, started=True, onset_t=0.0, db=-20.0),
        VadResult(speech=False, ended=True, end_t=0.8, db=-60.0),
        VadResult(speech=False, db=-60.0),
    ])
    eng._vad = SimpleNamespace(
        in_speech=False,
        process=lambda _pcm, _t: next(vad_results),
        reset=lambda: None,
    )
    eng._process(Frame(1, 0.02, np.full(320, 0.2, dtype=np.float32)), 0.02, 0.0)
    eng._process(Frame(2, 0.80, np.zeros(320, dtype=np.float32)), 0.80, 0.0)
    assert calls == ["end"]
    # 下一帧检测 take_sentence_flag() 后通过 _roll() 立即落句
    eng._process(Frame(3, 0.82, np.zeros(320, dtype=np.float32)), 0.82, 0.0)

    finals = [e for e in events if e.kind == "final" and not e.meta.get("placeholder")]
    assert any(e.text == "Hello world." for e in finals)

    # 2) 测试 _flush_on_stop 在 _tail_grace 前调用 notify_speech_end()
    calls.clear()
    fake_asr._turns.clear()
    eng._seg = eng_mod._Segment(id=2, t_onset=1.0, t_last_audio=1.5, text="Goodbye")
    eng._flush_on_stop(1.5)
    assert "end" in calls


# ------------------------------------------------------------------ 设置页 UI
@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def test_settings_dialog_supports_gemini_transcribe(qapp, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from echobridge.ui.settings import SettingsDialog

    assert qapp is not None

    cfg = _cfg("zh", key="AIza-initial-secret-999")
    cfg.gemini_transcribe.mode = "SMART"
    cfg.gemini_transcribe.auto_language = True
    cfg.gemini_transcribe.phrases = ["EchoBridge", "Gemini"]
    cfg.gemini_transcribe.url = "wss://example.com/ws"

    dlg = SettingsDialog(cfg, None, on_update=lambda _r: None)
    assert ("asr", "gemini_transcribe") in dlg._nav_items
    assert "Gemini Transcribe Live 1" in dlg._nav_items[("asr", "gemini_transcribe")].text(0)
    assert "gemini-transcribe-live-1" in dlg.lab_gem_hint.text()
    assert dlg.ed_gem_key.echoMode().name == "Password"
    assert dlg.ed_gem_key.text() == "AIza-initial-secret-999"
    assert dlg.cmb_gem_mode.currentData() == "SMART"
    assert dlg.chk_gem_auto_lang.isChecked() is True
    assert dlg.ed_gem_phr.text() == "EchoBridge、Gemini"
    assert dlg.ed_gem_url.text() == "wss://example.com/ws"

    # 收集回写
    dlg.ed_gem_key.setText("AIza-updated-secret-111")
    dlg.cmb_gem_mode.setCurrentIndex(dlg.cmb_gem_mode.findData("VERBATIM"))
    dlg.chk_gem_auto_lang.setChecked(False)
    dlg.ed_gem_phr.setText("Alpha, Beta，Gamma")
    draft = deepcopy(cfg)
    dlg._collect(draft)
    assert draft.gemini_transcribe.api_key == "AIza-updated-secret-111"
    assert draft.gemini_transcribe.mode == "VERBATIM"
    assert draft.gemini_transcribe.auto_language is False
    assert draft.gemini_transcribe.phrases == ["Alpha", "Beta", "Gamma"]

    # 凭证同步
    cfg.gemini_transcribe.api_key = "AIza-synced-888"
    dlg._sync_credential_widgets()
    assert dlg.ed_gem_key.text() == "AIza-synced-888"

    # 缺 key 时 _save() 拦截（不写盘）
    warnings: list[str] = []
    monkeypatch.setattr(QMessageBox, "warning", lambda _p, title, msg: warnings.append(f"{title}:{msg}"))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    dlg.ed_gem_key.setText("")
    dlg._save()
    assert warnings and "Gemini" in warnings[0]
    dlg.deleteLater()


# ------------------------------------------------------------------ 字幕去重与长会话续接回归
def test_live_subtitles_no_duplicates_verbatim_smart_and_resume():
    # 1) VERBATIM：中间草稿 -> 定稿 -> turnComplete 只产出 1 条定稿，同帧重复 interim 不残留
    asr_v = build_asr(_cfg("en"))
    asr_v.set_segment(1)
    asr_v._handle({"serverContent": {"interimInputTranscription": {"text": "Hello wor"}}})
    asr_v._handle({
        "serverContent": {
            "interimInputTranscription": {"text": "Hello world."},
            "inputTranscription": {"text": "Hello world."},
            "turnComplete": True,
        }
    })
    assert asr_v.take_final(1) == ("Hello world.", "")
    assert asr_v.take_final(1) is None
    assert asr_v._current_text() == ""

    # 2) VERBATIM 续接后若服务端重放上一句定稿，不重复输出；后续新话正常输出
    with asr_v._final_lock:
        asr_v._just_resumed = True
        asr_v._resume_dedup_text = asr_v._last_emitted_final
    asr_v._handle({"serverContent": {"inputTranscription": {"text": "Hello world."}}})
    assert asr_v.take_final(2) is None
    asr_v._handle({"serverContent": {"inputTranscription": {"text": "Next sentence."}}})
    assert asr_v.take_final(2) == ("Next sentence.", "")

    # 3) SMART：多轮累计不重复、重复帧与回退编辑不重复
    cfg_s = _cfg("en")
    cfg_s.gemini_transcribe.mode = "SMART"
    asr_s = build_asr(cfg_s)
    asr_s.set_segment(1)
    asr_s._handle({"serverContent": {"inputTranscription": {"text": "Turn one."}}})
    asr_s._handle({"serverContent": {"inputTranscription": {"text": "Turn one."}}})
    asr_s._handle({"serverContent": {"inputTranscription": {"text": "Turn one. Turn two."}}})
    asr_s._handle({"serverContent": {"inputTranscription": {"text": "Turn one."}}})
    assert asr_s.take_final(1) == ("Turn one.", "")
    assert asr_s.take_final(2) == ("Turn two.", "")
    assert asr_s.take_final(3) is None

    # 4) SMART 续接：无论服务端延续累计串还是重置累计串，都不重复也不漏字
    with asr_s._final_lock:
        asr_s._smart_prev = "Turn one. Turn two."
        asr_s._just_resumed = True
    asr_s._handle({"serverContent": {"inputTranscription": {"text": "Turn one. Turn two. Turn three."}}})
    assert asr_s.take_final(3) == ("Turn three.", "")

    with asr_s._final_lock:
        asr_s._just_resumed = True
    asr_s._handle({"serverContent": {"inputTranscription": {"text": "Turn four after fresh buffer."}}})
    assert asr_s.take_final(4) == ("Turn four after fresh buffer.", "")


def test_long_session_resumption_goaway_and_pending_audio_no_drop(monkeypatch):
    import websocket

    assert _parse_duration_s("60s") == 60.0
    assert _parse_duration_s("500ms") == 0.5
    assert _parse_duration_s({"seconds": 12, "nanos": 500_000_000}) == 12.5

    sockets: list[object] = []

    class Socket:
        def __init__(self, idx: int) -> None:
            self.idx = idx
            self.events: queue.Queue = queue.Queue()
            self.sent: list[dict] = []
            self.closed = False
            self.setup_seen = threading.Event()
            self.may_open = threading.Event()
            self.got_audio = threading.Event()

        def send(self, payload: str) -> None:
            obj = json.loads(payload)
            self.sent.append(obj)
            if "setup" in obj:
                self.setup_seen.set()
                assert self.may_open.wait(2.0)
                self.events.put((2, json.dumps({"setupComplete": {}}).encode("utf-8")))
                if self.idx == 1:
                    self.events.put((
                        2,
                        json.dumps({
                            "sessionResumptionUpdate": {
                                "newHandle": "handle-session-01",
                                "resumable": True,
                            }
                        }).encode("utf-8"),
                    ))
                    # 非可续接空更新不能抹掉已保存句柄
                    self.events.put((
                        2,
                        json.dumps({
                            "sessionResumptionUpdate": {
                                "newHandle": "",
                                "resumable": False,
                            }
                        }).encode("utf-8"),
                    ))
            elif "realtimeInput" in obj and "audio" in obj["realtimeInput"]:
                self.got_audio.set()
                if self.idx == 2:
                    self.events.put((
                        2,
                        json.dumps({
                            "serverContent": {
                                "inputTranscription": {"text": "续接后的完整字幕。"},
                                "turnComplete": True,
                            }
                        }).encode("utf-8"),
                    ))

        def recv_data(self, control_frame: bool = True):
            return self.events.get(timeout=3)

        def close(self) -> None:
            self.closed = True
            self.events.put((8, (1000).to_bytes(2, "big")))

    def fake_connect(*_args, **_kwargs):
        s = Socket(len(sockets) + 1)
        if s.idx == 1:
            s.may_open.set()
        sockets.append(s)
        return s

    monkeypatch.setattr(websocket, "create_connection", fake_connect)
    asr = build_asr(_cfg("zh"))
    try:
        # 1) 连接 1 建连并接收第一句 + sessionResumptionUpdate 句柄
        asr.accept(np.full(1600, 0.2, dtype=np.float32))
        deadline = threading.Event()
        for _ in range(80):
            if sockets and asr._resume_handle == "handle-session-01" and not asr._flushing:
                break
            deadline.wait(0.02)
        assert asr._resume_handle == "handle-session-01"
        assert sockets[0].sent[0]["setup"]["sessionResumption"] == {}

        sockets[0].events.put((
            2,
            json.dumps({
                "serverContent": {
                    "inputTranscription": {"text": "第一段字幕。"},
                    "turnComplete": True,
                }
            }).encode("utf-8"),
        ))
        for _ in range(50):
            if asr.take_sentence_flag():
                break
            deadline.wait(0.02)
        assert asr.take_final(1) == ("第一段字幕。", "")

        # 2) 在连接 1 残留半包音频（<3200B）时收到 goAway（持续讲话且已到强制续接窗口），
        #    残包 + 握手期间新音频必须全部保序补发到连接 2，不丢字节
        asr.accept(np.full(800, 0.25, dtype=np.float32))  # 1600B 留在 _pcm_buf
        sockets[0].events.put((2, json.dumps({"goAway": {"timeLeft": "1s"}}).encode("utf-8")))
        for _ in range(80):
            if len(sockets) >= 2 and sockets[1].setup_seen.is_set():
                break
            deadline.wait(0.02)
        assert len(sockets) == 2
        assert sockets[0].closed
        assert sockets[1].sent[0]["setup"]["sessionResumption"] == {"handle": "handle-session-01"}

        # 连接 2 握手尚未 setupComplete 时持续喂入音频（1600B），放行后合并 3200B 完整送达
        asr.accept(np.full(800, 0.3, dtype=np.float32))
        sockets[1].may_open.set()
        assert sockets[1].got_audio.wait(2.0)
        for _ in range(50):
            if asr.take_sentence_flag():
                break
            deadline.wait(0.02)
        sent_bytes = sum(
            len(base64.b64decode(m["realtimeInput"]["audio"]["data"]))
            for m in sockets[1].sent
            if "realtimeInput" in m and "audio" in m["realtimeInput"]
        )
        assert sent_bytes == 3200
        assert asr.dropped_ms == 0.0
        assert asr.take_final(2) == ("续接后的完整字幕。", "")
    finally:
        for s in sockets:
            s.may_open.set()
        asr.close()


def test_expired_resumption_handle_falls_back_to_fresh_session_and_preserves_audio(monkeypatch):
    import websocket

    sockets: list[object] = []

    class Socket:
        def __init__(self, idx: int) -> None:
            self.idx = idx
            self.events: queue.Queue = queue.Queue()
            self.sent: list[dict] = []
            self.closed = False
            self.got_audio = threading.Event()

        def send(self, payload: str) -> None:
            obj = json.loads(payload)
            self.sent.append(obj)
            if "setup" in obj:
                if obj["setup"]["sessionResumption"].get("handle") == "expired-handle":
                    # 模拟句柄过期被服务端在 setup 阶段以 1008 拒绝
                    self.events.put((8, (1008).to_bytes(2, "big") + b"session handle not found"))
                else:
                    self.events.put((2, json.dumps({"setupComplete": {}}).encode("utf-8")))
            elif "realtimeInput" in obj and "audio" in obj["realtimeInput"]:
                self.got_audio.set()

        def recv_data(self, control_frame: bool = True):
            return self.events.get(timeout=3)

        def close(self) -> None:
            self.closed = True
            self.events.put((8, (1000).to_bytes(2, "big")))

    def fake_connect(*_args, **_kwargs):
        s = Socket(len(sockets) + 1)
        sockets.append(s)
        return s

    errors: list[str] = []
    monkeypatch.setattr(websocket, "create_connection", fake_connect)
    asr = build_asr(_cfg("en"), on_error=errors.append)
    asr._resume_handle = "expired-handle"
    try:
        asr.accept(np.full(1600, 0.25, dtype=np.float32))
        deadline = threading.Event()
        for _ in range(100):
            if len(sockets) >= 2 and sockets[1].got_audio.is_set():
                break
            deadline.wait(0.02)
        assert len(sockets) == 2
        assert sockets[0].sent[0]["setup"]["sessionResumption"] == {"handle": "expired-handle"}
        assert sockets[1].sent[0]["setup"]["sessionResumption"] == {}
        assert not asr._hard_failed
        assert errors == []
        assert asr.dropped_ms == 0.0
    finally:
        asr.close()


def test_send_failure_requeues_unsent_audio_and_hard_rotate_triggers_during_continuous_speech(monkeypatch):
    import websocket

    sockets: list[object] = []

    class FlakySocket:
        def __init__(self, idx: int) -> None:
            self.idx = idx
            self.events: queue.Queue = queue.Queue()
            self.sent: list[dict] = []
            self.closed = False
            self.got_audio = threading.Event()

        def send(self, payload: str) -> None:
            obj = json.loads(payload)
            if self.idx == 1 and "realtimeInput" in obj and "audio" in obj["realtimeInput"]:
                raise OSError("socket reset mid-send")
            self.sent.append(obj)
            if "setup" in obj:
                self.events.put((2, json.dumps({"setupComplete": {}}).encode("utf-8")))
            elif "realtimeInput" in obj and "audio" in obj["realtimeInput"]:
                self.got_audio.set()

        def recv_data(self, control_frame: bool = True):
            return self.events.get(timeout=3)

        def close(self) -> None:
            self.closed = True
            self.events.put((8, (1000).to_bytes(2, "big")))

    def fake_connect(*_args, **_kwargs):
        s = FlakySocket(len(sockets) + 1)
        sockets.append(s)
        return s

    monkeypatch.setattr(websocket, "create_connection", fake_connect)
    asr = build_asr(_cfg("en"))
    try:
        asr.warmup()
        deadline = threading.Event()
        for _ in range(50):
            if sockets and asr._opened and not asr._flushing:
                break
            deadline.wait(0.02)
        assert len(sockets) == 1

        # 连接 1 推音频中途抛错，未发出的 3200B 音频必须回队并由连接 2 完整送出
        asr._backoff.ok()
        asr.accept(np.full(1600, 0.3, dtype=np.float32))
        for _ in range(100):
            if len(sockets) >= 2 and sockets[1].got_audio.is_set():
                break
            deadline.wait(0.02)
        assert len(sockets) == 2
        audio_bytes = sum(
            len(base64.b64decode(m["realtimeInput"]["audio"]["data"]))
            for m in sockets[1].sent
            if "realtimeInput" in m and "audio" in m["realtimeInput"]
        )
        assert audio_bytes == PCM_CHUNK_BYTES

        # 持续讲话到达 SESSION_HARD_ROTATE_S 时强制轮换到连接 3
        with asr._state_lock:
            asr._opened_at -= SESSION_HARD_ROTATE_S + 1.0
            asr._audio_since_end = True
        asr.accept(np.full(800, 0.2, dtype=np.float32))
        for _ in range(100):
            if len(sockets) >= 3 and sockets[2].got_audio.is_set():
                break
            deadline.wait(0.02)
        assert len(sockets) == 3
    finally:
        asr.close()


@pytest.mark.parametrize("fail", [True, False])
def test_goaway_during_direct_send_preserves_pcm_order(monkeypatch, fail):
    asr = build_asr(_cfg())
    sent = []
    rotations = []
    monkeypatch.setattr(asr, "_kick_connect", lambda: rotations.append(asr._pending.take()))

    class Socket:
        def send(self, raw):
            # 发送 100ms 时收到强制续接，此时还有 20ms 在本地攒包。
            asr._handle({"goAway": {"timeLeft": "1s"}}, ws=self)
            if fail:
                raise OSError("send interrupted")
            sent.append(base64.b64decode(json.loads(raw)["realtimeInput"]["audio"]["data"]))

        def close(self):
            pass

    asr._ws = Socket()
    asr._alive = asr._opened = True
    pcm = np.linspace(-0.5, 0.5, 1920, dtype=np.float32)
    asr.accept(pcm)
    assert len(rotations) == 1
    assert b"".join(sent + rotations[0]) == (pcm * 32767).astype("<i2").tobytes()
    assert asr.dropped_ms == 0


@pytest.mark.parametrize("failed_index", [0, 1])
def test_goaway_during_tail_retries_only_unsent_frames(monkeypatch, failed_index):
    asr = build_asr(_cfg())
    retried = []
    sent = []
    monkeypatch.setattr(asr, "_kick_connect", lambda: retried.extend(asr._pending.take()))

    class Socket:
        def send(self, raw):
            if len(sent) == failed_index:
                asr._handle({"goAway": {"timeLeft": "1s"}}, ws=self)
                raise OSError("interrupted")
            sent.append(base64.b64decode(json.loads(raw)["realtimeInput"]["audio"]["data"]))

        def close(self):
            pass

    asr._ws = Socket()
    asr._alive = asr._opened = True
    pcm = np.full(320, 0.5, dtype=np.float32)
    asr.accept(pcm)
    asr.notify_speech_end()
    assert sent + retried == [(pcm * 32767).astype("<i2").tobytes(), b""]


def test_old_socket_cannot_poison_resumption(monkeypatch):
    errors = []
    asr = build_asr(_cfg(), on_error=errors.append)
    monkeypatch.setattr(asr, "_kick_connect", lambda: None)

    class OldSocket:
        def recv_data(self, control_frame):
            asr._handle({"goAway": {"timeLeft": "1s"}}, ws=self)
            return 8, (1008).to_bytes(2, "big") + b"old session ended"

        def close(self):
            pass

    ws = asr._ws = OldSocket()
    asr._alive = asr._opened = True
    asr._resume_handle = "valid"
    asr._receive(ws)
    assert asr._ws is None
    asr._handle({"error": {"code": 403}}, ws=ws)
    asr._handle({"serverContent": {"inputTranscription": {"text": "过期"}}}, ws=ws)
    assert not asr._hard_failed
    assert asr._resume_handle == "valid"
    assert not asr.take_sentence_flag()
    assert not errors


def test_live_caption_routing_and_zh_monotonic_split():
    for lang in ("en", "zh", "ja"):
        for mt in ("deepseek", "tencent_mt"):
            c = _cfg(lang)
            c.mode = "interp"
            c.mt.provider = mt
            assert caps.uses_live_caption_units(c) is True

    for mt in ("baidu", "llamacpp", "passthrough"):
        c = _cfg("en")
        c.mode = "interp"
        c.mt.provider = mt
        assert caps.uses_live_caption_units(c) is False

    c_asr = _cfg("en")
    c_asr.mode = "asr"
    c_asr.mt.provider = "deepseek"
    assert caps.uses_live_caption_units(c_asr) is False

    # 非 gemini 引擎行为保持不变
    c_volc = _cfg("zh")
    c_volc.asr.provider = "volc"
    c_volc.mode = "interp"
    c_volc.mt.provider = "deepseek"
    assert caps.uses_live_caption_units(c_volc) is False

    c_qwen = _cfg("ja")
    c_qwen.asr.provider = "qwen_cloud_asr"
    c_qwen.mode = "interp"
    c_qwen.mt.provider = "deepseek"
    c_qwen.mt.target_lang = "zh"
    assert caps.uses_live_caption_units(c_qwen) is False

    # 中文单调切分：前一块 >=24 字在逗号后出现新字即切出，后续继续增长前一块长度不回缩
    c_zh = _cfg("zh")
    c_zh.mt.provider = "deepseek"
    full = "如果我们把所有资源都集中在单一的防线上面而没有任何冗余，一旦发生极端突发情况，整个系统就会立刻陷入瘫痪。"
    p1 = "如果我们把所有资源都集中在单一的防线上面而没有任何冗余，一旦发生"
    u1 = live_caption_units(p1, c_zh)
    u2 = live_caption_units(full, c_zh)
    assert len(u1) == 2 and len(u2) >= 2
    assert u2[0] == u1[0]


def test_engine_backfills_gemini_multi_unit_caption_backlog(monkeypatch):
    import echobridge.engine as eng_mod

    monkeypatch.setattr(eng_mod, "build_asr", lambda *_a, **_k: SimpleNamespace(name="gemini_transcribe"))
    cfg = _cfg("en")
    cfg.mode = "interp"
    cfg.mt.provider = "deepseek"
    eng = Engine(cfg, lambda _ev: None)
    eng._live_caption_done = False

    u0 = "I'm Dr. Steven Kapetzky. A cardiologist at Mayo Clinic."
    u1 = "In this video, we'll cover the basics. What is it?"
    eng._offer_live_caption(Event("partial", 1, u0 + " In this video, we'll", meta={"vid": 1}))
    assert [(j.row, j.index, j.source, j.final) for j in eng._live_caption_backlog] == [
        (1, 0, u0, True),
    ]
    assert eng._live_caption_job is not None and eng._live_caption_job.index == 1

    # 英译中审计路径定稿由主翻译队列收敛（0ms 缓存晋升/缺块补齐/整行终译），
    # 新行开场后的迟到旧行 final 不再塞回 backlog 与主队列打架。
    u0_fixed = "I'm Dr. Stephen Kopecky, a cardiologist at Mayo Clinic. We help."
    eng._offer_live_caption(Event("partial", 2, "The symptoms, diagnosis, and treatment.", meta={"vid": 1}))
    eng._offer_live_caption(
        Event("final", 1, u0_fixed + " " + u1, meta={"vid": 2, "rev": 1})
    )
    assert (1, 0, u0_fixed, True) not in [
        (j.row, j.index, j.source, j.final) for j in eng._live_caption_backlog
    ]


def test_panel_and_overlay_align_merged_sentences_without_drift_or_ellipsis(qapp):
    """复现 eng 医学.mp4 场景：逐块有精准译文，整行终译合句后两边不拉链错位、无 …、无重复兜底块。"""
    from echobridge.ui import overlay as ov_mod
    from echobridge.ui.panel import ControlPanel

    cfg = _cfg("en")
    cfg.mode = "interp"
    cfg.mt.provider = "deepseek"
    cfg.ui.motion = "off"
    cfg.ui.overlay_width = 1200
    cfg.ui.overlay_height = 360

    panel = ControlPanel(cfg)
    ov = ov_mod.Overlay(cfg)
    ov.history = 4
    ov.show()
    qapp.processEvents()

    u0 = "I'm Dr. Stephen Kopecky, a cardiologist at Mayo Clinic. In this video, we'll cover CAD."
    u1 = "What is it? Who gets it?"
    src = f"{u0} {u1}"
    t0 = "我是Mayo Clinic的心脏科医生Stephen Kopecky医生。在本视频中，我们将介绍CAD。"
    t1 = "它是什么？谁会得这种病？"
    # 整行终译将前 3 句合译为 2 句（总共 3 句 != 原文 4 句），若走比例硬切会拉链错位
    whole_merged = (
        "我是Mayo Clinic心脏科医生Stephen Kopecky，本视频介绍CAD。它是什么？谁会得这种病？"
    )

    events = [
        Event("final", 1, src, meta={"rev": 1, "seq": 1, "vid": 1, "seg": 1}),
        Event(
            "draft_translation",
            1,
            "我是Mayo Clinic的心脏科医生",
            meta={
                "rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 2,
                "cover_text": src, "stream_preview": 10, "caption_index": 0, "caption_source": u0, "seg": 1,
            },
        ),
        Event(
            "draft_translation",
            1,
            t0,
            meta={
                "rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 3,
                "cover_text": src, "caption_index": 0, "caption_source": u0,
                "caption_only": True, "caption_committed": True, "seg": 1,
            },
        ),
        Event(
            "draft_translation",
            1,
            t1,
            meta={
                "rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 4,
                "cover_text": src, "caption_index": 1, "caption_source": u1,
                "caption_only": True, "caption_committed": True, "seg": 1,
            },
        ),
        Event(
            "translation",
            1,
            whole_merged,
            meta={
                "rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 5,
                "cover_text": src, "seg": 1,
            },
        ),
    ]
    for ev in events:
        panel.apply_event(ev)
        ov.apply_event(ev)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()

    ov_rows = [(r.caption[0], r.caption[2]) for r in ov._visible_rows()]
    pn_rows = [(" ".join(it.src.text().split()), " ".join(it.dst.text().split())) for it in panel._flat]
    assert ov_rows == [(u0, t0), (u1, t1)]
    assert pn_rows == [(u0, t0), (u1, t1)]

    # 若第 2 块尚无句块译文、整行终译又合句拆不动 → 两边同步收敛为 1 对 1 整行双语块，无 … 且无空原文兜底块
    cfg2 = _cfg("en")
    cfg2.mode = "interp"
    cfg2.mt.provider = "deepseek"
    cfg2.ui.motion = "off"
    panel2 = ControlPanel(cfg2)
    ov2 = ov_mod.Overlay(cfg2)
    ov2.history = 4
    ov2.show()
    for ev in events[:3] + [events[4]]:
        panel2.apply_event(ev)
        ov2.apply_event(ev)
    panel2._flush_dirty()
    ov2._flush_dirty()
    ov2._flush_layout()
    qapp.processEvents()

    ov2_rows = [(r.caption[0], r.caption[2]) for r in ov2._visible_rows()]
    pn2_rows = [(" ".join(it.src.text().split()), it.dst.text().replace("\n", "")) for it in panel2._flat]
    assert ov2_rows == [(src, whole_merged)]
    assert pn2_rows == [(src, whole_merged)]

    panel.close()
    ov.close()
    panel2.close()
    ov2.close()



# ------------------------------------------------------------------ 话轮归属与中译英对齐回归
def test_interleaved_turn_ownership_without_duplicate_or_draft_loss():
    # 新话轮草稿先到（间隔 > 0.35s），上一话轮定稿后到：
    # 1) 不应把上一话轮归属清掉导致串行；
    # 2) 上一话轮迟到定稿通过 sink 回填 seg 1，且不能抹掉 seg 2 已到达的草稿。
    asr = build_asr(_cfg("zh"))
    late: list[tuple[int, str, str]] = []
    asr.bind_final_sink(lambda seg, src, dst: late.append((seg, src, dst)))

    asr.set_segment(1)
    asr._handle({"serverContent": {"interimInputTranscription": {"text": "第一句话快说完了"}}})
    assert asr.take_final(1) is None
    # 旧段进入 awaiting 后，清空残余草稿避免下一段继承
    assert asr._current_text() == ""

    asr.set_segment(2)
    # 模拟 0.6s 后新话轮草稿先到（超过旧代码 0.35s 阈值）
    with asr._final_lock:
        asr._awaiting = deque([(1, asr._awaiting[0][1] - 0.6)])
        asr._sync_awaiting_locked()
    asr._handle({"serverContent": {"interimInputTranscription": {"text": "第二句话先到了"}}})
    assert asr._current_text() == "第二句话先到了"

    # 上一话轮迟到定稿到达 -> 准确回填 seg 1，不进 _turns，且保留 seg 2 草稿
    asr._handle({"serverContent": {"inputTranscription": {"text": "第一句话说完了。"}}})
    assert late == [(1, "第一句话说完了。", "")]
    assert not asr.take_sentence_flag()
    assert asr._current_text() == "第二句话先到了"


def test_gemini_zh_audit_dedupes_single_unit_final_and_drops_stale_draft(tmp_path, monkeypatch):
    import echobridge.engine as eng_mod
    from echobridge.metrics import MtAudit

    monkeypatch.setattr(eng_mod, "build_asr", lambda *_a, **_k: SimpleNamespace(name="gemini_transcribe"))
    cfg = _cfg("zh")
    cfg.mode = "interp"
    cfg.mt.provider = "deepseek"
    assert caps.uses_gemini_zh_audit(cfg) is True
    cfg_en = _cfg("en")
    cfg_en.mode = "interp"
    cfg_en.mt.provider = "deepseek"
    assert caps.uses_gemini_zh_audit(cfg_en) is False

    eng = Engine(cfg, lambda _ev: None)
    eng._live_caption_done = False
    eng._mt_audit = MtAudit(tmp_path, "deepseek", 1, prefix="gemini-mt", asr="gemini_transcribe")
    assert eng._mt_audit.path.name.startswith("gemini-mt-")

    # 1) 单块定稿由主翻译队列处理，不应重复排入 _live_caption_job，同时清除同行的待发草稿
    eng._offer_live_caption(Event("partial", 1, "如果没有谎言，恐怕", meta={"vid": 1, "rev": 0}))
    assert eng._live_caption_job is not None and eng._live_caption_job.row == 1
    eng._book.get(1).apply_source("如果没有谎言，恐怕就会没有犯罪。")
    eng._offer_live_caption(Event("final", 1, "如果没有谎言，恐怕就会没有犯罪。", meta={"vid": 2, "rev": 1}))
    assert eng._live_caption_job is None
    assert not eng._live_caption_backlog

    # 2) 同行已出 rev=1 定稿后，迟到 rev=0 草稿不得再入句块通道
    eng._offer_live_caption(Event("partial", 1, "如果没有谎言，恐怕", meta={"vid": 3, "rev": 0}))
    assert eng._live_caption_job is None


def test_gemini_zh_overlay_and_panel_preserve_translation_on_revision_and_audit_paints(qapp, tmp_path):
    from echobridge.metrics import MtAudit
    from echobridge.ui import overlay as ov_mod
    from echobridge.ui.mt_paint_audit import MtPaintAudit
    from echobridge.ui.panel import ControlPanel

    cfg = _cfg("zh")
    cfg.mode = "interp"
    cfg.mt.provider = "deepseek"
    cfg.ui.motion = "off"
    cfg.ui.overlay_width = 1200
    cfg.ui.overlay_height = 267

    panel = ControlPanel(cfg)
    ov = ov_mod.Overlay(cfg)
    panel.resize(780, 820)
    ov.resize(1200, 267)
    panel.show()
    ov.show()
    qapp.processEvents()

    ledger = MtAudit(tmp_path, "deepseek", 1, prefix="gemini-mt", asr="gemini_transcribe")
    paint_audit = MtPaintAudit(qapp, ledger, panel, ov)

    # 先让 Row 1 出现可读译文
    e1 = Event("partial", 1, "如果没有谎言，恐怕就会", meta={"vid": 1, "seg": 1, "rev": 0})
    e2 = Event(
        "draft_translation",
        1,
        "If there were no lies, probably",
        meta={
            "rev": 0, "src_rev": 0, "cover_rev": 0, "attach_rev": 0, "seq": 1, "seg": 1,
            "caption_index": 0, "caption_source": "如果没有谎言，恐怕", "caption_only": True,
            "cover_text": "如果没有谎言，恐怕就会",
        },
    )
    for ev in (e1, e2):
        paint_audit.observe(ev)
        panel.apply_event(ev)
        ov.apply_event(ev)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert ov._blocks[1][0].caption[2] == "If there were no lies, probably"

    # 定稿微改字（"如果没有" -> "倘若没有"）：DraftHandoff 保留已有可读译文，不闪回 `…`
    e3 = Event("final", 1, "倘若没有谎言，恐怕就会没有犯罪。", meta={"vid": 2, "seg": 1, "rev": 1, "seq": 2})
    paint_audit.observe(e3)
    panel.apply_event(e3)
    ov.apply_event(e3)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert ov._blocks[1][0].caption[2] == "If there were no lies, probably"
    assert ov._blocks[1][0].caption[2] != "…"
    assert "If there were no lies" in panel._blocks[1][0].dst.text()

    # 迟到的 rev=0 未提交草稿不得覆盖，终译到达后整包替换为终稿并触发双窗口绘制审计
    e_final = Event(
        "translation",
        1,
        "If there were no lies, there would probably be no crime.",
        meta={"rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 3, "seg": 1,
              "cover_text": "倘若没有谎言，恐怕就会没有犯罪。"},
    )
    paint_audit.observe(e_final)
    panel.apply_event(e_final)
    ov.apply_event(e_final)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert ov._blocks[1][0].caption[2] == "If there were no lies, there would probably be no crime."
    assert ov._blocks[1][0].caption[3] is False
    assert "no crime." in panel._blocks[1][0].dst.text()

    paint_audit.close()
    panel.close()
    ov.close()



def test_gemini_zh_final_aligns_comma_split_sentences_and_holds_punctuation_resplit(qapp):
    """流式阶段中文长句按逗号单调拆块，定稿后终译沿用原文块，零 … 零重复块。"""
    from echobridge.ui import overlay as ov_mod
    from echobridge.ui.panel import ControlPanel

    cfg = _cfg("zh")
    cfg.mode = "interp"
    cfg.mt.provider = "deepseek"
    cfg.ui.motion = "off"
    cfg.ui.overlay_width = 1200
    cfg.ui.overlay_height = 360

    panel = ControlPanel(cfg)
    ov = ov_mod.Overlay(cfg)
    ov.history = 4
    panel.show()
    ov.show()
    qapp.processEvents()

    # 1) 标点定型把 2 块重切为 7 块时，DraftHandoff 保留已有可读译文，不回退成 `…`
    p_before = "还是会有差距, 会不会有匮乏?匮乏不是没有谎言就可以消失的, 会不会有嫉妒? 人会不会愤怒? 会不会有仇恨? 这些都是消除不了的。"
    p_after = "还是会有差距。会不会有匮乏？匮乏不是没有谎言就可以消失的。会不会有嫉妒？人会不会愤怒？会不会有仇恨？这些都是消除不了的。"
    for ev in (
        Event("partial", 6, p_before, meta={"vid": 1, "seg": 6, "rev": 0}),
        Event(
            "draft_translation",
            6,
            "There would still be gaps. Would there be scarcity?",
            meta={
                "rev": 0, "src_rev": 0, "cover_rev": 0, "attach_rev": 0, "seq": 1, "seg": 6,
                "caption_index": 0, "caption_source": "还是会有差距, 会不会有匮乏?",
                "caption_only": True, "caption_committed": True, "cover_text": p_before,
            },
        ),
    ):
        panel.apply_event(ev)
        ov.apply_event(ev)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert ov._blocks[6][0].caption[2] == "There would still be gaps. Would there be scarcity?"

    # 标点改写 partial + 同文 final 到达 -> 不闪回 `…`
    for ev in (
        Event("partial", 6, p_after, meta={"vid": 2, "seg": 6, "rev": 0}),
        Event("final", 6, p_after, meta={"vid": 2, "seg": 6, "rev": 1, "seq": 2}),
    ):
        panel.apply_event(ev)
        ov.apply_event(ev)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert ov._blocks[6][0].caption[2] == "There would still be gaps. Would there be scarcity?"

    # 2) 中文逗号单调拆成 3 块，整行终译为 2 句，双窗口均沿用原文 3 块，无 `…` 无兜底块
    src9 = "我认为罪恶永远会自行找到出路。你只要仍然会愤怒，仍然会嫉妒，仍然想要不属于你的东西，不能说谎，你一定能够想到方法去得到。"
    dst9 = (
        "I think evil will always find its own way out. "
        "As long as you still get angry, still get jealous, still want things that don't belong to you, "
        "even if you can't lie, you'll definitely find a way to get them."
    )
    assert len(live_caption_units(src9, cfg)) == 3
    for ev in (
        Event("final", 9, src9, meta={"vid": 1, "seg": 9, "rev": 1, "seq": 1}),
        Event("translation", 9, dst9, meta={"rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 2, "seg": 9, "cover_text": src9}),
    ):
        panel.apply_event(ev)
        ov.apply_event(ev)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()

    ov9 = [(r.caption[0], r.caption[2], r.caption[3]) for r in ov._blocks[9]]
    pn9 = [(" ".join(it.src.text().split()), " ".join(it.dst.text().split())) for it in panel._blocks[9]]
    assert [s for s, _, _ in ov9] == live_caption_units(src9, cfg)
    assert [s for s, _ in pn9] == live_caption_units(src9, cfg)
    assert " ".join(d for _, d, _ in ov9) == dst9
    assert " ".join(d for _, d in pn9) == dst9
    assert all(not draft and dst and dst != "…" for _s, dst, draft in ov9)
    assert all(s and d for s, d in pn9)

    panel.close()
    ov.close()



@pytest.mark.parametrize("mode", ["VERBATIM", "SMART"])
@pytest.mark.parametrize("src,dst", [
    (
        "感谢主持人的介绍，特别荣幸能够参加今天的会议。这个题目是在我们反复核对了三遍之后确定的。",
        "Thank you for the introduction. It is an honor to attend today's meeting. "
        "We settled on the topic after checking it three times.",
    ),
    (
        "我们首先看看今天的安排。接下来我们讨论老师们提出的几个具体问题。最后大家一起回顾讨论的成果。",
        "Let's start with today's agenda. Next we will discuss the questions raised by the teachers, "
        "and finally review the results of the discussion together.",
    ),
    (
        "第一项是支持国际交流。第二项是为更多年轻的研究人员提供资金。第三项是做好年度报告。",
        "Our priorities are to support international exchanges and provide funding for more young "
        "researchers and produce a comprehensive annual report for the entire organization.",
    ),
    (
        "首先让我们听一听同学们对于这一次国际交流活动的想法，然后请各位带队老师谈一谈今年的计划，最后再一起讨论。",
        "First let us hear what the students think of the international exchange, "
        "then we will ask the teachers to present their plans for this year, and finally we can discuss.",
    ),
], ids=["split", "merged", "continuous", "long-clause"])
def test_gemini_zh_unequal_sentences_keep_final_bilingual_in_both_views(qapp, mode, src, dst):
    import re
    from echobridge.ui.overlay import Overlay
    from echobridge.ui.panel import ControlPanel

    cfg = _cfg("zh")
    cfg.mode = "interp"
    cfg.mt.provider = "deepseek"
    cfg.gemini_transcribe.mode = mode
    cfg.ui.motion = "off"
    panel, ov = ControlPanel(cfg), Overlay(cfg)
    try:
        for view in (panel, ov):
            view.show()
            view.apply_event(Event("final", 1, src, meta={"vid": 1, "rev": 1, "seq": 1, "seg": 1}))
            view.apply_event(Event("translation", 1, dst, meta={
                "rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 2, "seg": 1, "cover_text": src,
            }))
        for width in (1100, 560):
            for view in (panel, ov):
                view.resize(width, 400)
                view._reflow(1)
                view._flush_dirty()
            ov._flush_layout()
            qapp.processEvents()
            labels = [(r.src.text(), r.dst.text()) for r in panel._blocks[1]]
            captions = [(r.caption[0], r.caption[2]) for r in ov._blocks[1]]
            assert len(labels) == len(captions) > 1
            assert all(not r.caption[3] for r in ov._blocks[1])
            for blocks in (labels, captions):
                assert all(s.strip() and t.strip() not in ("", "…") for s, t in blocks)
                assert "".join("".join(s.split()) for s, _ in blocks) == "".join(src.split())
                assert " ".join(" ".join(t.split()) for _, t in blocks) == dst
            assert [re.sub(r"\s+", "", t) for _, t in labels] == [re.sub(r"\s+", "", t) for _, t in captions]
    finally:
        panel.close()
        ov.close()


def test_gemini_zh_final_reuses_only_complete_matching_parts():
    from echobridge.ui.caption import CaptionPart, final_caption_layout

    cfg = _cfg("zh")
    cfg.mode = "interp"
    cfg.mt.provider = "deepseek"
    src = "第一项。我们还要仔细检查所有报告中的数字。"
    units = live_caption_units(src, cfg)
    first = "First, look at the results of this year's independent review."
    rest = "Please check the figures. Check all the reports."
    dst = first + " " + rest
    parts = {0: CaptionPart(units[0], first, False, 1)}
    # 即使首块比例悬殊，已确认的译文原样保留，不会重复出现在下一块。
    assert final_caption_layout(cfg, src, src, dst, units, units, parts)[2] == [first, rest]
    parts[1] = CaptionPart("我们还要仔细检查", "We should also check", False, 2)
    assert final_caption_layout(cfg, src, src, dst, units, units, parts)[2] == [first, rest]
    parts[1] = CaptionPart(units[1], "We should also check the figures in every report.", False, 3)
    assert final_caption_layout(cfg, src, src, dst, units, units, parts)[2] == []


def test_gemini_zh_revised_english_preserves_contrast_and_short_merged_sentences():
    from echobridge.ui.caption import final_caption_layout

    cfg = _cfg("zh")
    cfg.mode = "interp"
    cfg.mt.provider = "deepseek"
    src = "大家可以报名。也可以直接来。"
    dst = "Sign up or drop in."
    units = live_caption_units(src, cfg)
    assert final_caption_layout(cfg, src, src, dst, units, units, {}) == (units, units, ["Sign up", "or drop in."])

    src = "如果能够把我们学到的理论和日常实践结合起来当然就更好了，但是我们今天不妨先从比较简单的内容开始。"
    dst = "Combining theory and practice, of course, would be even better, but let's start with something easy today."
    units = live_caption_units(src, cfg)
    assert len(units) == 2
    targets = final_caption_layout(cfg, src, src, dst, units, units, {})[2]
    assert targets == ["Combining theory and practice, of course, would be even better,",
                       "but let's start with something easy today."]


def test_gemini_zh_overlay_final_keeps_live_blocks_and_visible_tail(qapp):
    """后一行已入场，终译到达仍保留前一行 3 块及尾块可见槽位。"""
    from echobridge.ui import overlay as ov_mod

    cfg = _cfg("zh")
    cfg.mode = "interp"
    cfg.mt.provider = "deepseek"
    cfg.ui.motion = "off"
    cfg.ui.overlay_width = 1200
    cfg.ui.overlay_height = 267

    ov = ov_mod.Overlay(cfg)
    ov.resize(1200, 267)
    ov.show()
    qapp.processEvents()

    src11 = "我认为罪恶永远会自行找到出路。你只要仍然会愤怒，仍然会嫉妒，仍然想要不属于你的东西，不能说谎，你一定能够想到方法去得到。"
    dst11 = (
        "I think evil will always find its own way out. "
        "As long as you still get angry, still get jealous, still want things that don't belong to you—"
        "if you can't lie, you'll definitely find a way to get them."
    )
    ov.apply_event(Event("partial", 11, src11, meta={"vid": 1, "seg": 11, "rev": 0}))
    ov.apply_event(Event("final", 11, src11, meta={"vid": 2, "seg": 11, "rev": 1, "seq": 1}))
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert len(ov._blocks[11]) == 3

    # 新行 12 入场，使得 Row 11 仅剩第 3 块可见
    ov.apply_event(Event("partial", 12, "对方说", meta={"vid": 1, "seg": 12, "rev": 0}))
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    ov._visible_ids = {id(ov._blocks[11][2]), id(ov._blocks[12][0])}

    tail = ov._blocks[11][2]
    ov.apply_event(
        Event(
            "translation",
            11,
            dst11,
            meta={"rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 2, "seg": 11, "cover_text": src11},
        )
    )
    ov._flush_dirty()
    assert [r.caption[0] for r in ov._blocks[11]] == live_caption_units(src11, cfg)
    assert ov._blocks[11][2] is tail and id(tail) in ov._visible_ids
    ov.close()


def test_smart_disjoint_final_matches_live_drafts_once():
    cfg = _cfg()
    cfg.gemini_transcribe.mode = "SMART"
    asr = build_asr(cfg)
    previous = "第一轮的发言已经完整记录并确认，本段不应当在主持人讲话的时候再次送译。" * 3
    sentence = "好，感谢反方辩手。接下来有请正方进行总结陈词。"

    def receive(key, text):
        asr._handle({"serverContent": {key: {"text": text}}})

    receive("inputTranscription", previous)
    for draft in ("好的，感谢反方辩手，接下来", "好的，感谢反方辩手，接下来有请。"):
        receive("interimInputTranscription", draft)
    receive("inputTranscription", sentence)
    receive("inputTranscription", sentence)
    receive("inputTranscription", sentence + " 请。")
    assert list(asr._turns) == [previous, sentence, "请。"]


def test_smart_unrelated_draft_or_replayed_history_does_not_start_turn():
    cfg = _cfg()
    cfg.gemini_transcribe.mode = "SMART"
    joined = "之前的历史记录完整保留。"
    sentence = "感谢反方辩手，接下来有请正方发言。"
    for old, draft in ((joined * 6, "这段新的草稿说的是另一件事"),
                       (joined * 6 + sentence, sentence)):
        asr = build_asr(cfg)
        for key, value in (("inputTranscription", old),
                           ("interimInputTranscription", draft[:-2]),
                           ("interimInputTranscription", draft),
                           ("inputTranscription", sentence)):
            asr._handle({"serverContent": {key: {"text": value}}})
        assert list(asr._turns) == [old]


@pytest.mark.parametrize("mode", ["SMART", "VERBATIM"])
def test_stable_draft_prefix_keeps_native_punctuation_and_final_correction(mode):
    cfg = _cfg()
    cfg.gemini_transcribe.mode = mode
    asr = build_asr(cfg)
    prefix = "今天的气温最低为 12 度，出门前请记得加衣！"
    draft = "接下来为大家介绍今晚到明天清晨各地区的天气变化情况"
    final = "接下来为大家介绍今夜到明天清晨各地区的天气变化情况。"
    for tail in ("很", "很大", "很大。还有"):
        asr._handle({"serverContent": {"interimInputTranscription": {"text": prefix + draft + tail}}})
    asr._handle({"serverContent": {"inputTranscription": {"text": final}}})
    assert list(asr._turns) == [prefix + final]
    if mode == "SMART":
        asr._handle({"serverContent": {"inputTranscription": {"text": final + "明天见。"}}})
        assert list(asr._turns) == [prefix + final, "明天见。"]


@pytest.mark.parametrize("case", ["duplicate", "partial", "edit", "repeated", "awaiting", "resume", "reset"])
def test_draft_protection_skips_uncertain_evidence(case):
    cfg = _cfg()
    cfg.gemini_transcribe.mode = "VERBATIM"
    asr = build_asr(cfg)
    intro = "首先了解这一种药物的临床试验和随访结果。"
    body = "接下来请听研究人员详细讲解整个过程"
    if case == "duplicate":
        asr._last_emitted_final = intro
    if case == "partial":
        intro = intro[:-1] + "，"
    if case == "repeated":
        intro = body + "。" + intro
    for i in range(3):
        value = intro + body + "和数据"[:i]
        if case == "edit" and i == 1:
            value = value.replace("临床", "对照")
        asr._handle({"serverContent": {"interimInputTranscription": {"text": value}}})
    if case == "awaiting":
        asr.take_final(1)
    if case == "resume":
        asr._just_resumed = True
    if case == "reset":
        asr._handle({"serverContent": {"turnComplete": True}})
    asr._handle({"serverContent": {"inputTranscription": {"text": body}}})
    assert list(asr._turns) == [body]


def test_speech_progress_requires_repeated_or_sustained_stalls():
    watch = _SpeechProgress()
    for idx in range(100):
        assert not watch.observe_level(400 + 800 * (idx % 2), idx / 10)
    for idx in range(60):
        if idx % 20 == 0:
            watch.progress()
        slow = watch.observe_level(400 + 800 * (idx % 2), 10 + idx / 10)
    assert slow
    watch = _SpeechProgress()
    watch.progress()
    for idx in range(63):
        slow = watch.observe_level(400 + 800 * (idx % 2), idx / 10)
        if idx == 35:
            assert watch.suspect and not slow
    assert slow and not watch.at_pause()
    for i in range(3):
        watch.observe_level(150, 7 + i / 10)
    assert watch.at_pause()


@pytest.mark.parametrize("case", ["silence", "steady", "catchup", "healthy"])
def test_speech_progress_ignores_noise_silence_fast_flush_and_healthy_input(case):
    watch = _SpeechProgress()
    watch.progress()
    for i in range(150):
        level = {"silence": 15, "steady": 680}.get(case, 400 + 800 * (i % 2))
        if case == "healthy" and i % 10 == 0:
            watch.progress()
        assert not watch.observe_level(level, i / (100 if case == "catchup" else 10))


@pytest.mark.parametrize("case", ["confirmed", "timeout", "idle", "resumed", "draft", "pending_text", "setup_error", "goaway"])
def test_recovery_keeps_pending_order_and_only_switches_on_clean_turn(monkeypatch, case):
    asr = build_asr(_cfg())
    asr._resume_handle = "existing"
    asr._alive = asr._opened = asr._recovering = True
    sent = []
    closed = []

    class Socket:
        def send(self, frame):
            obj = json.loads(frame)
            if "setup" in obj:
                assert obj["setup"]["sessionResumption"] == {}
                return
            sent.append((self, obj["realtimeInput"]))

        def recv(self):
            return '{"error": {}}' if case == "setup_error" else '{"setupComplete": {}}'

        def settimeout(self, timeout):
            pass

        def close(self):
            closed.append(self)

    old, new = Socket(), Socket()
    asr._ws = old
    if case in ("idle", "resumed", "draft"):
        asr._handle({"voiceActivity": {"type": "ACTIVITY_END"}}, ws=old)
        if case == "resumed":
            asr._handle({"voiceActivity": {"type": "ACTIVITY_START"}}, ws=old)
        elif case == "draft":
            asr._handle({"serverContent": {"interimInputTranscription": {"text": "还在说"}}}, ws=old)
    monkeypatch.setattr(asr, "_dial", lambda: new)
    monkeypatch.setattr(asr, "_receive", lambda ws: None)

    def cut(timeout):
        assert asr._standby_for is old
        asr._flushing = asr._connecting = True
        asr._cut.set()
        asr._pending.push(b"first")
        asr._pending.mark_end()
        asr._pending.push(b"last")
        return True

    def drain(timeout):
        assert timeout == (0.65 if case == "idle" else 3.5)
        if case in ("timeout", "idle", "resumed", "draft"):
            return False
        if case == "goaway":
            asr._handle({"goAway": {"timeLeft": "30s"}}, ws=old)
        content = {"inputTranscription": {"text": "上一段完成。"}, "turnComplete": True}
        if case == "pending_text":
            content["interimInputTranscription"] = {"text": "仍在讲话"}
        asr._handle({"serverContent": content}, ws=old)
        return True

    monkeypatch.setattr(asr._cut, "wait", cut)
    monkeypatch.setattr(asr._drain_done, "wait", drain)
    asr._recover(old)
    switched = case == "confirmed"
    assert asr.recovery_count == int(switched)
    assert asr._ws is (new if switched else old)
    assert closed == [old if switched else new]
    assert not asr._recovering and not asr._flushing and not asr._connecting
    if case == "setup_error":
        assert not sent
        return
    end = {"audioStreamEnd": True}
    assert sent == [(old, end), (asr._ws, asr.audio_frame(b"first")["realtimeInput"]),
                    (asr._ws, end), (asr._ws, asr.audio_frame(b"last")["realtimeInput"])]
    if switched:
        asr._handle({"serverContent": {"inputTranscription": {"text": "迟到的旧包。"}}}, ws=old)
        assert list(asr._turns) == ["上一段完成。"]
        assert not asr._resume_handle


@pytest.mark.parametrize("reason", ["clean", "already_ended", "waiting", "goaway", "english"])
def test_standby_does_not_interrupt_a_pending_boundary(monkeypatch, reason):
    asr = build_asr(_cfg("en" if reason == "english" else "zh"))
    asr._ws = asr._standby_for = object()
    asr._alive = asr._opened = asr._recovering = True
    asr._audio_since_end = reason != "already_ended"
    asr._rotate_needed = reason == "goaway"
    if reason == "waiting":
        asr._awaiting.append((5, 0.0))
    monkeypatch.setattr(asr._progress, "sent", lambda pcm, now: True)
    monkeypatch.setattr(asr._progress, "at_pause", lambda: True)
    monkeypatch.setattr(asr._progress, "still_slow", lambda now: True)
    asr._watch_sent(asr._ws, b"frame")
    assert asr._flushing == asr._connecting == asr._cut.is_set() == (reason == "clean")


def test_recovery_expires_after_recognition_resumes():
    watch = _SpeechProgress()
    watch.progress()
    for idx in range(65):
        watch.observe_level(400 + 800 * (idx % 2), idx / 10)
    assert watch.still_slow(7)
    for idx in range(65, 120):
        if idx % 7 == 0:
            watch.progress()
        watch.observe_level(400 + 800 * (idx % 2), idx / 10)
    assert not watch.still_slow(12)


def _chinese_turns(monkeypatch):
    from echobridge.mt import interpreting as ip
    cfg = _cfg()
    cfg.mode = "interp"
    cfg.mt.provider = "deepseek"
    cfg.gemini_transcribe.auto_language = True
    events = []
    eng = Engine(cfg, events.append)
    eng._asr = asr = build_asr(cfg)
    eng._interpreter = ip.Session(ip.Boundaries(None, "zh", "en", ""))
    asr.bind_final_sink(eng._on_asr_final)
    monkeypatch.setattr(asr, "accept", lambda block: asr._current_text())
    eng._vad = SimpleNamespace(in_speech=True, reset=lambda: None,
                               process=lambda *_: VadResult(speech=True, db=-20))
    eng._begin(0, 0)

    def step(t, text="", draft=False):
        if text:
            key = "interimInputTranscription" if draft else "inputTranscription"
            asr._handle({"serverContent": {key: {"text": text}}})
        eng._process(Frame(round(t * 50), t, np.zeros(320, dtype=np.float32)), t, 0)

    return eng, events, step


@pytest.mark.parametrize("head,preview,tail", [
    ("先了解一件", "事情，大家", "事情，大家要认真听。"),
    ("我们应该怎样提高效", "效率？", "率？接下来介绍方法。"),
    ("请检查原材", "料的质量", "料的质量。"),
    ("每家都要重", "重新检查", "重新检查。"),
])
def test_gemini_open_chinese_final_continues_without_splitting_or_losing_text(
        monkeypatch, head, preview, tail):
    eng, events, step = _chinese_turns(monkeypatch)
    step(1, head)
    assert eng._seg.text == head and not any(e.kind == "final" for e in events)
    step(1.5, preview, True)
    step(1.52)
    assert eng._seg.text == head + (preview[1:] if preview[0] == head[-1] else preview)
    step(3, tail)
    assert [e.text for e in events if e.kind == "final"] == [head + tail]
    assert not eng._asr.take_sentence_flag()


@pytest.mark.parametrize("case", ["punctuation", "timeout", "language", "disabled", "stop"])
def test_gemini_turn_join_is_bounded_and_optional(monkeypatch, case):
    eng, events, step = _chinese_turns(monkeypatch)
    if case == "disabled":
        eng._interpreter = None
    text = "请听下一位发言" + ("。" if case == "punctuation" else "")
    step(1, text)
    if case == "timeout":
        step(2.25, "谢谢大家", True)
    elif case == "language":
        step(1.4, "Next topic", True)
    elif case == "stop":
        monkeypatch.setattr(eng, "_tail_grace", lambda *_: None)
        eng._flush_on_stop(1.1)
    assert [e.text for e in events if e.kind == "final"] == [text]


@pytest.mark.parametrize("receives_text", [True, False])
def test_gemini_new_activity_allows_one_bounded_wait_for_first_packet(monkeypatch, receives_text):
    eng, events, step = _chinese_turns(monkeypatch)
    eng._asr._handle({"voiceActivity": {"type": "ACTIVITY_END"}})
    step(1, "我们需要提升生产")
    eng._asr._handle({"voiceActivity": {"type": "ACTIVITY_START"}})
    step(2.1)
    step(2.25, "效率" if receives_text else "", True)
    assert not any(e.kind == "final" for e in events)
    step(2.85, "效率。" if receives_text else "")
    expected = "我们需要提升生产" + ("效率。" if receives_text else "")
    assert [e.text for e in events if e.kind == "final"] == [expected]


def test_joined_gemini_placeholder_and_late_final_keep_the_same_prefix(monkeypatch):
    eng, events, step = _chinese_turns(monkeypatch)
    step(1, "项目已经进入最后的阶")
    step(1.4, "阶段", True)
    step(1.42)
    eng._finalize(1.5, keep_vad=False)
    eng._asr._handle({"serverContent": {"inputTranscription": {"text": "段。"}}})
    assert [(e.seg_id, e.text) for e in events if e.kind == "final"] == [
        (1, "项目已经进入最后的阶段"), (1, "项目已经进入最后的阶段。")]


def test_gemini_formatted_draft_does_not_replace_speech_or_hide_the_final():
    asr = build_asr(_cfg())
    initial = "这部分叫 Release Notes"
    formatted = "*   **Outline**\n   * **Goals:** Follow up"
    for text in (initial, formatted):
        asr._handle({"serverContent": {"interimInputTranscription": {"text": text}}})
    assert asr._current_text() == initial
    asr._handle({"serverContent": {"inputTranscription": {"text": formatted}}})
    assert asr.take_final(1)[0].startswith("*   **Outline**")


def test_verbatim_auto_language_diagnostics_are_content_free_and_isolated(monkeypatch):
    cfg = _cfg()
    cfg.gemini_transcribe.auto_language = True
    asr = build_asr(cfg)
    events = []
    asr.bind_stream_audit(lambda kind, **kw: events.append((kind, kw)))
    assert asr.setup_frame()["setup"]["inputAudioTranscription"]["languageCodes"] == []
    assert events[0][1]["auto_language"] and events[0][1]["mode"] == "VERBATIM"
    asr._handle({"voiceActivity": {"type": "ACTIVITY_START", "audioOffset": "1.320s"}})
    asr._handle({"serverContent": {"inputTranscription": {"text": "안녕하세요"}}})
    assert asr.take_final(1)[0] == "안녕하세요"
    assert events[1][1]["offset_s"] == 1.32
    assert events[2][1]["delivered_chars"] == 5
    assert "안녕하세요" not in str(events) and cfg.gemini_transcribe.api_key not in str(events)
    sends = []
    monkeypatch.setattr(asr, "_send_json", lambda *args: sends.append(args))
    asr._send_pcm(None, b"sample" * 16)
    assert events[-1][1]["sent_ms"] == 3
    asr._next_report = 0
    asr._audit = lambda *args, **kw: 1 / 0
    asr._send_pcm(None, b"sample" * 16)
    assert len(sends) == 2 and asr._audit is None


def test_gemini_draft_rescue_requires_stable_boundary_and_chinese_anchor():
    cfg = _cfg()
    cfg.gemini_transcribe.auto_language = True
    intro = "这里有需要核对的上一轮讨论的主要数据"
    for marks, tail in (("，。。", "下一位发言人会解释本次研究的最新成果。"),
                        ("。。。", "The next speaker is introducing a different topic.")):
        asr = build_asr(cfg)
        for i, mark in enumerate(marks):
            draft = intro + mark + tail + "继续"[:i]
            asr._handle({"serverContent": {"interimInputTranscription": {"text": draft}}})
        asr._handle({"serverContent": {"inputTranscription": {"text": tail}}})
        assert asr.take_final(1)[0] == tail


def test_gemini_short_translation_keeps_source_and_does_not_repeat():
    from echobridge.ui.caption import CaptionPart, caption_target, final_caption_layout

    cfg = _cfg()
    cfg.mode = "interp"
    cfg.mt.provider = "deepseek"
    src = "行。没问题。"
    units = live_caption_units(src, cfg)
    old = CaptionPart(units[0], "OK.", True, 1)
    result = final_caption_layout(cfg, src, src, "OK.", units, units, {0: old})
    assert result == (units, units, ["", "OK."])
    assert caption_target(cfg, 0, units[0], "", False, 2, old, None, aligned_final=True) == ("", False)
    src2 = "昨天的问题已经处理好了吗？都完成了。"
    dst2 = "Have they finished dealing with the issues from yesterday? All done."
    units2 = live_caption_units(src2, cfg)
    assert final_caption_layout(cfg, src2, src2, dst2, units2, units2, {})[2][-1] == "All done."


def test_continuous_speech_hard_stall_switches_without_waiting_for_pause(monkeypatch):
    # 连续演讲中夹杂 0.5s 短换气且无 300ms 音量低谷：8.5s 有声无字直接触发 hard_stalled 并切线
    watch = _SpeechProgress()
    watch.progress()
    now = 0.0
    for idx in range(92):
        # 在第 40–44 帧插 0.5s 短气口，不应清零停滞计时
        level = 120 if 40 <= idx < 45 else (600 + 900 * (idx % 2))
        now = idx / 10
        watch.observe_level(level, now)
    assert watch.still_slow(now)
    assert not watch.at_pause()
    assert watch.hard_stalled(now)

    # 处于 ACTIVITY_END 且无待定原文的僵死连接：超时未回 turnComplete 仍应果断切到 standby
    asr = build_asr(_cfg())
    asr._alive = asr._opened = asr._recovering = True
    asr._progress = watch
    closed = []

    class Sock:
        def send(self, frame):
            pass

        def recv(self):
            return '{"setupComplete": {}}'

        def settimeout(self, timeout):
            pass

        def close(self):
            closed.append(self)

    old, new = Sock(), Sock()
    asr._ws = old
    asr._handle({"voiceActivity": {"type": "ACTIVITY_END"}}, ws=old)
    monkeypatch.setattr(asr, "_dial", lambda: new)
    monkeypatch.setattr(asr, "_receive", lambda ws: None)
    monkeypatch.setattr(asr._progress, "hard_stalled", lambda t: True)

    def cut(timeout):
        asr._flushing = asr._connecting = True
        asr._cut.set()
        return True

    monkeypatch.setattr(asr._cut, "wait", cut)
    monkeypatch.setattr(asr._drain_done, "wait", lambda timeout: False)
    asr._recover(old)
    assert asr.recovery_count == 1
    assert asr._ws is new
    assert closed == [old]
