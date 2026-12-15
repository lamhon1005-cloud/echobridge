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
    _StallWatchdog,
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
    assert setup["realtimeInputConfig"] == {
        "automaticActivityDetection": {
            "disabled": False,
            "endOfSpeechSensitivity": "END_SENSITIVITY_HIGH",
            "silenceDurationMs": 500,
        }
    }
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
    if mode == "VERBATIM":
        # 句末展示锁：候切点成型后先锁定在句界，下一句开头留在尾缓冲里。
        assert asr._current_text() == "请大家了解一件事, 对方很在意的结辩环节。"
    else:
        assert asr._current_text() == clean
    asr._handle({"serverContent": {"inputTranscription": {"text": raw}}})
    first = asr.take_final(1)
    second_piece = asr.take_final(1)
    assert first is not None and second_piece is not None
    assert first[0] + second_piece[0] == clean
    assert first[0] == "请大家了解一件事, 对方很在意的结辩环节。"
    second = "我 们 的数 据是 3.5 mg，B 轮融资。"
    asr._handle({"serverContent": {"inputTranscription": {
        "text": (clean if mode == "SMART" else "") + second,
    }}})
    assert asr.take_final(2) == ("我们的数据是 3.5 mg，B 轮融资。", "")
    en = build_asr(_cfg("en"))
    en._handle({"serverContent": {"inputTranscription": {"text": raw}}})
    parts = []
    while en.take_sentence_flag():
        parts.append(en.take_final(1)[0])
    assert "".join(parts) == raw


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
    asr._opened = True
    monkeypatch.setattr(eng_mod, "build_asr", lambda *_a, **_k: asr)
    events = []
    eng = Engine(cfg, events.append)
    eng.prepare()
    eng._begin(0.0, 0.0)
    asr._handle({"serverContent": {"inputTranscription": {"text": "First sentence."}}})
    eng._process(Frame(1, 0.1, np.full(1600, 0.2, dtype=np.float32)), 0.1, 0.0)
    # 连续直通：服务端 final 收口当前回合，正常说话期间不发送 audioStreamEnd
    assert eng._seg is None
    assert any(e.kind == "final" and e.text == "First sentence." for e in events)
    assert all("audioStreamEnd" not in list(frame.get("realtimeInput", {})) for frame in sent)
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
    # Gemini 同传走直通路径：1 回合 = 1 块，旧句块/阅读分组门控全部让路
    for lang in ("en", "zh", "ja"):
        for mt in ("deepseek", "tencent_mt", "llamacpp", "baidu"):
            c = _cfg(lang)
            c.mode = "interp"
            c.mt.provider = mt
            assert caps.uses_direct_turn_interp(c) is True
            assert caps.uses_live_caption_units(c) is False
            assert caps.uses_spoken_reading_groups(c) is False
            assert caps.uses_caption_en_audit(c) is False

    c_pass = _cfg("en")
    c_pass.mode = "interp"
    c_pass.mt.provider = "passthrough"
    assert caps.uses_direct_turn_interp(c_pass) is False

    c_asr = _cfg("en")
    c_asr.mode = "asr"
    c_asr.mt.provider = "deepseek"
    assert caps.uses_direct_turn_interp(c_asr) is False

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
    turns = list(asr._turns)
    assert "".join(turns) == previous + sentence + "请。"
    assert turns[-2:] == [sentence, "请。"]
    assert all(len(t) <= 52 for t in turns)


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
        turns = list(asr._turns)
        assert turns
        assert "".join(turns) == old
        assert all(len(t) <= 52 for t in turns)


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
    turns = list(asr._turns)
    # VERBATIM 会把已稳定的句末软切成独立回合；最终定稿的正文必须以完整 body 落在队尾。
    assert turns and turns[-1] == body


def _voiced(chunk_s: float = 0.1, level: int = 800) -> bytes:
    n = int(16000 * chunk_s)
    arr = np.full(n, level, dtype="<i2")
    return arr.tobytes()


def _silence(chunk_s: float = 0.1) -> bytes:
    return b"\x00" * int(32000 * chunk_s)


def test_stall_watchdog_triggers_after_ten_seconds_voiced_without_text_progress():
    watch = _StallWatchdog()
    now = 0.0
    for _ in range(99):
        assert not watch.sent(_voiced(), now)
        now += 0.1
    assert watch.sent(_voiced(), now) is True
    # 冷却 15s 内不再触发
    assert not watch.sent(_voiced(), now + 1.0)


def test_stall_watchdog_short_gap_does_not_reset_long_silence_does():
    watch = _StallWatchdog()
    now = 0.0
    for _ in range(60):
        watch.sent(_voiced(), now)
        now += 0.1
    # 0.5s 短气口不清零
    for _ in range(5):
        assert not watch.sent(_silence(), now)
        now += 0.1
    for _ in range(39):
        assert not watch.sent(_voiced(), now)
        now += 0.1
    assert watch.sent(_voiced(), now) is True

    watch = _StallWatchdog()
    now = 0.0
    for _ in range(60):
        watch.sent(_voiced(), now)
        now += 0.1
    for _ in range(12):
        watch.sent(_silence(), now)
        now += 0.1
    for _ in range(99):
        assert not watch.sent(_voiced(), now)
        now += 0.1
    assert watch.sent(_voiced(), now) is True


def test_stall_watchdog_progress_and_non_voice_never_trigger():
    watch = _StallWatchdog()
    now = 0.0
    for idx in range(200):
        assert not watch.sent(_voiced(level=100), now)
        now += 0.1
    for idx in range(150):
        if idx % 10 == 0:
            watch.progress()
        assert not watch.sent(_voiced(), now)
        now += 0.1


@pytest.mark.parametrize("language", ["zh", "en", "ja", "ko"])
def test_stall_reconnect_all_languages_commits_interim_and_replays_hot_tail(monkeypatch, language):
    asr = build_asr(_cfg(language))
    asr._ws = old = object()
    asr._alive = asr._opened = True
    asr._handle({"serverContent": {"interimInputTranscription": {"text": "已经识别出的半句"}}}, ws=old)
    asr._recent_pcm.extend([_voiced() for _ in range(15)])  # 1.5s，只保留最近 1.0s
    dialed = []
    monkeypatch.setattr(asr, "_kick_connect", lambda: dialed.append(True))
    monkeypatch.setattr(asr, "_trace", lambda kind, **fields: asr._events.append((kind, fields)) if hasattr(asr, "_events") else None)
    asr._stall_reconnect(old, 10.0)
    assert dialed == [True]
    assert asr.recovery_count == 1 and asr.stall_reconnects == 1
    assert asr._ws is None and not asr._alive
    assert asr._resume_handle == ""
    assert list(asr._turns) == ["已经识别出的半句"]
    assert len(asr._hot_tail) == 10  # <=1.0s 热尾
    assert asr._current_text() == "已经识别出的半句"


def test_engine_continuous_direct_turn_no_repeat_and_one_to_one(monkeypatch):
    import echobridge.engine as eng_mod

    cfg = _cfg("zh")
    cfg.mode = "interp"
    cfg.mt.provider = "deepseek"
    events = []
    eng = Engine(cfg, events.append)
    fake = SimpleNamespace(
        name="gemini_transcribe", continuous_audio=True, uses_server_turns=True,
        keep_server_turn_open=True, last_decode_ms=1.0, dropped_ms=0.0,
        provides_translation=False,
    )
    fake._text = ""
    fake._final = None
    fake.set_segment = lambda _s: None
    fake.reset = lambda: None
    fake.bind_stream_audit = lambda _cb: None
    fake.bind_final_sink = lambda _cb: None
    fake.take_sentence_flag = lambda: fake._final is not None
    def _accept(_pcm):
        return fake._final if fake._final is not None else fake._text
    fake.accept = _accept
    def _take_final(_sid):
        t = fake._final
        fake._final = None
        return (t, "") if t is not None else None
    fake.take_final = _take_final
    fake.close = lambda: None
    monkeypatch.setattr(eng_mod, "build_asr", lambda *_a, **_k: fake)
    eng._asr = fake
    eng._translate = True
    eng._mt = SimpleNamespace(name="deepseek", translate=lambda *a, **k: "translated")
    eng._provisional_on = False

    # 连续推流：无有效文本时不建段、不产生空行
    frame = Frame(1, 0.0, np.zeros(320, dtype=np.float32))
    eng._process(frame, 0.0, 0.0)
    assert eng._seg is None
    assert not [e for e in events if e.kind in ("partial", "final")]

    # interim 出现 → 建当前 seg；同一 turn 多版 interim 不新建行
    fake._text = "第一句还没说完"
    eng._process(Frame(2, 0.1, np.zeros(320, dtype=np.float32)), 0.1, 0.0)
    assert eng._seg is not None and eng._seg.id == 1
    fake._text = "第一句还没说完，继续说"
    eng._process(Frame(3, 0.2, np.zeros(320, dtype=np.float32)), 0.2, 0.0)
    assert eng._seg is not None and eng._seg.id == 1

    # 服务端 final → 当前 seg 收口为 1 条 final，下一 turn 才开新 seg
    fake._final = "第一句说完了。"
    eng._process(Frame(4, 0.3, np.zeros(320, dtype=np.float32)), 0.3, 0.0)
    finals = [e for e in events if e.kind == "final" and e.text == "第一句说完了。"]
    assert len(finals) == 1 and finals[0].seg_id == 1
    assert eng._seg is None
    fake._text = "第二句"
    eng._process(Frame(5, 0.4, np.zeros(320, dtype=np.float32)), 0.4, 0.0)
    assert eng._seg is not None and eng._seg.id == 2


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
        pieces = []
        while asr.take_sentence_flag():
            pieces.append(asr.take_final(1)[0])
        # 已稳定的前文可作为软切回合先交付，但拼接必须与原文一致、末尾定稿是 tail。
        assert pieces and pieces[-1] == tail
        assert "".join(pieces[:-1]) in ("", intro + "。")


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


# ------------------------------------------------------------------ 直通分段修复（2026-12-15）
_INTERVIEW_563 = (
    "Can I ask you about China? It's, you know, this time last year, many people at the "
    "same conference said it was a good opportunity, remains a good opportunity. It's "
    "structurally bullish. It's still a good opportunity. The market doesn't seem to be "
    "responding. Just your sense if are we too bearish? Are we just not patient enough? "
    "How do you look at the Chinese market? So we're about to celebrate next year, we'll "
    "celebrate 40 years in Hong Kong. We've had a JV in China for over 20 years. You know, "
    "the innovation that's happening in China is amazing. Precisely."
)


def test_soft_cut_en_guards_abbrev_decimal_and_fake_period():
    from echobridge.asr.gemini_transcribe import (
        _find_en_cut_candidate,
        _is_cjk_dominant,
    )

    assert not _is_cjk_dominant("This is an English sentence.")
    assert _is_cjk_dominant("我们今天的重点是产品和市场。")

    # Mr. / U.S. / Inc. 缩写与小数字点不作句界
    text = (
        "Mr. Smith said the U.S. market grew 1.5% this year. It is a good result for us. "
        "Are we just not patient enough? The next question is coming soon."
    )
    pos, reason = _find_en_cut_candidate(text)
    assert reason == "sent2"
    assert text[:pos].endswith("for us.")
    assert not text[:pos].endswith("Mr.")
    assert "Mr. Smith" in text[:pos] and "U.S." in text[:pos] and "1.5%" in text[:pos]

    # 悬空词后的假句号（"It is a." / "Are we just."）不作为切点
    assert _find_en_cut_candidate("Are we just. Next sentence continues here.") == (0, "")
    assert _find_en_cut_candidate("It is a thing that we. ") == (0, "")

    # 数字小数：不把 "5." 当句界
    pos, reason = _find_en_cut_candidate(
        "The total amount is 5.000 units and the next sentence is longer than the threshold."
    )
    assert pos == 0 and reason == ""


def test_soft_cut_zh_comma_fallback_skips_dangling_conjunction():
    from echobridge.asr.gemini_transcribe import _find_zh_cut_candidate

    # 单句超长无句号：在安全逗号处切开
    text = (
        "我们今天讨论了很多关于产品设计和市场推广方面的问题，后面还有很长的内容"
        "要继续说下去，包括渠道、价格和售后等很多细节都还没有提到"
    )
    assert len(text) >= 52
    pos, reason = _find_zh_cut_candidate(text)
    assert reason == "comma_cap" and pos > 0
    assert text[:pos].rstrip().endswith("，")
    assert len(text[pos:]) >= 6

    # 范围 [24, 46] 内唯一的逗号前是悬空连词（"…但是，"）：不切
    dangling = (
        "我们今天讨论了很多关于产品设计和市场推广的问题，但是，后面还有很长的内容"
        "要继续说下去并且还会补充更多细节说明情况"
    )
    assert len(dangling) >= 52
    assert _find_zh_cut_candidate(dangling) == (0, "")

    # 短文本不够阈值不切
    assert _find_zh_cut_candidate("好的。") == (0, "")


def test_soft_cut_thresholds_switch_by_actual_text_content():
    from echobridge.asr.gemini_transcribe import (
        _find_en_cut_candidate,
        _find_zh_cut_candidate,
    )

    # 中文：首句 >= 18 字即切（无需按 self.source 写死语种）
    zh_ok = "我们今天重点讨论产品设计和市场推广方案。后面还有一句话要说。"
    pos, reason = _find_zh_cut_candidate(zh_ok)
    assert reason == "sent" and zh_ok[:pos].endswith("方案。")
    assert _find_zh_cut_candidate("我们今天的重点。再说。") == (0, "")

    # 英文：单句 >= 120 字符才切，短单句不切
    long_sentence = ("word " * 24).strip() + ". Next sentence starts here."
    pos, reason = _find_en_cut_candidate(long_sentence)
    assert reason == "sent1_long" and 120 <= pos <= 130
    assert _find_en_cut_candidate(("word " * 10).strip() + ". ") == (0, "")


def test_soft_cut_realign_anchor_prefers_nearest_occurrence():
    from echobridge.asr.gemini_transcribe import _alnum_skeleton, _realign_consumed

    first = "We saw a good opportunity."
    anchor = _alnum_skeleton(first)[0][-16:]
    full = "We saw a good opportunity. Then we saw a good opportunity again in Asia."
    approx = len(first) + 1
    pos = _realign_consumed(full, approx, anchor, cjk=False)
    assert full[pos:].startswith("Then we saw")
    # 前文被微改（加了 Well, 和空格/标点变化）后仍按骨架重对准，不跳回前一次出现
    edited = "Well, we saw a good opportunity!  Then we saw a good opportunity again in Asia."
    pos2 = _realign_consumed(edited, approx + 6, anchor, cjk=False)
    assert edited[pos2:].startswith("Then we saw")


def test_verbatim_soft_cut_splits_interview_without_final_and_final_tail_clean():
    import re as _re

    from echobridge.asr.base import join_text

    cfg = _cfg()
    cfg.gemini_transcribe.auto_language = True
    asr = build_asr(cfg)
    sample = _INTERVIEW_563
    assert len(sample) == 563

    segs: list[str] = []
    shown_len = 0
    shrinks = 0
    for n in range(10, len(sample) + 1, 25):
        asr._handle({"serverContent": {"interimInputTranscription": {"text": sample[:n]}}})
        cur = asr._current_text()
        if len(cur) < shown_len:
            shrinks += 1
        shown_len = len(cur)
        if asr.take_sentence_flag():
            segs.append(asr.take_final(1)[0])
            shown_len = 0
    while asr.take_sentence_flag():
        segs.append(asr.take_final(1)[0])

    assert 5 <= len(segs) <= 6
    assert shrinks == 0  # 无回缩显示锁：整个过程中单段展示长度单调不减
    for piece in segs:
        ends = _re.findall(r"[.?!]+(?=\s|$)", piece)
        assert 1 <= len(ends) <= 2, piece
        assert len(piece) <= 220

    # 服务端迟到整段 563 字 raw_final：只剩最后 1–2 句作为尾巴交付
    asr._handle({"serverContent": {"inputTranscription": {"text": sample}}})
    tail: list[str] = []
    while asr.take_sentence_flag():
        tail.append(asr.take_final(1)[0])
    assert len(tail) == 1
    assert tail[0] == (
        "You know, the innovation that's happening in China is amazing. Precisely."
    )
    assert not asr._interim and not asr._soft_anchor and asr._soft_consumed == 0
    joined = join_text(segs + tail)
    assert joined == sample  # 0 重复 0 漏字


def test_smart_burst_final_splits_multi_sentence_turns():
    cfg = _cfg()
    cfg.gemini_transcribe.mode = "SMART"
    asr = build_asr(cfg)
    sentences = [f"第{i}句的内容比较长一些用来验证突发多句的拆分效果" for i in range(1, 6)]
    final = "。".join(sentences) + "。"
    asr._handle({"serverContent": {"inputTranscription": {"text": final}}})
    turns: list[str] = []
    while asr.take_sentence_flag():
        turns.append(asr.take_final(1)[0])
    assert len(turns) >= 3
    assert "".join(turns) == final
    for piece in turns:
        assert 1 <= piece.count("。") <= 2


def test_stall_reconnect_does_not_replay_soft_cut_prefix(monkeypatch):
    cfg = _cfg()
    cfg.gemini_transcribe.auto_language = True
    asr = build_asr(cfg)
    asr._ws = old = object()
    asr._alive = asr._opened = True
    draft = (
        "First sentence is complete. Second sentence is complete too. "
        "Third sentence is still being spoken right now"
    )
    cut_pieces: list[str] = []
    steps = list(range(20, len(draft) + 1, 6))
    if steps[-1] != len(draft):
        steps.append(len(draft))
    for n in steps:
        asr._handle({"serverContent": {"interimInputTranscription": {"text": draft[:n]}}}, ws=old)
        while asr.take_sentence_flag():
            cut_pieces.append(asr.take_final(1)[0])
    assert cut_pieces == ["First sentence is complete. Second sentence is complete too."]
    asr._recent_pcm.extend([_voiced() for _ in range(15)])
    dialed = []
    monkeypatch.setattr(asr, "_kick_connect", lambda: dialed.append(True))
    asr._stall_reconnect(old, 10.0)
    assert dialed == [True]
    remaining = "".join(asr._turns)
    assert remaining == "Third sentence is still being spoken right now"
    assert "First sentence" not in remaining
    assert asr._interim == "" and asr._soft_consumed == 0


def test_setup_vad_config_falls_back_when_server_rejects(monkeypatch):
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
                if "realtimeInputConfig" in obj["setup"]:
                    # 模拟 gemini-transcribe-live-1 不接受自动 Activity Detection 覆写
                    self.events.put((2, json.dumps({
                        "error": {
                            "code": 400,
                            "status": "INVALID_ARGUMENT",
                            "message": "realtimeInputConfig is not supported",
                        }
                    }).encode("utf-8")))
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
    traces: list[tuple[str, dict]] = []
    monkeypatch.setattr(asr, "_trace", lambda kind, **fields: traces.append((kind, fields)))
    try:
        asr.accept(np.full(1600, 0.25, dtype=np.float32))
        deadline = threading.Event()
        for _ in range(100):
            if len(sockets) >= 2 and sockets[1].got_audio.is_set():
                break
            deadline.wait(0.02)
        assert len(sockets) == 2
        assert "realtimeInputConfig" in sockets[0].sent[0]["setup"]
        assert "realtimeInputConfig" not in sockets[1].sent[0]["setup"]
        assert asr._vad_config_disabled and not asr._hard_failed
        assert any(kind == "vad_config_fallback" for kind, _ in traces)
        assert not errors
    finally:
        asr.close()


def test_bypass_hybrid_vad_guards_and_triggers(monkeypatch):
    import echobridge.engine as eng_mod

    class FakeContinuousAsr:
        name = "gemini_transcribe"
        continuous_audio = True
        uses_server_turns = True
        keep_server_turn_open = True
        last_decode_ms = 1.0
        dropped_ms = 0.0
        provides_translation = False

        def __init__(self) -> None:
            self.text = "First sentence."
            self.open_interim = True
            self.ends: list[float] = []

        def warmup(self): return 0.0
        def set_segment(self, _seg): pass
        def reset(self): pass
        def close(self): pass
        def bind_stream_audit(self, _cb): pass
        def bind_final_sink(self, _cb): pass
        def take_sentence_flag(self): return False
        def accept(self, _pcm): return self.text
        def has_open_interim(self): return self.open_interim

        def notify_speech_end(self):
            self.ends.append(1.0)

    fake = FakeContinuousAsr()
    monkeypatch.setattr(eng_mod, "build_asr", lambda *_a, **_k: fake)
    cfg = _cfg("en")
    cfg.mode = "asr"
    cfg.mt.provider = "passthrough"
    events: list[Event] = []
    eng = Engine(cfg, events.append)
    eng.prepare()

    results = iter([
        VadResult(speech=True, started=True, onset_t=0.0, db=-20.0),
        VadResult(speech=False, ended=True, end_t=1.0, db=-60.0),
        VadResult(speech=False, ended=True, end_t=1.2, db=-60.0),
        VadResult(speech=False, ended=True, end_t=1.4, db=-60.0),
        VadResult(speech=False, ended=True, end_t=1.6, db=-60.0),
        VadResult(speech=False, ended=True, end_t=2.4, db=-60.0),
        VadResult(speech=True, soft_break=True, db=-30.0),
        VadResult(speech=False, ended=True, end_t=8.0, db=-60.0),
    ])
    eng._vad = SimpleNamespace(
        in_speech=False,
        process=lambda _pcm, _t: next(results),
        reset=lambda: None,
    )

    def step(t: float, wall: float) -> None:
        eng._process(Frame(int(t * 1000), t, np.full(320, 0.2, dtype=np.float32)), wall, 0.0)

    step(0.0, 0.0)          # 起段
    assert eng._seg is not None and eng._seg.text == "First sentence."

    # 1) 刚收到 final（has_open_interim()==False）后遇静音：不发 audioStreamEnd
    fake.open_interim = False
    step(1.0, 10.0)
    assert fake.ends == []

    # 2) 1.5s 冷却内不重复触发（前两次间隙 <1.5s）
    fake.open_interim = True
    eng._last_stream_end_t = 10.0
    step(1.2, 11.0)
    step(1.4, 11.4)
    assert fake.ends == []
    # 3) 冷却已过 + 本地 VAD 判停：准确触发一次
    step(1.6, 12.0)
    assert len(fake.ends) == 1
    # 4) 紧接着再次判停（0.5s 内）被冷却拦住
    step(2.4, 12.5)
    assert len(fake.ends) == 1
    # 5) 段龄 >=6s + 句末 + 短气口（soft_break）：再触发一次
    eng._seg.t_onset = 8.2 - 6.5
    step(8.2, 15.0)
    assert len(fake.ends) == 2
