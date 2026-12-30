"""验证 ECHOBRIDGE_USE_RUST 切换开关与中英混排/Emoji 三编码索引一致性。"""

from __future__ import annotations

import pytest

from echobridge import _rust_core, capabilities, events, subtitle
from echobridge.config import AppConfig


def test_switch_off_uses_python_fallback(monkeypatch):
    monkeypatch.setenv("ECHOBRIDGE_USE_RUST", "0")
    assert _rust_core.use_rust() is False
    assert _rust_core.is_active() is False
    assert "disabled" in _rust_core.status()

    ln = subtitle.Line(1)
    assert type(ln) is subtitle.Line
    bk = subtitle.LineBook()
    assert type(bk) is subtitle.LineBook
    asm = subtitle.RowAssembler()
    assert type(asm) is subtitle.RowAssembler


def test_switch_on_hits_rust_when_module_installed(monkeypatch):
    monkeypatch.setenv("ECHOBRIDGE_USE_RUST", "1")
    core = _rust_core.get_core()
    if core is None:
        pytest.skip("echobridge_core not available on PYTHONPATH in this run")

    assert _rust_core.is_active() is True
    assert "rust-active" in _rust_core.status()

    # 状态对象应命中 Rust 子类且仍是原类实例
    ln = subtitle.Line(1)
    assert isinstance(ln, subtitle.Line) and type(ln).__name__ == "_RustLine"
    bk = subtitle.LineBook(capacity=32)
    assert isinstance(bk, subtitle.LineBook) and type(bk).__name__ == "_RustLineBook"
    asm = subtitle.RowAssembler()
    assert isinstance(asm, subtitle.RowAssembler) and type(asm).__name__ == "_RustRowAssembler"

    # 中英混排 + 4 字节 Emoji 三编码偏移核验
    mixed = "A你好🔑B🚀! Mr. 🔑测试。下一句"
    off4 = core.scalar_to_text_offset(mixed, 4)
    assert off4.utf8_byte == len(mixed[:4].encode("utf-8"))
    assert off4.unicode_scalar == 4
    assert off4.utf16_unit == len(mixed[:4].encode("utf-16-le")) // 2

    rng = core.utf16_range_from_scalars(mixed, 3, 6)
    assert rng.location == len(mixed[:3].encode("utf-16-le")) // 2
    assert rng.length == len(mixed[3:6].encode("utf-16-le")) // 2
    # 代理对中间位置应向下对齐到 '🔑' (标量 3) 与 '🚀' (标量 5)
    assert core.utf16_to_scalar(mixed, 4) == 3
    assert core.utf16_to_scalar(mixed, 7) == 5

    # 单例策略引用一致性与路由判定
    assert capabilities.subtitle_policy("volc") is capabilities.VOLC_SENTENCE
    assert capabilities.subtitle_policy("missing") is capabilities.CLOUD_SENTENCE

    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "google"
    cfg.mt.provider = "tencent_mt"
    cfg.google.model = "long"
    cfg.mt.source_lang, cfg.mt.target_lang = "zh", "en"
    assert capabilities.uses_google_zh_audit(cfg) is True

    # SegmentTiming 委托一致
    t = events.SegmentTiming(seg_id=1, t_onset=1.0, t_speech_end=2.0, t_final=2.3, t_translation=3.1)
    snap = t.snapshot()
    assert snap["落句_ms"] == 300.0 and snap["可见_ms"] == 1100.0

    # 与 Python 模式对比纯函数输出一致
    sample = "Mr. 🔑测试。下一句🚀"
    rs_idx = subtitle.punct_end_index(sample)
    rs_pref = subtitle._prefix_index("Mr. 🔑测试", sample)
    monkeypatch.setenv("ECHOBRIDGE_USE_RUST", "0")
    assert rs_idx == subtitle.punct_end_index(sample)
    assert rs_pref == subtitle._prefix_index("Mr. 🔑测试", sample)
