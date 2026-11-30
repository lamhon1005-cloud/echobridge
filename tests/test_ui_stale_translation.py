"""迟到旧译不得在新版原文之后抵达面板。

A 的并发反例：暂停"已受理但尚未发出"的 `rev1` 译文事件，先送达带条件的
`rev2` 原文，再放行旧译——离屏面板一度把「带条件的新原文 + 无条件的旧译文」
放在同一行。

根因两处，都得堵：
1. 事件里的版本/序号是**受理之后现读**的（`_emit` 被挂起时读到的是别人的版本）；
2. 面板受理译文时不看它对应的原文版本。
"""

from __future__ import annotations

import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from echobridge.config import AppConfig
from echobridge.engine import Engine
from echobridge.events import Event
from echobridge.subtitle import LineBook
from echobridge.ui.panel import ControlPanel


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_panel_drops_late_old_translation_after_newer_source(qapp) -> None:
    panel = ControlPanel(AppConfig())
    panel.apply_event(
        Event("final", 20, "仅当警报解除，阀门保持开启。", meta={"rev": 2, "seq": 2})
    )
    # 迟到旧译：受理时原文还是 rev1
    panel.apply_event(
        Event("translation", 20, "valve stays open",
              meta={"rev": 1, "src_rev": 1, "seq": 1})
    )
    assert 20 not in panel._dst_raw, "迟到旧译不得上屏"

    # 新版译文正常上屏
    panel.apply_event(
        Event("translation", 20,
              "the valve stays open only after the alarm is cleared",
              meta={"rev": 2, "src_rev": 2, "seq": 3})
    )
    assert panel._dst_raw[20][0].startswith("the valve stays open only")
    panel.close()


def test_panel_drops_out_of_order_translation_within_same_rev(qapp) -> None:
    """同一版本内序号更旧的也要拦（乱序抵达）。"""
    panel = ControlPanel(AppConfig())
    panel.apply_event(Event("final", 21, "阀门保持开启。", meta={"rev": 1, "seq": 1}))
    panel.apply_event(
        Event("translation", 21, "second", meta={"rev": 1, "src_rev": 1, "seq": 5})
    )
    panel.apply_event(
        Event("translation", 21, "first", meta={"rev": 1, "src_rev": 1, "seq": 4})
    )
    assert panel._dst_raw[21][0] == "second"
    panel.close()


def test_interleaved_emit_never_shows_old_translation_with_new_source(qapp) -> None:
    """发出前交错：rev1 译文受理后挂起 emit，rev2 原文先到，再放行旧译。"""
    cfg = AppConfig()
    cfg.mode = "interp"
    panel = ControlPanel(cfg)
    eng = Engine(cfg, panel.apply_event)
    eng._translate = True
    eng._book = LineBook()

    held: list[Event] = []
    real_emit = eng._emit
    eng._emit = held.append  # 暂停：已受理、尚未发出

    line = eng._book.get(20)
    rev1 = line.apply_source("阀门保持开启。")
    ok, reason = eng._publish_translation_ex(
        20, "T:无条件", rev1, source_text="阀门保持开启。"
    )
    assert (ok, reason) == (True, "ok")
    assert held, "译文事件必须已经生成、只是没发出去"

    # rev2 原文先抵达面板
    eng._emit = real_emit
    rev2 = line.apply_source("仅当警报解除，阀门保持开启。")
    real_emit(
        Event("final", 20, line.source, meta={"rev": rev2, "seq": line.seq, "seg": 20})
    )

    # 再放行被挂起的 rev1 译文
    for ev in held:
        real_emit(ev)

    assert 20 not in panel._dst_raw, "新原文之后不得再出现无条件旧译"
    # 事件带的是受理时的版本与序号，面板据此拦截
    stale = [e for e in held if e.kind == "translation"]
    assert stale and stale[0].meta.get("src_rev") == rev1
    assert stale[0].meta.get("seq") is not None
    panel.close()


# ------------------------------------------------ 两个界面、两种到达顺序
from echobridge.ui import overlay as O  # noqa: E402


def _overlay(qapp) -> O.Overlay:
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.ui.history_lines = 2
    ov = O.Overlay(cfg)
    ov.show()
    qapp.processEvents()
    return ov


def test_azure_english_preview_rolls_before_the_final_in_both_views(qapp):
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "azure_translate"
    cfg.azure.language = cfg.mt.source_lang = "en"
    cfg.mt.target_lang = "zh"
    panel, overlay = ControlPanel(cfg), O.Overlay(cfg)
    first = "We finished checking the equipment"
    second = "the next train leaves at noon"
    first_target, second_target = "设备已经检查完毕", "下一班车中午出发"
    source = f"{first} {second}"
    target = first_target + second_target
    for view in (panel, overlay):
        view.apply_event(Event("partial", 1, first))
        view.apply_event(Event(
            "draft_translation", 1, first_target, meta={"cover_text": first, "speech_pause_ms": 280},
        ))
        view._flush_dirty()
        assert len(view._blocks[1]) == 1
        view.apply_event(Event("partial", 1, source))
        view.apply_event(Event("draft_translation", 1, target, meta={"cover_text": source}))
        view._flush_dirty()
        before = list(view._blocks[1])
        assert len(before) == 2
        assert second_target in before[1].dst.text().replace("\n", "")
        final_source = f"{first}. {second.capitalize()}."
        view.apply_event(Event("final", 1, final_source))
        view.apply_event(Event("translation", 1, f"{first_target}。{second_target}。", meta={"cover_text": final_source}))
        assert view._blocks[1] == before
        assert second_target in before[1].dst.text().replace("\n", "")
        view.close()


def test_overlay_drops_late_old_translation_after_new_source(qapp) -> None:
    """悬浮字幕条：rev2 原文先到、rev1 译文后到，不得配成一行。"""
    ov = _overlay(qapp)
    ov.apply_event(
        Event("final", 20, "仅当警报解除，阀门保持开启。", meta={"rev": 2, "seq": 2})
    )
    ov.apply_event(
        Event("translation", 20, "valve stays open",
              meta={"rev": 1, "src_rev": 1, "seq": 1})
    )
    assert 20 not in ov._dst_raw, "悬浮条不得把旧译配给新原文"

    ov.apply_event(
        Event("translation", 20,
              "the valve stays open only after the alarm is cleared",
              meta={"rev": 2, "src_rev": 2, "seq": 3})
    )
    assert ov._dst_raw[20][0].startswith("the valve stays open only")
    ov.close()


def test_both_views_keep_new_source_when_old_source_arrives_last(qapp) -> None:
    """反过来：旧原文最后抵达——两个界面都不许回退原文。"""
    panel = ControlPanel(AppConfig())
    ov = _overlay(qapp)
    for view in (panel, ov):
        view.apply_event(
            Event("final", 21, "仅当警报解除，阀门保持开启。",
                  meta={"rev": 2, "seq": 2})
        )
        view.apply_event(
            Event("translation", 21,
                  "the valve stays open only after the alarm is cleared",
                  meta={"rev": 2, "src_rev": 2, "seq": 3})
        )
        # 迟到的旧原文
        view.apply_event(
            Event("final", 21, "阀门保持开启。", meta={"rev": 1, "seq": 1})
        )

    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[21][0] == "仅当警报解除，阀门保持开启。", name
        assert view._dst_raw[21][0].startswith("the valve stays open only"), name
    panel.close()
    ov.close()


def test_both_views_drop_old_translation_in_interleaved_order(qapp) -> None:
    """两种到达顺序都试：旧译文要么被拦，要么不许改写已定的新译。"""
    panel = ControlPanel(AppConfig())
    ov = _overlay(qapp)
    for view in (panel, ov):
        view.apply_event(Event("final", 22, "阀门保持开启。", meta={"rev": 1, "seq": 1}))
        view.apply_event(
            Event("translation", 22, "valve stays open",
                  meta={"rev": 1, "src_rev": 1, "seq": 2})
        )
        view.apply_event(
            Event("final", 22, "仅当警报解除，阀门保持开启。",
                  meta={"rev": 2, "seq": 3})
        )
        # 迟到旧译
        view.apply_event(
            Event("translation", 22, "valve stays open",
                  meta={"rev": 1, "src_rev": 1, "seq": 2})
        )

    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[22][0] == "仅当警报解除，阀门保持开启。", name
        # 旧译被拦；新版译文到之前这一行没有译文，而不是"旧译配新原文"
        assert view._dst_raw.get(22, ("", False))[0] != "valve stays open", name
    panel.close()
    ov.close()


# --------------------------------------- 引擎 → 双界面：同文新版 / 首条定稿
def _wire(qapp):
    """引擎事件同时送到主面板与悬浮字幕条。"""
    cfg = AppConfig()
    cfg.mode = "interp"
    panel = ControlPanel(cfg)
    ov = _overlay(qapp)
    eng = Engine(cfg, lambda ev: (panel.apply_event(ev), ov.apply_event(ev)))
    eng._translate = True
    eng._book = LineBook()
    return eng, panel, ov


def _both(panel, ov, seg: int, attr: str):
    return getattr(panel, attr).get(seg), getattr(ov, attr).get(seg)


def test_punctuation_only_version_keeps_translation_on_both_views(qapp) -> None:
    """原文只改标点、两版译文同文：升版清屏后必须能拿回译文。"""
    eng, panel, ov = _wire(qapp)
    line = eng._book.get(20)

    rev1 = line.apply_source("阀门保持开启。")
    eng._emit(Event("final", 20, line.source, meta={"rev": rev1, "seq": line.seq}))
    assert eng._publish_translation_ex(
        20, "T:阀门保持开启。", rev1, source_text="阀门保持开启。"
    ) == (True, "ok")
    assert _both(panel, ov, 20, "_dst_raw")[0] == ("T:阀门保持开启。", False)

    rev2 = line.apply_source("阀门保持开启！")          # 只改标点
    eng._emit(Event("final", 20, line.source, meta={"rev": rev2, "seq": line.seq}))
    # 只改标点 = 同一句，**不清译文**（清一次就是一段空白，这是 11-13 修的回退）
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._dst_raw[20][0] == "T:阀门保持开启。", name

    # 新版译文一字不差：不是重复，必须受理并推进 mt_rev
    assert eng._publish_translation_ex(
        20, "T:阀门保持开启。", rev2, source_text="阀门保持开启！"
    ) == (True, "ok")
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._dst_raw[20][0] == "T:阀门保持开启。", name
    assert line.mt_rev == rev2 == 2
    panel.close()
    ov.close()


def test_first_final_clears_rev0_draft_on_both_views(qapp) -> None:
    """首条 partial 没有 rev，草稿属于 rev0：首条定稿一到就该清掉。"""
    eng, panel, ov = _wire(qapp)
    line = eng._book.get(21)

    eng._emit(Event("partial", 21, "阀门保持开启", meta={"seg": 21}))
    assert eng._publish_translation_ex(21, "D:无条件", None, draft=True) == (True, "ok")
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._dst_raw[21][1] is True, f"{name}: 草稿应已上屏"

    rev1 = line.apply_source("仅当警报解除，阀门保持开启。")
    eng._emit(Event("final", 21, line.source, meta={"rev": rev1, "seq": line.seq}))
    assert _both(panel, ov, 21, "_dst_raw") == (None, None), (
        "首条定稿要清掉 rev0 草稿，不能等终译"
    )

    assert eng._publish_translation_ex(
        21, "T:带条件", rev1, source_text=line.source
    ) == (True, "ok")
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._dst_raw[21][0] == "T:带条件", name
    panel.close()
    ov.close()


# ---------------------------- 占位转正 / ASR 草稿（缺 rev、seq）
class _EchoMT:
    name = "echo"
    supports_context = False
    glossary_mode = "none"

    def translate(self, text, context=None, *, terms=None):
        return "T:" + text


def test_asr_draft_without_rev_seq_cleared_by_first_final(qapp) -> None:
    """ASR 自带草稿既无 `rev` 也无 `seq`：首条定稿到达时必须立刻清掉。"""
    eng, panel, ov = _wire(qapp)
    eng._emit(Event("partial", 21, "阀门保持开启", meta={"seg": 21}))
    # 真实 ASR 草稿事件的 meta 就长这样：只有 src/by
    eng._emit(Event("draft_translation", 21, "D:无条件",
                    meta={"src": "阀门保持开启", "by": "asr"}))
    for name, view in (("panel", panel), ("overlay", ov)):
        assert 21 in view._dst_raw, f"{name}: 草稿应已上屏"

    line = eng._book.get(21)
    rev1 = line.apply_source("仅当警报解除，阀门保持开启。")
    eng._emit(Event("final", 21, line.source, meta={"rev": rev1, "seq": line.seq}))
    for name, view in (("panel", panel), ("overlay", ov)):
        assert 21 not in view._dst_raw, f"{name}: 首条定稿要立刻清掉无 rev/seq 的旧草稿"
    panel.close()
    ov.close()


def test_placeholder_then_same_text_final_still_gets_translation(qapp, monkeypatch) -> None:
    """草稿 → 占位 → 同文真定稿 → 封口：终译必须到，两个界面都要有译文。"""
    import types

    import echobridge.bench as bench

    notes: list[tuple] = []
    monkeypatch.setattr(bench, "note", lambda kind, **kw: notes.append((kind, kw.get("rev"))))

    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()

    # 1) ASR 草稿上屏（先有 partial，界面才会收译文）
    eng._emit(Event("partial", 20, "阀门保持开启。", meta={"seg": 20}))
    eng._emit(Event("draft_translation", 20, "D:无条件",
                    meta={"src": "阀门保持开启。", "by": "asr"}))
    assert panel._dst_raw[20][1] is True

    # 2) 占位：清掉草稿（占位本身不入队翻译）
    seg = types.SimpleNamespace(id=20, t_onset=0.0, t_last_audio=1.0)
    got = eng._publish_final_one(seg, "阀门保持开启。", 1.0, 1.0, True, True, 20,
                                 independent=True)
    assert got is not None
    assert _both(panel, ov, 20, "_dst_raw") == (None, None), "占位先清掉草稿"

    # 3) 同文真定稿：不能被原文去重挡掉，必须触发一次终译
    got = eng._publish_final_one(seg, "阀门保持开启。", 2.0, 2.0, False, True, 20,
                                 independent=True)
    assert got is not None, "同文占位转真定稿必须被受理"
    assert [k for k, _ in notes].count("mt_submit") == 1, notes

    # 4) 跑完翻译 → 封口 → 两个界面都要有译文
    eng._feeder_step()
    eng._stop.set()
    eng._mt_exit_ok.set()
    eng._mt_loop()
    eng._stop.clear()
    eng._mt_exit_ok.clear()
    eng._seal(20)

    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._dst_raw.get(20), f"{name}: 封口后不能没有译文"
        assert view._dst_raw[20][0] == "T:阀门保持开启。", name
    panel.close()
    ov.close()


# ------------------------- 迟到占位：提交前挂起 / 送达前挂起
def _drain_mt(eng) -> None:
    eng._feeder_step()
    eng._stop.set()
    eng._mt_exit_ok.set()
    eng._mt_loop()
    eng._stop.clear()
    eng._mt_exit_ok.clear()


def _seg(seg_id: int):
    import types

    return types.SimpleNamespace(id=seg_id, t_onset=0.0, t_last_audio=1.0)


def test_late_placeholder_submission_cannot_overwrite_confirmed(qapp) -> None:
    """提交前挂起：占位的受理晚于真定稿——不得改原文、不得让终译过期。"""
    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()
    seg = _seg(20)

    # 真定稿先到（带条件），随后终译上屏
    assert eng._publish_final_one(
        seg, "仅当警报解除，阀门保持开启。", 1.0, 1.0, False, True, 20, independent=True
    )
    _drain_mt(eng)
    assert panel._src_raw[20][0] == "仅当警报解除，阀门保持开启。"
    assert panel._dst_raw[20][0] == "T:仅当警报解除，阀门保持开启。"

    # 迟到的占位提交（旧正文）：不得被受理
    assert eng._publish_final_one(
        seg, "阀门保持开启。", 2.0, 2.0, True, True, 20, independent=True
    ) is None, "已确认的行不得再被迟到占位改写"

    eng._seal(20)
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[20][0] == "仅当警报解除，阀门保持开启。", name
        assert view._src_raw[20][1] is False, f"{name}: 不得切回占位态"
        assert view._dst_raw[20][0] == "T:仅当警报解除，阀门保持开启。", name
    panel.close()
    ov.close()


def test_late_placeholder_event_cannot_switch_back_to_placeholder(qapp) -> None:
    """送达前挂起：占位事件已发出但晚送达——两个界面都不得切回占位态。"""
    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()
    seg = _seg(21)

    held: list = []
    real_emit = eng._emit
    eng._emit = held.append                      # 占位事件被挂起（已受理、未送达）
    assert eng._publish_final_one(
        seg, "阀门保持开启。", 1.0, 1.0, True, True, 21, independent=True
    )
    eng._emit = real_emit
    assert held, "占位事件必须已经生成"

    # 同文真定稿先送达（占位 → 真定稿，rev 不变）
    assert eng._publish_final_one(
        seg, "阀门保持开启。", 2.0, 2.0, False, True, 21, independent=True
    )
    _drain_mt(eng)
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[21] == ("阀门保持开启。", False), name
        assert view._dst_raw[21][0] == "T:阀门保持开启。", name

    eng._seal(21)
    # 放行迟到的占位事件
    for ev in held:
        real_emit(ev)

    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[21] == ("阀门保持开启。", False), (
            f"{name}: 迟到占位不得把界面切回占位态"
        )
        assert view._dst_raw[21][0] == "T:阀门保持开启。", name
    panel.close()
    ov.close()


# ------------- 两段拼一行：确认状态按音频段，走正常拼行路径（_rows.commit）
def test_next_segment_placeholder_shows_after_row_confirmed(qapp) -> None:
    """第一段确认后，**下一段**的正常占位必须能显示（不能被上一段的确认拦掉）。"""
    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()

    # 段 101：真定稿（不收口，留给下一段续写）
    row, full, closed = eng._publish_final_one(
        _seg(101), "仅当警报解除，阀门保持开启", 1.0, 1.0, False, False, 101
    )
    assert closed is False
    _drain_mt(eng)
    assert panel._src_raw[row][0] == "仅当警报解除，阀门保持开启"

    # 段 102：正常占位（续写同一行）
    got = eng._publish_final_one(
        _seg(102), "仅当警报解除，阀门保持开启，请立即撤离", 2.0, 2.0, True, False, 102
    )
    assert got is not None, "下一段的正常占位不得被上一段的确认状态拦掉"
    row2, full2, _closed2 = got
    assert row2 == row
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[row][0] == full2, name
        assert view._src_raw[row][1] is True, f"{name}: 该显示占位态"

    # 段 102 的真定稿照常确认
    got = eng._publish_final_one(
        _seg(102), "仅当警报解除，阀门保持开启，请立即撤离。", 3.0, 3.0, False, False, 102
    )
    assert got is not None
    _drain_mt(eng)
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[row][1] is False, name
        assert view._dst_raw[row][0].startswith("T:"), name
    eng._seal(row)
    panel.close()
    ov.close()


def test_rejected_placeholder_keeps_row_assembly_for_next_segment(qapp) -> None:
    """旧占位被拒后，下一段续写仍保留**已确认的条件**。"""
    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()

    # 段 101：真定稿带条件（不收口）
    row, full, closed = eng._publish_final_one(
        _seg(101), "仅当警报解除，阀门保持开启", 1.0, 1.0, False, False, 101
    )
    _drain_mt(eng)

    # 段 101 的迟到占位（旧正文、无条件）：必须在改拼行状态之前被拦
    assert eng._publish_final_one(
        _seg(101), "阀门保持开启", 1.5, 1.5, True, False, 101
    ) is None, "同段迟到占位不得受理"

    # 段 102 续写（正常拼行路径）：已确认条件必须还在
    got = eng._publish_final_one(
        _seg(102), "仅当警报解除，阀门保持开启，请立即撤离。", 2.0, 2.0, False, False, 102
    )
    assert got is not None
    row2, full2, closed2 = got
    assert row2 == row
    assert "仅当警报解除" in full2, f"已确认条件不能丢：{full2!r}"
    assert closed2 is True

    _drain_mt(eng)
    eng._seal(row)
    for name, view in (("panel", panel), ("overlay", ov)):
        assert "仅当警报解除" in view._src_raw[row][0], name
        assert view._dst_raw[row][0].startswith("T:"), name
    panel.close()
    ov.close()


# ------------- 检查通过后暂停占位：真定稿不得插进同一临界区
def test_placeholder_paused_after_check_cannot_overtake_final(qapp) -> None:
    """占位通过同段检查、还没拼行时挂起：真定稿不许插队，封口后译文必须还在。

    A 的反例：真定稿先提交并排队翻译，放行占位后它仍拿到更大的 rev，
    终译在发布核对时被判过期（原文已是无条件版），两个界面封口后都没有译文。
    """
    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()
    seg = _seg(20)

    real_commit = eng._rows.commit
    entered = threading.Event()
    release = threading.Event()

    def slow_commit(seg_id, text, *, cut=False, **_kw):
        if text.strip() == "阀门保持开启。" and not entered.is_set():
            entered.set()
            assert release.wait(5), "占位提交没有被放行"
        return real_commit(seg_id, text, cut=cut, **_kw)

    eng._rows.commit = slow_commit
    events: list[Event] = []
    eng._on_event = events.append        # 工作线程不碰 Qt，事件回主线程再送界面
    out: dict = {}

    def do_placeholder() -> None:
        out["placeholder"] = eng._publish_final_one(
            seg, "阀门保持开启。", 1.0, 1.0, True, False, 20
        )

    t = threading.Thread(target=do_placeholder)
    t.start()
    assert entered.wait(5), "占位没有走到拼行提交"

    final_done = threading.Event()

    def do_final() -> None:
        out["final"] = eng._publish_final_one(
            seg, "仅当警报解除，阀门保持开启。", 2.0, 2.0, False, False, 20
        )
        final_done.set()

    tf = threading.Thread(target=do_final)
    tf.start()
    assert not final_done.wait(0.5), "真定稿不得插进占位「检查→拼行」的临界区"

    release.set()
    t.join(5)
    tf.join(5)
    eng._rows.commit = real_commit
    assert not t.is_alive() and not tf.is_alive(), "两个落句线程都必须结束"

    _drain_mt(eng)
    for ev in events:
        panel.apply_event(ev)
        ov.apply_event(ev)
    eng._seal(20)

    line = eng._book.get(20)
    assert line.source == "仅当警报解除，阀门保持开启。"
    assert line.translation.startswith("T:仅当警报解除"), (
        f"真定稿的终译不得被判过期：{line.translation!r}"
    )
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[20][0] == "仅当警报解除，阀门保持开启。", name
        assert view._src_raw[20][1] is False, f"{name}: 不得停在占位态"
        assert view._dst_raw[20][0] == "T:仅当警报解除，阀门保持开启。", name
    panel.close()
    ov.close()


# ------------- 真定稿与上一段同文：纠正该段预览、复用已有终译
def test_same_text_final_corrects_bad_preview_and_reuses_translation(
    qapp, monkeypatch
) -> None:
    """第二段预览多出「仅当警报解除」，真定稿恢复为上一段已确认的正文。

    行级同文去重会返回改不动，但音频段仍要登记确认、界面要收到纠正事件；
    已有终译直接复用，不得再入队翻译。
    """
    import echobridge.bench as bench

    notes: list[str] = []
    monkeypatch.setattr(bench, "note", lambda kind, **kw: notes.append(kind))

    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()

    got = eng._publish_final_one(
        _seg(101), "阀门保持开启。", 1.0, 1.0, False, False, 101
    )
    assert got is not None
    row_id = got[0]
    _drain_mt(eng)
    submits = notes.count("mt_submit")
    assert panel._dst_raw[row_id][0] == "T:阀门保持开启。"

    # 段 102 的 partial 把这一行预览改错（多出条件）
    rid, rtext = eng._rows.preview(102, "阀门保持开启。仅当警报解除")
    assert rid == row_id
    eng._emit(Event("partial", rid, rtext, meta={"seg": 102}))
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[row_id][0] == "阀门保持开启。仅当警报解除", name

    # 段 102 真定稿恢复为上一段已确认的正文：同文，但必须受理并纠正
    got = eng._publish_final_one(
        _seg(102), "阀门保持开启。", 2.0, 2.0, False, False, 102
    )
    assert got is not None, "与已确认正文同文的真定稿也必须读作一次落句"
    assert got[0] == row_id
    assert 102 in eng._seg_confirmed, "音频段确认必须独立登记"

    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[row_id] == ("阀门保持开启。", False), (
            f"{name}: 本段的错误预览必须纠正"
        )
        assert view._dst_raw[row_id][0] == "T:阀门保持开启。", (
            f"{name}: 应复用已有终译"
        )
    assert notes.count("mt_submit") == submits, "同文真定稿不得重复入队翻译"

    # 这一段的迟到占位（带错误条件）不得再改拼行/界面
    assert eng._publish_final_one(
        _seg(102), "阀门保持开启。仅当警报解除", 3.0, 3.0, True, False, 102
    ) is None
    eng._seal(row_id)
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[row_id][0] == "阀门保持开启。", name
        assert view._dst_raw[row_id][0] == "T:阀门保持开启。", name
    panel.close()
    ov.close()


def test_same_text_final_in_phrase_mode_repairs_preview(qapp) -> None:
    """按标点切行的中文路径：整句已交付时也要纠回预览、登记确认。"""
    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()

    first = eng._publish_final(_seg(111), "阀门保持开启", 1.0, 1.0)
    assert first is not None
    row_id, _, closed = first
    assert closed is False, "这一行没收口，下一段才会拼进同一行"
    _drain_mt(eng)

    rid, rtext = eng._rows.preview(112, "阀门保持开启，仅当警报解除")
    assert rid == row_id
    eng._emit(Event("partial", rid, rtext, meta={"seg": 112}))

    # 同一句整版又下发一次：`_diff_text` 剥成空增量，走 repair 分支
    again = eng._publish_final(_seg(112), "阀门保持开启", 2.0, 2.0)
    assert again is not None, "同文真定稿不得在增量去重处被吞掉"
    assert again[0] == row_id
    assert 112 in eng._seg_confirmed

    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[row_id] == ("阀门保持开启", False), name
        assert view._dst_raw[row_id][0] == "T:阀门保持开启", name
    panel.close()
    ov.close()


# ---------- 错误预览已转占位：空增量纠正必须用已确认正文
def test_phrase_repair_uses_confirmed_body_not_placeholder(qapp) -> None:
    """中文空增量分支：占位已把错误条件写进原文，纠正要取已确认正文。

    A 的反例：段 102 先占位为「阀门保持开启，仅当警报解除」，真定稿只回
    「阀门保持开启」。`_diff_text` 剥成空增量后，旧实现从 `line.source`
    （占位正文）取回，按真定稿发布并送翻，两个界面都保留了错误条件。
    """
    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()

    first = eng._publish_final(_seg(131), "阀门保持开启", 1.0, 1.0)
    assert first is not None
    row_id, _, closed = first
    assert closed is False
    _drain_mt(eng)

    # 段 132 占位：错误条件进原文，界面转灰
    ph = eng._publish_final(
        _seg(132), "阀门保持开启，仅当警报解除", 2.0, 2.0, placeholder=True
    )
    assert ph is not None
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[row_id] == ("阀门保持开启，仅当警报解除", True), name

    # 段 132 真定稿只回已确认正文：空增量 → 纠正
    fin = eng._publish_final(_seg(132), "阀门保持开启", 3.0, 3.0)
    assert fin is not None
    assert fin[0] == row_id
    _drain_mt(eng)

    line = eng._book.get(row_id)
    assert line.source == "阀门保持开启"
    assert line.placeholder is False
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[row_id] == ("阀门保持开启", False), (
            f"{name}: 错误条件不得被转成真定稿"
        )
        assert view._dst_raw[row_id][0] == "T:阀门保持开启", name
    panel.close()
    ov.close()


# ---------- rev 与 vid 必须同序（并发交付）
def test_concurrent_final_rev_and_vid_follow_commit_order(qapp) -> None:
    """旧正文先提交、新正文后提交：rev 与 vid 必须同序，界面才配得对。

    A 的反例：`vid` 在锁外算，旧正文被调度拖后拿到 `vid2`、新正文拿到
    `vid1`；界面按 `vid` 拒掉新版原文，却收下新版译文（src_rev 更新）。
    """
    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()
    seg = _seg(20)

    real_vid = eng._src_vid_for
    entered = threading.Event()
    release = threading.Event()

    def slow_vid(row_id, text):
        if text == "阀门保持开启" and not entered.is_set():
            entered.set()
            assert release.wait(5), "旧正文的 vid 分配没有被放行"
        return real_vid(row_id, text)

    eng._src_vid_for = slow_vid
    events: list[Event] = []
    eng._on_event = events.append
    out: dict = {}

    def old_final() -> None:
        out["old"] = eng._publish_final_one(
            seg, "阀门保持开启", 1.0, 1.0, False, True, 20, independent=True
        )

    t = threading.Thread(target=old_final)
    t.start()
    assert entered.wait(5), "旧正文没有走到 vid 分配"

    done = threading.Event()

    def new_final() -> None:
        out["new"] = eng._publish_final_one(
            seg, "仅当警报解除，阀门保持开启。", 2.0, 2.0, False, True, 20,
            independent=True,
        )
        done.set()

    tf = threading.Thread(target=new_final)
    tf.start()
    assert not done.wait(0.5), "vid 必须与 rev 在同一临界区里按提交顺序分配"

    release.set()
    t.join(5)
    tf.join(5)
    eng._src_vid_for = real_vid
    assert not t.is_alive() and not tf.is_alive()

    finals = [e for e in events if e.kind == "final"]
    assert len(finals) == 2, [(e.meta.get("rev"), e.meta.get("vid")) for e in finals]
    old_ev, new_ev = finals
    assert old_ev.text == "阀门保持开启" and new_ev.text.startswith("仅当警报解除")
    assert old_ev.meta["rev"] < new_ev.meta["rev"]
    assert old_ev.meta["vid"] < new_ev.meta["vid"], (
        f"旧正文不得拿到更大的 vid：{old_ev.meta} vs {new_ev.meta}"
    )

    _drain_mt(eng)
    for ev in events:
        panel.apply_event(ev)
        ov.apply_event(ev)
    eng._seal(20)

    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[20] == ("仅当警报解除，阀门保持开启。", False), name
        assert view._dst_raw[20][0] == "T:仅当警报解除，阀门保持开启。", name
    panel.close()
    ov.close()


# ---------- 下一段同文占位不得吞掉真定稿事件
def test_same_text_placeholder_does_not_swallow_final(qapp, monkeypatch) -> None:
    """段 142 的占位与已确认正文同文：不发事件、不登记，真定稿仍要送达确认。

    A 的反例：同文占位把 `src_seg` 记成 142，随后的真定稿被当成"同段重复"
    静默丢掉；引擎里已确认，两个界面却一直停在占位态。
    """
    import echobridge.bench as bench

    notes: list[str] = []
    monkeypatch.setattr(bench, "note", lambda kind, **kw: notes.append(kind))

    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()

    first = eng._publish_final_one(
        _seg(141), "阀门保持开启", 1.0, 1.0, False, False, 141
    )
    assert first is not None
    row_id = first[0]
    _drain_mt(eng)
    submits = notes.count("mt_submit")

    # 同文占位：不发事件、不改界面、不登记这一段的去重标记
    held: list[Event] = []
    real_emit = eng._emit
    eng._emit = held.append
    ph = eng._publish_final_one(
        _seg(142), "阀门保持开启", 2.0, 2.0, True, False, 142
    )
    eng._emit = real_emit
    assert ph is None, "同文占位不得作为一条新事件下发"
    assert not held, [(e.kind, e.meta) for e in held]
    assert 142 not in eng._seg_confirmed

    # 真定稿同文：必须送达确认，且复用已有终译
    fin = eng._publish_final_one(
        _seg(142), "阀门保持开启", 3.0, 3.0, False, False, 142
    )
    assert fin is not None, "下一段的同文真定稿不得被占位登记吞掉"
    assert fin[0] == row_id
    assert 142 in eng._seg_confirmed

    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[row_id] == ("阀门保持开启", False), (
            f"{name}: 不得停在占位态"
        )
        assert view._dst_raw[row_id][0] == "T:阀门保持开启", name
    assert notes.count("mt_submit") == submits, "同文真定稿应复用已有终译"
    panel.close()
    ov.close()


# ---------- 上一行收口 → 错误占位另起一行 → 空增量真定稿
def test_empty_increment_retracts_phantom_row_on_both_views(qapp) -> None:
    """错误占位另起的空行，在空增量真定稿后必须整行撤掉。

    A 的反例：第一段确认「阀门保持开启。」并收口；第二段预览多出
    「仅当警报解除」，另起一行占位；真定稿只重复第一句，新行没有
    `confirmed_source`——旧实现登记确认就返回，封口后两个界面仍显示
    真定稿里没有的条件。
    """
    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()

    # 第一段：确认并收口
    first = eng._publish_final(_seg(201), "阀门保持开启。", 1.0, 1.0)
    assert first == (201, "阀门保持开启。", True)
    row1 = first[0]
    _drain_mt(eng)
    assert panel._dst_raw[row1][0] == "T:阀门保持开启。"

    # 第二段：错误预览另起一行占位
    ph = eng._publish_final(_seg(202), "仅当警报解除", 2.0, 2.0, placeholder=True)
    assert ph is not None
    row2 = ph[0]
    assert row2 != row1
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[row2] == ("仅当警报解除", True), name

    # 真定稿只重复第一句：空增量 → 撤掉这一行
    fin = eng._publish_final(_seg(202), "阀门保持开启。", 3.0, 3.0)
    assert fin is None, "没有已确认正文可纠的新行不得按定稿发布"
    assert eng._rows.row_of(202) is None, "拼行状态必须清掉这一行"
    assert eng._rows.current is not None and eng._rows.current.id == row1
    assert 202 in eng._seg_confirmed

    eng._seal(202)
    eng._seal(row1)
    for name, view in (("panel", panel), ("overlay", ov)):
        assert row2 not in view._src_raw, f"{name}: 错误新行必须撤掉"
        assert row2 not in view._dst_raw, name
        assert not view._blocks.get(row2), f"{name}: 该行的块也要删除"
        assert all(item.seg_id != row2 for item in view._flat), name
        # 上一行的真定稿与终译原样保留
        assert view._src_raw[row1] == ("阀门保持开启。", False), name
        assert view._dst_raw[row1][0] == "T:阀门保持开启。", name

    # 撤掉之后，这一段的迟到占位不得把行画回来
    assert eng._publish_final_one(
        _seg(202), "仅当警报解除", 4.0, 4.0, True, False, 202
    ) is None
    for name, view in (("panel", panel), ("overlay", ov)):
        assert row2 not in view._src_raw, name
    panel.close()
    ov.close()


def test_empty_increment_retracts_preview_only_row(qapp) -> None:
    """只有 partial 预览、连占位正文都没有的新行：同样整行撤掉。"""
    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()

    first = eng._publish_final(_seg(301), "阀门保持开启。", 1.0, 1.0)
    assert first is not None
    row1 = first[0]
    _drain_mt(eng)

    rid, rtext = eng._rows.preview(302, "仅当警报解除")
    assert rid != row1
    eng._emit(Event("partial", rid, rtext, meta={"seg": 302}))
    assert panel._src_raw[rid] == ("仅当警报解除", False)
    assert eng._book.find(rid) is None, "只有预览，书稿里还没有这一行"

    fin = eng._publish_final(_seg(302), "阀门保持开启。", 3.0, 3.0)
    assert fin is None
    assert eng._rows.row_of(302) is None
    assert eng._rows.current is not None and eng._rows.current.id == row1

    eng._seal(302)
    for name, view in (("panel", panel), ("overlay", ov)):
        assert rid not in view._src_raw, f"{name}: 只有预览的新行也要撤掉"
        assert not view._blocks.get(rid), name
        assert view._src_raw[row1] == ("阀门保持开启。", False), name
        assert view._dst_raw[row1][0] == "T:阀门保持开启。", name
    panel.close()
    ov.close()


# ---------- 下一行已出现：撤历史错行，当前行不动
class _StubAsr:
    """只够 `_begin` 用的识别器替身：起段要 `set_segment`/`reset`。"""

    provides_translation = False

    def set_segment(self, _seg_id: int) -> None:
        pass

    def reset(self) -> None:
        pass


def _begin(eng) -> int:
    """走正常起段入口，返回新音频段号。"""
    eng._begin(0.0, 0.0)
    return eng._seg.id


def _asr_final(eng, seg, text: str, end_t: float = 1.0, now: float = 1.0) -> None:
    """走异步定稿入口（`_on_asr_final`），不直接调 `_publish_final_one`。"""
    eng._awaiting[seg.id] = (seg, end_t, now)
    eng._on_asr_final(seg.id, text, "")


def test_retract_historical_phantom_keeps_active_row(qapp) -> None:
    """第三行已经出现时，第二段的空增量真定稿仍要撤掉第二条错行。

    A 的反例：撤行只认当前活跃行。第三行先出现后，第二段的错误占位行
    永远撤不掉；封口后两个界面都留着真定稿里没有的条件。
    """
    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()

    # 第一段：确认并出终译（收口）
    first = eng._publish_final(_seg(201), "阀门保持开启。", 1.0, 1.0)
    assert first == (201, "阀门保持开启。", True)
    row1 = first[0]
    _drain_mt(eng)

    # 第二段：错误占位另起一行
    ph = eng._publish_final(_seg(202), "仅当警报解除。", 2.0, 2.0, placeholder=True)
    assert ph is not None
    row2 = ph[0]
    assert row2 != row1
    assert panel._src_raw[row2] == ("仅当警报解除。", True)

    # 第三段：先出现（预览），成为当前活跃行
    rid3, text3 = eng._rows.preview(203, "请立即撤离现场。")
    assert rid3 not in (row1, row2)
    eng._emit(Event("partial", rid3, text3, meta={"seg": 203}))
    assert eng._rows.current.id == rid3

    # 第二段此刻才返回空增量真定稿：只撤第二行，第三行保持活跃
    _asr_final(eng, _seg(202), "阀门保持开启。", 2.0, 2.0)
    assert eng._rows.row_of(202) is None, "历史错行必须撤掉"
    assert eng._rows.row_of(203) == rid3, "当前活跃行必须保留"
    assert eng._rows.current.id == rid3

    for name, view in (("panel", panel), ("overlay", ov)):
        assert row2 not in view._src_raw, f"{name}: 只撤第二条错行"
        assert view._src_raw[row1] == ("阀门保持开启。", False), name
        assert view._dst_raw[row1][0] == "T:阀门保持开启。", name
        assert view._src_raw[rid3][0] == "请立即撤离现场。", name

    # 同一条确认重复到达：不得再发一次 retract
    held: list[Event] = []
    real_emit = eng._emit
    eng._emit = held.append
    _asr_final(eng, _seg(202), "阀门保持开启。", 2.5, 2.5)
    eng._emit = real_emit
    assert not [e for e in held if e.kind == "retract"], "重复确认只能发一次 retract"

    # 第三段的真定稿与终译照常走
    _asr_final(eng, _seg(203), "请立即撤离现场。", 3.0, 3.0)
    _drain_mt(eng)
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[rid3] == ("请立即撤离现场。", False), name
        assert view._dst_raw[rid3][0] == "T:请立即撤离现场。", name

    # 封口后再送第二段的迟到占位：错行不得复活
    eng._seal(201)
    eng._seal(202)
    eng._seal(203)
    assert eng._publish_final_one(
        _seg(202), "仅当警报解除。", 4.0, 4.0, True, False, 202
    ) is None
    for name, view in (("panel", panel), ("overlay", ov)):
        assert row2 not in view._src_raw, name
    panel.close()
    ov.close()


def test_retract_keeps_row_with_other_segment_content(qapp) -> None:
    """同一行还接过别的音频段内容：不整行撤（对照）。"""
    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()

    first = eng._publish_final(_seg(211), "阀门保持开启。", 1.0, 1.0)
    row1 = first[0]
    _drain_mt(eng)

    ph = eng._publish_final(_seg(212), "仅当警报解除", 2.0, 2.0, placeholder=True)
    row2 = ph[0]
    # 段 213 的预览续写进同一行：这一行不再"只由 212 产生"
    rid, text = eng._rows.preview(213, "仅当警报解除，请立即撤离")
    assert rid == row2
    eng._emit(Event("partial", rid, text, meta={"seg": 213}))

    _asr_final(eng, _seg(212), "阀门保持开启。", 2.0, 2.0)
    assert eng._rows.row_of(212) == row2, "含别段内容的行必须保留"
    assert row2 in panel._src_raw
    assert row1 in panel._src_raw
    panel.close()
    ov.close()


def test_retract_keeps_row_with_confirmed_source(qapp) -> None:
    """含已确认正文的行：空增量确认只纠正，不撤行（对照）。"""
    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()

    first = eng._publish_final(_seg(221), "阀门保持开启。", 1.0, 1.0)
    assert first is not None
    row = first[0]
    _drain_mt(eng)
    assert panel._dst_raw[row][0] == "T:阀门保持开启。"

    _asr_final(eng, _seg(221), "阀门保持开启。", 2.0, 2.0)
    assert eng._rows.row_of(221) == row, "含已确认正文的行必须保留"
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[row] == ("阀门保持开启。", False), name
        assert view._dst_raw[row][0] == "T:阀门保持开启。", name
    panel.close()
    ov.close()


# ---------- 第三段已定稿/出终译后，第二段才回空增量真定稿
def _late_final_setup(qapp, base: int):
    """R1 定稿、R2 单独占位、R3 定稿并出终译。返回 (eng, panel, ov, row1, row2, row3)。"""
    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()

    first = eng._publish_final(_seg(base), "阀门保持开启。", 1.0, 1.0)
    assert first is not None
    row1 = first[0]
    _drain_mt(eng)

    ph = eng._publish_final(_seg(base + 1), "仅当警报解除。", 2.0, 2.0, placeholder=True)
    assert ph is not None
    row2 = ph[0]

    _asr_final(eng, _seg(base + 2), "请立即撤离现场。", 3.0, 3.0)
    _drain_mt(eng)
    row3 = eng._rows.row_of(base + 2)
    assert row3 is not None
    assert panel._dst_raw[row3][0] == "T:请立即撤离现场。"
    return eng, panel, ov, row1, row2, row3


def test_late_final_after_next_segment_confirmed_still_retracts(qapp, monkeypatch) -> None:
    """第三段已定稿后，第二段的迟到真定稿仍按**本段前缀**判空增量并撤行。"""
    import echobridge.bench as bench

    notes: list[tuple] = []
    monkeypatch.setattr(
        bench, "note", lambda kind, **kw: notes.append((kind, kw.get("row")))
    )
    eng, panel, ov, row1, row2, row3 = _late_final_setup(qapp, 401)

    delivered_before = eng._delivered
    assert delivered_before.endswith("请立即撤离现场。"), "第三段的已交付前缀"
    assert "阀门保持开启" in delivered_before, "累计链要覆盖第一段"
    assert not [n for n in notes if n[0] == "mt_submit" and n[1] == row2]

    held: list[Event] = []
    real_emit = eng._emit
    eng._emit = held.append
    _asr_final(eng, _seg(402), "阀门保持开启。", 4.0, 4.0)
    _asr_final(eng, _seg(402), "阀门保持开启。", 4.5, 4.5)   # 同一确认重复送达
    eng._emit = real_emit
    for ev in held:
        panel.apply_event(ev)
        ov.apply_event(ev)

    retracts = [e for e in held if e.kind == "retract"]
    assert len(retracts) == 1 and retracts[0].seg_id == row2, (
        f"只撤第二行、且只发一次 retract：{[(e.kind, e.seg_id) for e in held]}"
    )
    assert eng._rows.row_of(402) is None
    assert eng._rows.current is not None and eng._rows.current.id == row3
    assert eng._delivered == delivered_before, "短回包不得改掉第三段的已交付前缀"
    assert not [n for n in notes if n[0] == "mt_submit" and n[1] == row2], (
        "被撤行不得新增 mt_submit"
    )

    for name, view in (("panel", panel), ("overlay", ov)):
        assert row2 not in view._src_raw, f"{name}: 只撤第二行"
        assert view._src_raw[row1] == ("阀门保持开启。", False), name
        assert view._dst_raw[row1][0] == "T:阀门保持开启。", name
        assert view._src_raw[row3] == ("请立即撤离现场。", False), name
        assert view._dst_raw[row3][0] == "T:请立即撤离现场。", name
        assert sum(1 for txt, _ph in view._src_raw.values() if "阀门保持开启" in txt) == 1, (
            f"{name}: 首句只能显示一次"
        )
    panel.close()
    ov.close()


def test_late_final_with_new_tail_is_delivered_once(qapp, monkeypatch) -> None:
    """对照：第二段确有可归属的新尾句时，仍按现有规则交付一次。"""
    import echobridge.bench as bench

    notes: list[tuple] = []
    monkeypatch.setattr(
        bench, "note", lambda kind, **kw: notes.append((kind, kw.get("row")))
    )
    eng, panel, ov, row1, row2, row3 = _late_final_setup(qapp, 411)

    _asr_final(eng, _seg(412), "阀门保持开启。请注意脚下。", 4.0, 4.0)
    _drain_mt(eng)

    assert eng._rows.row_of(412) is not None, "有新尾句的行不撤"
    tail_rows = [
        rid for rid, (txt, _ph) in panel._src_raw.items() if "请注意脚下" in txt
    ]
    assert len(tail_rows) == 1, f"新尾句只能交付一次：{panel._src_raw}"
    tail_row = tail_rows[0]
    assert panel._dst_raw[tail_row][0] == "T:请注意脚下。"
    assert [n for n in notes if n[0] == "mt_submit" and n[1] == tail_row], (
        "新尾句要照常翻译"
    )
    # 第一行与第三行不受影响
    assert panel._src_raw[row1] == ("阀门保持开启。", False)
    assert panel._src_raw[row3] == ("请立即撤离现场。", False)
    panel.close()
    ov.close()


def test_retract_restores_cut_prefix_for_next_accumulated_text(qapp) -> None:
    """撤掉当前错行时恢复换行前的 `_cut`，下一段累积全文只显示新句子。"""
    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()

    first = eng._publish_final(_seg(301), "阀门保持开启。", 1.0, 1.0)
    assert first is not None
    row1 = first[0]
    _drain_mt(eng)
    saved_cut = eng._rows._cut
    assert saved_cut == "阀门保持开启。"

    # 足够长的错误占位：另起一行并触发硬收口，`_cut` 被改成长占位正文
    long_text = "仅当警报解除。" + "补充条件" * 210
    ph = eng._publish_final(_seg(302), long_text, 2.0, 2.0, placeholder=True)
    assert ph is not None
    row2 = ph[0]
    assert row2 != row1
    assert eng._rows._cut == long_text, "硬收口会改写 `_cut`"
    assert eng._rows._find_row(row2).prev_cut == saved_cut  # 撤行前保存的前缀

    _asr_final(eng, _seg(302), "阀门保持开启。", 2.0, 2.0)
    assert eng._rows.row_of(302) is None
    assert eng._rows._cut == saved_cut, "撤行必须恢复换行前保存的切分前缀"
    assert eng._rows.current.id == row1

    # 下一段是累积全文：新行只能显示增量，不能重抄上一行
    got = eng._publish_final_one(
        _seg(303), "阀门保持开启。请立即撤离现场。", 3.0, 3.0, False, True, 303
    )
    assert got is not None
    row3 = got[0]
    assert row3 != row1
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[row3][0] == "请立即撤离现场。", name
        assert view._src_raw[row1] == ("阀门保持开启。", False), name
    panel.close()
    ov.close()


# ---------- 前缀链路：前一段在本段开口后才确认 / 空闲旧段补尾句
def _wire_with_begin(qapp, base: int = 400):
    """带起段入口的引擎：`_begin` 需要识别器替身。"""
    eng, panel, ov = _wire(qapp)
    eng._mt = _EchoMT()
    eng._asr = _StubAsr()
    eng._seg_id = base
    return eng, panel, ov


def test_next_segment_increment_uses_late_prior_final(qapp, monkeypatch) -> None:
    """段 1 在段 2 开口后才确认：段 2 的累计全文只发布新增的那句。"""
    import echobridge.bench as bench

    notes: list[tuple] = []
    monkeypatch.setattr(
        bench, "note", lambda kind, **kw: notes.append((kind, kw.get("row")))
    )
    eng, panel, ov = _wire_with_begin(qapp)

    s1 = _begin(eng)
    ph = eng._publish_final(_seg(s1), "阀门保持开启。", 1.0, 1.0, placeholder=True)
    assert ph is not None
    # 段 2 先开口：此时段 1 还没确认，不能把空前缀拍死
    s2 = _begin(eng)
    assert eng._delivered == ""

    # 段 1 现在才确认（迟到真定稿）并出终译
    _asr_final(eng, _seg(s1), "阀门保持开启。", 2.0, 2.0)
    _drain_mt(eng)
    assert eng._delivered_seg == s1
    assert eng._delivered.endswith("阀门保持开启。")

    # 段 2 返回累计全文：只能发布并翻译「请立即撤离现场。」
    held: list[Event] = []
    real_emit = eng._emit
    eng._emit = held.append
    _asr_final(eng, _seg(s2), "阀门保持开启。请立即撤离现场。", 3.0, 3.0)
    eng._emit = real_emit
    # 先把 final 送回界面，再跑翻译（否则译文事件到得比原文早，会被界面丢掉）
    for ev in held:
        panel.apply_event(ev)
        ov.apply_event(ev)
    _drain_mt(eng)

    finals = [e for e in held if e.kind == "final"]
    assert [e.text for e in finals] == ["请立即撤离现场。"], (
        f"段 2 只发布增量：{[(e.kind, e.seg_id, e.text) for e in held]}"
    )
    submits = [n for n in notes if n[0] == "mt_submit" and n[1] == s2]
    assert len(submits) == 1, f"段 2 只提交一次翻译：{submits}"

    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[s1] == ("阀门保持开启。", False), name
        assert view._src_raw[s2] == ("请立即撤离现场。", False), name
        assert view._dst_raw[s2][0] == "T:请立即撤离现场。", name
        assert sum(1 for txt, _ph in view._src_raw.values() if "阀门保持开启" in txt) == 1, (
            f"{name}: 首句只能出现一次"
        )
    panel.close()
    ov.close()


def test_idle_old_tail_does_not_regress_global_prefix(qapp) -> None:
    """段 3 定稿后空闲：段 2 补尾句照常交付，但全局前缀不退回旧段。"""
    eng, panel, ov = _wire_with_begin(qapp)

    s1 = _begin(eng)
    _asr_final(eng, _seg(s1), "阀门保持开启。", 1.0, 1.0)
    _drain_mt(eng)

    s2 = _begin(eng)
    ph = eng._publish_final(_seg(s2), "仅当警报解除。", 2.0, 2.0, placeholder=True)
    assert ph is not None

    s3 = _begin(eng)
    _asr_final(eng, _seg(s3), "请立即撤离现场。", 3.0, 3.0)
    _drain_mt(eng)

    saved = eng._delivered
    assert saved.endswith("请立即撤离现场。")
    assert eng._delivered_seg == s3

    # 进入空闲：迟到的段 2 补回新尾句
    eng._seg = None
    _asr_final(eng, _seg(s2), "请注意脚下。", 4.0, 4.0)
    _drain_mt(eng)

    assert eng._delivered == saved, "旧段尾句不得回退全局前缀"
    assert eng._delivered_seg == s3
    tail_rows = [
        rid for rid, (txt, _ph) in panel._src_raw.items() if "请注意脚下" in txt
    ]
    assert len(tail_rows) == 1, "旧尾句只交付一次"
    tail_row = tail_rows[0]
    assert panel._dst_raw[tail_row][0] == "T:请注意脚下。", "旧尾句照常翻译"

    # 段 4 返回累计全文：首句和段 3 的正文都不能重发
    s4 = _begin(eng)
    _asr_final(eng, _seg(s4), "阀门保持开启。请立即撤离现场。在集合点等候。", 5.0, 5.0)
    _drain_mt(eng)

    assert panel._src_raw[s4] == ("在集合点等候。", False)
    assert panel._dst_raw[s4][0] == "T:在集合点等候。"
    for name, view in (("panel", panel), ("overlay", ov)):
        assert sum(1 for txt, _ph in view._src_raw.values() if "阀门保持开启" in txt) == 1, (
            f"{name}: 首句不得重发"
        )
        assert sum(1 for txt, _ph in view._src_raw.values() if "请立即撤离现场" in txt) == 1, (
            f"{name}: 段 3 正文不得重发"
        )
    panel.close()
    ov.close()


# ---------- 前缀回退与连接隔离：首段迟到 / 降级后仍用旧连接前缀
class _RecordingMT(_EchoMT):
    """记录每条真正提交去翻译的原文（`mt_submit` 的文本侧证据）。"""

    def __init__(self) -> None:
        self.seen: list[str] = []

    def translate(self, text, context=None, *, terms=None):
        self.seen.append(text)
        return "T:" + text


def _drain_all(eng) -> None:
    """排空**所有**入站任务再跑翻译线程。

    一次 final 按标点切成两三句时，inbox 里会有多条；只转交一条就等
    `_mt_loop` 退出会一直卡住（`_drain_mt` 只够单条的场景）。
    """
    while eng._feeder_step():
        pass
    eng._stop.set()
    eng._mt_exit_ok.set()
    eng._mt_loop()
    eng._stop.clear()
    eng._mt_exit_ok.clear()


def test_late_first_final_does_not_borrow_later_prefix(qapp, monkeypatch) -> None:
    """首段迟到：没有已确认的前序段时取**空前缀**，三句都要交付。

    A 的反例：段 1 尚未确认，段 2 先交付两句；段 1 的真定稿以这两句开头、
    共三句。旧实现退回全局水位（段 2 的正文），首句和第二句被当"已交付"
    剥掉，段 1 只发布并翻译了最后一句。
    """
    import echobridge.bench as bench

    notes: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        bench, "note", lambda kind, **kw: notes.append((kind, kw))
    )
    eng, panel, ov = _wire_with_begin(qapp)
    mt = _RecordingMT()
    eng._mt = mt

    s1 = _begin(eng)
    assert eng._publish_final(
        _seg(s1), "阀门保持开启。", 1.0, 1.0, placeholder=True
    ) is not None
    s2 = _begin(eng)
    _asr_final(eng, _seg(s2), "阀门保持开启。请立即撤离现场。", 2.0, 2.0)
    _drain_all(eng)
    assert eng._delivered_seg == s2
    assert eng._seg_prefix[(eng._link_no, s2)] == "阀门保持开启。请立即撤离现场。"

    # 段 1 现在才确认：本段没交付过，也没有更小的已交付段 → 空前缀
    assert eng._seg_prefix_for(s1) == "", "首段不得借用后段前缀"

    held: list[Event] = []
    real_emit = eng._emit
    eng._emit = held.append
    _asr_final(eng, _seg(s1), "阀门保持开启。请立即撤离现场。在集合点等候。", 3.0, 3.0)
    eng._emit = real_emit
    for ev in held:
        panel.apply_event(ev)
        ov.apply_event(ev)
    _drain_all(eng)

    finals = [e.text for e in held if e.kind == "final"]
    assert finals == [
        "阀门保持开启。", "请立即撤离现场。", "在集合点等候。"
    ], f"首段三句都必须交付：{finals}"

    # 段 2 的已交付结果保留：全局水位不被更早的段拉回
    assert eng._delivered_seg == s2
    assert eng._delivered == "阀门保持开启。请立即撤离现场。"

    # 三句都能在界面上找到译文（首句/第二句可能复用段 2 已出的终译）
    submits = [(kw.get("row"), kw.get("rev")) for kind, kw in notes if kind == "mt_submit"]
    for want in ("阀门保持开启。", "请立即撤离现场。", "在集合点等候。"):
        rows = [
            rid for rid, (txt, ph) in panel._src_raw.items() if txt == want and not ph
        ]
        assert rows, f"主面板缺这句：{want}"
        assert all(panel._dst_raw.get(r, ("",))[0] == "T:" + want for r in rows), (
            f"主面板缺译文：{want}"
        )
        assert any(txt == want for txt in mt.seen), f"这句没有进入翻译：{want}（{submits}）"
    panel.close()
    ov.close()


def _real_seg(seg_id: int):
    """真实 `_Segment`：受控剥离档位要读 `aliyun_delivered` 字段。"""
    from echobridge.engine import _Segment

    return _Segment(seg_id, 0.0, 1.0)


def _wire_aliyun(qapp, strip: bool, monkeypatch):
    """阿里连接（离线回包）+ 双界面；`_bind_asr_final` 用真实绑定入口。"""
    from echobridge import dedupe
    from echobridge.asr.aliyun_nls import AliyunNlsAsr

    monkeypatch.setattr(dedupe, "STRIP", strip)
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "aliyun"
    cfg.azure.language = "zh"
    cfg.aliyun.app_key = cfg.aliyun.token = "offline-test"
    panel = ControlPanel(cfg)
    ov = _overlay(qapp)
    eng = Engine(cfg, lambda ev: (panel.apply_event(ev), ov.apply_event(ev)))
    eng._translate = True
    eng._book = LineBook()
    mt = _RecordingMT()
    eng._mt = mt
    asr = AliyunNlsAsr(cfg.asr, cfg.aliyun)
    asr._ws = object()
    asr.warmup = lambda: None
    eng._asr = asr
    eng._seg_id = 600
    eng._bind_asr_final()
    assert eng._dedupe_strip is strip, "受控剥离档位必须按用例生效"
    return eng, panel, ov, asr, mt


@pytest.mark.parametrize("strip", [False, True])
def test_fallback_prefix_is_scoped_to_recognition_link(qapp, monkeypatch, strip) -> None:
    """降级换连接后，新连接从自己的首段开始累计；旧回调只写旧连接的账。

    A 的反例：阿里已交付「阀门保持开启。」，降级到本机后 `_delivered` 清空，
    但 `_seg_prefix` 还留着阿里的账；本机首段合法复说的同一句被剥掉。
    """
    eng, panel, ov, asr, mt = _wire_aliyun(qapp, strip, monkeypatch)

    s1 = _begin(eng)
    eng._awaiting[s1] = (_real_seg(s1), 1.0, 1.0)
    asr._sink(s1, "阀门保持开启。", "")
    _drain_all(eng)
    assert eng._delivered == "阀门保持开启。"
    old_link = eng._link_no

    from echobridge import engine as engine_mod

    class _Local:
        name = "rumble2_flash"
        provides_translation = False

        def set_segment(self, _sid: int) -> None:
            pass

        def reset(self) -> None:
            pass

        def warmup(self) -> None:
            pass

    local = _Local()
    monkeypatch.setattr(engine_mod, "build_asr", lambda *a, **kw: local)
    eng.running = True
    eng._fallback_asr()
    assert eng.provider_name() == "rumble2_flash"
    assert eng._link_no == old_link + 1, "降级安装必须换连接号"
    assert eng._delivered == "", "降级后全局水位清空"

    s2 = _begin(eng)
    assert eng._seg_prefix_for(s2) == "", "新连接首段不得继承旧连接前缀"

    held: list[Event] = []
    real_emit = eng._emit
    eng._emit = held.append
    _asr_final(eng, _real_seg(s2), "阀门保持开启。请立即撤离现场。", 2.0, 2.0)
    eng._emit = real_emit
    for ev in held:
        panel.apply_event(ev)
        ov.apply_event(ev)
    _drain_all(eng)

    finals = [e.text for e in held if e.kind == "final"]
    assert finals == ["阀门保持开启。", "请立即撤离现场。"], (
        f"新连接首段两句都要交付：{finals}"
    )
    assert "请立即撤离现场。" in mt.seen, f"第二句必须进翻译：{mt.seen}"

    # 旧连接的迟到回调：走它自己绑定的 sink（连接号仍是旧连接）
    late = 900
    eng._awaiting[late] = (_real_seg(late), 2.0, 2.0)
    asr._sink(late, "尚未确定其他预算。", "")
    _drain_all(eng)
    assert eng._delivered == "阀门保持开启。请立即撤离现场。", "旧连接回调不得改新连接水位"
    assert (old_link, late) in eng._seg_prefix, "旧回调只能写旧连接的账"
    assert (eng._link_no, late) not in eng._seg_prefix

    # 本机下一段仍只用本机已交付的前缀
    s3 = _begin(eng)
    assert eng._seg_prefix_for(s3) == "阀门保持开启。请立即撤离现场。"
    held3: list[Event] = []
    eng._emit = held3.append
    _asr_final(eng, _real_seg(s3), "阀门保持开启。请立即撤离现场。在集合点等候。", 3.0, 3.0)
    eng._emit = real_emit
    for ev in held3:
        panel.apply_event(ev)
        ov.apply_event(ev)
    _drain_all(eng)
    assert [e.text for e in held3 if e.kind == "final"] == ["在集合点等候。"]
    panel.close()
    ov.close()


# ---------- 降级边界：新连接首段独立成行 / 旧识别器自带译文
class _SyncLocalAsr:
    """同步落句的本机替身：`result()` 返回这一段的全文。"""

    name = "rumble2_flash"
    provides_translation = False

    def __init__(self, text: str = "") -> None:
        self.text = text

    def set_segment(self, _sid: int) -> None:
        pass

    def reset(self) -> None:
        pass

    def warmup(self) -> None:
        pass

    def result(self) -> str:
        return self.text


class _AzureAsr:
    """一体识别替身：自带终译，回调是 `(seg_id, src, dst)`。"""

    name = "azure_speech"
    provides_translation = True

    def __init__(self) -> None:
        self._sink = None

    def bind_final_sink(self, cb) -> None:
        self._sink = cb

    def set_segment(self, _sid: int) -> None:
        pass

    def reset(self) -> None:
        pass

    def warmup(self) -> None:
        pass

    def result(self) -> str:
        return ""

    def close(self) -> None:
        pass


def _notes(monkeypatch) -> list[tuple[str, dict]]:
    import echobridge.bench as bench

    out: list[tuple[str, dict]] = []
    monkeypatch.setattr(bench, "note", lambda kind, **kw: out.append((kind, kw)))
    return out


@pytest.mark.parametrize("with_partial", [False, True])
@pytest.mark.parametrize("strip", [False, True])
def test_new_connection_first_segment_gets_own_row(
    qapp, monkeypatch, strip, with_partial
) -> None:
    """降级后新连接首段说同一句：独立成行、独立翻译，旧行保留。

    A 的反例：前缀已按连接隔离，但拼行仍按"内容相同就并回"把新连接的首句
    并入阿里旧行——沿用旧 `rev`/终译，新连接只为第二句提交翻译，界面上
    两次独立发言合成一次。
    """
    notes = _notes(monkeypatch)
    eng, panel, ov, asr, mt = _wire_aliyun(qapp, strip, monkeypatch)

    s1 = _begin(eng)
    eng._awaiting[s1] = (_real_seg(s1), 1.0, 1.0)
    asr._sink(s1, "阀门保持开启。", "")
    _drain_all(eng)
    old_row = eng._rows.row_of(s1)
    assert old_row == s1

    from echobridge import engine as engine_mod

    local = _SyncLocalAsr("阀门保持开启。请立即撤离现场。")
    monkeypatch.setattr(engine_mod, "build_asr", lambda *a, **kw: local)
    eng.running = True
    eng._fallback_asr()

    s2 = _begin(eng)
    if with_partial:
        rid, rtext = eng._rows.preview(s2, "阀门保持开启。")
        eng._emit(Event("partial", rid, rtext, meta={"seg": s2}))
        assert rid != old_row, "新连接首段的 partial 也不能并回旧行"
    eng._finalize_sync(eng._seg, 2.0, keep_vad=True)
    _drain_all(eng)

    new_row = eng._rows.row_of(s2)
    assert new_row is not None and new_row != old_row, (
        f"新连接首段必须独立成行：old={old_row} new={new_row}"
    )
    second = [r for r, (txt, _ph) in panel._src_raw.items() if txt == "请立即撤离现场。"]
    assert len(second) == 1
    second_row = second[0]

    submits = [
        (kw.get("row"), kw.get("rev")) for kind, kw in notes if kind == "mt_submit"
    ]
    assert (new_row, 1) in submits, f"新连接首句必须提交翻译：{submits}"
    assert (second_row, 1) in submits, f"新连接第二句必须提交翻译：{submits}"
    assert ("阀门保持开启。" in mt.seen) and ("请立即撤离现场。" in mt.seen)

    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[old_row] == ("阀门保持开启。", False), name
        assert view._dst_raw[old_row][0] == "T:阀门保持开启。", name
        assert view._src_raw[new_row] == ("阀门保持开启。", False), name
        assert view._dst_raw[new_row][0] == "T:阀门保持开启。", name
        assert view._dst_raw[second_row][0] == "T:请立即撤离现场。", name
    panel.close()
    ov.close()


def test_old_integrated_callback_uses_its_own_translation(qapp, monkeypatch) -> None:
    """降级后旧一体识别的迟到回调：只发 `by=asr`，不再送外部 MT。

    A 的反例：普通回调绑定时没带原识别器，引擎按当前本机引擎判"没有自带译文"，
    同一行先收 `by=asr`、又被外部 MT 译一遍；旧回调还推进了当前连接的前缀。
    """
    notes = _notes(monkeypatch)
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "azure"
    cfg.azure.language = "zh"
    panel = ControlPanel(cfg)
    ov = _overlay(qapp)
    eng = Engine(cfg, lambda ev: (panel.apply_event(ev), ov.apply_event(ev)))
    eng._translate = True
    eng._book = LineBook()
    mt = _RecordingMT()
    eng._mt = mt
    azure = _AzureAsr()
    eng._asr = azure
    eng._seg_id = 800
    eng._bind_asr_final()

    events: list[Event] = []
    real_on_event = eng._on_event
    eng._on_event = lambda ev: (events.append(ev), real_on_event(ev))

    s1 = _begin(eng)
    eng._awaiting[s1] = (_real_seg(s1), 1.0, 1.0)

    from echobridge import engine as engine_mod

    local = _SyncLocalAsr("阀门保持开启。")
    monkeypatch.setattr(engine_mod, "build_asr", lambda *a, **kw: local)
    eng.running = True
    eng._fallback_asr()
    assert eng._delivered == ""

    # 本机首段确认前，放行 Azure 的旧回调（同时带原文和自带译文）
    azure._sink(s1, "阀门保持开启。", "valve stays open.")
    _drain_all(eng)

    row = eng._rows.row_of(s1)
    assert row is not None
    trans = [e for e in events if e.kind == "translation"]
    assert [(e.seg_id, e.meta.get("by"), e.text) for e in trans] == [
        (row, "asr", "valve stays open.")
    ], f"旧回调只应发一条 by=asr：{[(e.seg_id, e.meta.get('by'), e.text) for e in trans]}"
    assert mt.seen == [], f"旧识别器自带译文，不得再走外部 MT：{mt.seen}"
    assert not [1 for k, _kw in notes if k == "mt_submit"], "不得有 mt_submit"
    # 自带终译按自己的来源记账：不进外部 MT 的 `mt_publish`（否则对账多一条 unknown）
    assert sum(1 for k, _kw in notes if k == "mt_publish") == 0
    assert sum(1 for k, _kw in notes if k == "asr_publish") == 1, "自带终译应单独记账"
    assert eng._delivered == "", "旧回调不得推进当前连接的前缀"

    # 本机首段照常走外部 MT
    s2 = _begin(eng)
    eng._finalize_sync(eng._seg, 2.0, keep_vad=True)
    _drain_all(eng)
    assert mt.seen == ["阀门保持开启。"], f"本机首段应走外部 MT：{mt.seen}"
    assert [(kw.get("row"), kw.get("rev")) for k, kw in notes if k == "mt_submit"] == [
        (s2, 1)
    ]
    assert panel._dst_raw[row][0] == "valve stays open."
    assert panel._dst_raw[s2][0] == "T:阀门保持开启。"
    assert eng._delivered == "阀门保持开启。"
    panel.close()
    ov.close()


def test_late_old_final_updates_its_own_row_not_active(qapp, monkeypatch) -> None:
    """交错：旧连接迟到定稿更新自己的历史行，不抢新连接的活跃行。

    A 的反例：本机活跃行已从「The valve stays open」续到「only if the alarm
    clears」，Azure 旧定稿到达后把 `_row` 切回旧连接；本机定稿随后另起一行，
    只把条件从句送去翻译，两个界面都多出一条「only if ...」。
    """
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "azure"
    cfg.azure.language = "en"
    cfg.mt.source_lang = "en"
    cfg.mt.target_lang = "zh"
    panel = ControlPanel(cfg)
    ov = _overlay(qapp)
    eng = Engine(cfg, lambda ev: (panel.apply_event(ev), ov.apply_event(ev)))
    eng._translate = True
    eng._book = LineBook()
    mt = _RecordingMT()
    eng._mt = mt
    azure = _AzureAsr()
    eng._asr = azure
    eng._seg_id = 700
    eng._bind_asr_final()
    events: list[Event] = []
    real_on_event = eng._on_event
    eng._on_event = lambda ev: (events.append(ev), real_on_event(ev))

    base = "The valve stays open"
    tail = "only if the alarm clears"
    full = "The valve stays open only if the alarm clears"

    # 旧连接：已经有一行部分结果，随后降级
    old_seg = _begin(eng)
    old_row, old_text = eng._rows.preview(old_seg, base)
    eng._emit(Event("partial", old_row, old_text, meta={"seg": old_seg}))
    eng._awaiting[old_seg] = (_real_seg(old_seg), 1.0, 1.0)
    assert old_row == old_seg

    from echobridge import engine as engine_mod

    local = _SyncLocalAsr(base)
    monkeypatch.setattr(engine_mod, "build_asr", lambda *a, **kw: local)
    eng.running = True
    eng._fallback_asr()

    # 新连接第一段确认，第二段预览并入同一行
    local_seg = _begin(eng)
    eng._finalize_sync(eng._seg, 2.0, keep_vad=True)
    _drain_all(eng)
    active = eng._rows.row_of(local_seg)
    assert active is not None and active != old_row

    tail_seg = _begin(eng)
    rid, rtext = eng._rows.preview(tail_seg, tail)
    eng._emit(Event("partial", rid, rtext, meta={"seg": tail_seg}))
    assert rid == active
    assert rtext == full, f"预览必须并入同一行：{rtext!r}"
    assert panel._src_raw[active] == (full, False)

    active_before = eng._rows.current.id
    cut_before = eng._rows._cut

    # Azure 旧定稿 + 自带终译
    azure._sink(old_seg, full, "valve translation")
    _drain_all(eng)

    assert eng._rows.current.id == active_before, "旧回调不得抢走活跃行"
    assert eng._rows._cut == cut_before, "旧回调不得改新连接的切分前缀"
    assert eng._rows.row_of(old_seg) == old_row
    assert panel._src_raw[old_row] == (full, False), "旧段更新自己的历史行"

    # 本机落句：整行完整句，不得只剩条件从句
    local.text = full
    eng._finalize_sync(eng._seg, 3.0, keep_vad=True)
    _drain_all(eng)

    assert panel._src_raw[active] == (full, False)
    assert panel._dst_raw[active][0] == "T:" + full
    assert mt.seen[-1] == full, f"本机最终应提交完整句：{mt.seen}"
    assert tail not in mt.seen, f"不得只提交条件从句：{mt.seen}"

    asr_trans = [
        e for e in events
        if e.kind == "translation" and e.meta.get("by") == "asr"
    ]
    assert [(e.seg_id, e.text) for e in asr_trans] == [(old_row, "valve translation")]
    seen_texts = [txt for txt, _ph in panel._src_raw.values()]
    assert seen_texts.count(tail) == 0, f"不得出现单独的条件从句行：{seen_texts}"
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[old_row] == (full, False), name
        assert view._src_raw[active] == (full, False), name
        assert view._dst_raw[old_row][0] == "valve translation", name
        assert view._dst_raw[active][0] == "T:" + full, name
        assert tail not in [txt for txt, _ph in view._src_raw.values()], name
    panel.close()
    ov.close()


def test_shared_historical_row_replaces_own_segment_fragment(qapp, monkeypatch) -> None:
    """旧连接共享行：早段纠正只替换自己的片段，按原顺序拼回整行。

    A 的反例：旧行由段 1「The valve stays open」和段 2「only if the alarm
    clears」拼成；段 1 的迟到定稿却追加到行尾，整行变成两句叠加，外部 MT
    也收到重复的条件从句。
    """
    notes = _notes(monkeypatch)
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "aliyun"
    cfg.azure.language = "en"
    cfg.mt.source_lang = "en"
    cfg.mt.target_lang = "zh"
    cfg.aliyun.app_key = cfg.aliyun.app_key_en = "offline-test"
    cfg.aliyun.token = "offline-test"
    cfg.aliyun.language = "en"
    panel = ControlPanel(cfg)
    ov = _overlay(qapp)
    eng = Engine(cfg, lambda ev: (panel.apply_event(ev), ov.apply_event(ev)))
    eng._translate = True
    eng._book = LineBook()
    mt = _RecordingMT()
    eng._mt = mt
    from echobridge.asr.aliyun_nls import AliyunNlsAsr

    asr = AliyunNlsAsr(cfg.asr, cfg.aliyun)
    asr._ws = object()
    asr.warmup = lambda: None
    eng._asr = asr
    eng._seg_id = 900
    eng._bind_asr_final()

    s1_text = "The valve stays open"
    s2_text = "only if the alarm clears"
    fixed = "The valve remains open"
    full_fixed = "The valve remains open only if the alarm clears"
    local_text = "Keep clear of the east gate."

    # 旧连接段 1 占位，段 2 定稿并入同一行
    s1 = _begin(eng)
    assert eng._publish_final(
        _real_seg(s1), s1_text, 1.0, 1.0, placeholder=True
    ) is not None
    row = eng._rows.row_of(s1)
    s2 = _begin(eng)
    eng._awaiting[s2] = (_real_seg(s2), 1.0, 1.0)
    asr._sink(s2, s2_text, "")
    _drain_all(eng)
    hist = eng._rows._find_row(row)
    assert hist is not None
    assert hist.full == f"{s1_text} {s2_text}"
    assert hist.parts == [(s1, s1_text), (s2, s2_text)]

    from echobridge import engine as engine_mod

    local = _SyncLocalAsr(local_text)
    monkeypatch.setattr(engine_mod, "build_asr", lambda *a, **kw: local)
    eng.running = True
    eng._fallback_asr()

    s3 = _begin(eng)
    eng._finalize_sync(eng._seg, 2.0, keep_vad=True)
    _drain_all(eng)
    active = eng._rows.row_of(s3)
    assert active is not None and active != row
    cut = eng._rows._cut
    rev_before = eng._book.get(row).rev

    # 旧段 1 回来纠正：只替换它自己的片段
    eng._awaiting[s1] = (_real_seg(s1), 2.0, 2.0)
    asr._sink(s1, fixed, "")
    _drain_all(eng)

    line = eng._book.get(row)
    assert line.source == full_fixed, line.source
    assert line.rev == rev_before + 1, "整行正文变化只推进一次 rev"
    assert hist.parts == [(s1, fixed), (s2, s2_text)], hist.parts
    assert eng._rows.current.id == active, "旧纠正不得改新连接的活跃行"
    assert eng._rows._cut == cut, "旧纠正不得改新连接的切分前缀"

    assert mt.seen[-1] == full_fixed, f"MT 输入必须是重组后的完整句：{mt.seen}"
    assert mt.seen.count(full_fixed) == 1
    assert s1_text not in mt.seen[-1]
    submits = [
        (kw.get("row"), kw.get("rev")) for k, kw in notes if k == "mt_submit"
    ]
    assert submits.count((row, line.rev)) == 1, submits
    publishes = [
        (kw.get("row"), kw.get("rev")) for k, kw in notes if k == "mt_publish"
    ]
    assert publishes.count((row, line.rev)) == 1, publishes

    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[row] == (full_fixed, False), name
        assert view._dst_raw[row][0] == "T:" + full_fixed, name
        assert view._src_raw[active] == (local_text, False), name
        assert view._dst_raw[active][0] == "T:" + local_text, name
        texts = [txt for txt, _ph in view._src_raw.values()]
        assert texts.count(s2_text) == 0, f"{name}: 条件从句不得单独成行"
        assert all(s1_text not in t for t in texts), f"{name}: 旧版必须被替换"

    # 重复送达同一纠正：提交次数不增加
    before = len([1 for k, _kw in notes if k == "mt_submit"])
    eng._awaiting[s1] = (_real_seg(s1), 3.0, 3.0)
    asr._sink(s1, fixed, "")
    _drain_all(eng)
    after = len([1 for k, _kw in notes if k == "mt_submit"])
    assert after == before, "重复同一纠正不得再提交"
    assert eng._book.get(row).source == full_fixed
    panel.close()
    ov.close()


def test_cumulative_later_segment_keeps_earlier_parts(qapp, monkeypatch) -> None:
    """后段返回累计全文：保留前序段边界，只把新增尾部记给后段。

    A 的反例：段 2 的整句回包把 `parts` 全记在自己名下，段 1 回来纠正时
    找不到位置，只能追加到行尾，整行与 MT 都变成旧整句 + 纠正句。
    """
    notes = _notes(monkeypatch)
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "aliyun"
    cfg.azure.language = "en"
    cfg.aliyun.language = "en"
    cfg.mt.source_lang = "en"
    cfg.mt.target_lang = "zh"
    cfg.aliyun.app_key = cfg.aliyun.app_key_en = "offline-test"
    cfg.aliyun.token = "offline-test"
    panel = ControlPanel(cfg)
    ov = _overlay(qapp)
    eng = Engine(cfg, lambda ev: (panel.apply_event(ev), ov.apply_event(ev)))
    eng._translate = True
    eng._book = LineBook()
    mt = _RecordingMT()
    eng._mt = mt
    from echobridge.asr.aliyun_nls import AliyunNlsAsr

    asr = AliyunNlsAsr(cfg.asr, cfg.aliyun)
    asr._ws = object()
    asr.warmup = lambda: None
    eng._asr = asr
    eng._seg_id = 900
    eng._bind_asr_final()

    s1_text = "The valve stays open"
    s2_text = "only if the alarm clears"
    full0 = f"{s1_text} {s2_text}"
    fixed = "The valve remains open"
    full1 = f"{fixed} {s2_text}"
    local_text = "Keep clear of the east gate."

    s1 = _begin(eng)
    assert eng._publish_final(
        _real_seg(s1), s1_text, 1.0, 1.0, placeholder=True
    ) is not None
    row = eng._rows.row_of(s1)
    s2 = _begin(eng)
    eng._awaiting[s2] = (_real_seg(s2), 1.0, 1.0)
    asr._sink(s2, full0, "")          # 后段回整句（累计全文）
    _drain_all(eng)
    hist = eng._rows._find_row(row)
    assert hist is not None
    assert hist.full == full0
    assert hist.parts == [(s1, s1_text), (s2, s2_text)], (
        f"后段整句回包必须保留前序段边界：{hist.parts}"
    )

    from echobridge import engine as engine_mod

    local = _SyncLocalAsr(local_text)
    monkeypatch.setattr(engine_mod, "build_asr", lambda *a, **kw: local)
    eng.running = True
    eng._fallback_asr()
    s3 = _begin(eng)
    eng._finalize_sync(eng._seg, 2.0, keep_vad=True)
    _drain_all(eng)
    active = eng._rows.row_of(s3)
    cut = eng._rows._cut
    rev_before = eng._book.get(row).rev

    eng._awaiting[s1] = (_real_seg(s1), 2.0, 2.0)
    asr._sink(s1, fixed, "")
    _drain_all(eng)

    line = eng._book.get(row)
    assert line.source == full1, line.source
    assert line.rev == rev_before + 1
    assert hist.parts == [(s1, fixed), (s2, s2_text)], hist.parts
    assert eng._rows.current.id == active
    assert eng._rows._cut == cut
    assert mt.seen[-1] == full1, f"MT 输入必须是重组后的完整句：{mt.seen}"
    assert mt.seen.count(full1) == 1
    submits = [
        (kw.get("row"), kw.get("rev")) for k, kw in notes if k == "mt_submit"
    ]
    assert submits.count((row, line.rev)) == 1, submits

    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[row] == (full1, False), name
        assert view._dst_raw[row][0] == "T:" + full1, name
        assert view._src_raw[active] == (local_text, False), name
        assert s1_text not in view._src_raw[row][0], name
    panel.close()
    ov.close()


def test_restore_resets_parts_with_confirmed_body(qapp, monkeypatch) -> None:
    """空增量纠正：正文、`parts`、`tail_from` 一起恢复，撤回的条件不得复活。

    A 的反例：`restore` 只改了 `row.full`，错误预览仍留在 `parts` 里；后来
    旧段纠正按段重组，把已撤回的条件从句重新带回界面和 MT。
    """
    _notes(monkeypatch)
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "aliyun"
    cfg.azure.language = "zh"
    cfg.aliyun.language = "zh"
    cfg.mt.source_lang = "zh"
    cfg.mt.target_lang = "en"
    cfg.aliyun.app_key = cfg.aliyun.token = "offline-test"
    panel = ControlPanel(cfg)
    ov = _overlay(qapp)
    eng = Engine(cfg, lambda ev: (panel.apply_event(ev), ov.apply_event(ev)))
    eng._translate = True
    eng._book = LineBook()
    mt = _RecordingMT()
    eng._mt = mt
    from echobridge.asr.aliyun_nls import AliyunNlsAsr

    asr = AliyunNlsAsr(cfg.asr, cfg.aliyun)
    asr._ws = object()
    asr.warmup = lambda: None
    eng._asr = asr
    eng._seg_id = 900
    eng._bind_asr_final()

    confirmed = "阀门保持开启"
    bad = "仅当警报解除"
    corrected = "阀门应保持开启"
    local_text = "请保持通道畅通。"

    s1 = _begin(eng)
    assert eng._publish_final(
        _real_seg(s1), confirmed, 1.0, 1.0
    ) is not None
    row = eng._rows.row_of(s1)
    hist = eng._rows._find_row(row)
    assert hist is not None and hist.parts == [(s1, confirmed)]

    # 下一段预览多出条件从句
    s2 = _begin(eng)
    rid, rtext = eng._rows.preview(s2, bad)
    eng._emit(Event("partial", rid, rtext, meta={"seg": s2}))
    assert rid == row
    assert bad in rtext
    assert hist.parts == [(s1, confirmed), (s2, bad)], hist.parts

    # 空增量真定稿：正文纠回，parts 同步恢复
    eng._awaiting[s2] = (_real_seg(s2), 1.5, 1.5)
    asr._sink(s2, confirmed, "")
    _drain_all(eng)
    assert eng._book.get(row).source == confirmed
    assert hist.parts == [(s1, confirmed)], f"撤回的预览仍在 parts：{hist.parts}"

    from echobridge import engine as engine_mod

    local = _SyncLocalAsr(local_text)
    monkeypatch.setattr(engine_mod, "build_asr", lambda *a, **kw: local)
    eng.running = True
    eng._fallback_asr()
    s3 = _begin(eng)
    eng._finalize_sync(eng._seg, 2.0, keep_vad=True)
    _drain_all(eng)
    active = eng._rows.row_of(s3)

    # 旧段回来纠正：重组结果不得带回已撤回的条件
    eng._awaiting[s1] = (_real_seg(s1), 3.0, 3.0)
    asr._sink(s1, corrected, "")
    _drain_all(eng)

    line = eng._book.get(row)
    assert line.source == corrected, line.source
    assert hist.parts == [(s1, corrected)], hist.parts
    assert bad not in line.source
    assert mt.seen[-1] == corrected, f"MT 输入不得带已撤回条件：{mt.seen}"
    assert all(bad not in t for t in mt.seen)
    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[row] == (corrected, False), name
        assert view._dst_raw[row][0] == "T:" + corrected, name
        assert all(bad not in txt for txt, _ph in view._src_raw.values()), name
        assert view._src_raw[active] == (local_text, False), name
    panel.close()
    ov.close()


def test_same_segment_cumulative_final_rewrites_head(qapp, monkeypatch) -> None:
    """同段累计定稿改写句首：整行归本段，不能把旧句首拼进去。

    A 的反例：段 2 的累计 partial 以「尾句」身份并入共享行（`tail_from` 指向
    条件从句）；累计 final 把句首的 stays 改成 remains 后，旧实现只替换
    `tail_from` 之后那截，结果旧句首 + 新整句，两个句首同时出现。
    """
    notes = _notes(monkeypatch)
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "aliyun"
    cfg.azure.language = "en"
    cfg.aliyun.language = "en"
    cfg.mt.source_lang = "en"
    cfg.mt.target_lang = "zh"
    cfg.aliyun.app_key = cfg.aliyun.app_key_en = "offline-test"
    cfg.aliyun.token = "offline-test"
    panel = ControlPanel(cfg)
    ov = _overlay(qapp)
    eng = Engine(cfg, lambda ev: (panel.apply_event(ev), ov.apply_event(ev)))
    eng._translate = True
    eng._book = LineBook()
    mt = _RecordingMT()
    eng._mt = mt
    from echobridge.asr.aliyun_nls import AliyunNlsAsr

    asr = AliyunNlsAsr(cfg.asr, cfg.aliyun)
    asr._ws = object()
    asr.warmup = lambda: None
    eng._asr = asr
    eng._seg_id = 900
    eng._bind_asr_final()

    s1_text = "The valve stays open"
    tail = "only if the alarm clears"
    partial = f"{s1_text} {tail}"
    final = f"The valve remains open {tail}"

    s1 = _begin(eng)
    assert eng._publish_final(
        _real_seg(s1), s1_text, 1.0, 1.0, placeholder=True
    ) is not None
    row = eng._rows.row_of(s1)
    s2 = _begin(eng)
    rid, rtext = eng._rows.preview(s2, partial)
    eng._emit(Event("partial", rid, rtext, meta={"seg": s2}))
    hist = eng._rows._find_row(row)
    assert hist is not None
    assert hist.parts == [(s1, s1_text), (s2, tail)], hist.parts
    assert hist.tail_from > 0

    eng._awaiting[s2] = (_real_seg(s2), 1.5, 1.5)
    asr._sink(s2, final, "")
    _drain_all(eng)

    assert hist.full == final, hist.full
    assert "The valve stays open" not in hist.full
    assert hist.parts == [(s2, final)], f"parts 必须与正文一致：{hist.parts}"
    assert hist.tail_from == 0
    assert eng._book.get(row).source == final
    assert mt.seen == [final], f"只允许一次 MT 提交且用完整新句：{mt.seen}"
    submits = [
        (kw.get("row"), kw.get("rev")) for k, kw in notes if k == "mt_submit"
    ]
    assert len(submits) == 1, submits

    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[row] == (final, False), name
        assert view._dst_raw[row][0] == "T:" + final, name
    panel.close()
    ov.close()


def test_restore_then_same_segment_tail_keeps_confirmed_body(qapp, monkeypatch) -> None:
    """restore 后同段补尾句：尾句从恢复正文末尾接入，不覆盖已确认那截。

    A 的反例：`restore` 沿用快照里的 `tail_from`（0），当前段补「并通知值班员」
    时被当成整行替换，界面/MT 丢掉已确认的「并保持通道畅通」。
    """
    notes = _notes(monkeypatch)
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "aliyun"
    cfg.azure.language = "zh"
    cfg.aliyun.language = "zh"
    cfg.mt.source_lang = "zh"
    cfg.mt.target_lang = "en"
    cfg.aliyun.app_key = cfg.aliyun.token = "offline-test"
    panel = ControlPanel(cfg)
    ov = _overlay(qapp)
    eng = Engine(cfg, lambda ev: (panel.apply_event(ev), ov.apply_event(ev)))
    eng._translate = True
    eng._book = LineBook()
    mt = _RecordingMT()
    eng._mt = mt
    from echobridge.asr.aliyun_nls import AliyunNlsAsr

    asr = AliyunNlsAsr(cfg.asr, cfg.aliyun)
    asr._ws = object()
    asr.warmup = lambda: None
    eng._asr = asr
    eng._seg_id = 900
    eng._bind_asr_final()

    confirmed = "阀门保持开启并保持通道畅通"
    bad = "仅当警报解除"
    tail = "并通知值班员"
    full = confirmed + tail

    s1 = _begin(eng)
    assert eng._publish_final(_real_seg(s1), confirmed, 1.0, 1.0) is not None
    row = eng._rows.row_of(s1)
    hist = eng._rows._find_row(row)
    assert hist is not None and hist.parts == [(s1, confirmed)]

    # 下一段预览多出条件，随后空增量真定稿恢复
    s2 = _begin(eng)
    rid, rtext = eng._rows.preview(s2, bad)
    eng._emit(Event("partial", rid, rtext, meta={"seg": s2}))
    assert rid == row
    eng._awaiting[s2] = (_real_seg(s2), 1.5, 1.5)
    asr._sink(s2, confirmed, "")
    _drain_all(eng)
    assert hist.parts == [(s1, confirmed)], hist.parts
    assert hist.tail_from == len(confirmed), (
        f"当前段没有已确认片段，尾句应从行尾接入：{hist.tail_from}"
    )

    # 同段补尾句：已确认正文必须保留
    eng._awaiting[s2] = (_real_seg(s2), 2.0, 2.0)
    asr._sink(s2, tail, "")
    _drain_all(eng)

    assert eng._book.get(row).source == full, eng._book.get(row).source
    assert hist.parts == [(s1, confirmed), (s2, tail)], hist.parts
    joined = hist.parts[0][1] + hist.parts[1][1]
    assert joined == full
    assert all(part in full for part in ("阀门保持开启", "并保持通道畅通", "并通知值班员"))
    assert mt.seen[-1] == full, f"MT 输入不得丢已确认正文：{mt.seen}"
    submits = [
        (kw.get("row"), kw.get("rev")) for k, kw in notes if k == "mt_submit"
    ]
    assert submits[-1][0] == row

    for name, view in (("panel", panel), ("overlay", ov)):
        assert view._src_raw[row] == (full, False), name
        assert view._dst_raw[row][0] == "T:" + full, name
        assert bad not in view._src_raw[row][0], name
    panel.close()
    ov.close()


def test_late_final_after_display_settled_is_still_accepted(qapp) -> None:
    """显示安定（1.5s 封口）之后、停止接纳（8s）之前，迟到真定稿仍要能纠正。"""
    eng, panel, ov = _wire_with_begin(qapp)
    s1 = _begin(eng)
    seg1 = eng._seg
    assert eng._publish_final(_seg(s1), "阀门保持开启。", 1.0, 1.0, placeholder=True)
    # 占位落句后正常由 `_finalize_async` 挂等待项；这里直接构造同一状态
    eng._awaiting[s1] = (seg1, 1.0, 1.0)

    # 1.5 秒静默：显示安定（封口 + 指标），但条目必须保留
    eng._sweep_awaiting(3.0)
    assert s1 in eng._awaiting, "显示安定不能摘条目"
    assert s1 in eng._settled_awaiting

    held: list[Event] = []
    real_emit = eng._emit
    eng._emit = held.append
    _asr_final(eng, _seg(s1), "阀门保持开启，仅当警报解除。", 3.2, 3.2)
    eng._emit = real_emit
    finals = [e.text for e in held if e.kind == "final"]
    assert finals == ["阀门保持开启，仅当警报解除。"], f"迟到定稿被丢了：{finals}"

    # 超过 8 秒：停止接纳，条目真正摘掉（时间以条目最后活动为基准）
    eng._sweep_awaiting(eng._awaiting[s1][2] + 9.0)
    assert s1 not in eng._awaiting
    held.clear()
    real_emit = eng._emit
    eng._emit = held.append
    # 直接走回调入口：真实路径不会先把条目加回去
    eng._on_asr_final(s1, "再晚就不收了。", "", link=eng._link_no)
    eng._emit = real_emit
    assert not [e for e in held if e.kind == "final"], "8 秒后不该再收迟到定稿"


def test_panel_and_overlay_render_the_same_live_caption_events(qapp):
    from echobridge.ui.overlay import Overlay

    cfg = AppConfig()
    cfg.asr.provider, cfg.mt.provider = "google", "deepseek"
    cfg.mt.source_lang, cfg.mt.target_lang = "zh", "en"
    cfg.google.model = "long"
    panel, overlay = ControlPanel(cfg), Overlay(cfg)
    first, second = "设备检查结束。", "会议将在上午九点开始。"
    meta = {"caption_index": 1, "caption_source": second}
    def send(kind, text, **fields):
        event = Event(kind, 1, text, meta=fields)
        for view in (panel, overlay):
            view.apply_event(event)
            view._flush_dirty()

    def targets():
        return [row.dst.text().replace("\n", " ") for row in panel._blocks[1]]

    try:
        send("final", first + second, rev=1)
        send("draft_translation", "The meeting", stream_preview=3, seq=4, **meta)
        assert overlay._blocks[1][1].caption[2] == "The meeting"
        assert targets() == ["", "The meeting"]
        send("draft_translation", "The meeting starts at nine.", caption_only=True,
             caption_committed=True, seq=5, **meta)
        send("draft_translation", "", stream_end=3)
        assert targets() == ["", "The meeting starts at nine."]
        send("draft_translation", "Late draft", caption_only=True, seq=6, **meta)
        assert targets()[1] == "The meeting starts at nine."
        send("translation", "Inspection complete. The meeting begins at nine.", rev=1,
             seq=7, cover_text=first + second)
        assert targets() == ["Inspection complete.", "The meeting begins at nine."]
        send("final", first + "会议取消了。", rev=2)
        send("draft_translation", "Stale.", caption_only=True, seq=8, **meta)
        assert targets()[1] == ""
        send("retract", "")
        send("draft_translation", "Late.", caption_only=True, seq=9, **meta)
        assert 1 not in panel._blocks
    finally:
        panel.close()
        overlay.close()


def test_adjacent_english_finals_keep_independent_corrections_and_joint_mt(qapp):
    from echobridge.ui.overlay import Overlay

    cfg = AppConfig()
    cfg.asr.provider, cfg.mt.provider = "google", "deepseek"
    cfg.mt.source_lang, cfg.mt.target_lang = "en", "zh"
    panel, ov = ControlPanel(cfg), Overlay(cfg)
    events = []
    eng = Engine(cfg, events.append)
    mt = _RecordingMT()
    eng._mt = mt
    eng._live_caption_done = False

    def deliver():
        while events:
            event = events.pop(0)
            for view in (panel, ov):
                view.apply_event(event)
                view._flush_dirty()

    def check(first, target):
        assert " ".join(panel._blocks[1][0].src.text().splitlines()) == first
        assert panel._blocks[1][0].dst.text().replace("\n", "") == target.replace(" ", "")
        assert ov._blocks[1][0].caption[0] == first
        assert ov._blocks[1][0].caption[2] == (target or "…")

    try:
        a, b = "The gate is open.", "Please come inside."
        eng._publish_final(_seg(1), a, 1.0, 1.0)
        eng._publish_final(_seg(2), b, 2.0, 2.0)
        deliver()
        assert not panel._blocks[2] and not ov._blocks[2]
        check(a + " " + b, "")

        job = eng._live_caption_job
        mt.translate = lambda text, context: mt.seen.append(text) or "大门开着，请进。"
        eng._read_live_caption(job, None)
        assert mt.seen == [a + " " + b]
        late = events[0]
        deliver()
        check(a + " " + b, "大门开着，请进。")

        eng._publish_final(_seg(2), "Please wait outside.", 2.0, 3.0)
        deliver()
        events.append(late)
        deliver()
        check(a + " Please wait outside.", "")
        eng._publish_final(_seg(3), "Staff will assist.", 3.0, 4.0)
        deliver()
        assert len(panel._flat) == len(ov._flat) == 2
        eng._publish_final(_seg(1), "The gate is closed.", 1.0, 5.0)
        events.append(late)
        deliver()
        check("The gate is closed. Please wait outside.", "")
        eng._emit(Event("retract", 2))
        deliver()
        check("The gate is closed.", "")
    finally:
        panel.close()
        ov.close()


def test_two_sentence_row_accepts_single_sentence_final_translation(qapp):
    from echobridge.ui.overlay import Overlay

    cfg = AppConfig()
    cfg.asr.provider, cfg.mt.provider = "google", "deepseek"
    cfg.mt.source_lang, cfg.mt.target_lang = "en", "zh"
    panel, ov = ControlPanel(cfg), Overlay(cfg)
    source = "The gate is open. Please come inside."
    try:
        for view in (panel, ov):
            view.apply_event(Event("final", 1, source, meta={"rev": 1}))
            view.apply_event(Event("translation", 1, "大门开着，请进。",
                                   meta={"rev": 1, "seq": 2, "cover_text": source}))
            view._flush_dirty()
        assert panel._blocks[1][0].dst.text() == ov._blocks[1][0].caption[2] == "大门开着，请进。"
    finally:
        panel.close()
        ov.close()


def test_pending_azure_english_groups_match_before_translation(qapp):
    from echobridge.ui.overlay import Overlay

    cfg = AppConfig()
    cfg.asr.provider = "azure_translate"
    cfg.mt.source_lang, cfg.mt.target_lang = "en", "zh"
    panel, ov = ControlPanel(cfg), Overlay(cfg)
    source = "The gate is open. Please come inside. Everyone is waiting."
    try:
        for view in (panel, ov):
            view.apply_event(Event("partial", 1, source))
            view._flush_dirty()
        expected = ["The gate is open. Please come inside.", "Everyone is waiting."]
        assert [" ".join(b.src.text().splitlines()) for b in panel._blocks[1]] == expected
        assert [b.caption[0] for b in ov._blocks[1]] == expected
    finally:
        panel.close()
        ov.close()


def test_english_pair_survives_first_final_arriving_after_second_partial(qapp):
    from echobridge.ui.overlay import Overlay

    cfg = AppConfig()
    cfg.mt.source_lang, cfg.mt.target_lang = "en", "zh"
    cfg.asr.provider, cfg.mt.provider = "google", "deepseek"
    events = []
    eng = Engine(cfg, events.append)
    eng._live_caption_done = False
    panel, ov = ControlPanel(cfg), Overlay(cfg)
    try:
        eng._emit(Event("partial", 1, "Keep the gate", meta={"vid": 1}))
        eng._emit(Event("partial", 2, "Wait for the signal", meta={"vid": 1}))
        eng._emit(Event("final", 1, "Keep the gate open.", meta={"vid": 2, "rev": 1}))
        eng._emit(Event("final", 2, "Wait for the signal.", meta={"vid": 2, "rev": 1}))
        assert eng._live_caption_job.previous == (1, "Keep the gate open.")
        for event in events:
            for view in (panel, ov):
                view.apply_event(event)
                view._flush_dirty()
        assert len(panel._flat) == len(ov._flat) == 1
        assert ov._flat[0].caption[0] == "Keep the gate open. Wait for the signal."
    finally:
        panel.close()
        ov.close()
