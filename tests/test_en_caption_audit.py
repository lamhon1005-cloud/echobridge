"""英译中（en->zh）阶段 1 专项回归测试：T1 句块通道与终译收敛 + T2 DraftHandoff 暂留旧译。"""

from __future__ import annotations

import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from echobridge import capabilities as caps
from echobridge.config import AppConfig
from echobridge.engine import Engine, _LiveCaption
from echobridge.events import Event
from echobridge.subtitle import live_caption_units
from echobridge.ui import overlay as O
from echobridge.ui.caption import exact_caption_targets
from echobridge.ui.panel import ControlPanel


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _en_cfg(
    provider: str = "azure_mai_sdk",
    *,
    src: str = "en",
    dst: str = "zh",
    mt: str = "deepseek",
    mode: str = "interp",
) -> AppConfig:
    cfg = AppConfig()
    cfg.mode = mode
    cfg.asr.provider = provider
    cfg.asr.language = src
    cfg.azure.language = src
    cfg.google.language = src
    cfg.mt.provider = mt
    cfg.mt.source_lang = src
    cfg.mt.target_lang = dst
    cfg.ui.motion = "off"
    cfg.ui.overlay_width = 1200
    cfg.ui.overlay_height = 280
    return cfg


def _board(qapp, cfg: AppConfig) -> tuple[ControlPanel, O.Overlay]:
    panel = ControlPanel(cfg)
    ov = O.Overlay(cfg)
    ov.history = 3
    ov.show()
    qapp.processEvents()
    return panel, ov


def _feed(qapp, panel: ControlPanel, ov: O.Overlay, *events: Event) -> None:
    for ev in events:
        panel.apply_event(ev)
        ov.apply_event(ev)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()


def test_en_caption_audit_gate_routing_and_isolation():
    for provider in ("gemini_transcribe", "azure_mai_sdk", "qwen_cloud_asr", "google"):
        for mt in ("deepseek", "tencent_mt"):
            c = _en_cfg(provider, src="en", dst="zh", mt=mt)
            assert caps.uses_live_caption_units(c) is True
            assert caps.uses_caption_en_audit(c) is True
            assert caps.uses_caption_zh_audit(c) is False
            assert caps.uses_reading_first_mai_zh(c) is False

    # 中译英与非目标路径严格隔离
    assert caps.uses_caption_en_audit(_en_cfg("azure_mai_sdk", src="zh", dst="en")) is False
    assert caps.uses_live_caption_units(_en_cfg("azure_mai_sdk", src="zh", dst="en")) is False
    assert caps.uses_reading_first_mai_zh(_en_cfg("azure_mai_sdk", src="zh", dst="en")) is True

    assert caps.uses_caption_en_audit(_en_cfg("qwen_cloud_asr", src="zh", dst="en")) is False
    assert caps.uses_caption_zh_audit(_en_cfg("qwen_cloud_asr", src="zh", dst="en")) is True

    assert caps.uses_caption_en_audit(_en_cfg("volc", src="en", dst="zh")) is False
    assert caps.uses_caption_en_audit(_en_cfg("azure_mai_sdk", src="en", dst="zh", mt="llamacpp")) is False
    assert caps.uses_caption_en_audit(_en_cfg("qwen_cloud_asr", src="en", dst="zh", mt="baidu")) is False
    assert caps.uses_caption_en_audit(_en_cfg("gemini_transcribe", src="en", dst="zh", mode="asr")) is False
    assert caps.uses_caption_en_audit(_en_cfg("google", src="en", dst="en")) is False


def test_en_caption_final_zero_call_cache_promotion_and_partial_block_fill():
    events: list[Event] = []
    cfg = _en_cfg("qwen_cloud_asr")
    eng = Engine(cfg, events.append)
    calls: list[str] = []

    class FakeMt:
        name = "deepseek"
        streaming = False
        supports_context = True

        def translate(self, text, context=None, terms=None):
            calls.append(text)
            return f"译:{text}"

    eng._mt = FakeMt()
    eng._live_caption_done = False

    u0 = "First sentence here. Second sentence here."
    u1 = "Third sentence here. Fourth sentence here."
    full = f"{u0} {u1}"
    assert live_caption_units(full, cfg) == [u0, u1]

    # Case 1: 全部句块已在缓存中 -> 0 次 HTTP 调用直接晋升，并补发未 committed 的块终稿
    eng._book.get(1).source = full
    eng._book.get(1).rev = 1
    eng._live_caption_out[(1, 0)] = (u0, None, "第一句。第二句。")
    eng._live_caption_out[(1, 1)] = (u1, None, "第三句。第四句。")
    eng._live_caption_sent[(1, 0)] = (u0, True, None)
    eng._live_caption_sent[(1, 1)] = (u1, False, None)

    res = eng._resolve_en_caption_final(1, 1, 1, full, [])
    assert res == ("第一句。第二句。第三句。第四句。", True)
    assert calls == []
    committed_idx = [
        e.meta["caption_index"]
        for e in events
        if e.meta.get("caption_only") and e.meta.get("caption_committed")
    ]
    assert committed_idx == [1]

    # Case 2: 仅缺末块 u1 -> 只翻译 u1（1 次调用），不整行重翻 u0
    events.clear()
    eng._book.get(2).source = full
    eng._book.get(2).rev = 1
    eng._live_caption_out[(2, 0)] = (u0, None, "第一句。第二句。")
    eng._live_caption_sent[(2, 0)] = (u0, True, None)

    res2 = eng._resolve_en_caption_final(2, 2, 1, full, [])
    assert res2 is not None and res2[1] is False
    assert calls == [u1]
    assert res2[0] == f"第一句。第二句。译:{u1}"


def test_en_final_clears_stale_caption_backlog_and_pending():
    cfg = _en_cfg("gemini_transcribe")
    eng = Engine(cfg, lambda _ev: None)
    eng._live_caption_done = False

    s_partial = "Sentence one. Sentence two. Sentence three"
    eng._offer_live_caption(Event("partial", 1, s_partial, meta={"seg": 1, "rev": 0, "vid": 1}))
    assert eng._live_caption_job is not None or eng._live_caption_backlog

    # 定稿到达后立即收敛当前行及更早行的残余句块任务，防止与主队列打架
    s_final = "Sentence one. Sentence two. Sentence three done."
    eng._offer_live_caption(Event("final", 1, s_final, meta={"seg": 1, "rev": 1, "vid": 2}))
    assert eng._live_caption_job is None
    assert not any(j.row <= 1 for j in eng._live_caption_backlog)


def test_en_overlay_and_panel_preserve_committed_blocks_without_zipper_or_fallback(qapp):
    """MAI / Qwen 英译中多块均已 committed 时，整行终译句数不等也不得截断错位或追加无原文兜底块。"""
    for provider in ("azure_mai_sdk", "qwen_cloud_asr"):
        cfg = _en_cfg(provider)
        panel, ov = _board(qapp, cfg)
        try:
            u0 = "China is innovating rapidly. Robotics is a big focus."
            u1 = "Battery tech is leading globally. Investors see strong opportunity."
            src = f"{u0} {u1}"
            t0 = "中国创新迅速，机器人是一大重点。"
            t1 = "电池技术全球领先，投资者看到了巨大机遇。"
            # 整行终译合为 2 句（与英文 4 句不等），验证 exact_caption_targets 拒假对齐
            whole = "中国在机器人与电池领域创新迅速，投资者看到了巨大机遇。"
            assert exact_caption_targets(cfg, [u0, u1], whole) == []

            _feed(
                qapp, panel, ov,
                Event("final", 1, src, meta={"rev": 1, "seq": 1, "vid": 1, "seg": 1}),
                Event("draft_translation", 1, t0, meta={
                    "rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 2,
                    "cover_text": src, "caption_index": 0, "caption_source": u0,
                    "caption_only": True, "caption_committed": True, "seg": 1,
                }),
                Event("draft_translation", 1, t1, meta={
                    "rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 3,
                    "cover_text": src, "caption_index": 1, "caption_source": u1,
                    "caption_only": True, "caption_committed": True, "seg": 1,
                }),
                Event("translation", 1, whole, meta={
                    "rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 4,
                    "cover_text": src, "seg": 1,
                }),
            )
            ov_rows = [(r.caption[0], r.caption[2], r.caption[3]) for r in ov._flat]
            pn_rows = [(it.src.text().replace("\n", " "), " ".join(it.dst.text().split())) for it in panel._flat]
            assert ov_rows == [(u0, t0, False), (u1, t1, False)]
            assert pn_rows == [(u0, t0), (u1, t1)]
        finally:
            panel.close()
            ov.close()


def test_en_overlay_accepts_unsplittable_final_after_draft_and_converges_cleanly(qapp):
    """已有旧整行草稿时，句数不等的整行终译不得在悬浮条事件入口被丢弃而永久卡在草稿/省略号。"""
    cfg = _en_cfg("azure_mai_sdk")
    panel, ov = _board(qapp, cfg)
    try:
        u0 = "First point is clear. Second point follows."
        u1 = "Third point wraps up the argument."
        src = f"{u0} {u1}"
        old_draft = "第一点很清楚。"
        final_dst = "第一点与第二点都很明确，第三点总结了整个论点。"

        _feed(
            qapp, panel, ov,
            Event("partial", 1, u0, meta={"rev": 0, "seq": 1, "vid": 1, "seg": 1}),
            Event("draft_translation", 1, old_draft, meta={
                "rev": 0, "src_rev": 0, "cover_rev": 0, "attach_rev": 0, "seq": 2,
                "cover_text": u0, "seg": 1,
            }),
            Event("final", 1, src, meta={"rev": 1, "seq": 3, "vid": 2, "seg": 1}),
            Event("translation", 1, final_dst, meta={
                "rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 4,
                "cover_text": src, "seg": 1,
            }),
        )
        ov_rows = [(r.caption[0], r.caption[2], r.caption[3]) for r in ov._flat]
        pn_dsts = [" ".join(it.dst.text().split()) for it in panel._flat]
        assert ov_rows == [(src, final_dst, False)]
        assert pn_dsts == [final_dst]
    finally:
        panel.close()
        ov.close()


def test_en_draft_handoff_prevents_ellipsis_regression_and_short_preview_clobber(qapp):
    """T2：原文修订/定稿瞬间双窗口暂留完整旧译不闪白退回 …，且不被短流式预览顶掉。"""
    cfg = _en_cfg("gemini_transcribe")
    panel, ov = _board(qapp, cfg)
    try:
        p1 = "Robotics and automation are transforming factories quickly."
        d1 = "机器人和自动化技术正在迅速改变现代工厂。"
        p2 = "Robotics and automation are rapidly transforming global factories."
        f2 = "Robotics and automation are rapidly transforming global factories today."

        _feed(
            qapp, panel, ov,
            Event("partial", 1, p1, meta={"rev": 0, "seq": 1, "vid": 1, "seg": 1}),
            Event("draft_translation", 1, d1, meta={
                "rev": 0, "src_rev": 0, "cover_rev": 0, "attach_rev": 0, "seq": 2,
                "cover_text": p1, "caption_index": 0, "caption_source": p1,
                "caption_only": True, "caption_committed": False, "seg": 1,
            }),
        )
        assert ov._flat[0].caption[2] == d1
        assert panel._flat[0].dst.text().replace("\n", "") == d1

        # 1) 非前缀修订：必须触发 DraftHandoff 暂留旧译，不得退回 "…"
        _feed(qapp, panel, ov, Event("partial", 1, p2, meta={"rev": 0, "seq": 3, "vid": 2, "seg": 1}))
        assert 1 in ov._draft_handoff.timers
        assert 1 in panel._draft_handoff.timers
        assert ov._flat[0].caption[2] == d1
        assert panel._flat[0].dst.text().replace("\n", "") == d1

        # 2) 暂留旧译期间刚吐出 3 字短流式预览 "机器人" (< 75%)：不得提前破锁把旧译闪短
        _feed(
            qapp, panel, ov,
            Event("draft_translation", 1, "机器人", meta={
                "rev": 0, "src_rev": 0, "cover_rev": 0, "attach_rev": 0, "seq": 4,
                "cover_text": p2, "stream_preview": 10, "caption_index": 0,
                "caption_source": p2, "seg": 1,
            }),
        )
        assert ov._flat[0].caption[2] == d1
        assert panel._flat[0].dst.text().replace("\n", "") == d1

        # 3) 整行定稿到达且尚无终译：继续维持暂留，不回退 "…"
        _feed(qapp, panel, ov, Event("final", 1, f2, meta={"rev": 1, "seq": 5, "vid": 3, "seg": 1}))
        assert ov._flat[0].caption[2] == d1
        assert panel._flat[0].dst.text().replace("\n", "") == d1

        # 4) 终译送达：立刻解封并替换为完整终稿
        d_final = "如今，机器人和自动化技术正在迅速改变全球工厂。"
        _feed(
            qapp, panel, ov,
            Event("translation", 1, d_final, meta={
                "rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 6,
                "cover_text": f2, "seg": 1,
            }),
        )
        assert ov._flat[0].caption[2] == d_final
        assert ov._flat[0].caption[3] is False
        assert panel._flat[0].dst.text().replace("\n", "") == d_final
    finally:
        panel.close()
        ov.close()


def test_gemini_pause_long_multi_block_final_never_collapses_into_one_mega_block(qapp):
    """复现 Gemini 暂停/定稿 5 块 800 字符全部润色改写场景：主队列按块并发收敛，双窗口保持 5 块不合并。"""
    cfg = _en_cfg("gemini_transcribe")
    events: list[Event] = []
    eng = Engine(cfg, events.append)
    calls: list[str] = []

    class FakeMt:
        name = "deepseek"
        streaming = False
        supports_context = True

        def translate(self, text, context=None, terms=None):
            calls.append(text)
            return f"块译：{text[:18]}。"

    eng._mt = FakeMt()
    eng._live_caption_done = False

    units = [
        "The robotics and EV battery sector is growing rapidly. China used to not be part of that market.",
        "Now they are a significant part of the drug pipeline. There is tremendous investment opportunity.",
        "People are slightly bearish because consumers are cautious. In the US consumer spending drives growth.",
        "If you visit Shenzhen right next to Hong Kong, people are optimistic. They see innovation nearby.",
        "The question is when is the right timing to enter. Innovation globally is led by US and China.",
    ]
    full = " ".join(units)
    assert len(live_caption_units(full, cfg)) == 5

    # 模拟 SMART 定稿润色了全部 5 块（0 块命中缓存）
    eng._book.get(4).source = full
    eng._book.get(4).rev = 1
    res = eng._resolve_en_caption_final(4, 4, 1, full, [])
    assert res is not None and res[1] is False
    assert len(calls) == 5
    committed = [
        e for e in events if e.meta.get("caption_only") and e.meta.get("caption_committed")
    ]
    assert [e.meta["caption_index"] for e in committed] == [0, 1, 2, 3, 4]

    panel, ov = _board(qapp, cfg)
    try:
        seq = 1
        panel.apply_event(Event("final", 4, full, meta={"rev": 1, "seq": seq, "vid": 1, "seg": 4}))
        ov.apply_event(Event("final", 4, full, meta={"rev": 1, "seq": seq, "vid": 1, "seg": 4}))
        for ev in committed:
            seq += 1
            ev.meta["seq"] = seq
            panel.apply_event(ev)
            ov.apply_event(ev)
        seq += 1
        whole_ev = Event("translation", 4, "整行合句终译，句数不等。", meta={
            "rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": seq,
            "cover_text": full, "seg": 4,
        })
        _feed(qapp, panel, ov, whole_ev)
        assert len(ov._blocks[4]) == 5
        assert len(panel._blocks[4]) == 5
        assert all(not r.caption[3] and r.caption[2] != "…" for r in ov._blocks[4])
    finally:
        panel.close()
        ov.close()


def test_en_ui_guard_prevents_mega_block_collapse_even_without_committed_parts(qapp):
    """UI 兜底护栏：即使 5 块长段只收到合句整行 translation（无句块译文），也不得坍缩合并为 1 个巨块。"""
    cfg = _en_cfg("gemini_transcribe")
    panel, ov = _board(qapp, cfg)
    try:
        units = [
            "Sentence one about robotics. Sentence two about batteries.",
            "Sentence three about biotech. Sentence four about opportunity.",
            "Sentence five about consumers. Sentence six about spending.",
            "Sentence seven about Shenzhen. Sentence eight about Hong Kong.",
            "Sentence nine about timing. Sentence ten about global innovation.",
        ]
        full = " ".join(units)
        merged_dst = "关于机器人与电池的讨论非常热烈。生物科技与消费领域也备受关注。深圳和香港的创新让投资者看到了全球机遇。"
        _feed(
            qapp, panel, ov,
            Event("final", 4, full, meta={"rev": 1, "seq": 1, "vid": 1, "seg": 4}),
            Event("translation", 4, merged_dst, meta={
                "rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 2,
                "cover_text": full, "seg": 4,
            }),
        )
        assert len(ov._blocks[4]) == 5
        assert len(panel._blocks[4]) == 5
        assert all(r.caption[0] and r.caption[2] not in ("", "…") and not r.caption[3] for r in ov._blocks[4])
    finally:
        panel.close()
        ov.close()
