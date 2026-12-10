"""千问 3.1 流式识别（qwen_cloud_asr）中译英三层优化专项回归测试（安全软切、调度对账、双窗口绘制）。"""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from echobridge import capabilities as caps
from echobridge.asr.qwen_cloud_asr import QwenCloudAsr
from echobridge.config import AppConfig
from echobridge.engine import Engine
from echobridge.events import Event
from echobridge.subtitle import live_caption_units


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _qwen_cfg(src: str = "zh", dst: str = "en", *, mode: str = "interp", mt: str = "deepseek") -> AppConfig:
    cfg = AppConfig()
    cfg.mode = mode
    cfg.dashscope.api_key = "offline-test-key"
    cfg.asr.provider = "qwen_cloud_asr"
    cfg.asr.language = src
    cfg.azure.language = src
    cfg.mt.provider = mt
    cfg.mt.source_lang = src
    cfg.mt.target_lang = dst
    cfg.ui.motion = "off"
    cfg.ui.overlay_width = 1200
    cfg.ui.overlay_height = 267
    return cfg


def _rx(asr: QwenCloudAsr, sid: int, text: str, *, final: bool = False):
    return {
        "header": {"task_id": asr._task_id, "event": "result-generated"},
        "payload": {
            "output": {
                "sentence": {
                    "sentence_id": sid,
                    "text": text,
                    "sentence_end": final,
                }
            }
        },
    }


def test_qwen_zh_audit_gate_is_strictly_isolated():
    assert caps.uses_live_caption_units(_qwen_cfg("zh", "en")) is True
    assert caps.uses_qwen_zh_audit(_qwen_cfg("zh", "en")) is True
    assert caps.uses_caption_zh_audit(_qwen_cfg("zh", "en")) is True
    assert caps.uses_qwen_zh_audit(_qwen_cfg("zh", "en", mt="tencent_mt")) is True
    # 非目标路径全部保持关闭
    assert caps.uses_live_caption_units(_qwen_cfg("zh", "en", mt="llamacpp")) is False
    assert caps.uses_qwen_zh_audit(_qwen_cfg("zh", "en", mt="llamacpp")) is False
    assert caps.uses_live_caption_units(_qwen_cfg("ja", "zh")) is False
    assert caps.uses_live_caption_units(_qwen_cfg("en", "zh")) is True
    assert caps.uses_qwen_zh_audit(_qwen_cfg("en", "zh")) is False
    assert caps.uses_caption_zh_audit(_qwen_cfg("en", "zh")) is False
    assert caps.uses_qwen_zh_audit(_qwen_cfg("zh", "en", mode="asr")) is False
    assert caps.uses_qwen_zh_audit(_qwen_cfg("zh", "zh")) is False


def test_qwen_zh_soft_cut_waits_for_stable_tail_and_preserves_quotes_and_alignment():
    """中文同传安全软切：须前包稳定+尾缓冲充足，不劈未闭合引号，服务端增删早期标点后锚点重对齐零丢字。"""
    asr = QwenCloudAsr(_qwen_cfg("zh", "en"))
    asr.set_segment(1)

    s1 = "好，我们先来聊全场一直对方很在意的一件事情，犯罪。"
    s2 = "没有谎言，恐怕就会没有犯罪。"
    s3 = "可是请大家了解一件事。"

    # 1) 刚出句号（无尾缓冲）：不切
    asr._handle(_rx(asr, 1, s1))
    assert not asr.take_sentence_flag()

    # 2) 首次出现足够尾缓冲，但前包未出现完整 s1+尾缓冲稳定前不抢切；
    #    第一包已有 s1 完整出现，第二包带足 >=18 字尾缓冲后安全切出 s1
    asr._handle(_rx(asr, 1, s1 + s2 + s3[:6]))
    assert asr.take_sentence_flag()
    assert asr.take_final(1) == (s1, "")
    assert asr._current_text() == s2 + s3[:6]

    # 3) 服务端把已切出的 s1 早期加了一个逗号（长度+1），锚点必须自动重对齐，不得多字或吞字
    revised_s1 = "好，我们先来聊，全场一直对方很在意的一件事情，犯罪。"
    asr._handle(_rx(asr, 1, revised_s1 + s2 + s3, final=True))
    assert asr.take_sentence_flag()
    assert asr.take_final(1) == (s2 + s3, "")
    assert asr.take_final(1) is None

    # 4) 未闭合双引号内绝不切分，闭合后才允许切分
    q_open = "对方说：“你们现在到底在讨论什么核心问题？"
    q_tail = "其实我们根本没有逃避，而且我们还要继续把话说完，不能半途而废。"
    asr._handle(_rx(asr, 2, q_open))
    asr._handle(_rx(asr, 2, q_open + q_tail))
    assert not asr.take_sentence_flag()
    asr._handle(_rx(asr, 2, q_open + "”" + q_tail))
    asr._handle(_rx(asr, 2, q_open + "”" + q_tail + "结束。"))
    assert asr.take_sentence_flag()
    assert asr.take_final(2) == (q_open + "”", "")


def test_qwen_soft_cut_disabled_for_non_zh_interp():
    """英译中与纯识别模式绝不触发中文安全软切。"""
    for cfg in (_qwen_cfg("en", "zh"), _qwen_cfg("zh", "en", mode="asr")):
        asr = QwenCloudAsr(cfg)
        assert asr._zh_soft_cut is False
        asr.set_segment(1)
        s1 = "好，我们先来聊全场一直对方很在意的一件事情，犯罪。"
        s2 = "没有谎言，恐怕就会没有犯罪。可是请大家了解一件事，谎言不是动机。"
        asr._handle(_rx(asr, 1, s1))
        asr._handle(_rx(asr, 1, s1 + s2))
        assert not asr.take_sentence_flag()


def test_qwen_zh_monotonic_units_audit_ledger_and_cache_reuse(tmp_path):
    """千问 3.1 中译英：单调逗号切块、qwen-mt 审计落盘、定稿清理残余句块、同文晋升零调用复用缓存。"""
    from echobridge.metrics import MtAudit

    cfg = _qwen_cfg("zh", "en")
    cfg.interim.interval_s = 0.0
    u0 = "如果我们把所有资源都集中在单一的防线上面而没有任何冗余，"
    u1 = "一旦发生极端突发情况就会瘫痪。"
    assert live_caption_units(u0 + "一旦发生", cfg) == [u0, "一旦发生"]
    assert live_caption_units(u0 + u1, cfg) == [u0, u1]

    events: list[Event] = []
    eng = Engine(cfg, events.append)
    eng._translate = True
    eng._live_caption_done = False
    eng._mt_audit = MtAudit(tmp_path, "deepseek", 1, prefix="qwen-mt", asr="qwen_cloud_asr")
    assert eng._mt_audit.path.name.startswith("qwen-mt-")

    # 4 字过短未封口尾块受 6 字防抖保护不急发，>=6 字稳定前缀正常入队；定稿到达后清掉残余任务
    eng._offer_live_caption(Event("partial", 1, u0 + "一旦发生极端", meta={"vid": 1, "rev": 0}))
    assert len(eng._live_caption_backlog) == 1
    assert eng._live_caption_job is None
    eng._offer_live_caption(Event("partial", 1, u0 + "一旦发生极端突发", meta={"vid": 2, "rev": 0}))
    assert eng._live_caption_job is not None
    eng._book.get(1).apply_source(u0 + u1)
    eng._offer_live_caption(Event("final", 1, u0 + u1, meta={"vid": 3, "rev": 1}))
    assert not eng._live_caption_backlog
    assert eng._live_caption_job is None

    # 同文晋升 committed=True 必须零调用复用缓存
    calls: list[str] = []

    class _FakeMt:
        name = "deepseek"
        streaming = False

        def translate(self, text, context=None):
            calls.append(text)
            return f"EN:{text}"

    eng._mt = _FakeMt()
    s1 = "谎言不是犯罪的动机。"
    s2 = "人跟人会不会有差距？"
    eng._offer_live_caption(Event("partial", 2, s1 + "人", meta={"vid": 1, "rev": 0}))
    # 上一句 s1 已完整切块并推入 backlog (committed=True)；再测草稿同文晋升：
    eng._live_caption_backlog.clear()
    eng._live_caption_job = None
    eng._live_caption_sent.clear()
    eng._live_caption_out.clear()

    # 手工让 idx=0 以非 committed 草稿先翻，随后新句到来晋升 committed=True
    eng._offer_live_caption(Event("partial", 3, s1 + "，我", meta={"vid": 1, "rev": 0}))
    # 改为测试无尾字的单句稳定前缀：先直接构造同文草稿 -> committed
    eng._live_caption_backlog.clear()
    eng._live_caption_job = None
    eng._offer_live_caption(Event("partial", 4, "谎言不是犯罪的动机啊。", meta={"vid": 1, "rev": 0}))
    # stable_prefix("谎言不是犯罪的动机啊。") == "谎言不是犯罪的动机"；
    # 直接测试当 idx=0 以 exact source 在 _live_caption_out 中缓存时晋升零调用
    eng._live_caption_sent[(5, 0)] = (s1, False, None)
    eng._live_caption_out[(5, 0)] = (s1, None, "Lies are not the motive for crime.")
    eng._offer_live_caption(Event("partial", 5, s1 + s2, meta={"vid": 1, "rev": 0}))

    orig_read = eng._read_live_caption

    def wrapped_read(job, stream_id):
        orig_read(job, stream_id)
        eng._live_caption_done = True

    eng._read_live_caption = wrapped_read
    eng._live_caption_loop()

    # idx=0 走缓存零调用晋升，calls 只包含 idx=1 的稳定前缀
    assert s1 not in calls
    cap_evs = [e for e in events if e.kind == "draft_translation" and e.meta.get("caption_only") and e.seg_id == 5]
    assert any(e.meta.get("caption_index") == 0 and e.meta.get("caption_committed") for e in cap_evs)


def test_qwen_zh_double_window_collapses_mismatched_final_and_keeps_draft_on_soft_cut(qapp, tmp_path):
    """千问 3.1 中译英双窗口：软切缩块不闪回 …，多句整行终译合句/拆句不等时 1 对 1 整行收敛且记双窗口绘制。"""
    from echobridge.metrics import MtAudit
    from echobridge.ui import overlay as ov_mod
    from echobridge.ui.mt_paint_audit import MtPaintAudit
    from echobridge.ui.panel import ControlPanel

    cfg = _qwen_cfg("zh", "en")
    panel = ControlPanel(cfg)
    ov = ov_mod.Overlay(cfg)
    panel.resize(780, 820)
    ov.resize(1200, 267)
    panel.show()
    ov.show()
    qapp.processEvents()

    ledger = MtAudit(tmp_path, "deepseek", 1, prefix="qwen-mt", asr="qwen_cloud_asr")
    paint_audit = MtPaintAudit(qapp, ledger, panel, ov)

    # 1) 软切缩块：流式阶段 Row 2 显示 2 块且第 0 块已有译文；软切定稿仅保留第 0 块时不闪回 …
    u0 = "好，我们先来聊全场一直对方很在意的一件事情，犯罪。"
    u1 = "没有谎言，恐怕就会没有犯罪。"
    for ev in (
        Event("partial", 2, u0 + u1, meta={"vid": 1, "seg": 2, "rev": 0}),
        Event(
            "draft_translation", 2,
            "Alright, let's first talk about something the other side cares deeply about: crime.",
            meta={
                "rev": 0, "src_rev": 0, "cover_rev": 0, "attach_rev": 0, "seq": 1, "seg": 2,
                "caption_index": 0, "caption_source": u0, "caption_only": True,
                "caption_committed": True, "cover_text": u0 + u1,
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
    assert len(ov._blocks[2]) == 2

    ev_cut = Event("final", 2, u0, meta={"vid": 2, "seg": 2, "rev": 1, "seq": 2})
    paint_audit.observe(ev_cut)
    panel.apply_event(ev_cut)
    ov.apply_event(ev_cut)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert len(ov._blocks[2]) == 1
    assert ov._blocks[2][0].caption[2] not in ("", "…")
    assert panel._blocks[2][0].dst.text().strip() != ""

    # 2) 多句整行终译句数不等（3 句中文 -> 2 句英文）：双窗口 1 对 1 整行收敛，零 … 零空原文孤立块
    src3 = "会不会有嫉妒？人会不会愤怒？会不会有仇恨？这些都是消除不了的。"
    dst3 = "Will there be jealousy, anger, and hatred? None of these can be eliminated."
    for ev in (
        Event("partial", 3, src3, meta={"vid": 1, "seg": 3, "rev": 0}),
        Event("final", 3, src3, meta={"vid": 2, "seg": 3, "rev": 1, "seq": 1}),
        Event(
            "translation", 3, dst3,
            meta={"rev": 1, "src_rev": 1, "cover_rev": 1, "attach_rev": 1, "seq": 2, "seg": 3, "cover_text": src3},
        ),
    ):
        paint_audit.observe(ev)
        panel.apply_event(ev)
        ov.apply_event(ev)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()

    assert len(ov._blocks[3]) == 1
    assert ov._blocks[3][0].caption[0] == src3
    assert ov._blocks[3][0].caption[2] == dst3
    assert ov._blocks[3][0].caption[3] is False
    assert len(panel._blocks[3]) == 1
    assert panel._blocks[3][0].src.text().replace("\n", "") == src3
    assert " ".join(panel._blocks[3][0].dst.text().split()) == dst3

    paint_audit.close()
    panel.close()
    ov.close()


def test_qwen_zh_partial_revision_arms_3000ms_draft_handoff_without_ellipsis(qapp):
    """千问 3.1 同音改字（如 他→它）在 partial 阶段启用 3000ms DraftHandoff 保护窗，防止新版首字前闪回 …。"""
    from echobridge.ui import overlay as ov_mod
    from echobridge.ui.panel import ControlPanel

    cfg = _qwen_cfg("zh", "en")
    panel = ControlPanel(cfg)
    ov = ov_mod.Overlay(cfg)
    panel.resize(780, 820)
    ov.resize(1200, 267)
    panel.show()
    ov.show()
    qapp.processEvents()

    s_old = "可是就算它是个罪恶的世界，他好歹得是个漂亮的"
    s_new = "可是就算它是个罪恶的世界，它好歹得是个漂亮的世界"
    for ev in (
        Event("partial", 17, s_old, meta={"vid": 1, "seg": 17, "rev": 0}),
        Event(
            "draft_translation", 17,
            "But even if it's a sinful world, he at least has to be beautiful",
            meta={
                "rev": 0, "src_rev": 0, "cover_rev": 0, "attach_rev": 0, "seq": 1, "seg": 17,
                "caption_index": 0, "caption_source": s_old, "caption_only": True, "cover_text": s_old,
            },
        ),
    ):
        panel.apply_event(ev)
        ov.apply_event(ev)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert ov._blocks[17][0].caption[2] not in ("", "…")

    # 同音改字：应启动 3000ms DraftHandoff 暂留旧译，不闪回 …
    ev_rev = Event("partial", 17, s_new, meta={"vid": 2, "seg": 17, "rev": 0})
    panel.apply_event(ev_rev)
    ov.apply_event(ev_rev)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()

    assert 17 in ov._draft_handoff.timers
    assert ov._draft_handoff.timers[17].interval() == 3000
    assert 17 in panel._draft_handoff.timers
    assert panel._draft_handoff.timers[17].interval() == 3000
    assert ov._blocks[17][0].caption[2] not in ("", "…")
    assert panel._blocks[17][0].dst.text().strip() != ""

    panel.close()
    ov.close()


def test_qwen_zh_feed_skips_transient_partial_when_turn_ready():
    """千问 3.1 中译英整句回合已就绪（take_sentence_flag=True）时，_feed 跳过同帧瞬态 partial 避免重复送译。"""
    import numpy as np
    from echobridge.engine import _Segment

    cfg = _qwen_cfg("zh", "en")
    events: list[Event] = []
    eng = Engine(cfg, events.append)
    eng._pol = caps.QWEN_CLOUD_SENTENCE
    eng._asr = SimpleNamespace(
        uses_server_turns=True,
        accept=lambda _b: "好，我们先来聊全场一直对方很在意的一件事情，犯罪。",
        take_sentence_flag=lambda: True,
        last_decode_ms=0.0,
    )
    eng._seg = _Segment(id=1, t_onset=0.0, t_last_audio=0.0)
    eng._feed(np.zeros(320, dtype=np.float32), 0.0, 0.5)
    assert [e for e in events if e.kind == "partial"] == []


def test_qwen_zh_agc_and_uniform_zero_rollback_soft_cut():
    """千问 3.1 中译英：低音量 AGC 仅对中译英启用；安全逗号与无标点 ICU 兜底软切且显示锁零回退。"""
    import numpy as np
    from echobridge.asr.qwen_cloud_asr import _SpeechConditioner

    # 1) AGC 严格隔离：中译英开启，英译中/纯识别关闭
    asr_zh = QwenCloudAsr(_qwen_cfg("zh", "en"))
    assert asr_zh._cond is not None
    assert QwenCloudAsr(_qwen_cfg("en", "zh"))._cond is None
    assert QwenCloudAsr(_qwen_cfg("zh", "en", mode="asr"))._cond is None

    # 2) -24 dB 正弦波经 _SpeechConditioner 拉升，幅度显著恢复且不削波
    cond = _SpeechConditioner()
    low = (np.sin(np.linspace(0, 20 * np.pi, 320, dtype=np.float32)) * (10.0 ** (-24.0 / 20.0))).astype(np.float32)
    out = low
    for _ in range(15):
        out = cond.process(low)
    assert float(np.sqrt(np.mean(out * out))) > float(np.sqrt(np.mean(low * low))) * 3.0
    assert float(np.max(np.abs(out))) <= 1.0

    # 3) 安全逗号锁定显示（不先露出尾字再撤回）+ 满 10 字缓冲切出
    c1 = "我们之所以不能想象，是因为我们一直生活在一个有谎言的世界里，"
    c2 = "所以更新的、更不一样的犯罪形式，"
    asr_zh.set_segment(1)
    asr_zh._handle(_rx(asr_zh, 1, c1))
    assert asr_zh._current_text() == c1
    assert not asr_zh.is_turn_held()
    # 逗号后冒出 5 字：显示锁定在 c1 且 is_turn_held=True，不提前暴露 c2[:5]
    asr_zh._handle(_rx(asr_zh, 1, c1 + c2[:5]))
    assert asr_zh._current_text() == c1
    assert asr_zh.is_turn_held()
    # 续出 10+ 字：安全切出 c1，零回退
    asr_zh._handle(_rx(asr_zh, 1, c1 + c2))
    assert asr_zh.take_sentence_flag()
    assert asr_zh.take_final(1) == (c1, "")
    assert asr_zh._current_text() == c2

    # 4) 极端无标点长串（>=52 字）：按 ICU 中文词界软切，不憋百字长串
    asr2 = QwenCloudAsr(_qwen_cfg("zh", "en"))
    asr2.set_segment(1)
    unpunct = (
        "我问你拍照片是不是撒谎对方说是其实不只是修图拍照时候取景也是撒谎"
        "不同的取景就是对现实的某些挑选我可以把一个大厅拍起来很广大"
    )
    asr2._handle(_rx(asr2, 1, unpunct[:52]))
    asr2._handle(_rx(asr2, 1, unpunct))
    assert asr2.take_sentence_flag()
    first = asr2.take_final(1)
    assert first is not None and 24 <= len(first[0]) <= 46

    # 5) 模型回补早期句号（落在已显示字数之前）不得把已上屏文字往回缩
    asr3 = QwenCloudAsr(_qwen_cfg("zh", "en"))
    asr3.set_segment(1)
    raw = "我问你P图是不是撒谎对方说是其实啊不只是P图"
    asr3._handle(_rx(asr3, 1, raw))
    shown1 = asr3._current_text()
    assert shown1 == raw
    retro = "我问你P图是不是撒谎？对方说是。其实啊，不只是P图，拍照时候取景"
    asr3._handle(_rx(asr3, 1, retro))
    assert not asr3.take_sentence_flag()  # 不得在 16 字处倒切撤回已显示的 22 字
    assert len(asr3._current_text()) >= len(shown1)


def test_qwen_zh_zero_call_final_cache_and_late_draft_rescue():
    """千问 3.1 中译英：同文标点微调复用缓存、主队列终译 0ms 缓存晋升、主队列在途时抢救有效草稿。"""
    cfg = _qwen_cfg("zh", "en")
    events: list[Event] = []
    eng = Engine(cfg, events.append)
    eng._translate = True
    eng._live_caption_done = False

    calls: list[str] = []

    class _FakeMt:
        name = "deepseek"
        streaming = False

        def translate(self, text, context=None, terms=None):
            calls.append(text)
            return f"EN:{text}"

    eng._mt = _FakeMt()

    # 1) _live_caption_out 已有完整单块译文（哪怕仅末尾逗号/句号差异），主队列终译 0ms 零调用晋升
    src_comma = "好，我们先来聊全场一直对方很在意的一件事情，犯罪，"
    src_period = "好，我们先来聊全场一直对方很在意的一件事情，犯罪。"
    cached_en = "Alright, let's talk about something the other side cares about: crime."
    eng._book.get(1).apply_source(src_period)
    eng._live_caption_out[(1, 0)] = (src_comma, None, cached_en)
    eng._execute_mt((1, src_period, False, 0.0, 1, 1), captioned=True)
    assert calls == []
    assert any(e.kind == "translation" and e.seg_id == 1 and e.text == cached_en for e in events)

    # 2) 主队列尚未出终译期间，已返回的合法前缀草稿即使 line.rev 已升到 1 也立即放行显示（不空白干等）
    from echobridge.engine import _LiveCaption

    src2 = "人要达成欲望，发泄仇恨，消弭嫉妒，不能巧取，那就豪夺。"
    eng._book.get(2).apply_source(src2)  # rev=1, translation=""
    job = _LiveCaption(
        row=2, seg=2, rev=0, index=0,
        source="人要达成欲望，发泄仇恨，消弭嫉妒，",
        full=src2, final=False, queued_at=0.0,
    )
    eng._read_live_caption(job, stream_id=None)
    assert any(
        e.kind == "draft_translation" and e.seg_id == 2 and e.meta.get("caption_only")
        for e in events
    )


def test_qwen_zh_draft_handoff_blocks_short_stream_preview_shrink(qapp):
    """千问 3.1 原文改字暂留旧译期间，新版流式预览仅吐出前 1–2 个词时不得把完整旧译闪退变短。"""
    from echobridge.ui import overlay as ov_mod
    from echobridge.ui.panel import ControlPanel

    cfg = _qwen_cfg("zh", "en")
    panel = ControlPanel(cfg)
    ov = ov_mod.Overlay(cfg)
    panel.resize(780, 820)
    ov.resize(1200, 267)
    panel.show()
    ov.show()
    qapp.processEvents()

    s_old = "他说没有什么了不起，来我跟各位报告，这世界上是罪恶"
    s_new = "他说没有什么了不起，来我跟各位报告，这世界上罪恶"
    old_en = "He said it's no big deal. Let me report to everyone, in this world"
    for ev in (
        Event("partial", 9, s_old, meta={"vid": 1, "seg": 9, "rev": 0}),
        Event(
            "draft_translation", 9, old_en,
            meta={
                "rev": 0, "src_rev": 0, "cover_rev": 0, "attach_rev": 0, "seq": 1, "seg": 9,
                "caption_index": 0, "caption_source": s_old, "caption_only": True, "cover_text": s_old,
            },
        ),
    ):
        panel.apply_event(ev)
        ov.apply_event(ev)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert ov._blocks[9][0].caption[2] == old_en

    # 原文改字触发 DraftHandoff；随后新版 stream_preview 刚吐出 'He'（2 字），不得把 66 字旧译闪退成 'He'
    for ev in (
        Event("partial", 9, s_new, meta={"vid": 2, "seg": 9, "rev": 0}),
        Event(
            "draft_translation", 9, "He",
            meta={
                "rev": 0, "src_rev": 0, "seq": 2, "seg": 9,
                "stream_preview": 99, "caption_index": 0, "caption_source": s_new, "cover_text": s_new,
            },
        ),
    ):
        panel.apply_event(ev)
        ov.apply_event(ev)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert ov._blocks[9][0].caption[2] == old_en
    assert " ".join(panel._blocks[9][0].dst.text().split()) == old_en

    # 新版流式预览追平长度后正常刷新上屏
    new_en = "He said it's no big deal, let me report to everyone, evil in this world"
    ev_full = Event(
        "draft_translation", 9, new_en,
        meta={
            "rev": 0, "src_rev": 0, "cover_rev": 0, "attach_rev": 0, "seq": 3, "seg": 9,
            "caption_index": 0, "caption_source": s_new, "caption_only": True, "cover_text": s_new,
        },
    )
    panel.apply_event(ev_full)
    ov.apply_event(ev_full)
    panel._flush_dirty()
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert ov._blocks[9][0].caption[2] == new_en

    panel.close()
    ov.close()

