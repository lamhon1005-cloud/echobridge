"""专业术语配置：三态 mode、TermsConfig 清洗、凭证保护与术语表路径兜底。"""

from __future__ import annotations

import json

from echobridge.config import AppConfig, TermsConfig, resolved_glossary_path


def test_disabled_azure_hint_preserves_existing_profile_and_backup(tmp_path):
    path = tmp_path / "config.json"
    backup = tmp_path / "config.json.bak"
    cfg = AppConfig()
    cfg.asr.provider = "gemini_transcribe"
    cfg.mt.provider = "deepseek"
    legacy = cfg.to_dict()
    legacy["terms"].pop("azure_translate_hotwords")
    path.write_text(json.dumps(legacy, ensure_ascii=False, indent=2), encoding="utf-8")
    backup.write_text('{"mode":"asr"}', encoding="utf-8")
    before = path.read_bytes(), backup.read_bytes()
    loaded = AppConfig.load(path)
    assert not loaded.terms.azure_translate_hotwords
    loaded.save(path)
    assert (path.read_bytes(), backup.read_bytes()) == before

    loaded.terms.azure_translate_hotwords = True
    loaded.save(path)
    assert backup.read_bytes() == before[0]
    assert AppConfig.load(path).terms.azure_translate_hotwords is True
    loaded.terms.azure_translate_hotwords = False
    loaded.save(path)
    assert AppConfig.load(path).terms.azure_translate_hotwords is False
    assert AppConfig.load(backup).terms.azure_translate_hotwords is True


def test_mode_three_states_roundtrip(tmp_path):
    path = tmp_path / "config.json"
    for mode in ("asr", "interp", "terms"):
        cfg = AppConfig()
        cfg.mode = mode
        cfg.save(path)
        assert AppConfig.load(path).mode == mode
    cfg = AppConfig.load(path)
    cfg.mode = "unknown"
    cfg.save(path)
    assert AppConfig.load(path).mode in ("asr", "interp", "terms")


def test_terms_invalid_values_clamped(tmp_path):
    path = tmp_path / "config.json"
    cfg = AppConfig()
    cfg.terms.display_mode = "bogus"
    cfg.terms.source_mode = "bogus"
    cfg.terms.panel_scroll_policy = "bogus"
    cfg.terms.panel_visibility = "bogus"
    cfg.terms.panel_side = "middle"
    cfg.terms.ai_provider = "bogus"
    cfg.terms.color_mode = "bogus"
    cfg.terms.inline_scope = "bogus"
    cfg.terms.highlight_color = "not-a-color"
    cfg.terms.panel_color = "bad"
    cfg.terms.inline_font_scale = 5
    cfg.terms.panel_width = 9999
    cfg.terms.panel_font_px = 1
    cfg.terms.panel_auto_hide_s = 3
    cfg.terms.ai_max_terms_per_sentence = 99
    cfg.terms.ai_timeout_s = 0
    cfg.save(path)
    loaded = AppConfig.load(path)
    t = loaded.terms
    assert t.display_mode == "off"
    assert t.source_mode == "hybrid"
    assert t.panel_scroll_policy == "row_synced"
    assert t.panel_visibility == "auto"
    assert t.panel_side == "right"
    assert t.ai_provider == "auto"
    assert t.color_mode == "single"
    assert t.inline_scope == "both"
    assert t.highlight_color == "#FF6B6B"
    assert t.panel_color == ""
    assert 90 <= t.inline_font_scale <= 140
    assert 220 <= t.panel_width <= 560
    assert 12 <= t.panel_font_px <= 40
    assert t.panel_auto_hide_s == 0 or 10 <= t.panel_auto_hide_s <= 180
    assert 1 <= t.ai_max_terms_per_sentence <= 12
    assert t.ai_timeout_s >= 1.0


def test_legacy_terms_config_bumps_old_default_and_keeps_explicit_value(tmp_path):
    path = tmp_path / "config.json"
    cfg = AppConfig()
    cfg.terms.ai_max_terms_per_sentence = 4
    data = cfg.to_dict()
    data["terms"].pop("ai_prompt_version", None)  # 模拟升级前的旧配置
    path.write_text(__import__("json").dumps(data, ensure_ascii=False), encoding="utf-8")
    loaded = AppConfig.load(path)
    assert loaded.terms.ai_max_terms_per_sentence == 8
    # 迁移后再手动设回 4 并保存，必须原样保留（不会被再次迁移）。
    loaded.terms.ai_max_terms_per_sentence = 4
    loaded.save(path)
    assert AppConfig.load(path).terms.ai_max_terms_per_sentence == 4
    assert TermsConfig().ai_max_terms_per_sentence == 8


def test_terms_ai_key_credential_guard_and_redaction(tmp_path):
    path = tmp_path / "config.json"
    cfg = AppConfig()
    cfg.terms.ai_api_key = "sk-terms-secret"
    cfg.deepseek.api_key = "sk-deepseek-secret"
    cfg.save(path)
    data = AppConfig.load(path).redacted()
    assert "sk-terms-secret" not in str(data["terms"]["ai_api_key"])
    assert "***" in str(data["terms"]["ai_api_key"])
    # 旧档有凭证、新档没有任何凭证时必须拒绝写入。
    other = AppConfig()
    raw = path.read_text(encoding="utf-8")
    assert "sk-terms-secret" in raw
    try:
        other.save(path)
    except Exception:
        pass
    assert "sk-terms-secret" in path.read_text(encoding="utf-8")


def test_glossary_path_three_level_fallback():
    cfg = AppConfig()
    cfg.terms.glossary_path = ""
    cfg.deepseek.glossary_path = "ds.csv"
    cfg.mt.glossary_path = "mt.csv"
    assert resolved_glossary_path(cfg) == "ds.csv"
    cfg.terms.glossary_path = "terms.csv"
    assert resolved_glossary_path(cfg) == "terms.csv"
    cfg.terms.glossary_path = ""
    cfg.deepseek.glossary_path = ""
    assert resolved_glossary_path(cfg) == "mt.csv"


def test_terms_defaults():
    t = TermsConfig()
    assert t.display_mode == "off"
    assert t.source_mode == "hybrid"
    assert t.enable_in_asr_mode is True
    assert t.ai_extract_proper_nouns is True
    assert t.ai_extract_domain_terms is True
    assert t.panel_scroll_policy == "row_synced"
    assert t.panel_visibility == "auto"
    assert t.panel_auto_hide_s == 45
    assert t.panel_width == 320
    assert t.panel_side == "right"
    assert t.panel_font_px == 17
    assert t.panel_bold is True
    assert t.panel_color == ""
    assert t.panel_show_explain is False
    assert t.panel_max_rows == 200
    assert t.panel_dedup_window_s == 45
