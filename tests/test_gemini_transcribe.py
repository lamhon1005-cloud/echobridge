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
            "startOfSpeechSensitivity": "START_SENSITIVITY_HIGH",
            "endOfSpeechSensitivity": "END_SENSITIVITY_HIGH",
            "silenceDurationMs": 380,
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
    assert tx2["languageCodes"] == [expected, LOCALE["en" if lang == "zh" else "zh"]]
    assert tx2["mode"] == "SMART"


def test_auto_language_bilingual_hint_uses_explicit_target_lang():
    cfg = _cfg("zh")
    cfg.gemini_transcribe.auto_language = True
    asr = build_asr(cfg)
    assert asr.setup_frame()["setup"]["inputAudioTranscription"]["languageCodes"] == [
        "cmn-Hans-CN", "en-US",
    ]
    cfg_en = _cfg("en")
    cfg_en.gemini_transcribe.auto_language = True
    asr_en = build_asr(cfg_en)
    assert asr_en.setup_frame()["setup"]["inputAudioTranscription"]["languageCodes"] == [
        "en-US", "cmn-Hans-CN",
    ]
    # 未传 target_lang 或目标语不明确时保持留空，零破坏旧单测
    bare = GeminiTranscribeAsr(cfg.asr, cfg.gemini_transcribe, source_lang="zh")
    assert bare.setup_frame()["setup"]["inputAudioTranscription"]["languageCodes"] == []
    for dst in ("", "auto", "自动", "autodetect"):
        weak = GeminiTranscribeAsr(
            cfg.asr, cfg.gemini_transcribe, source_lang="zh", target_lang=dst,
        )
        assert weak.setup_frame()["setup"]["inputAudioTranscription"]["languageCodes"] == []


def test_auto_language_off_keeps_single_explicit_language_code():
    cfg = _cfg("en")
    cfg.gemini_transcribe.auto_language = False
    asr = build_asr(cfg)
    assert asr.setup_frame()["setup"]["inputAudioTranscription"]["languageCodes"] == ["en-US"]
    # 关闭自动多语种时目标语不会混入提示
    assert asr.target == "zh"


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

    # 有效语音：320 样本 = 640B 不足一个 40ms 整包（1280B），先攒包；
    # notify_speech_end 刷出尾包 + audioStreamEnd
    asr._pcm_buf.clear()
    asr.accept(np.full(320, 0.2, dtype=np.float32))
    assert sent == []  # 640B < 1280B，仍在攒包
    asr.notify_speech_end()
    assert len(sent) == 2
    assert "audio" in sent[0]["realtimeInput"]
    assert len(base64.b64decode(sent[0]["realtimeInput"]["audio"]["data"])) == 640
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
        # 喂入 4 帧 20ms 音频 = 1280 样本 = 2560 字节（恰好 2 个 40ms chunk）
        for _ in range(4):
            asr.accept(np.full(320, 0.25, dtype=np.float32))
        if end_during_handshake:
            asr.notify_speech_end()
            asr.accept(np.full(1280, 0.5, dtype=np.float32))
            sock.may_open.set()
            assert sock.got_end.wait(2.0)
            assert sock.got_second_audio.wait(2.0)
            assert sock.received_first_final.wait(2.0)
            assert asr.take_final(1) == ("各位同事上午好。", "")
        assert sock.got_audio.wait(2.0)
        audio_msgs = [m for m in sock.sent if "realtimeInput" in m and "audio" in m["realtimeInput"]]
        assert len(audio_msgs) == (4 if end_during_handshake else 2)
        assert len(base64.b64decode(audio_msgs[0]["realtimeInput"]["audio"]["data"])) == PCM_CHUNK_BYTES

        out = asr.result()
        assert sock.got_end.wait(2.0)
        if end_during_handshake:
            frames = [m["realtimeInput"] for m in sock.sent if "realtimeInput" in m]
            assert [next(iter(f)) for f in frames] == [
                "audio", "audio", "audioStreamEnd", "audio", "audio", "audioStreamEnd",
            ]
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
        asr.accept(np.full(1280, 0.2, dtype=np.float32))  # 2560B = 恰好 2 个 40ms chunk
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

        # 2) 在连接 1 残留半包音频（<1280B）时收到 goAway（持续讲话且已到强制续接窗口），
        #    残包 + 握手期间新音频必须全部保序补发到连接 2，不丢字节
        asr.accept(np.full(320, 0.25, dtype=np.float32))  # 640B 留在 _pcm_buf
        sockets[0].events.put((2, json.dumps({"goAway": {"timeLeft": "1s"}}).encode("utf-8")))
        for _ in range(80):
            if len(sockets) >= 2 and sockets[1].setup_seen.is_set():
                break
            deadline.wait(0.02)
        assert len(sockets) == 2
        assert sockets[0].closed
        assert sockets[1].sent[0]["setup"]["sessionResumption"] == {"handle": "handle-session-01"}

        # 连接 2 握手尚未 setupComplete 时持续喂入音频（640B），放行后合并 1280B 完整送达
        asr.accept(np.full(320, 0.3, dtype=np.float32))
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
        assert sent_bytes == PCM_CHUNK_BYTES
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

        # 连接 1 推音频中途抛错，未发出的 1280B（1 个 40ms chunk）必须回队并由连接 2 完整送出
        asr._backoff.ok()
        asr.accept(np.full(640, 0.3, dtype=np.float32))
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
        asr.accept(np.full(400, 0.2, dtype=np.float32))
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
            # 发送第 1 个 40ms 包时收到强制续接，其余 80ms 尚未发出。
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
    if case == "repeated":
        # 首句 body 已由软切交付；最终定稿再次给出同一句（整句已交付）时不再重发成第二行，
        # 也不把未消费的重复尾巴（body+「和数」）兜底成新句（回放 final 去重）。
        assert turns == [body + "。", intro.split("。", 1)[1]]
        assert not asr._interim
        return
    if case == "reset":
        # turnComplete 已把未消费尾巴（body+「和数」）收口成一个回合；随后权威 final 只是
        # 该已交付尾巴的前缀（同一句已交付）→ 不再重复成新行，只保留已收口的回合。
        assert turns == [intro, body + "和数"]
        assert not asr._interim
        return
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
    asr._recent_pcm.extend([_voiced() for _ in range(30)])  # 1.5s（50ms/帧），只保留最近 1.0s
    dialed = []
    monkeypatch.setattr(asr, "_kick_connect", lambda: dialed.append(True))
    monkeypatch.setattr(asr, "_trace", lambda kind, **fields: asr._events.append((kind, fields)) if hasattr(asr, "_events") else None)
    asr._stall_reconnect(old, 10.0)
    assert dialed == [True]
    assert asr.recovery_count == 1 and asr.stall_reconnects == 1
    assert asr._ws is None and not asr._alive
    assert asr._resume_handle == ""
    assert list(asr._turns) == ["已经识别出的半句"]
    assert len(asr._hot_tail) == 25  # <=1.0s 热尾（25 帧 * 40ms）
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
    assert asr.setup_frame()["setup"]["inputAudioTranscription"]["languageCodes"] == [
        "cmn-Hans-CN", "en-US",
    ]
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


def test_soft_cut_en_six_char_tail_cuts_without_waiting_for_old_20_chars():
    from echobridge.asr.gemini_transcribe import SOFT_EN_MIN_CHARS, SOFT_EN_TRAIL_CHARS

    assert SOFT_EN_TRAIL_CHARS == 6
    assert SOFT_EN_MIN_CHARS == 45
    cfg = _cfg("en")
    asr = build_asr(cfg)
    head = "First sentence is complete. Second sentence is complete too."
    tail = "We've had"
    assert SOFT_EN_TRAIL_CHARS <= len(tail) < 20
    # 第 1 包建立双包骨架基准（尚无尾巴，不切）
    asr._handle({"serverContent": {"interimInputTranscription": {"text": head}}})
    assert list(asr._turns) == []
    # 第 2 包尾巴仅 9 字符（旧 20 字符阈值下不会切）：候选骨架与上一包相同（只是续了尾巴），
    # 先确认 1 次（让引擎先把带句点的可见文本展示出来），还差 1 次确认。
    asr._handle({"serverContent": {"interimInputTranscription": {"text": head + " " + tail}}})
    assert list(asr._turns) == [] and asr._held_packets == 1
    # 第 3 包（或一个音频节拍）再次确认同一骨架：>=6 字符的尾巴立即切出。
    asr._handle({"serverContent": {"interimInputTranscription": {"text": head + " " + tail}}})
    assert list(asr._turns) == [head]
    assert asr._interim[asr._soft_consumed:].strip() == tail
    assert asr._held_packets == 0


def test_soft_cut_short_tail_releases_after_two_stable_packets_without_deadlock():
    from echobridge.asr.gemini_transcribe import SOFT_EN_TRAIL_CHARS, _find_en_cut_candidate

    assert SOFT_EN_TRAIL_CHARS == 6
    cfg = _cfg("en")
    asr = build_asr(cfg)
    head = "We have reviewed the report carefully. The results look solid."
    tail = "So."
    text = head + " " + tail
    assert len(tail) < SOFT_EN_TRAIL_CHARS
    # 第 1 包：建立双包骨架基准（prev_rest 为空，尚未确认）
    asr._handle({"serverContent": {"interimInputTranscription": {"text": text}}})
    assert list(asr._turns) == []
    assert asr._held_packets == 0
    # 第 2 包：骨架稳定确认 1 次，但尾巴只有 3 字符 < 6 -> 继续等待不死锁
    asr._handle({"serverContent": {"interimInputTranscription": {"text": text}}})
    assert list(asr._turns) == []
    assert asr._held_packets == 1
    # 第 3 包：骨架连续稳定 2 包 -> 即使尾巴 < 6 字符也强制放行
    asr._handle({"serverContent": {"interimInputTranscription": {"text": text}}})
    assert list(asr._turns) == [head]
    assert asr._interim[asr._soft_consumed:].strip() == tail
    assert asr._held_packets == 0

    # 原有缩写（Dr. / U.S. / 3.5）仍 100% 不误切
    guarded = build_asr(_cfg("en"))
    for draft in (
        "Dr. Smith said the U.S. market grew 3.5% ",
        "Dr. Smith said the U.S. market grew 3.5% this year. It",
        "Dr. Smith said the U.S. market grew 3.5% this year. It is still growing",
    ):
        guarded._handle({"serverContent": {"interimInputTranscription": {"text": draft}}})
        assert list(guarded._turns) == []
    sample = (
        "Dr. Smith said the U.S. market grew 3.5% this year. It is a good result for us. "
        "Are we just not patient enough? Next question."
    )
    pos, reason = _find_en_cut_candidate(sample)
    assert reason == "sent2" and sample[:pos].endswith("for us.")
    assert "Dr. Smith" in sample[:pos] and "U.S." in sample[:pos] and "3.5%" in sample[:pos]


def test_soft_cut_audio_tick_cuts_without_new_interim_and_produces_final():
    """interim 出现完整句候选后不再有新 interim：节拍先让主循环展示可见文本，连续确认后再切并产 final。"""
    from echobridge.asr.gemini_transcribe import PCM_CHUNK_BYTES

    class FakeWs:
        def __init__(self):
            self.sent: list[str] = []

        def send(self, raw: str) -> None:
            self.sent.append(raw)

        def close(self) -> None:
            pass

    def make_asr():
        asr = build_asr(_cfg("en"))
        ws = FakeWs()
        asr._ws = ws
        asr._alive = asr._opened = True
        asr._watch_stall = lambda *a, **k: None
        asr._maybe_rotate = lambda *a, **k: None
        return asr, ws

    def audio_tick(asr):
        # 20ms 一帧，两帧凑一个 40ms（1280 字节）包才会触发一次发包节拍
        asr.accept(np.zeros(320, dtype=np.float32))
        asr.accept(np.zeros(320, dtype=np.float32))

    # 1) 完整句候选 + 尾巴 >= 6 字符：新文本改写的第 1 拍只记录（留一帧给引擎展示），
    #    之后每拍确认一次，累计第 2 次确认才切（共 3 拍 ≈120ms）。
    asr, ws = make_asr()
    head = "First sentence is complete. Second sentence is complete too."
    asr._handle({"serverContent": {"interimInputTranscription": {"text": head + " We have"}}})
    assert list(asr._turns) == [] and not asr.take_sentence_flag()
    audio_tick(asr)
    assert not asr.take_sentence_flag()
    # 引擎这一帧拿到的可见文本已经是句末锁定的候选句（→ 作为 partial 展示出来）
    assert asr._current_text() == head
    audio_tick(asr)
    assert not asr.take_sentence_flag()
    audio_tick(asr)
    assert asr.take_sentence_flag()
    assert asr.take_final(1)[0] == head
    assert asr._interim[asr._soft_consumed:].strip() == "We have"
    # 切完后 _prev_rest 不残留，续跑节拍不会重复切同一尾巴
    audio_tick(asr)
    audio_tick(asr)
    assert not asr.take_sentence_flag()
    assert list(asr._turns) == []
    # 软切节拍只发音频，绝不发 audioStreamEnd
    sent = [json.loads(x) for x in ws.sent]
    assert sent and all("realtimeInput" in x and "audioStreamEnd" not in x["realtimeInput"] for x in sent)

    # 2) 句末正好落在 interim 末尾（尾缓冲为空）：第 1 拍只记录新文本，随后连续 2 拍确认才切。
    asr2, _ = make_asr()
    text = "First sentence is complete. Second sentence is complete too."
    asr2._handle({"serverContent": {"interimInputTranscription": {"text": text}}})
    assert list(asr2._turns) == [] and not asr2.take_sentence_flag()
    audio_tick(asr2)
    assert not asr2.take_sentence_flag() and asr2._held_packets == 0
    audio_tick(asr2)
    assert not asr2.take_sentence_flag() and asr2._held_packets == 1
    audio_tick(asr2)
    assert asr2.take_sentence_flag()
    assert asr2.take_final(1)[0] == text
    assert asr2._interim[asr2._soft_consumed:].strip() == ""
    assert asr2._soft_consumed == len(text)


def test_audio_tick_does_not_force_release_fresh_short_tail_candidate():
    """短尾候选刚出现时，音频节拍不累计强制放行（避免 80ms 内抢切临时标点/半截新句）。"""
    from echobridge.asr.gemini_transcribe import PCM_CHUNK_BYTES

    class FakeWs:
        def send(self, raw: str) -> None:
            pass

        def close(self) -> None:
            pass

    asr = build_asr(_cfg("en"))
    ws = FakeWs()
    asr._ws = ws
    asr._alive = asr._opened = True
    asr._watch_stall = lambda *a, **k: None
    asr._maybe_rotate = lambda *a, **k: None
    head = "We have reviewed the report carefully. The results look solid."
    text = head + " So."
    assert PCM_CHUNK_BYTES == 1280

    def audio_tick():
        asr.accept(np.zeros(320, dtype=np.float32))
        asr.accept(np.zeros(320, dtype=np.float32))

    asr._handle({"serverContent": {"interimInputTranscription": {"text": text}}})
    assert list(asr._turns) == [] and asr._held_packets == 0
    audio_tick()
    audio_tick()
    audio_tick()
    assert list(asr._turns) == [] and asr._held_packets == 0
    # 真实 interim 包仍按原规则：连续 2 包稳定后强制放行
    asr._handle({"serverContent": {"interimInputTranscription": {"text": text}}})
    assert list(asr._turns) == [] and asr._held_packets == 1
    asr._handle({"serverContent": {"interimInputTranscription": {"text": text}}})
    assert list(asr._turns) == [head]
    assert asr._interim[asr._soft_consumed:].strip() == "So."


def test_soft_cut_short_tail_released_by_audio_ticks_when_server_stops_interim():
    """服务端停发 interim 后，短尾候选只靠 40ms 音频节拍在合理时限内强制放行并产 final。

    - 真实包仍是首选：第 2 个相同的真实包立刻放行（旧行为）；
    - 真实包停发时，节拍连续累计 SOFT_EN_TICK_RELEASE 次（≈280ms）也放行，不再无限等服务端 final；
    - 节拍确认不计入 `_held_packets`，临时标点/半截新句不会被前几个节拍抢切；
    - 全程只发音频，绝不发 audioStreamEnd。
    """
    from echobridge.asr.gemini_transcribe import SOFT_EN_TICK_RELEASE

    assert SOFT_EN_TICK_RELEASE == 7

    class FakeWs:
        def __init__(self):
            self.sent: list[str] = []

        def send(self, raw: str) -> None:
            self.sent.append(raw)

        def close(self) -> None:
            pass

    asr = build_asr(_cfg("en"))
    ws = FakeWs()
    asr._ws = ws
    asr._alive = asr._opened = True
    asr._watch_stall = lambda *a, **k: None
    asr._maybe_rotate = lambda *a, **k: None
    head = "We have reviewed the report carefully. The results look solid."
    text = head + " So."

    def audio_tick():
        asr.accept(np.zeros(320, dtype=np.float32))
        asr.accept(np.zeros(320, dtype=np.float32))

    asr._handle({"serverContent": {"interimInputTranscription": {"text": text}}})
    assert list(asr._turns) == [] and asr._held_packets == 0
    # 新文本改写的第 1 拍只记录；之后连续累计节拍：SOFT_EN_TICK_RELEASE-1 拍仍不切
    audio_tick()
    for _ in range(SOFT_EN_TICK_RELEASE - 1):
        audio_tick()
        assert list(asr._turns) == [] and asr._held_packets == 0
    # 再 1 拍达到阈值 → 强制放行（真实 interim 包一个都没再来）
    audio_tick()
    assert asr.take_sentence_flag()
    assert asr.take_final(1)[0] == head
    assert asr._interim[asr._soft_consumed:].strip() == "So."
    # 切完后续拍不会重复切同一尾巴
    audio_tick()
    audio_tick()
    assert list(asr._turns) == []
    sent = [json.loads(x) for x in ws.sent]
    assert sent and all("realtimeInput" in x and "audioStreamEnd" not in x["realtimeInput"] for x in sent)


def test_soft_cut_settled_end_repeat_and_dangling_guards():
    """英文 interim 缺句末标点：只有服务端原样重发同一停稳文本才整段收口，悬空半句绝不切。"""
    from echobridge.asr.gemini_transcribe import _en_settled_end_ok, _find_en_cut_candidate

    # 悬空/待续半句：冠词+形容词、系动词/待续动词、从句引导词、缩写、缩略语
    for bad in (
        "Can I ask about China? It's, you know, this time last year, many people at the same conference said it was a good",
        "uh the the name is Zepbound. The active ingredient is called",
        "CAD happens when coronary",
        "So we're about to celebrate next year we'll celebrate",
        "So look, I think there's tremendous investment",
        "Precisely. The the robotics, um, EV",
    ):
        assert not _en_settled_end_ok(bad), bad
        assert _find_en_cut_candidate(bad)[0] == 0, bad
    # 完整句尾（只是暂缺句号）才允许停稳兜底
    assert _en_settled_end_ok("Now, to make sure everybody's on the same page")
    assert _en_settled_end_ok("Cholesterol deposits or plaques")

    # 批次 4：重复两次无标点临时包只做预览和预译，不再单独强切行把未完句劈成两半（等句末标点或 server_final）。
    asr = build_asr(_cfg("en"))
    page = "Now, to make sure everybody's on the same page"
    asr._handle({"serverContent": {"interimInputTranscription": {"text": page}}})
    assert list(asr._turns) == []
    asr._handle({"serverContent": {"interimInputTranscription": {"text": page}}})
    assert list(asr._turns) == []
    assert asr._current_text() == page

    # 同样重复两次，但结尾是悬空半句：不切，继续等
    stalled = build_asr(_cfg("en"))
    bad_text = "many people at the same conference said it was a good"
    for _ in range(4):
        stalled._handle({"serverContent": {"interimInputTranscription": {"text": bad_text}}})
        assert list(stalled._turns) == []


def test_soft_cut_does_not_chase_temporary_period_from_interim():
    """interim 在停顿处临时补的句号（下一包就被改回/续写）不触发短句误切。"""
    from echobridge.asr.gemini_transcribe import _find_en_cut_candidate

    class FakeWs:
        def send(self, raw: str) -> None:
            pass

        def close(self) -> None:
            pass

    asr = build_asr(_cfg("en"))
    ws = FakeWs()
    asr._ws = ws
    asr._alive = asr._opened = True
    asr._watch_stall = lambda *a, **k: None
    asr._maybe_rotate = lambda *a, **k: None

    def audio_tick():
        asr.accept(np.zeros(320, dtype=np.float32))
        asr.accept(np.zeros(320, dtype=np.float32))

    # 单句 59 字符 < SOFT_EN_SINGLE_CHARS：临时句号不构成候选，节拍再多也不切
    temp = "Let's talk about these phenomenon that's changed the world."
    assert _find_en_cut_candidate(temp) == (0, "")
    asr._handle({"serverContent": {"interimInputTranscription": {"text": temp}}})
    for _ in range(8):
        audio_tick()
    assert list(asr._turns) == [] and not asr.take_sentence_flag()

    # 下一包句号被收回/续写，句子继续长到真正的句末（>= SOFT_EN_SINGLE_CHARS）才整句切出
    grown = "Let's talk about these phenomenon that's changed the world to some extent, which is the anti-obesity drug."
    asr._handle({"serverContent": {"interimInputTranscription": {"text": grown}}})
    for _ in range(4):
        audio_tick()
    assert asr.take_sentence_flag()
    assert asr.take_final(1)[0] == grown


def test_soft_cut_replay_interim_suppressed_until_final():
    """新回合 interim 若在复读本场已交付文本（Gemini 服务端回放），既不展示也不软切成第二行。"""
    asr = build_asr(_cfg("en"))
    asr._ws = object()
    asr._alive = asr._opened = True
    sink: list[tuple[int, str]] = []
    asr.bind_final_sink(lambda seg, src, dst: sink.append((seg, src)))

    def feed_interim(text: str) -> None:
        asr._handle({"serverContent": {"interimInputTranscription": {"text": text}}})

    def feed_final(text: str) -> None:
        asr._handle({"serverContent": {"inputTranscription": {"text": text}}})

    # 第 1 回合：正常软切交付（英文整句 ≥ SOFT_EN_SINGLE_CHARS；连续 3 个相同真实包 = 双包确认）
    first = ("Let's talk about these phenomenon that's changed the world to some extent, "
             "which is the anti-obesity drug.")
    feed_interim(first)
    feed_interim(first)
    feed_interim(first)
    assert list(asr._turns) == [first]
    assert asr.take_final(1)[0] == first
    feed_final(first)
    assert list(asr._turns) == [] and sink == []

    # 第 2 回合：服务端从头复读同一句（新回合 interim 与已交付文本开头完全一致）
    feed_interim(" Let's talk")
    feed_interim(" Let's talk about these phenomenon that's changed the world to some extent, which is the anti-obesity drug.")
    assert asr._current_text() == ""
    assert list(asr._turns) == [] and not asr.take_sentence_flag()
    # 权威 final 给出真正的新内容 → 解除回放嫌疑并正常交付
    feed_final(" Okay, so")
    assert list(asr._turns) == ["Okay, so"]
    assert asr.take_final(2)[0] == "Okay, so"
    assert sink == []

    # 中文回放（近似但不完全相同的历史句 + 大段历史重合）：同样不软切成第二行
    zh = build_asr(_cfg("zh"))
    zh._ws = object()
    zh._alive = zh._opened = True
    zh._remember_delivered((
        "48 岁猝死了。那为什么呢?",
        "因为大家知道医生也很忙, 2017 年呢, 中国有一半医生实际上每周工作是 60 个小时。",
    ))
    zh._handle({"serverContent": {"interimInputTranscription": {
        "text": " 48 岁就猝死。那为什么呢? 因为大家知道医生也很忙, 2017 年呢, 中国有一半医生"}}})
    assert zh._current_text() == ""
    assert list(zh._turns) == []
    # 该回合的权威 final 是真正说的话 → 直接交付（不是回放文本）
    zh._handle({"serverContent": {"inputTranscription": {"text": "后来我就想,"}}})
    assert zh.take_final(3)[0] == "后来我就想,"


def test_late_authoritative_final_after_placeholder_strips_already_cut_prefix():
    """收尾占位落句清空草稿后，服务端迟到的累计全文 final 仍按已软切前缀剥离，不从头重放成第二行。"""
    asr = build_asr(_cfg("en"))
    asr._ws = object()
    asr._alive = asr._opened = True
    sink: list[tuple[int, str]] = []
    asr.bind_final_sink(lambda seg, src, dst: sink.append((seg, src)))

    def audio_tick():
        asr.accept(np.zeros(320, dtype=np.float32))
        asr.accept(np.zeros(320, dtype=np.float32))

    pieces = [
        "We had a JV in China for over 20 years.",
        "You know, the innovation that's happening in China is amazing.",
        "The the robotics, EV battery, even the drug pipeline.",
        "China used to not be part of that.",
        "Now they're a significant part of the drug pipeline.",
        "So look, I think there's tremendous investment opportunity and innovation going on.",
        "I think people are a little bit bearish because the China consumer is not spending.",
        "The US, 70% of the market is the consumer spending, and the consumer keeps spending.",
        "And I think that's why there people are more bearish, but I think, you know, you go to",
    ]
    tail = "Shenzhen, which"
    full = " ".join(pieces + [tail])
    # 服务端在同一个回合里累计下发全文；客户端按句软切成多行（走真实包 + 节拍路径）
    delivered: list[str] = []
    for n in range(120, len(full) + 1, 40):
        asr._handle({"serverContent": {"interimInputTranscription": {"text": full[:n]}}})
        for _ in range(5):
            audio_tick()
        while asr.take_sentence_flag():
            delivered.append(asr.take_final(len(delivered) + 1)[0])
    asr._handle({"serverContent": {"interimInputTranscription": {"text": full}}})
    for _ in range(5):
        audio_tick()
    while asr.take_sentence_flag():
        delivered.append(asr.take_final(len(delivered) + 1)[0])
    assert delivered and delivered[0].startswith("We had a JV in China for over 20 years.")
    assert len(delivered) >= 4
    assert " ".join(delivered).count("We had a JV") == 1
    # 末尾还剩未消费的草稿尾巴（服务端尚未 final）
    rest = asr._interim[asr._soft_consumed:].strip()
    assert rest and rest.endswith("you go to Shenzhen, which")

    # 引擎收尾：先 take_final（占位落句）—— 清空草稿与软切状态
    owner = len(delivered) + 1
    assert asr.take_final(owner) is None
    assert asr._interim == "" and asr._soft_consumed == 0
    # 服务端迟到的权威 final（覆盖本回合全文）到达：只能交付未交付过的尾巴，不能重放开头
    asr._handle({"serverContent": {"inputTranscription": {"text": full}}})
    assert len(sink) == 1
    seg, text = sink[0]
    assert seg == owner
    assert "We had a JV" not in text and text.endswith("Shenzhen, which")
    assert list(asr._turns) == []
    # 已交付各行 + 迟到 final 补的尾巴 = 服务端整回合全文：0 重复 0 漏字
    assert " ".join(delivered + [text]) == full
    # 若没有已软切前缀（普通迟到 final），仍整段交付
    plain = build_asr(_cfg("en"))
    plain._ws = object()
    plain._alive = plain._opened = True
    got: list[tuple[int, str]] = []
    plain.bind_final_sink(lambda seg, src, dst: got.append((seg, src)))
    plain._handle({"serverContent": {"inputTranscription": {"text": "A short late final."}}})
    assert list(plain._turns) == ["A short late final."]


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


# ---------------------------------------------------------------- Wave 8 收尾回归
def test_soft_strip_final_one_char_edit_aligns_delivered_prefix():
    """interim→final 个别错别字/增删字（展生→衍生、累死→给累死）仍剥离已交付前缀，不整句重发。"""
    from echobridge.asr.gemini_transcribe import _alnum_skeleton, _soft_strip_final

    prefix = ("在市场最低迷的时候, 就是断子最多的时候, 因为这个时候大家已经赚不了钱了, "
              "那只能对吧, 使用阿Q的精神对自己自嘲而展生。")
    skel = _alnum_skeleton(prefix)[0]
    # 展生 → 衍生（1 字替换）：只交付未交付尾巴
    final = ("在市场最低迷的时候, 就是断子最多的时候, 因为这个时候大家已经赚不了钱了, 那只能对吧, "
             "使用阿Q的精神对自己自嘲而衍生一些所谓的心理的安慰, 所以呢我们")
    assert _soft_strip_final(final, len(prefix), skel[-10:], prefix_skel=skel) == (
        "一些所谓的心理的安慰, 所以呢我们")
    # 只有尾锚点（占位落句后迟到 final）也能容错对齐到同一位置
    assert _soft_strip_final(final, len(prefix), skel[-10:]) == "一些所谓的心理的安慰, 所以呢我们"

    # 累死 → 给累死（增 1 字）：整句已交付则丢弃（返回空串，不再成新行）
    prefix2 = ("我们怎样用一个手段, 或者我们怎样做哪些工作才能避免让更多的鱼来冲到沙滩上, "
               "而避免呢把我们每个农夫或者渔夫都累死呢?")
    skel2 = _alnum_skeleton(prefix2)[0]
    final2 = (" 我们怎样用一个手段, 或者我们怎样做哪些工作才能避免让更多的鱼来冲到沙滩上, "
              "而避免呢把我们每个农夫或者渔夫都给累死呢?")
    assert _soft_strip_final(final2, len(prefix2), skel2[-10:], prefix_skel=skel2) == ""

    # 锚点完全一致：保持原行为（剥到锚点末尾 / 空尾巴返回空串）
    exact = "We saw a good opportunity today."
    skel_e = _alnum_skeleton(exact)[0]
    whole = exact + " Then we saw something new."
    assert _soft_strip_final(whole, len(exact), skel_e[-16:], prefix_skel=skel_e) == (
        "Then we saw something new.")
    assert _soft_strip_final(whole, len(exact), skel_e[-16:]) == "Then we saw something new."
    assert _soft_strip_final(exact, len(exact), skel_e[-16:]) == ""


def test_late_final_after_interim_edit_does_not_duplicate_soft_cut_turn():
    """软切交付后权威 final 改了一个字并补全后半句：只交付尾巴，已交付句不重发成第二行。"""
    asr = build_asr(_cfg("zh"))
    asr._ws = object()
    asr._alive = asr._opened = True
    interim = ("在市场最低迷的时候, 就是断子最多的时候, 因为这个时候大家已经赚不了钱了, "
               "那只能对吧, 使用阿Q的精神对自己自嘲而展生。")
    for _ in range(3):
        asr._handle({"serverContent": {"interimInputTranscription": {"text": interim}}})
    assert asr.take_sentence_flag()
    piece = asr.take_final(1)[0]
    assert "展生" in piece
    final = ("在市场最低迷的时候, 就是断子最多的时候, 因为这个时候大家已经赚不了钱了, 那只能对吧, "
             "使用阿Q的精神对自己自嘲而衍生一些所谓的心理的安慰, 所以呢我们")
    asr._handle({"serverContent": {"inputTranscription": {"text": final}}})
    assert asr.take_final(2)[0] == "一些所谓的心理的安慰, 所以呢我们"
    assert not asr.take_sentence_flag() and not asr._turns
    assert "在市场最低迷的时候" not in " ".join(asr._turns)


def test_replayed_authoritative_final_is_dropped_or_stripped_to_fresh_tail():
    """authoritative final 大段复读已交付文本：整段已交付则丢弃，带真实新内容则只交付尾巴。"""
    r1 = ("Let's talk about these phenomenon that's changed the world to some extent, "
          "which is the anti-obesity drug.")
    r2 = ("Now, to make sure everybody's on the same page, what is the name of your "
          "anti-obesity drug? Okay, so")
    asr = build_asr(_cfg("en"))
    asr._ws = object()
    asr._alive = asr._opened = True
    for i, text in enumerate((r1, r2), start=1):
        asr._handle({"serverContent": {"inputTranscription": {"text": text}}})
        assert asr.take_final(i)[0] == text
    # 服务端把开场逐句重发为 final（已全部交付）→ 不产生新 turn/行
    replay = " " + r1 + " " + r2 + " the the"
    asr._handle({"serverContent": {"inputTranscription": {"text": replay}}})
    assert not asr.take_sentence_flag() and list(asr._turns) == []
    assert not asr._interim
    # final 偏离后带真实新内容：只交付未交付的尾巴
    fresh = r1 + " And that is exactly why we are here today to discuss the next question."
    asr._handle({"serverContent": {"inputTranscription": {"text": fresh}}})
    assert asr.take_final(3)[0] == (
        "And that is exactly why we are here today to discuss the next question.")
    # 普通 final 不被回放守卫误伤
    plain = build_asr(_cfg("en"))
    plain._ws = object()
    plain._alive = plain._opened = True
    plain._handle({"serverContent": {"inputTranscription": {"text": "Okay, so"}}})
    assert plain.take_final(1)[0] == "Okay, so"


def test_mid_turn_replayed_remainder_after_soft_cut_is_suppressed():
    """本回合已软切交付后，未消费尾巴若是已交付句子的开头（服务端复读）→ 不展示不提交。"""
    asr = build_asr(_cfg("en"))
    asr._ws = object()
    asr._alive = asr._opened = True
    first = "Now, to make sure everybody's on the same page."
    asr._handle({"serverContent": {"inputTranscription": {"text": first}}})
    assert asr.take_final(1)[0] == first
    head = ("So, we end up with these strange sounding names. Let's talk about these "
            "phenomenon that's changed the world to some extent, which is the anti-obesity drug.")
    mixed = head + " Now, to make sure everybody's"
    for _ in range(3):
        asr._handle({"serverContent": {"interimInputTranscription": {"text": mixed}}})
    assert asr.take_sentence_flag()
    assert asr.take_final(2)[0] == head
    # 下一包到达：尾巴 "Now, to make sure everybody's" 是已交付句子的开头 → 压住
    asr._handle({"serverContent": {"interimInputTranscription": {"text": mixed}}})
    assert asr._current_text() == ""
    assert not asr.take_sentence_flag()
    # 权威 final 给出真正的新内容 → 正常交付（不被误判成回放前缀）
    final = ("Yeah. So, by the way, who comes up with these names? Where do you get these names?")
    asr._handle({"serverContent": {"inputTranscription": {"text": final}}})
    assert asr.take_final(3)[0] == final


def test_formatted_list_interim_filter_covers_leading_space_and_bullets():
    """formatted-list 过滤：覆盖前导空白 + *Option / **Step 等形态，不误杀正常含 * 文本。"""
    from echobridge.asr.gemini_transcribe import _FORMATTED_LIST_RE

    for glitch in (
        '    *   *Option 1: The "Classic" (The "I\'m a student" approach).*',
        '    *   **Step 1: Identify the "Target":** The target is the last 3 digits',
        '*   **The "Big 4":** The undisputed kings.',
        " *Option 2: second choice",
        "**Note:** this is a generated heading",
    ):
        assert _FORMATTED_LIST_RE.match(glitch), glitch
    for normal in (
        "我们讨论了 2 * 3 = 6 这个例子。",
        "*重要*的内容需要提前准备。",
        "这一节讲的是 *emphasis* 的用法。",
        "The *option* value is missing in this config.",
    ):
        assert not _FORMATTED_LIST_RE.match(normal), normal

    asr = build_asr(_cfg("zh"))
    asr._handle({"serverContent": {"interimInputTranscription": {"text": "这部分叫 Release Notes"}}})
    asr._handle({"serverContent": {"interimInputTranscription": {
        "text": '    *   *Option 1: The "Classic" (The "I\'m a student" approach).*'}}})
    assert asr._current_text() == "这部分叫 Release Notes"
    asr._handle({"serverContent": {"interimInputTranscription": {"text": "接下来讲 *重要* 的内容。"}}})
    assert "*重要*" in asr._current_text()


def test_formatted_list_interim_garbage_dropped_for_english_source():
    """英文源同样丢弃 Gemini 偶发的 Markdown 列表 interim 垃圾，正常英文不受影响。"""
    garbage = (
        '        *   *Step 1: Identify the core problem.* The user wants to know '
        'how to get a "good" score on the SAT.\n        '
    )
    asr = build_asr(_cfg("en"))
    asr._handle({"serverContent": {"interimInputTranscription": {
        "text": "We are talking about heart health today."}}})
    assert "heart health" in asr._current_text()
    asr._handle({"serverContent": {"interimInputTranscription": {"text": garbage}}})
    assert "SAT" not in asr._current_text()
    # 正常英文句子（含句首普通单词与行内 *）不被当作格式化垃圾。
    asr._handle({"serverContent": {"interimInputTranscription": {
        "text": "Option two is also possible for this plan."}}})
    assert "Option two" in asr._current_text()


# ---------------------------------------------------------------------------
# 返工整改 A2–A5：回放门槛、_en_settled_end_ok、CoT 垃圾 final、stream_end 审计
# ---------------------------------------------------------------------------


def test_common_english_opening_not_suppressed_as_replay():
    asr = build_asr(_cfg("en"))
    asr._ws = object()
    asr._alive = asr._opened = True
    asr._remember_delivered(("I think that we should start now.",))
    assert len(asr._delivered_skels) == 1

    asr._handle({"serverContent": {"interimInputTranscription": {"text": "I think that"}}})
    assert asr._replay_turn is False
    assert asr._current_text() == "I think that"

    # 同开头但达到 16 alnum 的完整回放仍应被压住
    asr2 = build_asr(_cfg("en"))
    asr2._ws = object()
    asr2._alive = asr2._opened = True
    asr2._remember_delivered(("I think that we should start now.",))
    asr2._handle({"serverContent": {"interimInputTranscription": {
        "text": "I think that we should start now. Next part"
    }}})
    assert asr2._replay_turn is True
    assert asr2._current_text() == ""


def test_en_settled_end_ok_allows_determiner_plus_noun_blocks_adjective():
    from echobridge.asr.gemini_transcribe import _en_settled_end_ok

    assert _en_settled_end_ok("We need to visit the doctor") is True
    assert _en_settled_end_ok("We need to go to the store") is True
    assert _en_settled_end_ok("He told me that it was a good") is False
    # 弯引号缩写必须与直引号同等拦截
    assert _en_settled_end_ok("I want to know whether we’ll") is False
    assert _en_settled_end_ok("I want to know whether we'll") is False


def test_llm_cot_garbage_final_dropped_while_outline_final_kept():
    asr = build_asr(_cfg("en"))
    asr._ws = object()
    asr._alive = asr._opened = True
    events: list[tuple[str, dict]] = []
    asr.bind_stream_audit(lambda kind, **kw: events.append((kind, kw)))

    cot = (
        '*   *Step 1: Identify the core problem.* The user wants to know how '
        'to get a "good" score on the SAT.'
    )
    asr._handle({"serverContent": {"inputTranscription": {"text": cot}}})
    assert list(asr._turns) == []
    assert asr.take_final(1) is None
    discarded = [f for k, f in events if k == "asr_discarded_final"]
    assert discarded and discarded[0]["reason"] == "llm_cot_garbage"

    # 普通 Markdown 列表 final 仍必须原样交付（既有契约不变）
    outline = "*   **Outline**\n   * **Goals:** Follow up"
    asr._handle({"serverContent": {"inputTranscription": {"text": outline}}})
    assert asr.take_final(2)[0].startswith("*   **Outline**")


def test_notify_speech_end_emits_stream_end_sent_audit():
    sent: list[dict] = []
    audits: list[tuple[str, dict]] = []

    class FakeWs:
        def send(self, text: str) -> None:
            sent.append(json.loads(text))

        def close(self) -> None:
            pass

    asr = build_asr(_cfg("zh"))
    asr._ws = FakeWs()
    asr._alive = True
    asr.bind_stream_audit(lambda kind, **kw: audits.append((kind, kw)))

    asr.accept(np.full(320, 0.2, dtype=np.float32))
    asr.notify_speech_end()
    ends = [f for k, f in audits if k == "asr_stream_end_sent"]
    assert len(ends) == 1 and ends[0]["had_tail"] is True
    assert len(sent) == 2 and sent[-1] == {"realtimeInput": {"audioStreamEnd": True}}

    # 无尾包时（整包已发出）同样留痕 had_tail=False
    sent.clear()
    asr.accept(np.full(1280, 0.2, dtype=np.float32))
    asr.notify_speech_end()
    ends = [f for k, f in audits if k == "asr_stream_end_sent"]
    assert len(ends) == 2 and ends[1]["had_tail"] is False
    assert sent[-1] == {"realtimeInput": {"audioStreamEnd": True}}
