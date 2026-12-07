import threading
from types import SimpleNamespace

import pytest

from echobridge.asr.azure_speech import AzureMaiSdkAsr, AzureSpeechAsr
from echobridge.config import AppConfig, AzureConfig, clear_credentials
from echobridge.engine import Engine, _Segment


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
