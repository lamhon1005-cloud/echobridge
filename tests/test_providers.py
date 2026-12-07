"""供应商层单测：不联网、不需要真实密钥，只验证装配与凭据边界。"""

from __future__ import annotations

import pytest

from echobridge.asr.factory import build_asr
from echobridge.config import AppConfig
from echobridge.mt.base import TranslationError
from echobridge.mt.factory import build_translator


def test_redaction_hides_secrets():
    cfg = AppConfig()
    cfg.baidu.app_id = "12345678"
    cfg.baidu.api_key = "abcdefghijklmn"
    cfg.baidu.secret_key = "zyxwvutsrqponm"
    cfg.mt.api_key = "sk-1234567890abcdef"
    d = cfg.redacted()
    assert d["baidu"]["api_key"] != cfg.baidu.api_key
    assert d["baidu"]["secret_key"] != cfg.baidu.secret_key
    assert d["mt"]["api_key"].startswith("sk-1")
    # 原文不受影响（遮蔽只作用于导出副本）
    assert cfg.baidu.api_key == "abcdefghijklmn"


def test_config_roundtrip(tmp_path):
    cfg = AppConfig()
    cfg.google.model = "chirp_3"
    cfg.google.area = "us"
    cfg.asr.provider = "google"
    cfg.baidu.app_id = "42"
    p = tmp_path / "c.json"
    cfg.save(p)
    back = AppConfig.load(p)
    assert back.google.model == "chirp_3"
    assert back.google.area == "us"
    assert back.asr.provider == "google"
    assert back.baidu.app_id == "42"



def test_baidu_provider_requires_credentials():
    cfg = AppConfig()
    cfg.asr.provider = "baidu"
    with pytest.raises(RuntimeError):
        build_asr(cfg)

    cfg2 = AppConfig()
    cfg2.mt.provider = "baidu"
    with pytest.raises(TranslationError):
        build_translator(cfg2)
def test_google_requires_credentials():
    """v2 流式只认服务账号 JSON 或 access token，没凭证必须当场报错。"""
    cfg = AppConfig()
    cfg.asr.provider = "google"
    with pytest.raises(RuntimeError) as ei:
        build_asr(cfg)
    assert "服务账号" in str(ei.value)



def test_google_defaults_are_v2():
    cfg = AppConfig()
    assert cfg.google.model == "chirp_3"
    assert cfg.google.area == "us"


def test_local_mt_is_default_mt():
    """出厂默认是「本地识别 + 本地翻译」：不填账号、不联网也能出字幕。

    以前这里是 passthrough（什么都不翻），用户装好程序看到的第一屏是
    "只有原文、没有译文"，还得先摸进设置页选一家。
    """
    cfg = AppConfig()
    assert cfg.mt.provider == "llamacpp"
    assert cfg.asr.provider == "rumble2_flash"
    assert cfg.local_mt.model.startswith("hy-mt3:")

    # 显式选 passthrough 时仍然是原样返回，别被默认值带跑
    cfg.mt.provider = "passthrough"
    tr = build_translator(cfg)
    assert tr.name == "passthrough"
    assert tr.translate("hola") == "hola"


def test_baidu_signature_follows_documented_order():
    import hashlib

    from echobridge.mt.baidu import BaiduTranslator

    cfg = AppConfig()
    secret = "0123456789abcdef0123456789abcdef"  # 百度翻译密钥是 32 位十六进制
    cfg.fanyi.app_id = "20150630"
    cfg.fanyi.secret_key = secret
    tr = BaiduTranslator(cfg.mt, cfg.fanyi)

    sig = tr._sign("apple", "1435660288")
    expected = hashlib.md5(f"20150630apple1435660288{secret}".encode("utf-8")).hexdigest()
    assert sig == expected

    cfg.fanyi.secret_key = "f" * 32
    assert BaiduTranslator(cfg.mt, cfg.fanyi)._sign("apple", "1435660288") != expected


def test_fanyi_rejects_appid_pasted_as_secret():
    from echobridge.mt.baidu import BaiduTranslator

    cfg = AppConfig()
    cfg.fanyi.app_id = "20261028000000000"
    cfg.fanyi.secret_key = "20261028000000000"  # 典型误填：把 APPID 复制了两遍
    with pytest.raises(TranslationError) as ei:
        BaiduTranslator(cfg.mt, cfg.fanyi)
    assert "AppID" in str(ei.value)


def test_fanyi_allows_unusual_secret_format():
    """密钥格式不该由本地武断判定——交给百度返回 54001，再由提示解释。

    实际踩过：25 位密钥被本地"应为 32 位"拦下，反而掩盖了真正的签名错误。
    """
    from echobridge.mt.baidu import BaiduTranslator

    cfg = AppConfig()
    cfg.fanyi.app_id = "20150630"
    cfg.fanyi.secret_key = "cSvK9_aBcDeFgHiJkLmNoPq4rg"  # 25 位、含下划线
    tr = BaiduTranslator(cfg.mt, cfg.fanyi)
    assert tr.name == "baidu"


def test_config_strips_whitespace_in_secrets():
    """复制粘贴带尾随空格会让签名对不上，读配置时必须去掉。"""
    cfg = AppConfig.from_dict({"fanyi": {"app_id": " 20150630 ", "secret_key": "abc\n"}})
    assert cfg.fanyi.app_id == "20150630"
    assert cfg.fanyi.secret_key == "abc"


def test_baidu_start_frame_shape():
    from echobridge.asr.baidu_stream import BaiduRealtimeAsr

    cfg = AppConfig()
    cfg.baidu.app_id = "18534726"
    cfg.baidu.api_key = "test-key"
    cfg.asr.dev_pid = 15372
    a = BaiduRealtimeAsr(cfg.asr, cfg.baidu)
    f = a.start_frame()
    assert f["type"] == "START"
    d = f["data"]
    assert d["appid"] == 18534726 and isinstance(d["appid"], int)
    assert d["appkey"] == "test-key"
    assert d["dev_pid"] == 15372
    assert d["format"] == "pcm" and d["sample"] == 16000
    assert d["cuid"].startswith("echobridge-")


def test_pcm16_framing_matches_baidu_doc():
    import numpy as np

    from echobridge.asr.baidu_stream import BaiduRealtimeAsr

    # 160ms @16k = 2560 采样 = 5120 字节，与官方"建议 160ms 一帧"一致
    chunk = np.zeros(2560, dtype=np.float32)
    assert len(BaiduRealtimeAsr.to_pcm16(chunk)) == 5120
    # 满量程不会溢出，且正负对称
    assert BaiduRealtimeAsr.to_pcm16(np.array([1.0, -1.0], dtype=np.float32)) == b"\xff\x7f\x01\x80"


def test_baidu_start_frame_includes_lm_id_when_set():
    from echobridge.asr.baidu_stream import BaiduRealtimeAsr

    cfg = AppConfig()
    cfg.baidu.app_id = "12345678"
    cfg.baidu.api_key = "k" * 24
    a = BaiduRealtimeAsr(cfg.asr, cfg.baidu)
    assert "lm_id" not in a.start_frame()["data"]

    cfg.asr.lm_id = 12345
    assert BaiduRealtimeAsr(cfg.asr, cfg.baidu).start_frame()["data"]["lm_id"] == 12345


def test_baidu_multidialect_requires_user_field():
    """文档：dev_pid=15376 时 user 必填，否则服务端 -3008。"""
    from echobridge.asr.baidu_stream import BaiduRealtimeAsr

    cfg = AppConfig()
    cfg.baidu.app_id = "12345678"
    cfg.baidu.api_key = "k" * 24
    cfg.asr.dev_pid = 15376
    assert BaiduRealtimeAsr(cfg.asr, cfg.baidu).start_frame()["data"]["user"] == "echobridge"


# ---------------------------------------------------------------- 供应商插拔层
def test_registry_has_builtins():
    from echobridge import providers

    assert {"rumble2_flash", "baidu", "null"} <= set(providers.list_asr())
    assert {"passthrough", "llm", "baidu"} <= set(providers.list_mt())
    assert "sherpa_online" not in providers.list_asr()
    assert "gemini" not in providers.list_mt()
    assert not {"baidu_short", "azure_fast", "mai_batch"} & set(providers.list_asr())


def test_retired_models_migrate_without_enabling_a_cloud_service():
    raw = {"asr": {"provider": "sherpa_online"}, "mt": {"provider": "gemini"},
           "gemini": {"api_key": "old-key"}}
    cfg = AppConfig.from_dict(raw)
    assert (cfg.asr.provider, cfg.mt.provider) == ("rumble2_flash", "passthrough")
    assert "gemini" not in cfg.to_dict()
    raw["asr"] = {"provider": "ensemble", "members": [{"provider": "sherpa_online"}]}
    assert AppConfig.from_dict(raw).asr.provider == "rumble2_flash"
    raw["asr"]["members"].append({"provider": "baidu", "role": "final"})
    assert AppConfig.from_dict(raw).asr.members == [{"provider": "baidu", "role": "both"}]


def test_register_duplicate_rejected():
    from echobridge import providers

    with pytest.raises(ValueError):
        providers.register_asr("baidu", "echobridge.asr.baidu_stream", "build")


def test_unknown_provider_lists_available():
    from echobridge import providers

    with pytest.raises(ValueError) as ei:
        providers.get_asr("nope")
    assert "已注册" in str(ei.value)


class _FakeEngine:
    def __init__(self, name, text="", fail=False):
        self.name = name
        self._text = text
        self.fail = fail

    def reset(self):
        pass

    def accept(self, samples):
        return self._text

    def result(self):
        return self._text

    @property
    def last_decode_ms(self):
        return 1.0


def _patch_members(monkeypatch, table):
    import echobridge.asr.ensemble as ens

    monkeypatch.setattr(ens, "get_asr", lambda name: (lambda cfg, on_error=None: table[name]))


def test_ensemble_prefers_final_engine(monkeypatch):
    from echobridge.asr.ensemble import EnsembleAsr

    _patch_members(monkeypatch, {
        "d": _FakeEngine("d", "草稿有点错"),
        "f": _FakeEngine("f", "定稿完全正确"),
    })
    cfg = AppConfig()
    cfg.asr.provider = "ensemble"
    cfg.asr.members = [{"provider": "d", "role": "draft"}, {"provider": "f", "role": "final"}]
    e = EnsembleAsr(cfg)
    import numpy as np

    assert e.accept(np.zeros(320, dtype="float32")) == "草稿有点错"
    assert e.result() == "定稿完全正确"


def test_ensemble_falls_back_to_draft_when_final_empty(monkeypatch):
    from echobridge.asr.ensemble import EnsembleAsr

    _patch_members(monkeypatch, {"d": _FakeEngine("d", "只有草稿"), "f": _FakeEngine("f", "")})
    cfg = AppConfig()
    cfg.asr.members = [{"provider": "d", "role": "draft"}, {"provider": "f", "role": "final"}]
    assert EnsembleAsr(cfg).result() == "只有草稿"


def test_ensemble_survives_broken_member(monkeypatch):
    from echobridge.asr.ensemble import EnsembleAsr

    class Boom:
        def __init__(self, *a, **k):
            raise RuntimeError("炸了")

    import echobridge.asr.ensemble as ens

    table = {"ok": _FakeEngine("ok", "正常"), "boom": Boom}
    monkeypatch.setattr(ens, "get_asr", lambda name: (lambda cfg, on_error=None: table[name]() if name == "boom" else table[name]))
    cfg = AppConfig()
    cfg.asr.members = [{"provider": "boom", "role": "draft"}, {"provider": "ok", "role": "both"}]
    errs = []
    e = EnsembleAsr(cfg, errs.append)
    assert e.active == [("ok", "both")]
    assert any("已跳过" in m for m in errs)


def test_azure_config_masked():
    cfg = AppConfig()
    cfg.azure.api_key = "0123456789abcdef0123456789abcdef"
    assert cfg.redacted()["azure"]["api_key"] != cfg.azure.api_key


# ------------------------------------------------ Speech SDK 流式（原版同款）
def test_azure_speech_requires_region():
    from echobridge.asr.azure_speech import AzureSpeechAsr

    cfg = AppConfig()
    cfg.azure.api_key = "k" * 32
    with pytest.raises(RuntimeError) as ei:
        AzureSpeechAsr(cfg.azure)
    assert "region" in str(ei.value).lower()


def test_azure_speech_builds_without_network():
    """构造时只建对象、不联网；联网在 start_continuous_recognition 之后。"""
    from echobridge.asr.azure_speech import AzureSpeechAsr

    cfg = AppConfig()
    cfg.azure.api_key = "k" * 32
    cfg.azure.region = "swedencentral"
    cfg.azure.language = "zh"
    a = AzureSpeechAsr(cfg.azure)
    assert a.name == "azure_speech"
    a.close()


def test_azure_speech_locale_mapping():
    from echobridge.asr.azure_speech import AzureSpeechAsr

    assert AzureSpeechAsr._to_locale("zh") == "zh-CN"
    assert AzureSpeechAsr._to_locale("EN") == "en-US"
    assert AzureSpeechAsr._to_locale("swedencentral") == "swedencentral"


def test_azure_speech_joins_cjk_without_spaces():
    from echobridge.asr.azure_speech import AzureSpeechAsr

    assert AzureSpeechAsr._all_cjk(["安全检查", "整改完成"]) is True
    assert AzureSpeechAsr._all_cjk(["hello", "world"]) is False


def test_registry_has_azure_streaming_only():
    from echobridge import providers

    names = set(providers.list_asr())
    assert {"azure_speech", "azure_translate", "azure_mai_sdk"} <= names
    assert "azure_mai" not in names


# ------------------------------------------------ 识别+翻译一体（原版 TranslationRecognizer）
def test_azure_translate_requires_region():
    from echobridge.asr.azure_translate import AzureTranslateAsr

    cfg = AppConfig()
    cfg.azure.api_key = "k" * 32
    with pytest.raises(RuntimeError) as ei:
        AzureTranslateAsr(cfg.azure)
    assert "region" in str(ei.value).lower()


def test_azure_translate_rejects_same_source_and_target():
    """Azure 翻译不支持同语言，配成一样必须当场报错而不是静默返回原文。"""
    from echobridge.asr.azure_translate import AzureTranslateAsr

    cfg = AppConfig()
    cfg.azure.api_key = "k" * 32
    cfg.azure.region = "swedencentral"
    with pytest.raises(RuntimeError) as ei:
        AzureTranslateAsr(cfg.azure, source="zh", target="zh")
    assert "相同" in str(ei.value)
    assert "仅识别" in str(ei.value)


def test_azure_translate_builds_and_declares_capability():
    from echobridge.asr.azure_translate import AzureTranslateAsr

    cfg = AppConfig()
    cfg.azure.api_key = "k" * 32
    cfg.azure.region = "swedencentral"
    a = AzureTranslateAsr(cfg.azure, source="zh", target="en")
    assert a.name == "azure_translate"
    assert a.provides_translation is True  # 引擎据此跳过翻译线程
    assert a.take_translation() == ""
    a.close()


def test_registry_has_azure_translate():
    from echobridge import providers

    assert "azure_translate" in providers.list_asr()


def test_engine_uses_asr_translation_when_provided():
    """识别器自带译文时，落句直接出译文，不再排翻译任务（否则同一句译两遍）。"""
    import queue
    import types

    from echobridge.engine import Engine

    class FakeAsr:
        provides_translation = True

        def result(self):
            return "第三季度的安全检查结果"

        def reset(self):
            pass

        def take_translation(self):
            return "The Q3 safety inspection results"

    events = []
    eng = Engine(AppConfig(), events.append)
    eng._asr = FakeAsr()
    eng._mtq = queue.Queue()
    eng._seg = types.SimpleNamespace(
        id=1, text="第三季度的安全检查结果", t_onset=0.0, t_last_audio=0.0, last_emit_t=0.0
    )
    eng._finalize(0.0, keep_vad=True)

    kinds = [e.kind for e in events]
    assert "final" in kinds
    assert "translation" in kinds
    tr = next(e for e in events if e.kind == "translation")
    assert tr.text == "The Q3 safety inspection results"
    assert tr.meta["by"] == "asr"
    assert eng._mtq.empty(), "自带译文时不应再往翻译队列塞任务"


# ---------------------------------------------------------------- 能力表（唯一事实源）
def test_every_registered_asr_has_capability():
    from echobridge import capabilities as caps, providers

    for name in providers.list_asr():
        assert name in caps.ASR_CAPS, f"{name} 没有能力声明，界面渲染不出来"


def test_segmented_engines_removed():
    """分段的三条（百度短语音 / Azure 全文 / MAI 全文）已从工程删除。"""
    from echobridge import capabilities as caps, providers

    names = set(providers.list_asr()) | set(caps.ASR_CAPS)
    assert not {"baidu_short", "azure_fast", "mai_batch"} & names


def test_engine_choices_hide_non_ui_providers():
    from echobridge.ui.engines import ENGINE_CHOICES

    vals = {v for _, v in ENGINE_CHOICES}
    assert "baidu" in vals and "google" in vals
    assert "azure_mai_sdk" in vals
    assert not {"azure_mai", "ensemble", "null"} & vals
    # 只剩流式，下拉里不该再出现任何分段标记
    assert all("分段" not in label for label, _ in ENGINE_CHOICES)


def test_resolve_clamps_unsupported_language():
    """阿里不支持日文：传日文进来时仍应选中文项目。"""
    from echobridge import capabilities as caps

    cfg = AppConfig()
    caps.apply_to(cfg, "aliyun", "ja")
    assert cfg.mt.source_lang == "zh"
    assert cfg.aliyun.language == "zh"


def test_aliyun_selects_cantonese_project_and_never_falls_back(tmp_path):
    from echobridge import capabilities as caps
    cfg = AppConfig()
    ali = cfg.aliyun
    ali.app_key, ali.app_key_en, ali.token = "zh-test", "en-test", "offline-test"
    assert caps.supports("aliyun", "yue")
    caps.apply_to(cfg, "aliyun", "yue")
    assert (cfg.mt.source_lang, ali.language, ali.project_label()) == ("yue", "yue", "粤语")
    assert ali.resolved_app_key() == "" and not ali.ready()
    ali.app_key_yue = "yue-test-key-long"
    p = tmp_path / "config.json"
    cfg.save(p)
    loaded = AppConfig.load(p)
    for lang in ("zh", "en", "yue"):
        caps.apply_to(loaded, "aliyun", lang)
        assert loaded.aliyun.ready() and loaded.aliyun.resolved_app_key() == ("yue-test-key-long" if lang == "yue" else lang + "-test")
    assert loaded.redacted()["aliyun"]["app_key_yue"] == "***"


def test_resolve_writes_baidu_dev_pid():
    from echobridge import capabilities as caps

    cfg = AppConfig()
    caps.apply_to(cfg, "baidu", "en")
    assert (cfg.asr.dev_pid, cfg.mt.source_lang) == (17372, "en")
    caps.apply_to(cfg, "baidu", "yue")
    assert cfg.asr.dev_pid == 15376
    caps.apply_to(cfg, "baidu", "zh")
    assert cfg.asr.dev_pid == 15372


def test_targets_depend_on_translation_source():
    """自带译文由识别引擎定目标语种；否则由翻译层定，passthrough 时为空。"""
    from echobridge import capabilities as caps

    assert "ja" in caps.targets_of("azure_translate", "passthrough")
    assert caps.targets_of("baidu", "passthrough") == ()
    assert "en" in caps.targets_of("baidu", "llm")
    assert "llm" not in {provider for _, provider in caps.mt_choices()}
    assert caps.can_interp("azure_translate", "passthrough") is True
    assert caps.can_interp("baidu", "passthrough") is False


def test_language_support_matches_engine_declaration():
    from echobridge import capabilities as caps

    assert caps.supports("baidu", "en") and not caps.supports("baidu", "ja")
    assert caps.supports("google", "ja") and caps.supports("google", "ru")
    assert not caps.supports("aliyun", "ko")
    assert caps.supports("azure_speech", "es")


def test_build_asr_rejects_unsupported_language():
    """手改配置把百度设成日文时，必须直接报错——不能兜底成中文模型出乱码。"""
    cfg = AppConfig()
    cfg.asr.provider = "baidu"
    cfg.baidu.app_id, cfg.baidu.api_key = "appid", "key"
    cfg.mt.source_lang = "ja"
    with pytest.raises(RuntimeError) as ei:
        build_asr(cfg)
    assert "听不了" in str(ei.value)
    assert "英文" in str(ei.value)   # 报错里要写清能选什么


def test_azure_translate_builds_in_asr_mode_with_same_language():
    """识别模式下面板会把 target 设成和 source 一样；一体引擎不能因此启动失败。"""
    from echobridge.asr.azure_translate import build

    cfg = AppConfig()
    cfg.mode = "asr"
    cfg.azure.api_key = "k" * 32
    cfg.azure.region = "swedencentral"
    cfg.azure.language = "zh"
    cfg.mt.source_lang = cfg.mt.target_lang = "zh"
    a = build(cfg)          # 不应抛「源语言与目标语言相同」
    assert a.source != a.target
    a.close()


def test_baidu_take_final_then_fin_rewrites_with_punctuation():
    """落句不再等 0.5 秒：先交半成品，带标点的定稿到了原地补上。"""
    from echobridge.asr.baidu_stream import BaiduRealtimeAsr

    cfg = AppConfig()
    cfg.baidu.app_id = "18534726"
    cfg.baidu.api_key = "test-key"
    cfg.baidu.secret_key = "test-secret"
    a = BaiduRealtimeAsr(cfg.asr, cfg.baidu)
    got: list[tuple[int, str]] = []
    a.bind_final_sink(lambda seg, src, dst: got.append((seg, src)))

    a.set_segment(1)
    a._handle({"type": "MID_TEXT", "result": "各位同事"})
    assert a.take_final(1) == ("各位同事", "")     # 立刻返回，不等 FIN

    a._handle({"type": "FIN_TEXT", "result": "各位同事，"})
    assert got and got[-1][0] == 1
    assert got[-1][1].endswith("，")               # 定稿补上标点

    a.set_segment(2)
    assert a._window() == ""                       # 新段不继承旧段文字
