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

    c_qwen = _cfg("en")
    c_qwen.asr.provider = "qwen_cloud_asr"
    c_qwen.mode = "interp"
    c_qwen.mt.provider = "deepseek"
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

    # 前序块改字 + 最终定稿到达（含第 2 块开场后迟到抵达）→ 仍补进 backlog
    u0_fixed = "I'm Dr. Stephen Kopecky, a cardiologist at Mayo Clinic. We help."
    eng._offer_live_caption(Event("partial", 2, "The symptoms, diagnosis, and treatment.", meta={"vid": 1}))
    eng._offer_live_caption(
        Event("final", 1, u0_fixed + " " + u1, meta={"vid": 2, "rev": 1})
    )
    assert (1, 0, u0_fixed, True) in [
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

    # 若第 2 块尚无句块译文、整行终译又合句拆不动 → 两边同步追加整行兜底块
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
    pn2_rows = [(" ".join(it.src.text().split()), " ".join(it.dst.text().split())) for it in panel2._flat]
    assert any(s == "" and t == whole_merged for s, t in ov2_rows)
    assert any(s == "" and t == whole_merged for s, t in pn2_rows)

    panel.close()
    ov.close()
    panel2.close()
    ov2.close()
