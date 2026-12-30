"""Only explicitly opted-in Azure Speech Translation receives glossary source phrases."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from echobridge.config import AppConfig
from echobridge.engine import Engine


def _prepare(c):
    events = []
    e = Engine(c, events.append)
    stub = SimpleNamespace(name=c.asr.provider, provides_translation=c.asr.provider == "azure_translate")
    with (patch("echobridge.engine.build_asr", return_value=stub) as build,
          patch("echobridge.engine.build_vad", return_value=None),
          patch.object(e, "_build_mt", side_effect=lambda: setattr(e, "_mt", SimpleNamespace(name="deepseek")))):
        e.prepare()
    return build.call_args.args[0], events


@pytest.fixture
def terms_cfg(tmp_path):
    f = tmp_path / "terms.csv"
    f.write_text(
        "source,target,src_lang,dst_lang,domain,mandatory,aliases,note\n"
        "自动化,automation,zh,en,general,false,,备注\n"
        "量化宽松,quantitative easing,zh,en,finance,true,量宽|QE,重要\n"
        "冠心病,coronary disease,zh,en,medical,true,,\n"
        "market,市场,en,zh,finance,true,,\n", encoding="utf-8")
    c = AppConfig()
    c.mode, c.asr.provider = "interp", "azure_translate"
    c.mt.provider, c.mt.source_lang, c.mt.target_lang = "passthrough", "zh", "en"
    c.terms.glossary_path, c.terms.glossary_domain = str(f), "finance"
    c.azure.phrases = ["手工", "qe"]
    return c


def test_hotwords_default_off_strict_opt_in_and_isolated_save(tmp_path, terms_cfg):
    c = terms_cfg
    assert c.terms.azure_translate_hotwords is False
    for malformed in ("false", "true", 1, [], None):
        assert AppConfig.from_dict({"terms": {"azure_translate_hotwords": malformed}}).terms.azure_translate_hotwords is False
    assert _prepare(c)[0].azure.phrases == ["手工", "qe"]
    c.terms.azure_translate_hotwords = True
    p = tmp_path / "test.json"
    c.save(p)
    assert AppConfig.load(p).terms.azure_translate_hotwords is True
    prepared, events = _prepare(c)
    assert prepared.azure.phrases == ["手工", "qe", "量化宽松", "量宽", "自动化"]
    assert c.azure.phrases == ["手工", "qe"]
    assert not [e for e in events if e.kind == "error"]


@pytest.mark.parametrize("provider,mode", [
    ("azure_speech", "interp"), ("gemini_transcribe", "interp"), ("qwen_cloud_asr", "interp"),
    ("azure_translate", "asr"), ("azure_translate", "terms"),
])
def test_azure_opt_in_does_not_leak_to_other_modes(terms_cfg, provider, mode):
    c = terms_cfg
    c.asr.provider, c.mode = provider, mode
    c.terms.azure_translate_hotwords = True
    prepared, _ = _prepare(c)
    assert prepared.azure.phrases == ["手工", "qe"]
    assert not prepared.gemini_transcribe.phrases


def test_never_picks_fallback_glossary_and_invalid_file_does_not_stop_asr(terms_cfg):
    c = terms_cfg
    c.terms.azure_translate_hotwords = True
    c.deepseek.glossary_path, c.terms.glossary_path = c.terms.glossary_path, ""
    assert _prepare(c)[0].azure.phrases == ["手工", "qe"]
    c.terms.glossary_path = c.deepseek.glossary_path + ".missing"
    prepared, events = _prepare(c)
    assert prepared.azure.phrases == ["手工", "qe"]
    assert any(e.kind == "error" and e.meta["scope"] == "terms" for e in events)
    assert all(c.terms.glossary_path not in e.text for e in events)


def test_azure_manual_phrases_take_priority_at_limit(terms_cfg):
    c = terms_cfg
    c.terms.azure_translate_hotwords = True
    c.azure.phrases = [str(i) for i in range(999)]
    prepared, _ = _prepare(c)
    assert prepared.azure.phrases == c.azure.phrases + ["量化宽松"]


def test_azure_checkbox_roundtrip_uses_explicit_file_only(terms_cfg):
    from PySide6.QtWidgets import QApplication
    from echobridge.ui.settings import SettingsDialog

    app = QApplication.instance() or QApplication([])
    c = terms_cfg
    c.terms.azure_translate_hotwords = True
    dialog = SettingsDialog(c, initial_page="terms")
    try:
        box = dialog.chk_tr_azure_hotwords
        assert box.isEnabled() and box.isChecked()
        draft = AppConfig()
        dialog._collect_terms(draft.terms)
        assert draft.terms.azure_translate_hotwords
        dialog.ed_tr_glossary.clear()
        app.processEvents()
        assert not box.isEnabled()
        dialog._collect_terms(draft.terms)
        assert not draft.terms.azure_translate_hotwords
    finally:
        dialog.close()
        dialog.deleteLater()
