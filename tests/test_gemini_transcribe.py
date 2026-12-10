"""Gemini 3.5 Transcribe Live 离线协议、状态机、代理、引擎与 UI 回归测试。"""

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
    VAD_SILENCE_MS,
    GeminiTranscribeAsr,
    _clean_cjk_spaces,
    _parse_close_payload,
    _sanitize_error,
    _smart_delta,
    _strip_prev_tail,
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
    assert "gemini_transcribe" in providers.list_asr()
    assert "gemini_transcribe" in caps.ASR_CAPS
    assert "gemini_transcribe" in {k for _, k in caps.engine_choices()}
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
    assert setup["generationConfig"] == {"responseModalities": ["TEXT"]}
    assert setup["realtimeInputConfig"] == {
        "automaticActivityDetection": {
            "disabled": False,
            "endOfSpeechSensitivity": "END_SENSITIVITY_HIGH",
            "silenceDurationMs": VAD_SILENCE_MS,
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


# ------------------------------------------------------------------ 字幕对齐与悬浮条回归
def test_clean_cjk_spaces_and_handle_normalization():
    assert _clean_cjk_spaces("我们现在 将要 进行的是 最后的 结辩环节。") == "我们现在将要进行的是最后的结辩环节。"
    assert _clean_cjk_spaces("Hello world, this is Mayo Clinic.") == "Hello world, this is Mayo Clinic."
    assert _clean_cjk_spaces("这是 CAD 冠状动脉 疾病。") == "这是 CAD 冠状动脉疾病。"

    asr = build_asr(_cfg("zh"))
    asr.set_segment(1)
    asr._handle({"serverContent": {"interimInputTranscription": {"text": "好的， 我们 首先"}}})
    assert asr._current_text() == "好的，我们首先"
    asr._handle({
        "serverContent": {
            "inputTranscription": {"text": "好的， 我们 首先 有请 反方。"},
            "turnComplete": True,
        }
    })
    assert asr.take_final(1) == ("好的，我们首先有请反方。", "")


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



# ------------------------------------------------------------------ Gemini 中译英三层优化回归
def test_smart_delta_handles_historical_edits_condensation_and_tail_rewrite():
    # 1) 早期单字纠错（反方 -> 正方）同时追加新话轮
    prev = (
        "我们现在将要进行的是最后的辩环节。首先由反方进行辩。"
        "的确，我承认，在不能说谎了之后。"
    )
    full = (
        "我们现在将要进行的是最后的辩环节。首先由正方进行辩。"
        "的确，我承认，在不能说谎了之后。"
        "那可是没有办法，人要达成欲望、发泄仇恨、消灭嫉妒，不能巧取那就豪夺。"
    )
    assert _smart_delta(prev, full) == "那可是没有办法，人要达成欲望、发泄仇恨、消灭嫉妒，不能巧取那就豪夺。"

    # 2) 旧段落被凝练导致 len(full) < len(prev)，同时尾部追加了全新内容
    prev2 = (
        "谎言是犯罪的手段。谎言不是犯罪的动机。一个没有谎言的世界里，人跟人会不会有差距？"
        "还是会有差距。会不会有匮乏？会不会有嫉妒？人会不会愤怒？会不会有仇恨？这些都是消除不了的。"
        "我可以把一个大厅拍起来很广阔，可以把一个男的拍起来比较高，侧个脸让女朋友看起来脸小一点。"
    )
    full2 = (
        "谎言是犯罪的手段，不是犯罪的动机。人依然有差距与仇恨。"
        "我可以把一个大厅拍起来很广阔，可以把一个男的拍起来比较高，侧个脸让女朋友看起来脸小一点。"
        "这都是取景。你拍一部电影，几十个小时。"
    )
    assert len(full2) < len(prev2)
    assert _smart_delta(prev2, full2) == "这都是取景。你拍一部电影，几十个小时。"

    # 3) 末句被改写同时追加新话轮
    prev3 = "你一定能够想到方法去得到。\n\n对方说我们在讲犯罪，你们在讲劈腿，在讲小说。我们在讲美。"
    full3 = (
        "你一定能够想到方法去得到。\n\n对方说，是。拍照的时候取景其实也是撒谎。"
        "不同的取景就是对现实的某些挑选。我可以把一个大厅拍起来很广阔。"
    )
    delta3 = _smart_delta(prev3, full3)
    assert "拍照的时候取景其实也是撒谎" in delta3
    assert "大厅拍起来很广阔" in delta3

    # 4) 纯删减或仅改写末尾一词（无新增内容）仍返回空串
    assert _smart_delta("First sentence. Second.", "First sentence.") == ""
    assert _smart_delta("Hello world. How are you?", "Hello world. How are they?") == ""


def test_strip_prev_tail_and_interleaved_turn_ownership():
    prev_final = "可是，就算它是个罪恶的世界，它好歹得是个漂亮的世界。"
    assert _strip_prev_tail(prev_final, "个漂亮的世界。") == ""
    assert _strip_prev_tail(prev_final, "个漂亮的世界，我们生活在今天") == "我们生活在今天"
    assert _strip_prev_tail(prev_final, "我们生活在今天") == "我们生活在今天"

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
    """流式阶段中文长句按逗号单调拆块，定稿后按自然句界与整行终译 1 对 1 对齐，零 … 零重复块。"""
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

    # 2) 中文逗号单调拆成 3 块，整行终译按自然句界为 2 句 -> 双窗口均 2 对 2 精准落位，无 `…` 无兜底块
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
    assert len(ov9) == 2 and len(pn9) == 2
    assert all(not draft and dst and dst != "…" for _s, dst, draft in ov9)
    assert all(s and d for s, d in pn9)

    panel.close()
    ov.close()



def test_gemini_zh_overlay_shrink_blocks_preserves_visible_slot_for_final_hold(qapp):
    """流式 3 块在终译到达后合为 2 块且新行已入场时，新尾块须接管可见槽位以触发终译留读。"""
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

    # Row 11 终译到达，3 块合为 2 块：第 2 块（合并后的尾块）必须接管可见槽位并保留在屏幕完成绘制
    ov.apply_event(
        Event(
            "translation",
            11,
            dst11,
            meta={"rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 2, "seg": 11, "cover_text": src11},
        )
    )
    ov._flush_dirty()
    assert len(ov._blocks[11]) == 2
    assert id(ov._blocks[11][1]) in ov._visible_ids
    ov.close()


# ------------------------------------------------------------------ Gemini 英译中 T4 专项回归
def test_fix_latin_punct_spacing_handles_verbatim_glue_and_skips_urls_and_abbrevs():
    from echobridge.asr.gemini_transcribe import _clean_transcript, _fix_latin_punct_spacing

    assert _fix_latin_punct_spacing("people are bearish?are they wrong") == "people are bearish? are they wrong"
    assert _fix_latin_punct_spacing("innovation is amazing.We have a JV.") == "innovation is amazing. We have a JV."
    assert _fix_latin_punct_spacing("that's great!Now let's continue.") == "that's great! Now let's continue."
    # 排除 URL、小数、单字母缩写与常规称谓
    assert _fix_latin_punct_spacing("Visit https://aistudio.google.com/app?key=abc now.") == (
        "Visit https://aistudio.google.com/app?key=abc now."
    )
    assert _fix_latin_punct_spacing("U.S.Economy grew 1.5% under Dr.Smith.") == (
        "U.S.Economy grew 1.5% under Dr.Smith."
    )
    assert _clean_transcript("中国 创新 很强，bearish?are you sure.") == "中国创新很强，bearish? are you sure."


def test_smart_mode_recovers_swallowed_tail_and_prevents_duplicate_replay():
    cfg = _cfg("en")
    cfg.gemini_transcribe.mode = "SMART"
    asr = GeminiTranscribeAsr(cfg.asr, cfg.gemini_transcribe, source_lang="en")
    asr.set_segment(2)

    q_head = "How do you look at the Chinese market? Are people too bearish right now?"
    swallowed = (
        "So, we're about to celebrate 40 years in Hong Kong. "
        "We've had a JV in China for over 20 years. "
        "You know, the innovation that's happening in China is amazing."
    )
    peak_interim = f"{q_head} {swallowed}"

    # 1) 中间结果完整识别出 215+ 字符
    asr._handle({"serverContent": {"interimInputTranscription": {"text": peak_interim}}})
    assert asr._current_text() == peak_interim

    # 2) 定稿瞬间服务端 SMART 自主砍掉后 3 句 145+ 字符，只剩 70 字符提问
    asr._handle({"serverContent": {"inputTranscription": {"text": q_head}}})
    assert asr.take_final(2) == (q_head, "")
    # 守卫必须把被吞掉的 3 句补发到队列中
    recovered = asr.take_final(3)
    assert recovered is not None
    assert "40 years in Hong Kong" in recovered[0]
    assert "innovation that's happening in China is amazing" in recovered[0]

    # 3) 若下一轮服务端把刚才补发过的尾段又拼回累计串，防重锚点不得重复下发
    next_sentence = "And robotics is accelerating fast."
    asr._handle({"serverContent": {"inputTranscription": {"text": f"{q_head} {swallowed} {next_sentence}"}}})
    assert asr.take_final(4) == (next_sentence, "")


def test_smart_mode_minor_condensation_does_not_false_trigger_tail_recovery():
    from echobridge.asr.gemini_transcribe import _recover_smart_swallowed_tail

    peak = "Um, well, I think the market is basically very strong right now."
    final = "I think the market is very strong right now."
    assert _recover_smart_swallowed_tail(final, peak) == ""

    # 真实长段吞尾复现（504c -> 358c，比例 1.41x，且 final 末尾补回了问句）
    peak_real = (
        "Can I ask you about China? It's, you know, this time last year, many people at the same "
        "conference said it was a good opportunity. It remains a good opportunity and is structurally "
        "bullish. It's still a good opportunity, but the market doesn't seem to be responding. "
        "Just your sense, are we too bearish? Are we just not patient enough? "
        "So, we're about to celebrate next year we'll celebrate 40 years in Hong Kong. "
        "We've had a JV in China for over 20 years. "
        "You know, the innovation that's happening in China is amazing."
    )
    final_real = (
        "Can I ask you about China? This time last year, many people at the same conference said "
        "it was a good opportunity. It remains a good opportunity and is structurally bullish. "
        "It's still a good opportunity, but the market doesn't seem to be responding. "
        "Just your sense, are we too bearish? Are we just not patient enough? "
        "How do you look at the Chinese market?"
    )
    rec = _recover_smart_swallowed_tail(final_real, peak_real)
    assert "40 years in Hong Kong" in rec
    assert "JV in China for over 20 years" in rec
    assert "innovation that's happening in China is amazing" in rec

    # 长段末尾去口水词改写（1080c -> 978c，末段语义已在 final 中保留）不得误触发补发重复
    prefix_long = "The robotics and EV battery sector is growing rapidly across global supply chains. " * 10
    peak_filler = (
        prefix_long
        + "You're really seeing it. What could change that perception then. I mean, is it something "
        "that they need to do for the consumer? I mean I I I do think that you know that stimulus "
        "getting the consumer to spend is going to be very important in China. Interestingly, for China,"
    )
    final_clean = (
        prefix_long
        + "You're really seeing it. Is it something that they need to do? "
        "I do think the consumer is key. Getting the consumer stimulus and spending is going to be "
        "very important in China. Interestingly, for China,"
    )
    assert _recover_smart_swallowed_tail(final_clean, peak_filler) == ""

