"""双窗共享阅读分组、双向自然接续、滚动与反例回归测试。"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication

from echobridge.capabilities import uses_spoken_reading_groups
from echobridge.config import AppConfig
from echobridge.events import Event
from echobridge.ui import overlay as O
from echobridge.ui.caption import SpokenCaptions
from echobridge.ui.overlay import Overlay
from echobridge.ui.panel import ControlPanel
from echobridge.ui.reading_groups import ReadingGroupStore, should_start_new_group


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _cfg(src: str = "zh", dst: str = "en", *, motion: str = "soft") -> AppConfig:
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "gemini_transcribe"
    cfg.mt.provider = "deepseek"
    cfg.asr.language = "auto"
    cfg.azure.language = cfg.mt.source_lang = src
    cfg.mt.target_lang = dst
    cfg.deepseek.interpreter = True
    cfg.ui.motion = motion
    cfg.ui.motion_ms = 240
    cfg.ui.overlay_width = 919
    cfg.ui.overlay_height = 434
    cfg.save = lambda *a, **kw: None
    return cfg


def _both(qapp, src: str = "zh", dst: str = "en", *, motion: str = "soft"):
    cfg = _cfg(src, dst, motion=motion)
    panel, overlay = ControlPanel(cfg), Overlay(cfg)
    panel.resize(780, 820)
    overlay.resize(cfg.ui.overlay_width, cfg.ui.overlay_height)
    panel.show()
    overlay.show()
    qapp.processEvents()
    return panel, overlay


def _flush(panel, overlay, qapp):
    panel._flush_dirty()
    overlay._flush_dirty()
    overlay._flush_layout()
    qapp.processEvents()


# ------------------------------------------------------------------ 1. 开关与组合隔离
def test_scope_gate_and_fallback_env(monkeypatch):
    cfg = _cfg("zh", "en")
    assert uses_spoken_reading_groups(cfg)

    cfg_en = _cfg("en", "zh")
    assert uses_spoken_reading_groups(cfg_en)

    # 非目标模式/组合沿用原路径
    cfg_asr = _cfg("zh", "en")
    cfg_asr.mode = "asr"
    assert not uses_spoken_reading_groups(cfg_asr)

    cfg_other_asr = _cfg("zh", "en")
    cfg_other_asr.asr.provider = "google"
    assert not uses_spoken_reading_groups(cfg_other_asr)

    cfg_other_mt = _cfg("zh", "en")
    cfg_other_mt.mt.provider = "baidu"
    assert not uses_spoken_reading_groups(cfg_other_mt)

    cfg_no_interp = _cfg("zh", "en")
    cfg_no_interp.deepseek.interpreter = False
    assert not uses_spoken_reading_groups(cfg_no_interp)

    # 环境变量显式回退原路径
    monkeypatch.setenv("ECHOBRIDGE_SPOKEN_READING_GROUPS", "0")
    assert not uses_spoken_reading_groups(cfg)


# ------------------------------------------------------------------ 2. 双向自然接续规则
@pytest.mark.parametrize("prev,add,expected_new", [
    # 中译英：时间状语、条件前半句、数量单位、称谓职务保持连读
    ("他在48岁的时候。", "开始了新的研究。", False),
    ("去年年底。", "团队完成了临床试验。", False),
    ("如果成本继续上升。", "我们就调整采购计划。", False),
    ("大概500。", "万元左右。", False),
    ("张主任。", "介绍了医院的救治流程。", False),
    # 中译英：完整陈述句、明确问答、独立回应允许在新增处另起一组
    ("每天盲目奔波在临床第一线，抢救了很多病人。", "我们现在需要改变思路。", True),
    ("这个问题该如何解决？", "首先要提高基层诊疗能力。", True),
    ("好的。", "下面进入第二项议程。", True),
    # 英译中：助动词与否定、介词宾语（含专有名词大写）、短关系从句、小写续接保持连读
    ("Are we just not.", "patient enough?", False),
    ("We met at.", "Eli Lilly.", False),
    ("We saw a strong rebound.", "that surprised many analysts.", False),
    ("We discussed the outlook.", "and the supply chain.", False),
    ("Roughly 25.", "percent of patients responded.", False),
    # 英译中：完整问句后回答、完整句转题允许另起一组
    ("Are we just not patient enough?", "Look at the innovation happening there.", True),
    ("We have operated this joint venture for over twenty years.", "The local ecosystem changed rapidly.", True),
])
def test_bidirectional_natural_continuation_rules(prev, add, expected_new):
    assert should_start_new_group(prev, add) is expected_new


# ------------------------------------------------------------------ 3. 翻译切点滞后不迁移原文（双向双窗）
def test_late_mt_breaks_never_move_displayed_source_zh_en(qapp):
    panel, overlay = _both(qapp, "zh", "en", motion="off")
    try:
        s1 = "十多年前我也是普通医生，奔波在临床第一线，"
        s2 = s1 + "抢救了很多病人。"
        s3 = s2 + "我们现在讨论新方案。"
        t1 = "Over ten years ago I worked on the clinical front line,"
        t2 = t1 + " saving many patients."
        t3 = t2 + " Now let's discuss the new plan."

        for v in (panel, overlay):
            v.apply_event(Event("partial", 1, s1, meta={"vid": 1, "spoken_source": s1}))
            v.apply_event(Event("partial", 1, s2, meta={"vid": 2, "spoken_source": s2}))
        _flush(panel, overlay, qapp)

        # s2 已经在第 0 组完整显示
        assert len(panel._blocks[1]) == 1 and len(overlay._blocks[1]) == 1
        gid0_p = panel._blocks[1][0].group_key
        gid0_o = overlay._blocks[1][0].group_key
        assert gid0_p == gid0_o is not None
        assert "抢救了很多病人。" in panel._blocks[1][0].src.text().replace("\n", "")
        assert "抢救了很多病人。" in overlay._blocks[1][0].caption[0]

        # 此时迟来的译文带回落入第 0 组内部的切点 (len(s1), len(t1))，绝不能把后半句抽走！
        for v in (panel, overlay):
            v.apply_event(Event("draft_translation", 1, t2, meta={
                "seq": 1, "cover_text": s2, "spoken_breaks": ((len(s1), len(t1)),),
            }))
        _flush(panel, overlay, qapp)

        assert len(panel._blocks[1]) == 1 and len(overlay._blocks[1]) == 1
        assert panel._blocks[1][0].group_key == gid0_p
        assert overlay._blocks[1][0].group_key == gid0_o
        assert panel._blocks[1][0].src.text().replace("\n", "") == s2
        assert overlay._blocks[1][0].caption[0] == s2
        assert panel._blocks[1][0].dst.text().replace("\n", " ").strip() == t2
        assert overlay._blocks[1][0].caption[2] == t2

        # 随后收到 C（在完整句末后新增），从新增处另起第 1 组，第 0 组纹丝不动
        for v in (panel, overlay):
            v.apply_event(Event("final", 1, s3, meta={"vid": 3, "rev": 1, "spoken_source": s3}))
            v.apply_event(Event("translation", 1, t3, meta={
                "seq": 2, "rev": 1, "cover_text": s3,
                "spoken_breaks": ((len(s1), len(t1)), (len(s2), len(t2))),
            }))
        _flush(panel, overlay, qapp)

        assert len(panel._blocks[1]) == 2 and len(overlay._blocks[1]) == 2
        assert panel._blocks[1][0].src.text().replace("\n", "") == s2
        assert panel._blocks[1][1].src.text().replace("\n", "") == "我们现在讨论新方案。"
        assert overlay._blocks[1][0].caption[0] == s2
        assert overlay._blocks[1][1].caption[0] == "我们现在讨论新方案。"
        assert overlay._blocks[1][0].caption[2] == t2
        assert overlay._blocks[1][1].caption[2] == "Now let's discuss the new plan."
    finally:
        panel.close()
        overlay.close()


def test_late_mt_breaks_never_move_displayed_source_en_zh(qapp):
    panel, overlay = _both(qapp, "en", "zh", motion="off")
    try:
        # 场景 1：首包内含完整句号，到达时即清晰分成 2 组，且 "Are we just not" + "patient enough?" 顺接在第 2 组内
        a = "Markets seemed unimpressed."
        b = "Are we just not"
        b_full = "Are we just not patient enough?"
        s1 = a + " " + b
        s2 = a + " " + b_full
        for v in (panel, overlay):
            v.apply_event(Event("partial", 1, s1, meta={"vid": 1, "spoken_source": s1}))
            v.apply_event(Event("partial", 1, s2, meta={"vid": 2, "spoken_source": s2}))
        _flush(panel, overlay, qapp)

        assert len(panel._blocks[1]) == 2 and len(overlay._blocks[1]) == 2
        t_full = "市场似乎无动于衷。难道我们只是不够耐心吗？"
        cut_src = len(a)
        cut_dst = len("市场似乎无动于衷。")
        for v in (panel, overlay):
            v.apply_event(Event("draft_translation", 1, t_full, meta={
                "seq": 1, "cover_text": s2, "spoken_breaks": ((cut_src, cut_dst),),
            }))
        _flush(panel, overlay, qapp)

        assert len(panel._blocks[1]) == 2 and len(overlay._blocks[1]) == 2
        assert overlay._blocks[1][0].caption[0] == a
        assert overlay._blocks[1][0].caption[2] == "市场似乎无动于衷。"
        assert overlay._blocks[1][1].caption[0] == b_full
        assert overlay._blocks[1][1].caption[2] == "难道我们只是不够耐心吗？"

        # 场景 2：同一组内部（逗号衔接）收到迟到切点，不拆分、不迁移，两个译文片段合并到同一组内
        c1 = "Markets seemed unimpressed, and are we just not"
        c2 = c1 + " patient enough?"
        for v in (panel, overlay):
            v.apply_event(Event("partial", 2, c1, meta={"vid": 1, "spoken_source": c1}))
            v.apply_event(Event("partial", 2, c2, meta={"vid": 2, "spoken_source": c2}))
            v.apply_event(Event("draft_translation", 2, t_full, meta={
                "seq": 1, "cover_text": c2, "spoken_breaks": ((len("Markets seemed unimpressed,"), cut_dst),),
            }))
        _flush(panel, overlay, qapp)
        assert len(panel._blocks[2]) == 1 and len(overlay._blocks[2]) == 1
        assert overlay._blocks[2][0].caption[0] == c2
        assert overlay._blocks[2][0].caption[2] == t_full
    finally:
        panel.close()
        overlay.close()


# ------------------------------------------------------------------ 4. 跨组译文完整性、不确定对齐、重放与重复
def test_cross_group_translation_and_uncertain_alignment():
    store = ReadingGroupStore()
    store.note_source(1, "First complete sentence here.")
    store.note_source(1, "First complete sentence here. Second complete sentence follows.")
    views = store.display(1)
    assert [v.source for v in views] == [
        "First complete sentence here.",
        "Second complete sentence follows.",
    ]

    # 单个不可拆分译文覆盖两组：只在末组完整显示一次，保留覆盖关联，不按比例硬切、不重复
    store.note_translation(
        1,
        "这是把两句合并翻成的完整一句。",
        (),
        cover="First complete sentence here. Second complete sentence follows.",
    )
    views = store.display(1)
    assert [v.target for v in views] == ["", "这是把两句合并翻成的完整一句。"]
    assert views[1].covered_groups == (0, 1)

    # 对齐不确定时保留已显示译文，新增内容挂未分配区域，不重复、不覆盖
    store.note_translation(
        1,
        "这是把两句合并翻成的完整一句。还有补充。",
        (),
        cover="Completely unrelated cloud rewrite text",
    )
    views = store.display(1)
    assert views[0].target == ""
    assert views[1].target == "这是把两句合并翻成的完整一句。还有补充。"


def test_history_anchor_prevents_target_migration_when_breaks_missing():
    store = ReadingGroupStore()
    store.note_source(1, "We discussed the first topic.")
    store.note_translation(1, "我们讨论了第一个话题。", (), cover="We discussed the first topic.")
    assert [v.target for v in store.display(1)] == ["我们讨论了第一个话题。"]

    store.note_source(1, "We discussed the first topic. Now let's review costs.")
    # 即使上游未发 spoken_breaks，历史前缀锚点也保住第 0 组译文不消失、不搬家
    store.note_translation(
        1,
        "我们讨论了第一个话题。现在我们看看成本。",
        (),
        cover="We discussed the first topic. Now let's review costs.",
    )
    assert [v.target for v in store.display(1)] == ["我们讨论了第一个话题。", "现在我们看看成本。"]


def test_idempotent_replay_and_genuine_repetition():
    store = ReadingGroupStore()
    store.note_source(1, "好的。")
    before = [(v.group_id, v.source) for v in store.display(1)]
    # 同一事件重放：幂等不变
    store.note_source(1, "好的。")
    assert [(v.group_id, v.source) for v in store.display(1)] == before
    # 说话人真实重复发言：不误删
    store.note_source(1, "好的。好的。")
    assert [v.source for v in store.display(1)] == ["好的。", "好的。"]


# ------------------------------------------------------------------ 5. 无标点长句、缩短恢复、数字/否定修订、迟到终译、会话隔离
def test_unpunctuated_long_sentence_never_hard_cuts():
    store = ReadingGroupStore()
    text = ""
    for chunk in [
        "今天我们在大会上持续讨论人工智能在临床诊断与药物研发领域中的长期投入",
        "以及如何在确保患者安全与数据合规的前提下逐步推进真实世界研究项目",
        "从而让更多基层医疗机构和普通家庭能够切实受益于最新的医学进展",
    ]:
        text += chunk
        store.note_source(1, text)
    views = store.display(1)
    assert len(views) == 1
    assert views[0].source == text


def test_retraction_and_recovery_reuses_group_and_logs_reason():
    store = ReadingGroupStore()
    store.note_source(1, "今天我们重点讨论北京的会议安排")
    gid = store.display(1)[0].group_id
    # 未确认尾部临时撤回
    store.note_source(1, "今天我们重点讨论北京")
    assert store.display(1)[0].group_id == gid
    assert store.display(1)[0].source == "今天我们重点讨论北京"
    assert store.rows[1].revision_log[-1][0] == "asr_tail_retract"
    # 恢复时复用原归属，不重播、不漏显
    store.note_source(1, "今天我们重点讨论北京的会议安排")
    assert len(store.display(1)) == 1
    assert store.display(1)[0].group_id == gid
    assert store.display(1)[0].source == "今天我们重点讨论北京的会议安排"


def test_negation_and_number_revision_and_stale_event_guard(qapp):
    panel, overlay = _both(qapp, "zh", "en", motion="off")
    try:
        for v in (panel, overlay):
            v.apply_event(Event("partial", 1, "预算并不是50万。", meta={"vid": 1, "spoken_source": "预算并不是50万。"}))
            v.apply_event(Event("draft_translation", 1, "The budget is not 500,000.", meta={
                "seq": 1, "cover_text": "预算并不是50万。", "spoken_breaks": (),
            }))
        _flush(panel, overlay, qapp)

        # 数字定点修订 + 新句追加
        for v in (panel, overlay):
            v.apply_event(Event("partial", 1, "预算并不是15万。我们再核实。", meta={
                "vid": 2,
                "spoken_source": "预算并不是15万。我们再核实。",
                "spoken_numbers": ("The budget is not 500,000.", "The budget is not 150,000.", ()),
            }))
            # 迟到旧包不能覆盖新包
            v.apply_event(Event("draft_translation", 1, "The budget is not 500,000.", meta={
                "seq": 0, "cover_text": "预算并不是50万。", "spoken_breaks": (),
            }))
        _flush(panel, overlay, qapp)

        assert len(panel._blocks[1]) == 2 and len(overlay._blocks[1]) == 2
        assert panel._blocks[1][0].src.text().replace("\n", "") == "预算并不是15万。"
        assert overlay._blocks[1][0].caption[2] == "The budget is not 150,000."
    finally:
        panel.close()
        overlay.close()


def test_late_final_across_segments_and_reconnect_isolation(qapp):
    panel, overlay = _both(qapp, "zh", "en", motion="off")
    try:
        for v in (panel, overlay):
            v.apply_event(Event("final", 1, "第一段已经说完。", meta={"vid": 1, "rev": 1, "spoken_source": "第一段已经说完。"}))
            v.apply_event(Event("partial", 2, "第二段紧接着开始。", meta={"vid": 1, "spoken_source": "第二段紧接着开始。"}))
            # 第一段迟到终译独立到达，不影响第二段
            v.apply_event(Event("translation", 1, "The first segment has finished.", meta={
                "seq": 1, "rev": 1, "cover_text": "第一段已经说完。", "spoken_breaks": (),
            }))
        _flush(panel, overlay, qapp)

        assert overlay._blocks[1][0].caption[2] == "The first segment has finished."
        assert overlay._blocks[2][0].caption[0] == "第二段紧接着开始。"

        old_gid = overlay._blocks[1][0].group_key
        # 停止/重连清屏：隔离旧会话，新会话组标识不同
        panel.clear_stream()
        overlay.clear()
        for v in (panel, overlay):
            v.apply_event(Event("final", 1, "新会话第一段。", meta={"vid": 1, "rev": 1, "spoken_source": "新会话第一段。"}))
        _flush(panel, overlay, qapp)
        assert overlay._blocks[1][0].group_key[0] > old_gid[0]
        assert overlay._blocks[1][0].caption[0] == "新会话第一段。"
    finally:
        panel.close()
        overlay.close()


# ------------------------------------------------------------------ 6. 界面反例：阅读位置、窄窗/高缩放、仅译文、溢出裁剪、回看、关闭动画
def test_overlay_reading_position_stability_and_no_wipe_on_translation(qapp):
    panel, overlay = _both(qapp, "zh", "en", motion="soft")
    try:
        overlay.apply_event(Event("partial", 1, "第一句完整结束。", meta={"vid": 1, "spoken_source": "第一句完整结束。"}))
        overlay._flush_dirty()
        overlay._flush_layout()
        qapp.processEvents()
        y0 = overlay._blocks[1][0].mapTo(overlay, QPoint(0, 0)).y()

        # 译文回包：不漂移、不触发退场动画
        overlay.apply_event(Event("draft_translation", 1, "First sentence finished.", meta={
            "seq": 1, "cover_text": "第一句完整结束。", "spoken_breaks": (),
        }))
        overlay._flush_dirty()
        overlay._flush_layout()
        qapp.processEvents()
        y1 = overlay._blocks[1][0].mapTo(overlay, QPoint(0, 0)).y()
        assert abs(y1 - y0) <= 2
        assert not overlay._wipe_busy

        # 窗口有余量时新增第二组：保留第 0 组首行纵坐标不变（漂移 <= 2px）
        overlay.apply_event(Event("final", 1, "第一句完整结束。第二句跟着进来。", meta={
            "vid": 2, "rev": 1, "spoken_source": "第一句完整结束。第二句跟着进来。",
        }))
        overlay._flush_dirty()
        overlay._flush_layout()
        qapp.processEvents()
        overlay._finish_wipe()
        qapp.processEvents()
        y2 = overlay._blocks[1][0].mapTo(overlay, QPoint(0, 0)).y()
        assert abs(y2 - y0) <= 2
    finally:
        panel.close()
        overlay.close()


def test_narrow_window_resize_and_target_only_preserve_group_ownership(qapp):
    panel, overlay = _both(qapp, "en", "zh", motion="off")
    try:
        s1 = "This is the first complete sentence about clinical research."
        s2 = s1 + " Here comes the second sentence on supply chains."
        for v in (panel, overlay):
            v.apply_event(Event("partial", 1, s1, meta={"vid": 1, "spoken_source": s1}))
            v.apply_event(Event("final", 1, s2, meta={"vid": 2, "rev": 1, "spoken_source": s2}))
            v.apply_event(Event("translation", 1, "第一句关于临床研究。第二句关于供应链。", meta={
                "seq": 1, "rev": 1, "cover_text": s2,
                "spoken_breaks": ((len(s1), len("第一句关于临床研究。")),),
            }))
        _flush(panel, overlay, qapp)

        ids_before_p = [b.group_key for b in panel._blocks[1]]
        ids_before_o = [b.group_key for b in overlay._blocks[1]]
        assert len(ids_before_p) == 2 and ids_before_p == ids_before_o

        # 窄窗缩放：只重新折行，不改变分组归属
        panel.resize(420, 620)
        overlay.resize(360, 280)
        panel._reflow_all()
        overlay._sync_metrics()
        overlay._reflow_all()
        overlay._flush_layout()
        qapp.processEvents()
        assert [b.group_key for b in panel._blocks[1]] == ids_before_p
        assert [b.group_key for b in overlay._blocks[1]] == ids_before_o

        # 仅译文模式：隐藏原文但不丢分组与译文
        overlay.cfg.ui.show_source = False
        overlay.apply_ui_settings()
        qapp.processEvents()
        assert all(r.src.isHidden() for r in overlay._blocks[1])
        assert overlay._blocks[1][1].caption[2] == "第二句关于供应链。"
    finally:
        panel.close()
        overlay.close()


def test_overlay_overflow_trims_previous_top_lines_and_keeps_font_size(qapp):
    cfg = _cfg("zh", "en", motion="off")
    cfg.ui.overlay_width = 520
    cfg.ui.overlay_height = 240
    ov = Overlay(cfg)
    ov.resize(520, 240)
    ov.show()
    qapp.processEvents()
    try:
        base_font = ov.font_px
        s1 = "第一段是很长的医学临床背景介绍，包含很多具体指标和历史病例分析，用来撑满多行折行高度。"
        t1 = "The first paragraph is a very long clinical medical background with detailed metrics and historical case analysis to span multiple wrapped lines."
        s2 = "第二段接着说明当前治疗方案的调整方向。"
        t2 = "The second paragraph explains the adjustment direction for current treatment."
        ov.apply_event(Event("final", 1, s1, meta={"vid": 1, "rev": 1, "spoken_source": s1}))
        ov.apply_event(Event("translation", 1, t1, meta={"seq": 1, "rev": 1, "cover_text": s1, "spoken_breaks": ()}))
        ov.apply_event(Event("final", 2, s2, meta={"vid": 1, "rev": 1, "spoken_source": s2}))
        ov.apply_event(Event("translation", 2, t2, meta={"seq": 1, "rev": 1, "cover_text": s2, "spoken_breaks": ()}))
        ov._flush_dirty()
        ov._flush_layout()
        qapp.processEvents()

        vis = ov._visible_rows()
        # 保持用户字号不频繁缩放
        assert all(r.dst.font().pixelSize() == base_font for r in vis)
        # 在放得下上一组末行时保留上一组，不让其整组突然消失
        if len(vis) == 2:
            assert vis[0].seg_id == 1 and vis[1].seg_id == 2
            assert vis[0].height() + vis[1].height() <= ov.view.height() + 2
        # 回看滚到顶部时，第一段完整内容可恢复查看
        ov.scroll_rows(5)
        qapp.processEvents()
        top_row = ov._blocks[1][0]
        assert top_row in ov._visible_rows()
        assert t1 in top_row.caption[2]
        ov.scroll_to_latest()
        assert ov._review_anchor is None
    finally:
        ov.close()


# ------------------------------------------------------------------ 7. 实测问题回归：长段分段、旧切点防漂移与跨组句界对齐
def test_single_packet_multi_sentence_and_unconfirmed_tail_still_segment():
    """单包跨句界追加及未确认尾部修订后附带多句新内容，不能合坨成一大块。"""
    store = ReadingGroupStore()
    s1 = "We can't have names that only work in English, which is the anti-"
    s2 = s1 + "obesity drug. Now, to make sure everybody's on the same page."
    s3 = s2 + " What is the name of your drug? Okay, the name is Zepbound."
    store.note_source(1, s1)
    store.note_source(1, s2)
    assert [v.source for v in store.display(1)] == [
        "We can't have names that only work in English, which is the anti-obesity drug.",
        "Now, to make sure everybody's on the same page.",
    ]
    # 修订最后一组未确认尾部并一次附带两句新话：原未确认句留在本组，后续新句继续分段
    revised = s1 + "obesity drug. Now, to make sure everyone is on the same page. What is the name of your drug? Okay, the name is Zepbound."
    store.note_source(1, revised, final=True)
    views = store.display(1)
    assert len(views) == 4
    assert views[0].source.endswith("anti-obesity drug.")
    assert views[1].source == "Now, to make sure everyone is on the same page."
    assert views[2].source == "What is the name of your drug?"
    assert views[3].source == "Okay, the name is Zepbound."


def test_old_breaks_do_not_jump_to_repeated_words_or_shift_groups():
    """云端改写加长 cover_text 且后文有重复词时，旧切点不漂移、不锁死整段对齐，跨组按句末标点归位。"""
    store = ReadingGroupStore()
    g0 = "Can I ask you about China?"
    g1 = "Are we just not patient enough?"
    g2 = "How do you look at the Chinese market?"
    g3 = "So, we're about to"
    store.note_source(1, g0)
    store.note_source(1, f"{g0} {g1}")
    store.note_source(1, f"{g0} {g1} How do you look")
    t1 = "我可以问你关于中国的问题吗？是不是我们不够有耐心？你怎么看"
    br1 = ((len(g0), len("我可以问你关于中国的问题吗？")), (len(g0) + 1 + len(g1), len("我可以问你关于中国的问题吗？是不是我们不够有耐心？")))
    store.note_translation(1, t1, br1, cover=f"{g0} {g1} How do you look", draft=True)

    # 新增 g2 结尾与 g3，同时云端在 cover_text 前半段多插了语气词使下标后移
    store.note_source(1, f"{g0} {g1} {g2} {g3}", final=True)
    t2 = "我可以问你关于中国的问题吗？是不是我们不够有耐心？你怎么看中国市场？那么，我们即将"
    rewritten_cover = f"Um, well, {g0} You know, {g1} {g2} {g3}"
    store.note_translation(1, t2, br1, cover=rewritten_cover, draft=False)
    views = store.display(1)
    assert not store.rows[1].unassigned_target
    assert [v.target for v in views] == [
        "我可以问你关于中国的问题吗？",
        "是不是我们不够有耐心？",
        "你怎么看中国市场？",
        "那么，我们即将",
    ]


def test_one_char_boundary_bleed_does_not_pull_translation_into_next_group():
    """1–2 字的标点/空格偏移渗漏不能把前一组整句译文拖进下一组。"""
    store = ReadingGroupStore()
    g0 = "十多年前呢,我也是一个普通的大夫,每天盲目奔波在这个临床的第一线抢救了很多病人。"
    g1 = "我们心血管医生天天在教导别人改善生活方式。"
    store.note_source(1, g0)
    store.note_source(1, g0 + g1, final=True)
    # 模拟上游因多一个逗号，切点落在 len(g0) + 1（渗入 g1 首字“我”）
    t0_a = "More than ten years ago, on the clinical front line,"
    t0_b = " saving many patients."
    t1 = " We cardiovascular doctors teach others to improve their lifestyle."
    breaks = ((33, len(t0_a)), (len(g0) + 1, len(t0_a + t0_b)))
    store.note_translation(1, t0_a + t0_b + t1, breaks, cover=g0.replace("第一线抢", "第一线,抢") + g1, draft=False)
    views = store.display(1)
    assert views[0].target == (t0_a + t0_b).strip()
    assert views[1].target == t1.strip()
