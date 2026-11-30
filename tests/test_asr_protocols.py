"""三家云识别服务的协议层测试。

没有凭证也能测的部分：帧格式、签名、参数结构。
这些地方错一个字节就连不上，是调试成本最高的地方，所以要锁住。
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from echobridge.config import AliyunConfig, AppConfig, GoogleConfig, VolcConfig


# ------------------------------------------------------------------ 阿里 NLS
def _ali():
    c = AliyunConfig()
    c.access_key_id = "LTAI-test-id"
    c.access_key_secret = "test-secret"
    c.app_key = "appkey123"
    return c


def test_aliyun_ready_rules():
    c = AliyunConfig()
    assert c.ready() is False
    c.app_key = "k"
    assert c.ready() is False          # 光有 appkey 不够
    c.token = "manual-token"
    assert c.ready() is True           # 手填 token 也行
    c.token = ""
    c.access_key_id, c.access_key_secret = "id", "sec"
    assert c.ready() is True           # AK/SK 也行


def test_aliyun_url_uses_area():
    from echobridge.asr.aliyun_nls import AliyunNlsAsr

    cfg = AppConfig()
    cfg.aliyun = _ali()
    a = AliyunNlsAsr(cfg.asr, cfg.aliyun)
    assert a.url("T").startswith("wss://nls-gateway-cn-shanghai.aliyuncs.com/ws/v1?token=T")

    cfg.aliyun.area = "cn-beijing"
    assert "cn-beijing" in AliyunNlsAsr(cfg.asr, cfg.aliyun).url("T")


def test_aliyun_start_frame_shape():
    from echobridge.asr.aliyun_nls import AliyunNlsAsr

    cfg = AppConfig()
    cfg.aliyun = _ali()
    a = AliyunNlsAsr(cfg.asr, cfg.aliyun)
    f = a.start_frame()
    h = f["header"]
    assert h["namespace"] == "SpeechTranscriber"
    assert h["name"] == "StartTranscription"
    assert h["appkey"] == "appkey123"
    assert len(h["task_id"]) == 32
    p = f["payload"]
    assert p["format"] == "pcm" and p["sample_rate"] == 16000
    # 中间结果必须开，否则屏幕要等整句
    assert p["enable_intermediate_result"] is True
    assert 200 <= p["max_sentence_silence"] <= 6000


def test_aliyun_sentence_silence_follows_vad():
    """服务端断句要跟本地 VAD 对齐。

    写死 2000ms 时，VAD 650ms 就收句了，服务端还没定稿，result() 只能拿到
    partial，句尾缺字；写太小（600ms）又会在正常停顿处把句子切碎。
    """
    c = AliyunConfig()
    assert c.language == "zh"
    assert c.sentence_silence_ms() == 1000
    c.language = "en"
    assert c.sentence_silence_ms() == 1100
    c.max_sentence_silence = 1500          # 手填优先
    assert c.sentence_silence_ms() == 1500
    c.max_sentence_silence = 50            # 低于服务端下限时兜底
    assert c.sentence_silence_ms() == 200


def test_aliyun_hotword_uses_vocabulary_id_only():
    """阿里热词只能引用词表 ID，不能内联传字符串。"""
    from echobridge.asr.aliyun_nls import AliyunNlsAsr

    cfg = AppConfig()
    cfg.aliyun = _ali()
    cfg.aliyun.vocabulary_id = "vocab-123"
    p = AliyunNlsAsr(cfg.asr, cfg.aliyun).start_frame()["payload"]
    assert p["vocabulary_id"] == "vocab-123"


def test_aliyun_signature_is_deterministic():
    from echobridge.asr.aliyun_nls import AliyunToken

    t = AliyunToken(_ali())
    params = t.token_params(nonce="fixed-nonce")
    sig1 = t.signature(params, "test-secret")
    sig2 = t.signature(params, "test-secret")
    assert sig1 == sig2
    assert len(sig1) == 28          # HMAC-SHA1 → 20 字节 → base64 28 字符
    params["SignatureNonce"] = "other"
    assert t.signature(params, "test-secret") != sig1


def test_aliyun_parse_result_events():
    from echobridge.asr.aliyun_nls import AliyunNlsAsr

    cfg = AppConfig()
    cfg.aliyun = _ali()
    a = AliyunNlsAsr(cfg.asr, cfg.aliyun)
    a._handle({"header": {"name": "TranscriptionResultChanged"},
               "payload": {"result": "各位同事"}})
    assert a._partial == "各位同事"
    a._handle({"header": {"name": "SentenceEnd"}, "payload": {"result": "各位同事。"}})
    assert a._text == "各位同事。"
    assert a._partial == ""


# ------------------------------------------------------------------ 火山（豆包）
def test_volc_frame_layout():
    """4 字节 header + 4 字节大端长度 + payload。错一个字节服务端就断开。"""
    from echobridge.asr.volc_asr import MSG_AUDIO_ONLY, MSG_FULL_REQUEST, build_frame

    frame = build_frame(MSG_FULL_REQUEST, b'{"a":1}')
    assert frame[0] == 0x11          # version 1 + header size 4 字节
    assert frame[1] >> 4 == MSG_FULL_REQUEST
    assert frame[2] == 0x10          # JSON 序列化 + 不压缩
    assert frame[3] == 0x00
    assert int.from_bytes(frame[4:8], "big") == 7
    assert frame[8:] == b'{"a":1}'

    audio = build_frame(MSG_AUDIO_ONLY, b"\x01\x02", flags=0x02)
    assert audio[1] & 0x0F == 0x02   # 最后一包标记


def test_volc_frame_roundtrip():
    from echobridge.asr.volc_asr import MSG_FULL_RESPONSE, build_frame, parse_frame

    payload = json.dumps({"code": 1000, "result": {"text": "你好"}}).encode()
    mt, flags, ser, out = parse_frame(build_frame(MSG_FULL_RESPONSE, payload))
    assert mt == MSG_FULL_RESPONSE
    assert out == payload


def test_volc_headers_two_auth_styles():
    from echobridge.asr.volc_asr import VolcAsr

    cfg = AppConfig()
    cfg.volc = VolcConfig()
    cfg.volc.api_key = "ak-123"
    h = VolcAsr(cfg.asr, cfg.volc).headers()
    assert h["X-Api-Key"] == "ak-123"
    assert "X-Api-App-Key" not in h
    assert h["X-Api-Resource-Id"] == "volc.seedasr.sauc.duration"   # 默认 2.0
    assert h["X-Api-Sequence"] == "-1"

    cfg.volc = VolcConfig()
    cfg.volc.app_id, cfg.volc.access_token = "app1", "tok1"
    h2 = VolcAsr(cfg.asr, cfg.volc).headers()
    assert h2["X-Api-App-Key"] == "app1" and h2["X-Api-Access-Key"] == "tok1"
    assert "X-Api-Key" not in h2


def test_volc_first_payload_structure():
    from echobridge.asr.volc_asr import VolcAsr

    cfg = AppConfig()
    cfg.volc = VolcConfig()
    cfg.volc.api_key = "k"
    cfg.volc.boosting_table_name = "safety-terms"
    p = VolcAsr(cfg.asr, cfg.volc).first_payload()
    assert p["audio"]["format"] == "pcm"
    assert p["audio"]["rate"] == 16000
    assert p["audio"]["bits"] == 16
    assert p["request"]["show_utterances"] is True
    assert p["request"]["result_type"] == "single"
    assert p["request"]["boosting_table_name"] == "safety-terms"
    # 云端标点必须开着：我们不自己补（VOLC_SENTENCE.cloud_punct=True 不包
    # RulePunctuatedAsr），两边都补会出现"。。"和莫名其妙的逗号。
    assert p["request"]["enable_punc"] is True
    # 服务端判停必须**早于**本地 VAD：反过来的话这一句的定稿会落到下一段头上
    # （"每块最后一个词跑到下一块"）。原来写死 1200，中文本地 650，永远晚 550ms。
    assert p["request"]["end_window_size"] < VolcAsr.preferred_min_silence_ms


def test_volc_result_returns_only_new_text():
    """服务端给累积全文且没有 utterances 时，必须只吐新增部分。"""
    from echobridge.asr.volc_asr import VolcAsr

    cfg = AppConfig()
    cfg.volc = VolcConfig()
    cfg.volc.api_key = "k"
    a = VolcAsr(cfg.asr, cfg.volc)
    a._handle({"code": 1000, "result": {"text": "第一句话。"}})
    assert a.result() == "第一句话。"
    a.reset()
    a._handle({"code": 1000, "result": {"text": "第一句话。第二句话。"}})
    assert a.result() == "第二句话。"


def test_volc_utterances_split_definite_and_partial():
    """有 utterances 时按 definite 精确区分定稿/中间，这是同传能用的关键。"""
    from echobridge.asr.volc_asr import VolcAsr

    cfg = AppConfig()
    cfg.volc = VolcConfig()
    cfg.volc.api_key = "k"
    a = VolcAsr(cfg.asr, cfg.volc)
    a._handle({"code": 1000, "result": {"utterances": [
        {"text": "各位同事，", "definite": True, "start_time": 0},
        {"text": "今天上午", "definite": False, "start_time": 1200},
    ]}})
    # 中间结果要能立刻显示，不能等整句定稿
    assert a._partial == "今天上午"
    # result() 交付的是「本段到目前为止的完整文本」：已定稿 + 还没定稿的那一截。
    # 原来只交定稿，VAD 在句子中间落句时后半句会被吞掉（字幕从 115 字缩回 58 字）。
    assert a.result() == "各位同事，今天上午"

    # 同一句稍后变成 definite：起始时间已经取走，不能再吐一遍
    a._handle({"code": 1000, "result": {"utterances": [
        {"text": "各位同事，今天上午", "definite": True, "start_time": 1200},
    ]}})
    assert a.result() == ""

    # 真正的新一句（新的起始时间）照常交付
    a._handle({"code": 1000, "result": {"utterances": [
        {"text": "我们今天讨论三件事。", "definite": True, "start_time": 3000},
    ]}})
    assert a.result() == "我们今天讨论三件事。"


def test_volc_utterances_dedup_by_start_time():
    """服务端重复下发同一句时不重复拼接。"""
    from echobridge.asr.volc_asr import VolcAsr

    cfg = AppConfig()
    cfg.volc = VolcConfig()
    cfg.volc.api_key = "k"
    a = VolcAsr(cfg.asr, cfg.volc)
    for _ in range(3):
        a._handle({"code": 1000, "result": {"utterances": [
            {"text": "安全检查结果。", "definite": True, "start_time": 0},
        ]}})
    assert a.result() == "安全检查结果。"


def test_volc_requires_credentials():
    from echobridge.asr.volc_asr import VolcAsr

    cfg = AppConfig()
    with pytest.raises(RuntimeError) as ei:
        VolcAsr(cfg.asr, VolcConfig())
    assert "AppID" in str(ei.value)


# ------------------------------------------------------------------ Google v2
def test_google_requires_credentials():
    from echobridge.asr.google_grpc import GoogleGrpcAsr

    cfg = AppConfig()
    with pytest.raises(RuntimeError) as ei:
        GoogleGrpcAsr(cfg.asr, GoogleConfig())
    assert "服务账号" in str(ei.value)


def test_google_uses_windows_proxy_and_respects_explicit_routes(monkeypatch):
    from echobridge import netprobe

    host = "us-speech.googleapis.com"
    monkeypatch.setattr(netprobe.sys, "platform", "win32")
    for name in ("grpc_proxy", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(netprobe, "getproxies", lambda: {"https": "http://localhost:7890"})
    monkeypatch.setattr(netprobe, "proxy_bypass", lambda host: False)
    assert netprobe.grpc_proxy_options(host) == [("grpc.http_proxy", "http://localhost:7890")]
    monkeypatch.setenv("grpc_proxy", "http://localhost:8123")
    assert netprobe.grpc_proxy_options(host) == []
    monkeypatch.delenv("grpc_proxy")
    monkeypatch.setattr(netprobe, "proxy_bypass", lambda host: True)
    assert netprobe.grpc_proxy_options(host) == []


def test_google_locale_mapping():
    """普通话必须是 cmn-Hans-CN，zh-CN 在 Google 上不是合法代码。"""
    from echobridge.asr.google_grpc import LOCALE

    assert LOCALE["zh"] == "cmn-Hans-CN"
    assert LOCALE["yue"] == "yue-Hant-HK"
    assert LOCALE["en"] == "en-US"


def test_google_recognizer_path_needs_project():
    """v2 的请求路径离不开项目 ID，拼不出来要当场报错而不是发出去 404。"""
    from echobridge.asr.google_grpc import GoogleGrpcAsr

    cfg = AppConfig()
    g = GoogleConfig()
    g.access_token = "tok"
    g.project = "demo-proj"
    g.area = "us"
    a = GoogleGrpcAsr.__new__(GoogleGrpcAsr)   # 只测路径拼接，不建连接
    a.cfg = g
    assert a._resolve_project() == "demo-proj"



def test_registry_has_all_three():
    from echobridge import providers

    names = set(providers.list_asr())
    assert {"aliyun", "volc", "google"} <= names


def test_config_masks_new_credentials():
    cfg = AppConfig()
    cfg.aliyun.access_key_secret = "SECRETSECRETSECRET"
    cfg.volc.access_token = "TOKENTOKENTOKEN"
    cfg.google.access_token = "GTOKENGTOKENGTOKEN"
    red = cfg.redacted()
    assert red["aliyun"]["access_key_secret"] != cfg.aliyun.access_key_secret
    assert red["volc"]["access_token"] != cfg.volc.access_token
    assert red["google"]["access_token"] != cfg.google.access_token


def test_volc_parse_frame_strips_sequence_field():
    """flags bit0 表示带 4 字节 sequence，不跳过就解不出 JSON（真实踩过）。"""
    from echobridge.asr.volc_asr import parse_frame

    body = b'{"code":1000,"result":{"text":"\\u4f60\\u597d"}}'
    seq = (579).to_bytes(4, "big")
    header = bytes([0x11, (0x09 << 4) | 0x01, 0x10, 0x00])
    frame = header + (len(seq) + len(body)).to_bytes(4, "big") + seq + body

    mt, flags, ser, payload = parse_frame(frame)
    assert mt == 0x09 and flags == 0x01
    assert payload == body, "sequence 必须被剥掉，否则 json 解析必失败"


def test_azure_translate_target_locale_mapping():
    """SDK 返回的 translation 键是 locale（zh-Hans），用短码 zh 查会永远是空。

    这是英译中"完全没有译文"的真实原因，必须锁住。
    """
    from echobridge.asr.azure_translate import TARGET, AzureTranslateAsr

    cfg = AppConfig()
    cfg.azure.api_key = "k" * 32
    cfg.azure.region = "eastasia"
    a = AzureTranslateAsr(cfg.azure, source="en", target="zh")
    assert a.target == "zh"
    assert a.target_locale == "zh-Hans"
    assert TARGET["zh"] == "zh-Hans"
    a.close()


# ------------------------------------------------------------------ 未就绪音频与建连
class _FakeWS:
    def __init__(self) -> None:
        self.sent: list[bytes] = []

    def send_binary(self, payload: bytes) -> None:
        self.sent.append(payload)


def test_pending_audio_is_bounded_and_counted():
    """未就绪缓存必须有界；丢掉的量要能换算成毫秒，不能静默。"""
    from echobridge.asr.link import PendingAudio

    buf = PendingAudio(max_bytes=3200)          # 100 ms
    for _ in range(12):                          # 120 ms
        buf.push(b"x" * 320)
    kept = buf.take()
    assert sum(len(b) for b in kept) <= 3200
    assert 19 <= buf.dropped_ms <= 21           # 丢掉约 20 ms


def test_volc_buffers_when_not_ready(monkeypatch):
    """没连上时不能直接丢，也不能在回调里建连：先进缓存。"""
    from echobridge.asr.volc_asr import VolcAsr

    cfg = AppConfig()
    cfg.volc = VolcConfig()
    cfg.volc.api_key = "k"
    a = VolcAsr(cfg.asr, cfg.volc)
    monkeypatch.setattr(a, "_kick_connect", lambda: None)
    a.accept(np.zeros(320, dtype=np.float32))
    assert a._pending.queued_ms > 0
    assert a.dropped_ms == 0


def test_volc_connect_flushes_pending_in_order():
    """连上后先补发缓存，再直发新音频——顺序反了字幕就会前后颠倒。"""
    from echobridge.asr.volc_asr import VolcAsr

    cfg = AppConfig()
    cfg.volc = VolcConfig()
    cfg.volc.api_key = "k"
    a = VolcAsr(cfg.asr, cfg.volc)
    ws = _FakeWS()
    a._pending.push(b"first")
    a._pending.push(b"second")
    a._open = lambda: (setattr(a, "_ws", ws), setattr(a, "_alive", True), True)[2]
    a._connect_worker()
    assert ws.sent == [b"first", b"second"]
    assert a._pending.queued_ms == 0


def test_volc_accept_sends_directly_when_ready():
    from echobridge.asr.volc_asr import VolcAsr

    cfg = AppConfig()
    cfg.volc = VolcConfig()
    cfg.volc.api_key = "k"
    a = VolcAsr(cfg.asr, cfg.volc)
    a._ws = _FakeWS()
    a._alive = True
    a.accept(np.zeros(320, dtype=np.float32))
    assert len(a._ws.sent) == 1
    assert a._pending.queued_ms == 0


def test_aliyun_buffers_when_not_ready(monkeypatch):
    from echobridge.asr.aliyun_nls import AliyunNlsAsr

    cfg = AppConfig()
    cfg.aliyun = _ali()
    a = AliyunNlsAsr(cfg.asr, cfg.aliyun)
    monkeypatch.setattr(a, "_kick_connect", lambda: None)
    a.accept(np.zeros(320, dtype=np.float32))
    assert a._pending.queued_ms > 0


def _volc_with_ws():
    from echobridge.asr.volc_asr import VolcAsr

    cfg = AppConfig()
    cfg.volc = VolcConfig()
    cfg.volc.api_key = "k"
    a = VolcAsr(cfg.asr, cfg.volc)
    a._ws = _FakeWS()
    a._alive = True
    return a


def test_volc_late_definite_goes_to_previous_segment():
    """晚到的定稿要按音频偏移归回上一句，不能串到新一句的开头。"""
    a = _volc_with_ws()
    a.set_segment(1)
    for _ in range(50):                       # 段 1 说了 1 秒
        a.accept(np.zeros(320, dtype=np.float32))
    a._handle({"code": 1000, "result": {"utterances": [
        {"text": "第一句", "definite": True, "start_time": 0}]}})
    assert a.take_final(1) == ("第一句", "")
    a.reset()

    a.set_segment(2)                          # 段 2 已经开始
    a.accept(np.zeros(320, dtype=np.float32))
    a._handle({"code": 1000, "result": {"utterances": [
        {"text": "第一句补全", "definite": True, "start_time": 500}]}})
    assert a._current_text() == ""            # 新一句不能以旧句开头
    assert "补全" in a._late.get(1, "")        # 尾巴归到段 1


def test_volc_take_final_notifies_sink_with_cumulative_text():
    """迟到定稿通过回调原地改写：给的是整段累计文本，不是碎片。"""
    a = _volc_with_ws()
    got: list[tuple[int, str]] = []
    a.bind_final_sink(lambda seg, src, dst: got.append((seg, src)))
    a.set_segment(1)
    for _ in range(50):
        a.accept(np.zeros(320, dtype=np.float32))
    a._handle({"code": 1000, "result": {"utterances": [
        {"text": "各位同事", "definite": True, "start_time": 0}]}})
    assert a.take_final(1) == ("各位同事", "")

    a.set_segment(2)
    a.accept(np.zeros(320, dtype=np.float32))
    a._handle({"code": 1000, "result": {"utterances": [
        {"text": "各位同事，今天上午", "definite": True, "start_time": 200}]}})
    assert got and got[-1][0] == 1
    assert got[-1][1].startswith("各位同事")   # 累计，而不是只给"今天上午"


@pytest.mark.parametrize("marks,key,expect", [
    ({1: 0.0}, 0, 1),
    ({1: 0.0}, -200, 1),                    # 开口前的 preroll 属于第一段
    ({1: 0.0, 2: 1000.0}, 500, 1),
    ({1: 0.0, 2: 1000.0}, 999, 1),          # 新段刚开，旧句尾巴不能被它吞掉
    ({1: 0.0, 2: 1000.0}, 1000, 2),
    ({1: 0.0, 2: 1000.0, 3: 2000.0}, 1500, 2),
])
def test_owner_of_segment_windows(marks, key, expect):
    from echobridge.asr.link import owner_of

    assert owner_of(marks, key) == expect


def test_aliyun_take_final_is_non_blocking_and_keeps_late_sentence():
    from echobridge.asr.aliyun_nls import AliyunNlsAsr

    cfg = AppConfig()
    cfg.aliyun = _ali()
    a = AliyunNlsAsr(cfg.asr, cfg.aliyun)
    a._ws = _FakeWS()
    a._alive = True
    got: list[tuple[int, str]] = []
    a.bind_final_sink(lambda seg, src, dst: got.append((seg, src)))

    a.set_segment(1)
    a.accept(np.zeros(320, dtype=np.float32))
    a._handle({"header": {"name": "TranscriptionResultChanged"}, "payload": {"result": "各位同事"}})
    # 只有中间结果时不能空等 0.8 秒：立刻交出当前文本
    assert a.take_final(1) == ("各位同事", "")
    a.reset()

    a.set_segment(2)
    a.accept(np.zeros(320, dtype=np.float32))
    a._handle({"header": {"name": "SentenceEnd"},
               "payload": {"result": "各位同事，上午好", "begin_time": 5}})
    assert a._current_text() == ""          # 迟到的句尾不能串到新一句
    assert got and got[-1][0] == 1


# ------------------------------------------------------------------ Azure 只识别
class _FakeSdk:
    class ResultReason:
        RecognizedSpeech = "recognized"
        NoMatch = "nomatch"

    class CancellationReason:
        Error = "error"


class _Evt:
    """offset 单位是 100ns，和 SDK 一致。"""

    def __init__(self, text: str = "", offset_ms: float = 0.0, reason: str = "recognized") -> None:
        self.result = type(
            "R", (), {"text": text, "reason": reason, "offset": int(offset_ms * 10000)}
        )()
        self.reason = reason


def _azure_bare():
    """不装 SDK、不建连接，只测状态机本身。"""
    import threading

    from echobridge.asr.azure_speech import AzureSpeechAsr

    a = object.__new__(AzureSpeechAsr)
    a._lock = threading.Lock()
    a._partial = ""
    a._finals = []
    a._samples = 0
    a._decode_ms = 0.0
    a._closed = False
    a._rearm_at = 0.0
    a._sdk = _FakeSdk()
    a.on_error = lambda m: None
    a._seg = 0
    a._sent_ms = 0.0
    a._offset_base = 0.0
    a._last_offset_ms = -1.0
    a._seg_marks = {}
    a._closed_segs = set()
    a._late = {}
    a._sink = None
    a._stream = type("S", (), {"write": lambda self, b: None})()
    return a


def test_azure_speech_result_does_not_raise():
    """原来结尾写的是未定义的 `out`：每次落句都 NameError，从没成功交付过。"""
    a = _azure_bare()
    a._finals = ["第一句话。"]
    assert a.result() == "第一句话。"

    b = _azure_bare()
    b._partial = "只有中间结果"
    b._finals = []
    assert b.result() == "只有中间结果"


def test_azure_speech_take_final_is_non_blocking_and_rewrites_late_final():
    a = _azure_bare()
    got: list[tuple[int, str]] = []
    a.bind_final_sink(lambda seg, src, dst: got.append((seg, src)))

    a.set_segment(1)
    a._on_recognizing(_Evt("各位同事"))
    assert a.take_final(1) == ("各位同事", "")     # 立刻返回，不等 1.6 秒

    a._on_recognized(_Evt("各位同事，今天上午"))     # 定稿晚到，且比中间结果长
    assert got and got[-1][0] == 1
    assert got[-1][1] == "各位同事，今天上午"        # 重合部分只留一份，不重复
    assert a._finals == []                        # 没有留给下一句


def test_azure_speech_new_segment_does_not_inherit_tail():
    a = _azure_bare()
    a.set_segment(1)
    for _ in range(50):                            # 段 1 说了 1 秒
        a.accept(np.zeros(320, dtype=np.float32))
    a._on_recognizing(_Evt("第一句", 0))
    a.take_final(1)

    a.set_segment(2)                               # 新段开始（偏移已到 1000ms）
    a.accept(np.zeros(320, dtype=np.float32))
    a._on_recognized(_Evt("第一句补全", 200))        # 迟到的定稿，仍属段 1
    assert a._finals == []                         # 不能串到新一句
    assert a._display_locked() == ""
    assert "补全" in a._late.get(1, "")
