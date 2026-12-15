"""固定窗格内的字幕上行、裁剪和翻译归属。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel

from echobridge.config import AppConfig
from echobridge.events import Event
from echobridge.ui import overlay as O

SHORT_A = "第一行字幕，设备检查结束。"
SHORT_B = "第二行字幕，阀门保持开启。"


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _board(qapp, motion: str, history: int = 1, height: int = 0, width: int = 720) -> O.Overlay:
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.mt.provider = "baidu"
    cfg.ui.history_lines = history
    cfg.ui.overlay_height = height
    cfg.ui.overlay_width = width
    cfg.ui.motion = motion
    ov = O.Overlay(cfg)
    # 单句用例隔离旧的事件配对和缩字回归。滚动轨道另用实际两句布局验收。
    ov.history = history
    ov.show()
    qapp.processEvents()
    return ov


def _say_now(ov: O.Overlay, qapp, seg: int, text: str, **meta) -> None:
    """投一条 final 并立刻提交布局（**不等动画**，用来采中间帧）。"""
    ov.apply_event(Event("final", seg, text, meta={"rev": 1, **meta}))
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()


def _wait(qapp, predicate, timeout_ms: int = 2000, step_ms: int = 10) -> bool:
    waited = 0
    while waited <= timeout_ms:
        qapp.processEvents()
        if predicate():
            return True
        QTest.qWait(step_ms)
        waited += step_ms
    return predicate()


def _visible(ov: O.Overlay) -> list:
    return [r for r in ov._flat if id(r) in ov._visible_ids]


def _mask_rect(widget) -> tuple:
    return widget.mask().boundingRect().getRect()


def _visible_band(widget) -> tuple[int, int]:
    """(可见起点, 可见高度)。

    `setMask(QRegion())` 在 Qt 里等价于 `clearMask()`，所以"完全藏起来"用的是
    落在控件外的 1px 区域（`HIDDEN_REGION`）；这里按 x/y 为负识别它。
    """
    r = widget.mask().boundingRect()
    if not r.isValid() or r.width() <= 0 or r.height() <= 0:
        return 0, widget.height()
    if r.x() < 0 or r.y() < 0:
        return widget.height(), 0
    return r.y(), r.height()


# ---------------------------------------------------------------- 关闭动效
def test_motion_off_keeps_hard_switch(qapp):
    ov = _board(qapp, motion="off")
    _say_now(ov, qapp, 1, SHORT_A)
    _say_now(ov, qapp, 2, SHORT_B)

    assert not ov._wipe_busy, "关掉动效就不该有动画"
    assert not ov._wipe_clones, "关掉动效一个副本都不该建"
    assert [r.seg_id for r in _visible(ov)] == [2]
    ov.close()


# ---------------------------------------------------------------- 幕帘本体
def test_gemini_direct_update_does_not_restart_or_accelerate_wipe(qapp):
    ov = _board(qapp, motion="soft")
    ov.cfg.asr.provider = "gemini_transcribe"
    ov.cfg.mt.provider = "deepseek"
    ov.cfg.mt.source_lang, ov.cfg.mt.target_lang = "zh", "en"
    ov.cfg.ui.motion_ms = 450
    try:
        _say_now(ov, qapp, 1, SHORT_A)
        ov._blocks[1][0].final_painted_at = O.monotonic() - 2.0
        _say_now(ov, qapp, 2, SHORT_B)
        # 旧行尚无译文时仅做 ≤400ms 极短保护，随后正常进入幕帘
        assert _wait(qapp, lambda: ov._wipe_busy)
        anim = ov._wipe_anim
        assert anim is not None and anim.duration() == 450
        anim.setCurrentTime(100)
        text = "最新的语音结果"
        ov.apply_event(Event("partial", 3, text, meta={"vid": 1}))
        # 直通路径不再调用 _catch_up_wipe 打断动画
        assert ov._wipe_anim is anim
        assert anim.duration() == 450
        assert _wait(qapp, lambda: ov._wipe_anim is not anim)
        assert ov._blocks[3][0].caption[0] == text
    finally:
        ov.close()


def test_curtain_moves_the_text_and_edge_up(qapp):
    ov = _board(qapp, motion="soft")
    _say_now(ov, qapp, 1, SHORT_A)
    _say_now(ov, qapp, 2, SHORT_B)

    assert ov._wipe_busy, "挤出旧块时应启动幕帘"
    assert len(ov._wipe_clones) == 1
    clone = ov._wipe_clones[0]
    assert isinstance(clone, O.SubtitleRow), "旧内容必须是活控件副本，不是截图"
    assert not ov.findChildren(QLabel, "curtain"), "不许再有截图快照"

    # 记录"字在屏幕上的绝对位置"（view 的 y + 行在 view 里的 y）
    ov._wipe_anim.pause()
    live = _visible(ov)[0]
    viewport = ov.view.geometry()
    positions = []
    for t in (0.0, 0.25, 0.5, 0.75, 1.0):
        ov._apply_wipe_frame(t)
        positions.append((clone.y(), live.y()))
        assert ov.view.geometry() == viewport
    for column in zip(*positions):
        assert all(b < a for a, b in zip(column, column[1:])), column

    ov._wipe_anim.resume()
    assert _wait(qapp, lambda: not ov._wipe_busy, timeout_ms=2000)
    assert not ov._wipe_clones, "扫完副本要删掉"
    assert [r.seg_id for r in _visible(ov)] == [2]
    ov.close()


def test_roll_keeps_middle_caption_once_and_moves_it_up(qapp):
    ov = _board(qapp, motion="soft", history=2, height=267)
    ov.cfg.mode = "asr"
    _say_now(ov, qapp, 1, SHORT_A)
    _say_now(ov, qapp, 2, SHORT_B)
    assert _wait(qapp, lambda: not ov._wipe_busy)
    retained = _visible(ov)[1]
    start_y = ov.view.y() + retained.y()
    _say_now(ov, qapp, 3, "第三行字幕，应急出口保持畅通。")
    assert ov._wipe_busy and _visible(ov)[0] is retained
    ov._wipe_anim.pause()
    old, = ov._wipe_clones
    new = _visible(ov)[1]
    assert old.seg_id == 1 and new.seg_id == 3
    for t in (0.0, 0.25, 0.5, 0.75, 1.0):
        ov._apply_wipe_frame(t)
        assert old.geometry().bottom() < retained.y()
        assert retained.geometry().bottom() < new.y()
        if t == 0.0:
            assert ov.view.y() + retained.y() == start_y
            assert new.y() >= ov.view.height()
    assert old.geometry().bottom() < 0
    assert ov.view.y() + retained.y() < start_y
    ov._finish_wipe()
    ov.close()


def test_curtain_clips_rendered_letter_pixels(qapp):
    ov = _board(qapp, motion="soft", width=900, height=180)
    ov.cfg.mode = "asr"
    _say_now(ov, qapp, 1, "MMMMMMMMMMMMMMMM")
    _say_now(ov, qapp, 2, "XXXXXXXXXX")
    wipe = ov._wipe_anim
    assert wipe is not None
    wipe.pause()
    def pixels(t):
        ov._apply_wipe_frame(t)
        image = ov.grab().toImage()
        scale = image.devicePixelRatio()
        return bytes(image.copy(round(ov.view.x() * scale), round(ov.view.y() * scale),
                                round(ov.view.width() * scale), round(ov.view.height() * scale)).constBits())

    assert len({pixels(t) for t in (0.0, 0.5, 1.0)}) == 3
    ov._finish_wipe()
    ov.close()


def test_curtain_has_no_top_or_bottom_fade_overlay(qapp):
    """滚动期间视口内只包含字幕行控件，不在上下缘叠画暗色渐变遮罩。"""
    from PySide6.QtWidgets import QWidget

    ov = _board(qapp, motion="soft", width=900, height=180)
    ov.cfg.mode = "asr"
    _say_now(ov, qapp, 1, SHORT_A)
    _say_now(ov, qapp, 2, SHORT_B)
    assert ov._wipe_busy
    assert not hasattr(ov, "_curtain_fade")
    direct_children = [c for c in ov.view.children() if isinstance(c, QWidget)]
    assert direct_children and all(isinstance(c, O.SubtitleRow) for c in direct_children)

    # 校验视口上下缘留白区与外部背景同色（不出现更黑的横条）
    ov._wipe_anim.pause()
    ov._apply_wipe_frame(0.5)
    image = ov.grab().toImage()
    scale = image.devicePixelRatio()
    bg_pixel = image.pixelColor(round(12 * scale), round((ov.view.y() + ov.view.height() // 2) * scale))
    top_right_blank = image.pixelColor(
        round((ov.view.x() + ov.view.width() - 4) * scale),
        round((ov.view.y() + 2) * scale),
    )
    bot_right_blank = image.pixelColor(
        round((ov.view.x() + ov.view.width() - 4) * scale),
        round((ov.view.y() + ov.view.height() - 3) * scale),
    )
    assert top_right_blank == bg_pixel
    assert bot_right_blank == bg_pixel
    ov._finish_wipe()
    ov.close()


def test_pane_size_does_not_change_during_the_wipe(qapp):
    """过渡期间整个字幕条的尺寸不变：观众看到的是字被切，不是条子在动。"""
    ov = _board(qapp, motion="soft")
    _say_now(ov, qapp, 1, SHORT_A)
    _say_now(ov, qapp, 2, SHORT_B)
    size0 = ov.size()
    frames = []
    for _ in range(6):
        QTest.qWait(20)
        qapp.processEvents()
        frames.append(ov.size())
        if not ov._wipe_busy:
            break
    assert all(s == size0 for s in frames), f"字幕条在动画中变了尺寸：{size0} → {frames}"
    assert _wait(qapp, lambda: not ov._wipe_busy, timeout_ms=2000)
    ov.close()


# ---------------------------------------------------------------- 健壮性
def test_rapid_updates_keep_one_wipe_and_final_state(qapp):
    ov = _board(qapp, motion="soft")
    for i in range(1, 6):
        _say_now(ov, qapp, i, f"第{i}行字幕，内容正在快速更新。")
        qapp.processEvents()
        assert len(ov._wipe_clones) <= 1, "任何时刻只允许一份旧内容副本"
    assert _wait(qapp, lambda: not ov._wipe_busy, timeout_ms=2000)
    assert [r.seg_id for r in _visible(ov)] == [5]
    ov.close()


def test_wipe_finishes_under_interleaved_original_and_translation_updates(qapp):
    ov = _board(qapp, motion="soft", height=180)
    _say_now(ov, qapp, 1, SHORT_A)
    _say_now(ov, qapp, 2, SHORT_B.rstrip("。"))
    wipe = ov._wipe_anim
    assert wipe is not None
    wipe.pause()
    wipe.setCurrentTime(wipe.duration() // 2)
    boundary = ov.view.y()

    grown = SHORT_B.rstrip("。") + "，请通知值班员。"
    ov.apply_event(Event("partial", 2, grown))
    ov.apply_event(Event("draft_translation", 2, "Keep the valve open."))
    ov.apply_event(Event("final", 2, grown, meta={"rev": 2}))
    ov.apply_event(Event("translation", 2, "Keep the valve open and notify the operator.",
                         meta={"src_rev": 2}))
    ov._flush_dirty()
    ov._flush_layout()
    assert ov._wipe_anim is wipe
    assert ov.view.y() == boundary
    assert _visible(ov)[0].src.text() == SHORT_B.rstrip("。")

    wipe.resume()
    assert _wait(qapp, lambda: not ov._wipe_busy)
    row = _visible(ov)[0]
    assert row.src.text().replace("\n", "") == grown
    assert "notify the operator." in " ".join(row.dst.text().split())
    ov.close()


def test_cumulative_source_never_moves_previous_translation_to_the_next_sentence(qapp):
    ov = _board(qapp, motion="soft", height=180)
    old, new = "The first check is complete.", "Please open the emergency exit."
    _say_now(ov, qapp, 1, old)
    ov.apply_event(Event("translation", 1, "第一项检查已完成。", meta={"cover_rev": 1}))
    ov._flush_layout()
    ov.apply_event(Event("final", 1, f"{old} {new}", meta={"rev": 2}))
    ov._flush_layout()
    assert ov._wipe_busy, "同一识别行中的下一句也要启动幕帘"
    assert ov._wipe_clones[0].dst.text() == "第一项检查已完成。"
    assert _visible(ov)[0].dst.text() == "…"

    # 译文附着在新版本上，但实际只翻了前一句。
    ov.apply_event(Event("translation", 1, "第一项检查结束。",
                         meta={"cover_rev": 1, "attach_rev": 2, "cover_text": old}))
    assert _wait(qapp, lambda: not ov._wipe_busy)
    assert _visible(ov)[0].dst.text() == "…"

    ov.apply_event(Event("translation", 1, "第一项检查结束。请打开应急出口。",
                         meta={"cover_rev": 2, "attach_rev": 2}))
    ov._flush_layout()
    assert _visible(ov)[0].dst.text() == "请打开应急出口。"
    ov.close()


def test_cutback_replaces_the_visible_block_before_the_next_frame(qapp):
    ov = _board(qapp, motion="off")
    _say_now(ov, qapp, 1, "It's still a good opportunity. The market doesn't.")
    assert "The market" in _visible(ov)[0].src.text()

    corrected = "It's still a good opportunity, the market doesn't seem to be responding."
    ov.apply_event(Event("final", 1, corrected, meta={"rev": 2}))
    # Deliberately inspect before allowing another Qt timer or paint event.
    assert " ".join(_visible(ov)[0].src.text().split()) == corrected
    ov.close()


def test_volc_english_tail_joins_current_caption_until_two_sentences(qapp, monkeypatch):
    """英文本两句一块：**第二句并进当前块，第三句才换块**（`caption_unit_sentences`）。

    一句一块时，短尾（"The." / "Agreed."）会立刻另起一块，屏上不停翻页；
    两句一块之后，短尾在第二句的位置上被吸收，换块频率减半。
    """
    monkeypatch.setattr(O, "SHORT_TAIL_WAIT_MS", 160)
    ov = _board(qapp, motion="soft")
    ov.cfg.asr.provider = "volc"
    ov.cfg.mt.source_lang = "en"
    first = "It's still a good opportunity."
    second = "Nobody here is convinced."
    _say_now(ov, qapp, 1, first)
    assert " ".join(_visible(ov)[0].src.text().split()) == first

    ov.apply_event(Event("final", 1, f"{first} {second}", meta={"rev": 2}))
    ov._flush_layout()
    assert not ov._wipe_busy
    assert " ".join(_visible(ov)[0].src.text().split()) == f"{first} {second}"

    # 第三句攒满两块才换块。
    ov.apply_event(Event("final", 1, f"{first} {second} Agreed.", meta={"rev": 3}))
    ov._flush_layout()
    assert not ov._wipe_busy
    assert _wait(qapp, lambda: ov._wipe_busy, timeout_ms=800)
    assert _visible(ov)[0].src.text() == "Agreed."
    ov.close()


def test_volc_ambiguous_short_translation_does_not_outlive_its_source(qapp):
    ov = _board(qapp, motion="off")
    ov.cfg.asr.provider = "volc"
    ov.cfg.mt.source_lang = "en"
    short = "It's still."
    grown = "It's still a good opportunity."
    _say_now(ov, qapp, 1, short)
    ov.apply_event(Event("translation", 1, "还静止着。", meta={"rev": 1, "cover_text": short}))
    ov._flush_layout()
    assert _visible(ov)[0].dst.text() == "还静止着。"

    ov.apply_event(Event("final", 1, grown, meta={"rev": 2}))
    ov._flush_layout()
    assert _visible(ov)[0].dst.text() == "…"
    ov.apply_event(Event("translation", 1, "还静止着。",
                         meta={"cover_rev": 1, "attach_rev": 2, "cover_text": short}))
    ov._flush_layout()
    assert _visible(ov)[0].dst.text() == "…"
    ov.apply_event(Event("translation", 1, "这仍是个好机会。", meta={"rev": 2, "cover_text": grown}))
    ov._flush_layout()
    assert _visible(ov)[0].dst.text() == "这仍是个好机会。"
    ov.close()


def test_volc_unfinished_next_row_keeps_the_displayed_caption(qapp):
    ov = _board(qapp, motion="soft")
    ov.cfg.asr.provider = "volc"
    ov.cfg.mt.source_lang = "en"
    _say_now(ov, qapp, 1, "It's still a good opportunity.")
    _say_now(ov, qapp, 2, "The.")
    _say_now(ov, qapp, 3, "We are.")
    assert not ov._wipe_busy
    assert _visible(ov)[0].seg_id == 1

    _say_now(ov, qapp, 3, "We are examining the market.")
    assert ov._wipe_busy
    assert ov._wipe_clones[0].seg_id == 1
    assert _visible(ov)[0].seg_id == 3
    ov.close()


def test_volc_continuation_on_new_row_does_not_replay_the_sentence_wipe(qapp):
    ov = _board(qapp, motion="soft")
    ov.cfg.asr.provider = "volc"
    ov.cfg.mt.source_lang = "en"
    _say_now(ov, qapp, 46, "Consumer keeps spending.")
    continuation = "Consumer keeps spending, and I think that's why there are more people."
    _say_now(ov, qapp, 48, continuation)
    assert not ov._wipe_busy
    assert _visible(ov)[0].seg_id == 48
    assert " ".join(_visible(ov)[0].src.text().split()) == continuation
    ov.close()


def test_clear_during_wipe_is_safe(qapp):
    ov = _board(qapp, motion="soft")
    _say_now(ov, qapp, 1, SHORT_A)
    _say_now(ov, qapp, 2, SHORT_B)
    assert ov._wipe_busy
    ov.clear()
    assert not ov._wipe_busy
    assert not ov._wipe_clones
    qapp.processEvents()
    ov.close()


def test_stream_preview_is_ephemeral_and_final_replaces_it(qapp):
    ov = _board(qapp, motion="off")
    source = "The valve stays open."
    _say_now(ov, qapp, 1, source)
    meta = {"rev": 1, "seq": 1, "cover_text": source, "stream_preview": 1}
    ov.apply_event(Event("draft_translation", 1, "阀门保持", meta=meta))
    ov._flush_dirty()
    assert _visible(ov)[0].dst.text() == "阀门保持"
    assert 1 not in ov._dst_raw

    ov.apply_event(Event("translation", 1, "阀门保持开启。",
                         meta={"rev": 1, "seq": 2, "cover_text": source}))
    ov.apply_event(Event("draft_translation", 1, "", meta={"stream_end": 1}))
    ov.apply_event(Event("draft_translation", 1, "阀门保持", meta=meta))
    ov._flush_dirty()
    assert _visible(ov)[0].dst.text() == "阀门保持开启。"
    ov.close()


def test_stream_preview_cannot_move_to_next_sentence_in_same_row(qapp):
    ov = _board(qapp, motion="off")
    first = "The valve stays open."
    _say_now(ov, qapp, 1, first)
    ov.apply_event(Event("draft_translation", 1, "阀门保持",
                         meta={"rev": 1, "seq": 1, "cover_text": first, "stream_preview": 1}))
    ov._flush_dirty()
    assert _visible(ov)[0].dst.text() == "阀门保持"

    source = f"{first} Close the east gate."
    ov.apply_event(Event("final", 1, source, meta={"rev": 2}))
    ov._flush_layout()
    # 第二次整行翻译刚开始，收到的还是前一句的译文。
    ov.apply_event(Event("draft_translation", 1, "阀门保持开启。",
                         meta={"rev": 2, "seq": 2, "cover_text": source, "stream_preview": 2}))
    ov._flush_dirty()
    ov._flush_layout()
    assert _visible(ov)[0].src.text() == "Close the east gate."
    assert _visible(ov)[0].dst.text() == "…"
    ov.close()


def test_volc_tencent_late_translation_stays_with_its_caption(qapp):
    ov = _board(qapp, motion="off", width=1536, height=267)
    ov.cfg.asr.provider = "volc"
    ov.cfg.mt.provider = "tencent_mt"
    ov.cfg.mt.source_lang = "en"
    ov.cfg.mt.target_lang = "zh"
    # 英文本两句一块（`caption_unit_sentences`）：四句 = 两块。
    first, second = "The treatment reached the market.", "Patients asked about the dosage."
    third, fourth = "The label was updated.", "Doctors reviewed the leaflet."
    block0, block1 = f"{first} {second}", f"{third} {fourth}"
    _say_now(ov, qapp, 1, f"{block0} {block1}")

    # 块 0 的迟到译文不许串到块 1（history=1，屏上只有最后一块）。
    ov.apply_event(Event("draft_translation", 1, "这种药已经上市。患者询问了剂量。", meta={
        "seq": 1, "stream_preview": 1, "caption_index": 0, "caption_source": block0,
    }))
    ov._flush_dirty()
    ov._flush_layout()
    assert _visible(ov)[0].caption[2] == "…"

    ov.apply_event(Event("draft_translation", 1, "标签已更新。", meta={
        "seq": 2, "stream_preview": 2, "caption_index": 1, "caption_source": block1,
    }))
    ov._flush_dirty()
    ov._flush_layout()
    assert _visible(ov)[0].caption[2] == "标签已更新。"

    ov.apply_event(Event("draft_translation", 1, "标签已更新，医生审阅了说明书。", meta={
        "seq": 3, "caption_only": True, "caption_committed": True,
        "caption_index": 1, "caption_source": block1,
    }))
    ov.apply_event(Event("draft_translation", 1, "", meta={"stream_end": 2}))
    ov._flush_dirty()
    ov._flush_layout()
    row = _visible(ov)[0]
    assert row.caption == (block1, False, "标签已更新，医生审阅了说明书。", False)
    assert row.dst.y() - row.src.geometry().bottom() - 1 == row.layout().spacing() == 6
    ov.close()


def test_next_stream_never_shrinks_an_already_visible_draft(qapp):
    ov = _board(qapp, motion="off")
    source = "The valve stays open."
    _say_now(ov, qapp, 1, source)
    ov.apply_event(Event("draft_translation", 1, "阀门保持开启",
                         meta={"rev": 1, "seq": 1, "cover_text": source}))
    ov._flush_dirty()
    ov.apply_event(Event("draft_translation", 1, "阀门",
                         meta={"rev": 1, "seq": 2, "cover_text": source, "stream_preview": 1}))
    ov._flush_dirty()
    assert _visible(ov)[0].dst.text() == "阀门保持开启"
    ov.apply_event(Event("draft_translation", 1, "", meta={"stream_end": 1}))
    ov._flush_dirty()
    assert _visible(ov)[0].dst.text() == "阀门保持开启"
    ov.close()


def test_stale_translation_after_numeric_partial_edit_keeps_the_valid_draft(qapp):
    ov = _board(qapp, motion="off")
    source = "回调大概500点左右，对，500点左右。"
    ov.apply_event(Event("partial", 1, source))
    ov._flush_dirty()
    ov._flush_layout()
    first = "A pullback of about"
    ov.apply_event(Event("draft_translation", 1, first,
                         meta={"rev": 0, "seq": 1, "cover_text": "回调大概"}))
    ov._flush_dirty()
    assert " ".join(_visible(ov)[0].dst.text().split()) == first

    ov.apply_event(Event("draft_translation", 1, "A pullback of about 50 points",
                         meta={"rev": 0, "seq": 2, "cover_text": "回调大概50"}))
    ov._flush_dirty()
    assert " ".join(_visible(ov)[0].dst.text().split()) == first
    ov.close()


def test_final_cutting_off_a_partial_next_sentence_preserves_a_valid_translation(qapp):
    ov = _board(qapp, motion="off")
    source = "The market has moved to the next stage."
    _say_now(ov, qapp, 1, source)
    ov.apply_event(Event("draft_translation", 1, "市场已经进入下一个阶段。",
                         meta={"rev": 1, "seq": 1, "cover_text": source}))
    ov._flush_dirty()
    ov.apply_event(Event("partial", 1, source + " For example"))
    ov._flush_dirty()
    ov._flush_layout()

    ov.apply_event(Event("final", 1, source, meta={"rev": 2, "seq": 2}))
    ov._flush_layout()
    assert _visible(ov)[0].dst.text() == "市场已经进入下一个阶段。"
    ov.close()


def test_tencent_mismatched_sentences_use_an_unambiguous_question_boundary(qapp):
    ov = _board(qapp, motion="off")
    ov.cfg.mt.provider = "tencent_mt"
    source = "谈的是教育机会，情绪很低，对吧？上一轮是五百点。"
    _say_now(ov, qapp, 1, source)
    target = "Earlier, it was 500 points."
    ov.apply_event(Event("translation", 1, "We discussed education. Sentiment is low, right? " + target,
                         meta={"rev": 1, "seq": 1, "cover_text": source}))
    assert " ".join(_visible(ov)[0].dst.text().split()) == target

    ov.apply_event(Event("translation", 1, "We discussed education. Sentiment is low. The number was 500.",
                         meta={"rev": 1, "seq": 2, "cover_text": source}))
    assert " ".join(_visible(ov)[0].dst.text().split()) == target
    ov.close()


def test_resize_during_wipe_finishes_instead_of_hanging(qapp):
    ov = _board(qapp, motion="soft")
    _say_now(ov, qapp, 1, SHORT_A)
    _say_now(ov, qapp, 2, SHORT_B)
    assert ov._wipe_busy
    ov.resize(600, ov.height())     # 用户拖窄
    qapp.processEvents()
    assert not ov._wipe_busy, "用户改尺寸时立刻落终态，不能卡在中间"
    assert not ov._wipe_clones
    ov.close()


def test_wipe_survives_transition_from_elided_to_short_sentence(qapp):
    ov = _board(qapp, motion="soft", width=1536, height=267)
    ov.cfg.ui.overlay_font_px = 31
    ov.apply_ui_settings()
    ov.history = 1
    qapp.processEvents()

    long_dst = "我先把昨天下午在山谷里发生的事情说清楚，因为很多人一直在问我这件事，" * 5
    ov.apply_event(Event("final", 1, long_dst, meta={"rev": 1, "vid": 1}))
    ov.apply_event(
        Event("translation", 1, long_dst, meta={"rev": 1, "src_rev": 1, "attach_rev": 1})
    )
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert _wait(qapp, lambda: not ov._wipe_busy, timeout_ms=2000)
    assert _visible(ov)[0].dst.text().startswith("…")
    font = ov.font_px

    ov.apply_event(Event("final", 2, "Okay.", meta={"rev": 1, "vid": 1}))
    ov.apply_event(Event("translation", 2, "好。", meta={"rev": 1, "src_rev": 1, "attach_rev": 1}))
    ov._flush_dirty()
    ov._flush_layout()
    qapp.processEvents()
    assert ov.font_px == font
    assert ov._wipe_busy
    assert ov._wipe_anim is not None

    # 再等一拍（16ms 补拍就是在这里误杀的），幕帘必须还在
    QTest.qWait(40)
    qapp.processEvents()
    assert ov._wipe_busy or _visible(ov)[0].seg_id == 2
    assert _wait(qapp, lambda: not ov._wipe_busy, timeout_ms=2000)
    assert [r.seg_id for r in _visible(ov)] == [2]
    ov.close()
