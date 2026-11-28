"""腾讯混元翻译（hy-mt3-pro）接入测试：不联网，只验接线是否正确。

请求层复用 `mt/llm.py`，所以这里不重复测 prompt；真正要锁的是：
  1. 能力表里有它、界面能选到
  2. 工厂能按 provider 建出来，配置来自 `tencent` 那一节而不是 `mt`
  3. 缺 key 时报清楚的错，而不是发一个空 Bearer 出去
"""

from __future__ import annotations

import pytest

from echobridge import capabilities as caps
from echobridge.config import AppConfig
from echobridge.mt.base import TranslationError
from echobridge.mt.factory import build_translator
from echobridge.mt.tencent import DEFAULT_BASE, DEFAULT_MODEL, TencentMtTranslator


def _cfg(**kw) -> AppConfig:
    cfg = AppConfig()
    cfg.mt.source_lang = "zh"
    cfg.mt.target_lang = "en"
    cfg.mt.provider = "tencent_mt"
    for k, v in kw.items():
        setattr(cfg.tencent, k, v)
    return cfg


@pytest.mark.parametrize("saved, expected", [
    ({}, "hy-mt3-pro"),
    ({"model": "hy-mt2-pro"}, "hy-mt3-pro"),
    ({"model": "custom"}, "custom"),
])
def test_saved_tencent_model(saved, expected):
    cfg = AppConfig.from_dict({"tencent": saved})
    assert cfg.tencent.model == expected


# ------------------------------------------------------------------ 能力表
def test_capability_is_listed() -> None:
    assert "tencent_mt" in caps.MT_CAPS
    assert ("tencent_mt" in [v for _, v in caps.mt_choices()])


def test_capability_targets_exclude_yue() -> None:
    """模型官方支持 33 种，但项目里只放开实测过的短码。"""
    cap = caps.MT_CAPS["tencent_mt"]
    assert "zh" in cap.targets and "en" in cap.targets
    assert "yue" not in cap.targets


def test_short_summary_fits_dropdown() -> None:
    label = caps.MT_CAPS["tencent_mt"].choice_label()
    assert "腾讯混元翻译" in label
    assert len(label) < 24


# ------------------------------------------------------------------ 工厂
def test_build_uses_tencent_section() -> None:
    cfg = _cfg(api_key="sk-test", model="hy-mt3-pro", base_url="https://example.com/v1")
    t = build_translator(cfg)
    assert isinstance(t, TencentMtTranslator)
    assert t.name == "tencent_mt"
    assert t.cfg.api_key == "sk-test"
    assert t.cfg.model == "hy-mt3-pro"
    assert t.cfg.base_url == "https://example.com/v1"
    # 翻译方向跟主配置走，不是 tencent 自己的一份
    assert t.cfg.target_lang == "en"
    t._client.close()


def test_build_defaults_when_fields_blank() -> None:
    cfg = _cfg(api_key="sk-test", model="", base_url="")
    t = build_translator(cfg)
    assert t.cfg.model == DEFAULT_MODEL
    assert t.cfg.base_url == DEFAULT_BASE
    t._client.close()


def test_missing_key_raises() -> None:
    cfg = _cfg(api_key="")
    with pytest.raises(TranslationError, match="TokenHub"):
        build_translator(cfg)


def test_same_language_still_rejected() -> None:
    """源=目标时任何翻译器都只返回原文，工厂要拦在更前面。"""
    cfg = _cfg(api_key="sk-test")
    cfg.mt.target_lang = "zh"
    with pytest.raises(TranslationError, match="相同"):
        build_translator(cfg)


def test_redacted_hides_key() -> None:
    cfg = _cfg(api_key="sk-abcdefghijklmnop")
    shown = cfg.redacted()["tencent"]["api_key"]
    assert "abcdefghijklmnop" not in shown
