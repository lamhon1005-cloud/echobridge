"""Google Cloud Speech 中译英三层优化专项回归测试（切段防悬空、调度对账、双窗口绘制）。"""
from __future__ import annotations

import os
from types import SimpleNamespace

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from echobridge import capabilities as caps
from echobridge.audio.vad import VadResult
from echobridge.config import AppConfig
from echobridge.engine import Engine, Frame, _Segment
from echobridge.events import Event
from echobridge.subtitle import RowAssembler, live_caption_units


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _google_cfg(src: str = "zh", dst: str = "en", *, mode: str = "interp", mt: str = "deepseek") -> AppConfig:
    cfg = AppConfig()
    cfg.mode = mode
    cfg.asr.provider = "google"
    cfg.google.model = "long"
    cfg.google.area = "global"
    cfg.google.language = src
    cfg.asr.language = src
    cfg.mt.provider = mt
    cfg.mt.source_lang = src
    cfg.mt.target_lang = dst
    cfg.ui.motion = "off"
    cfg.ui.overlay_width = 1200
    cfg.ui.overlay_height = 267
    return cfg


def test_google_zh_audit_gate_is_strictly_isolated():
    assert caps.uses_google_zh_audit(_google_cfg("zh", "en")) is True
    assert caps.uses_caption_zh_audit(_google_cfg("zh", "en")) is True
    assert caps.uses_google_zh_audit(_google_cfg("zh", "en", mt="tencent_mt")) is True
    assert caps.uses_google_zh_audit(_google_cfg("zh", "en", mt="llamacpp")) is False
    assert caps.uses_google_zh_audit(_google_cfg("en", "zh")) is False
    assert caps.uses_caption_zh_audit(_google_cfg("en", "zh")) is False
    assert caps.uses_google_zh_audit(_google_cfg("zh", "en", mode="asr")) is False

    volc = _google_cfg("zh", "en")
    volc.asr.provider = "volc"
    assert caps.uses_google_zh_audit(volc) is False
    assert caps.uses_caption_zh_audit(volc) is False


def test_google_zh_breath_cut_holds_on_dangling_connectives_despite_provisional_period():
    """Google long 在每个 interim 末尾都带临时句号，悬空连词/引语词不能在 180-260ms 短气口被劈断。"""
    def run_cut(text: str, soft_pause_ms: int = 240, age: float = 8.5) -> list:
        cfg = _google_cfg("zh", "en")
        eng = Engine(cfg, lambda _ev: None)
        eng._pol = caps.GOOGLE_CHUNK
        eng.max_segment_s = caps.GOOGLE_CHUNK.max_segment_s
        eng._rows = RowAssembler(cjk=True)
        eng._asr = SimpleNamespace(accept=lambda _b: "", independent_segments=True)
        eng._vad = SimpleNamespace(
            in_speech=True,
            process=lambda _pcm, _t: VadResult(speech=True, db=-45.0),
            reset=lambda: None,
        )
        eng._seg = _Segment(id=1, t_onset=0.0, t_last_audio=age - 0.02, text=text)
        eng._seg.peak_db = -20.0
        eng._seg.pause_peak_db = -20.0
        eng._seg.soft_pause_ms = soft_pause_ms
        finalized = []
        eng._finalize = lambda end_t, keep_vad=False, cut=False: finalized.append((end_t, keep_vad, cut))
        eng._process(Frame(1, age, np.zeros(320, dtype=np.float32)), age, 0.0)
        return finalized

    # 1) 临时句号前的悬空连词/引语词：260ms 气口不切
    for dangling in (
        "你，我都要习惯与罪恶共处可是。",
        "我们在讲美，我问。",
        "你一定能够想到方法去得到，再来对方说。",
        "因为没有谎言所以。",
        "这些都是消除不了的，但是。",
    ):
        assert run_cut(dangling, soft_pause_ms=240) == [], dangling

    # 2) 同一悬空句尾若真正停顿 >= 720ms：正常切段不死等
    assert len(run_cut("你，我都要习惯与罪恶共处可是。", soft_pause_ms=700)) == 1

    # 3) 正常句尾（含「的。」）：短气口立刻切段
    assert len(run_cut("你们的世界编辑的结果都是你挑选的。", soft_pause_ms=160)) == 1

    # 4) 慢模型尚未出字（空文本）：420ms 清晰停顿即可切段，避免拖满 12s 硬切词中
    assert run_cut("", soft_pause_ms=240) == []
    assert len(run_cut("", soft_pause_ms=400)) == 1


def test_google_zh_audit_skips_placeholder_dedupes_final_and_writes_ledger(tmp_path):
    from echobridge.metrics import MtAudit

    cfg = _google_cfg("zh", "en")
    eng = Engine(cfg, lambda _ev: None)
    eng._live_caption_done = False
    eng._mt_audit = MtAudit(tmp_path, "deepseek", 1, prefix="google-mt", asr="google")
    assert eng._mt_audit.path.name.startswith("google-mt-")

    u0 = "他说没有什么了不起来，我跟各位报告，这世界上最后从来不会消失，"
    u1 = "你，我都要习惯与罪恶共处。"

    # 1) 流式 partial 正常把已完成前块推入 backlog，把尾块放进 _live_caption_job
    eng._offer_live_caption(Event("partial", 1, u0 + "你，我都要习惯", meta={"vid": 1, "rev": 0}))
    assert len(eng._live_caption_backlog) == 1
    assert eng._live_caption_job is not None and eng._live_caption_job.index == 1

    # 2) 占位 final(placeholder=True) 瞬态标点抖动不得推入新的 backlog 或改写任务
    eng._live_caption_backlog.clear()
    eng._live_caption_job = None
    eng._offer_live_caption(Event(
        "final", 1,
        "他说没有什么了不起来，我跟各位报告，这世界上最后从来不会消失你，我都要习惯与罪恶共处。",
        meta={"vid": 2, "rev": 1, "placeholder": True},
    ))
    assert not eng._live_caption_backlog
    assert eng._live_caption_job is None

    # 3) 真定稿到达后清掉当前及更早行残余句块任务（交主队列整行一次完成）
    eng._offer_live_caption(Event("partial", 1, u0 + "你，我都要习惯", meta={"vid": 3, "rev": 0}))
    assert len(eng._live_caption_backlog) == 1 and eng._live_caption_job is not None
    eng._book.get(1).apply_source(u0 + u1)
    eng._offer_live_caption(Event("final", 1, u0 + u1, meta={"vid": 4, "rev": 2}))
    assert not eng._live_caption_backlog
    assert eng._live_caption_job is None

    # 4) 迟到旧版本 partial 不得再入句块通道
    eng._offer_live_caption(Event("partial", 1, u0 + "你，我都要习惯", meta={"vid": 5, "rev": 0}))
    assert eng._live_caption_job is None


def test_google_zh_overlay_and_panel_preserve_translation_on_placeholder_revision_and_collapse_final(qapp, tmp_path):
    """Google 中译英：占位定稿改字不闪回 …，多块逗号长句整行终译自动收敛 1 对 1 完整落位并记双窗口绘制。"""
    from echobridge.metrics import MtAudit
    from echobridge.ui import overlay as ov_mod
    from echobridge.ui.mt_paint_audit import MtPaintAudit
    from echobridge.ui.panel import ControlPanel

    cfg = _google_cfg("zh", "en")
    panel = ControlPanel(cfg)
    ov = ov_mod.Overlay(cfg)
    panel.resize(780, 820)
    ov.resize(1200, 267)
    panel.show()
    ov.show()
    qapp.processEvents()

    ledger = MtAudit(tmp_path, "deepseek", 1, prefix="google-mt", asr="google")
    paint_audit = MtPaintAudit(qapp, ledger, panel, ov)

    u0 = "我们在讲犯罪啊，你们在讲P图在讲小说不，你知道我们在讲什么吗，"
    u1_draft = "我们在讲美。"
    u1_ph = "我们在讲美我。"
    u1_final = "我们在讲美，我问。"
    assert len(live_caption_units(u0 + u1_final, cfg)) == 2

    # 1) 流式阶段第 0/1 块出现可读译文
    for ev in (
        Event("partial", 12, u0 + u1_draft, meta={"vid": 1, "seg": 12, "rev": 0}),
        Event(
            "draft_translation", 12,
            "We're talking about crime—do you know what we're talking about?",
            meta={
                "rev": 0, "src_rev": 0, "cover_rev": 0, "attach_rev": 0, "seq": 1, "seg": 12,
                "caption_index": 0, "caption_source": u0, "caption_only": True,
                "caption_committed": True, "cover_text": u0 + u1_draft,
            },
        ),
        Event(
            "draft_translation", 12,
            "We're talking about beauty.",
            meta={
                "rev": 0, "src_rev": 0, "cover_rev": 0, "attach_rev": 0, "seq": 2, "seg": 12,
                "caption_index": 1, "caption_source": u1_draft, "caption_only": True,
                "cover_text": u0 + u1_draft,
            },
        ),
    ):
        paint_audit.observe(ev)
        panel.apply_event(ev)
        ov.apply_event(ev)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert ov._blocks[12][1].caption[2] == "We're talking about beauty."

    # 2) 占位 final(placeholder=True) 改字：DraftHandoff 保留已有可读译文，不闪回 `…`
    ev_ph = Event("final", 12, u0 + u1_ph, meta={"vid": 2, "seg": 12, "rev": 1, "seq": 3, "placeholder": True})
    paint_audit.observe(ev_ph)
    panel.apply_event(ev_ph)
    ov.apply_event(ev_ph)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert all(row.caption[2] != "…" for row in ov._blocks[12])
    assert all(row.dst.text().strip() for row in panel._blocks[12])

    # 3) 真定稿 + 3 句英文整行终译（与 2 个中文逗号块句数不等）：双窗口收敛为 1 块完整终译，无 … 无兜底重复块
    src_final = u0 + u1_final
    dst_final = (
        "We're talking about crime here—you guys are talking about Photoshopping, about novels, no? "
        "Do you know what we're talking about? We're talking about beauty, I'm asking."
    )
    for ev in (
        Event("final", 12, src_final, meta={"vid": 3, "seg": 12, "rev": 2, "seq": 4}),
        Event(
            "translation", 12, dst_final,
            meta={"rev": 2, "src_rev": 2, "cover_rev": 2, "attach_rev": 2, "seq": 5, "seg": 12,
                  "cover_text": src_final},
        ),
    ):
        paint_audit.observe(ev)
        panel.apply_event(ev)
        ov.apply_event(ev)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()

    assert len(ov._blocks[12]) == 1
    assert ov._blocks[12][0].caption[2] == dst_final
    assert ov._blocks[12][0].caption[3] is False
    assert len(panel._blocks[12]) == 1
    assert " ".join(panel._blocks[12][0].dst.text().split()) == dst_final

    paint_audit.close()
    panel.close()
    ov.close()


def test_google_zh_overlay_shrink_blocks_preserves_visible_slot_and_fits_oversized_final(qapp):
    """Google 中译英：流式 2 块合为 1 块终译时新尾块接管可见槽位，且超长终译自动缩字完整展示。"""
    from echobridge.ui import overlay as ov_mod

    cfg = _google_cfg("zh", "en")
    ov = ov_mod.Overlay(cfg)
    ov.resize(1200, 267)
    ov.show()
    qapp.processEvents()

    src14 = (
        "不同的取景就是对现实的某些挑选嘛，我可以把一个大厅拍起来很广大，"
        "可以把一个男的拍起来比较高侧的脸让女朋友看起来脸小一点对不对。"
    )
    dst14 = (
        "Different framing is just selecting certain parts of reality—I can make a hall look huge, "
        "I can shoot a guy to look taller, angle his face to the side so his girlfriend's face looks smaller, right?"
    )
    ov.apply_event(Event("partial", 14, src14, meta={"vid": 1, "seg": 14, "rev": 0}))
    ov.apply_event(Event("final", 14, src14, meta={"vid": 2, "seg": 14, "rev": 1, "seq": 1}))
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert len(ov._blocks[14]) == 2

    # 新行 15 入场，Row 14 仅剩第 2 块可见
    ov.apply_event(Event("partial", 15, "这都是剪辑", meta={"vid": 1, "seg": 15, "rev": 0}))
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    ov._visible_ids = {id(ov._blocks[14][1]), id(ov._blocks[15][0])}

    # Row 14 整行终译到达，2 块合为 1 块：第 1 块接管可见槽位
    ov.apply_event(Event(
        "translation", 14, dst14,
        meta={"rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 2, "seg": 14, "cover_text": src14},
    ))
    ov._flush_dirty()
    assert len(ov._blocks[14]) == 1
    assert id(ov._blocks[14][0]) in ov._visible_ids
    assert ov._blocks[14][0].caption[2] == dst14
    assert ov._blocks[14][0].caption[3] is False

    # 终译留读期间，旧行（Row 14）微缩字号与已入场的新行（Row 15）同屏展示，不把新行挤掉造成回跳
    ov._flush_layout()
    qapp.processEvents()
    vis_ids = [r.seg_id for r in ov._visible_rows()]
    assert 14 in vis_ids and 15 in vis_ids
    ov.close()


def test_google_zh_overlay_stream_end_after_stale_drop_does_not_regress_to_ellipsis(qapp):
    """流式预览已上屏但因原文升版被 stale 拦截后，stream_end 不得将可见译文闪回 …。"""
    from echobridge.ui import overlay as ov_mod

    cfg = _google_cfg("zh", "en")
    ov = ov_mod.Overlay(cfg)
    ov.resize(1200, 267)
    ov.show()
    qapp.processEvents()

    src = "没有人能够消除它的，我不认为有了没有了谎言，"
    ov.apply_event(Event("partial", 20, src, meta={"vid": 1, "seg": 20, "rev": 0}))
    ov.apply_event(Event(
        "draft_translation", 20, "No one can eliminate it.",
        meta={
            "rev": 0, "src_rev": 0, "seq": 1, "seg": 20,
            "stream_preview": 42, "caption_index": 0, "caption_source": src, "cover_text": src,
        },
    ))
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert ov._blocks[20][0].caption[2] == "No one can eliminate it."

    # 模拟 caption_drop_stale 后仅发 stream_end：DraftHandoff 暂留旧译不闪回 …
    ov.apply_event(Event("draft_translation", 20, "", meta={"stream_end": 42}))
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert ov._blocks[20][0].caption[2] == "No one can eliminate it."
    assert ov._blocks[20][0].caption[2] != "…"
    ov.close()


def test_google_zh_comma_blocks_never_misalign_to_english_sentence_boundaries(qapp):
    """纯逗号切出的 2 个中文块遇到 2 句英文整行终译时，不得按 2==2 错位切分，必须整句收敛 1 对 1 对齐。"""
    from echobridge.ui import overlay as ov_mod
    from echobridge.ui.caption import exact_caption_targets
    from echobridge.ui.panel import ControlPanel

    cfg = _google_cfg("zh", "en")
    src = "批土是不是撒谎，对方说是其实啊，不只是P图拍照时候取几，其实也是撒谎你知道吧？"
    dst = (
        "Is Putu lying? The other side says, actually, yeah, it's not just photoshopping—"
        "when you take photos and pick the angles, that's also lying, you know?"
    )
    units = live_caption_units(src, cfg)
    assert len(units) == 2 and units[0].endswith("，")
    assert exact_caption_targets(cfg, units, dst, partial=False) == []

    panel = ControlPanel(cfg)
    ov = ov_mod.Overlay(cfg)
    panel.resize(780, 820)
    ov.resize(1200, 267)
    panel.show()
    ov.show()
    qapp.processEvents()

    for ev in (
        Event("partial", 13, src, meta={"vid": 1, "seg": 13, "rev": 0}),
        Event("final", 13, src, meta={"vid": 2, "seg": 13, "rev": 1, "seq": 1}),
        Event("translation", 13, dst, meta={"rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 2, "seg": 13, "cover_text": src}),
    ):
        panel.apply_event(ev)
        ov.apply_event(ev)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()

    assert len(ov._blocks[13]) == 1
    assert ov._blocks[13][0].caption[0] == src
    assert ov._blocks[13][0].caption[2] == dst
    assert ov._blocks[13][0].caption[3] is False
    assert len(panel._blocks[13]) == 1
    assert panel._blocks[13][0].src.text().replace("\n", "") == src
    assert " ".join(panel._blocks[13][0].dst.text().split()) == dst

    panel.close()
    ov.close()


def test_google_zh_placeholder_does_not_drop_caption_and_identical_commit_reuses_cache():
    """placeholder 抬升 rev 不得误杀在途草稿译文；同文晋升 committed 必须复用缓存零次重调 MT。"""
    cfg = _google_cfg("zh", "en")
    cfg.google.model = "chirp_3"
    cfg.interim.interval_s = 0.0
    events: list[Event] = []
    eng = Engine(cfg, events.append)
    eng._translate = True
    eng._live_caption_done = False

    calls: list[str] = []

    class _FakeMt:
        name = "deepseek"
        streaming = False

        def translate(self, text, context=None):
            calls.append(text)
            if len(calls) == 1:
                # 模拟草稿仍在翻译期间，行先收到了 placeholder=True（rev=1）
                eng._book.get(1).apply_source("谎言不是犯罪的动机。", placeholder=True)
            return f"EN:{text}"

    eng._mt = _FakeMt()
    eng._asr = SimpleNamespace(is_turn_confirmed=lambda _sid: True)

    # 第 1 步：单句 confirmed partial -> 触发 1 次 MT（期间 line.rev 升到 1 且 placeholder=True）
    eng._offer_live_caption(Event("partial", 1, "谎言不是犯罪的动机。", meta={"vid": 1, "rev": 0}))
    # 第 2 步：新句追加使 idx=0 晋升为 committed=True（同文）
    orig_read = eng._read_live_caption
    step = {"n": 0}

    def wrapped_read(job, stream_id):
        orig_read(job, stream_id)
        step["n"] += 1
        if step["n"] == 1:
            eng._offer_live_caption(
                Event("partial", 1, "谎言不是犯罪的动机。人跟人会不会有差距？", meta={"vid": 2, "rev": 0})
            )
        else:
            eng._live_caption_done = True

    eng._read_live_caption = wrapped_read
    eng._live_caption_loop()

    # idx=0 的同文 committed 必须零调用晋升，总计只调用 2 次（idx=0 与 idx=1 各一次）
    assert calls == ["谎言不是犯罪的动机。", "人跟人会不会有差距？"]
    cap_evs = [e for e in events if e.kind == "draft_translation" and e.meta.get("caption_only")]
    assert any(e.meta.get("caption_index") == 0 and not e.meta.get("caption_committed") for e in cap_evs)
    assert any(e.meta.get("caption_index") == 0 and e.meta.get("caption_committed") for e in cap_evs)
    assert any(e.meta.get("caption_index") == 1 for e in cap_evs)


def test_google_zh_multi_sentence_count_mismatch_collapses_cleanly_without_ellipsis_or_orphan(qapp):
    """多句中文行整行终译出现英文合句/拆句（4句→3句 或 3句→4句）时，双窗口收敛为 1 对 1 完整块，零 … 零孤立重复块。"""
    from echobridge.ui import overlay as ov_mod
    from echobridge.ui.panel import ControlPanel

    cfg = _google_cfg("zh", "en")
    cfg.google.model = "chirp_3"
    panel = ControlPanel(cfg)
    ov = ov_mod.Overlay(cfg)
    panel.resize(780, 820)
    ov.resize(911, 643)
    panel.show()
    ov.show()
    qapp.processEvents()

    cases = [
        (
            3,
            "谎言不是犯罪的动机。一个没有谎言的世界里。人跟人会不会有差距？还是会有差距。",
            "Lies are not the motive for crime. In a world without lies, would there still be gaps between people? There would still be gaps.",
        ),
        (
            4,
            "会不会有匮乏，匮乏不是没有谎言就可以消失了。会不会有嫉妒？人会不会愤怒？",
            "Would there still be scarcity? Scarcity won't disappear just because there are no lies. Would there still be jealousy? Would people still get angry?",
        ),
    ]
    for rid, src, dst in cases:
        for ev in (
            Event("final", rid, src, meta={"vid": 1, "seg": rid, "rev": 1, "seq": 1}),
            Event(
                "translation", rid, dst,
                meta={"rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 2, "seg": rid, "cover_text": src},
            ),
        ):
            panel.apply_event(ev)
            ov.apply_event(ev)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()

    for rid, src, dst in cases:
        assert len(ov._blocks[rid]) == 1
        assert ov._blocks[rid][0].caption[0] == src
        assert ov._blocks[rid][0].caption[2] == dst
        assert ov._blocks[rid][0].caption[3] is False
        assert len(panel._blocks[rid]) == 1
        assert panel._blocks[rid][0].src.text().replace("\n", "") == src
        assert " ".join(panel._blocks[rid][0].dst.text().split()) == dst

    panel.close()
    ov.close()
