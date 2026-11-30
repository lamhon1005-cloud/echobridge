"""本地翻译（llama.cpp）的协议、队列优先级与状态灯。

不启动真的 `llama-server`：进程管理由 `test_llama_runtime.py` 覆盖，
这里只盯"请求怎么发、SSE 怎么解、界面读哪几个字段"。
"""
import json

import httpx
import pytest

from echobridge.config import AppConfig
from echobridge.engine import Engine
from echobridge.events import Event
from echobridge.mt.base import TranslationError
from echobridge.mt.factory import build_translator


class FakeServer:
    base = "http://127.0.0.1:18080"

    def __init__(self):
        self.released = 0

    def alive(self):
        return True

    def release(self):
        self.released += 1


def _sse(*deltas, finish=None):
    lines = []
    for delta in deltas:
        packet = {"choices": [{"delta": {"content": delta}, "finish_reason": None}]}
        lines.append("data: " + json.dumps(packet, ensure_ascii=False))
    lines.append("data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": finish or "stop"}]}))
    lines.append("data: [DONE]")
    return "\n\n".join(lines) + "\n\n"


def _translator(monkeypatch, handler, **cfg):
    monkeypatch.setattr("echobridge.mt.llama.llama_runtime.acquire", lambda spec: FakeServer())
    cfg = AppConfig.from_dict({
        "mt": {"provider": "llamacpp", "source_lang": "en", "target_lang": "zh", **cfg.pop("mt", {})},
        **cfg,
    })
    translator = build_translator(cfg)
    translator._server = FakeServer()
    translator._client.close()
    translator._client = httpx.Client(transport=httpx.MockTransport(handler),
                                     base_url=translator._server.base, trust_env=False)
    return translator, cfg


def test_stream_uses_llama_chat_endpoint_and_keeps_prompt(monkeypatch):
    seen = {}

    def respond(request):
        seen["url"] = str(request.url)
        seen["payload"] = json.loads(request.content)
        return httpx.Response(200, text=_sse("营收", "下降。"))

    translator, _ = _translator(monkeypatch, respond,
                                local_mt={"model": "hy-mt3:7b", "context_turns": 2})
    try:
        previews = []
        final = translator.translate_stream(
            "Revenue fell.", [("gross margin", "毛利率")], on_progress=previews.append,
        )
    finally:
        translator.close()

    assert seen["url"] == "http://127.0.0.1:18080/v1/chat/completions"
    assert seen["payload"]["model"] == "hy-mt3:7b"
    assert seen["payload"]["stream"] is True
    assert seen["payload"]["max_tokens"] == 4096
    assert seen["payload"]["temperature"] == 0.7
    assert seen["payload"]["top_k"] == 20 and seen["payload"]["top_p"] == 0.6
    message, = seen["payload"]["messages"]
    assert "简体中文" in message["content"]
    assert "gross margin → 毛利率" in message["content"]
    assert message["content"].endswith("Revenue fell.")
    assert previews == ["营收", "营收下降。"]
    assert final == "营收下降。"
    assert translator._server is None


@pytest.mark.parametrize(("status", "body", "error"), [
    (404, '{"error":"model not found"}', "找不到模型"),
    (200, 'data: {"choices":[{"delta":{"content":"半句"},"finish_reason":null}]}\n\n', "提前结束"),
    (200, _sse("半句", finish="length"), "长度上限"),
])
def test_translation_errors(monkeypatch, status, body, error):
    translator, _ = _translator(monkeypatch, lambda request: httpx.Response(status, text=body))
    try:
        with pytest.raises(TranslationError, match=error):
            translator.translate("测试。")
    finally:
        translator.close()


def test_warmup_reuses_one_server_for_ui_preload_and_engine(monkeypatch):
    acquired, released = [], []
    monkeypatch.setattr("echobridge.mt.llama.llama_runtime.acquire",
                        lambda spec: acquired.append(spec) or FakeServer())
    monkeypatch.setattr("echobridge.mt.llama.llama_runtime.release",
                        lambda server: released.append(server))
    cfg = AppConfig.from_dict({"mt": {"provider": "llamacpp"}})
    preload = build_translator(cfg)
    assert preload.warmup() and preload.warmup()
    assert len(acquired) == 1, "预热两次只该起一个进程"
    preload.close()
    engine = build_translator(cfg)
    assert engine.warmup()
    assert len(acquired) == 2 and acquired[0].model == acquired[1].model
    engine.close()
    assert len(released) == 2


def test_final_has_priority_over_pending_local_drafts():
    cfg = AppConfig.from_dict({"mt": {"provider": "llamacpp"}})
    engine = Engine(cfg, lambda event: None)
    engine._mt = build_translator(cfg)
    engine._accept_finals = True
    try:
        engine._enqueue_draft(1, "We will discuss coronary artery disease", rev=0)
        assert engine._mtq.qsize() == 1
        source = "We will discuss coronary artery disease today."
        engine._enqueue_mt(1, source, rev=1)
        engine._enqueue_draft(2, "It is a common form of heart disease", rev=0)
        assert engine._mtq.empty()
        assert engine._feeder_step()
        assert engine._take_mt(0)[:3] == (1, source, False)
        engine._enqueue_draft(2, "It is a common form of heart disease", rev=0)
        assert engine._mtq.empty()
    finally:
        engine._mt.close()


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication(["echobridge-test", "-platform", "offscreen"])


def test_warm_light_tracks_selected_model_and_stays_green_after_idle(qapp, monkeypatch):
    from PySide6.QtCore import QTimer
    from echobridge import llama_runtime
    from echobridge.ui import app
    from echobridge.ui.panel import ControlPanel

    cfg = AppConfig.from_dict({"mode": "interp", "asr": {"provider": "google"},
                               "mt": {"provider": "llamacpp"}})
    window = app.Application.__new__(app.Application)
    window.panel = ControlPanel(cfg)
    window.cfg = cfg
    window._local_mt_target = None
    window._local_mt_generation = 0
    window._local_mt_needs_preload = False
    window._local_mt_warm = False
    window._local_mt_timer = QTimer(window.panel)
    pending = []
    monkeypatch.setattr(app, "run_background", lambda parent, work, done: pending.append((work, done)))
    state = {"up": True, "resident": True}
    monkeypatch.setattr(llama_runtime, "acquire",
                        lambda spec: FakeServer() if state["up"] else (_ for _ in ()).throw(RuntimeError("no bin")))
    monkeypatch.setattr(llama_runtime, "release", lambda server: None)
    monkeypatch.setattr(llama_runtime, "peek",
                        lambda spec: FakeServer() if state["resident"] else None)
    light = window.panel.local_mt_light
    try:
        window._sync_local_mt_light()
        assert not light.isHidden() and "预热中" in light.text()
        old_work, old_done = pending.pop()
        cfg.local_mt.model = "hy-mt3:7b"
        window._sync_local_mt_light()
        old_done(old_work())
        assert "预热中" in light.text() and "7b" in light.toolTip()

        done = pending.pop()[1]
        done(False)
        assert "未就绪" in light.text()
        red = light.styleSheet()

        state["up"] = True
        window._check_local_mt()
        work, done = pending.pop()
        done(work())
        assert "已就绪" in light.text() and light.styleSheet() != red

        # 空闲回收（peek 拿不到进程）不该把状态翻红：下一条请求会自己拉起。
        state["resident"] = False
        window._check_local_mt()
        work, done = pending.pop()
        done(work())
        assert "已就绪" in light.text()

        cfg.mode = "asr"
        window._sync_local_mt_light()
        assert light.isHidden() and not window._local_mt_timer.isActive()
    finally:
        window.panel.close()


def test_main_panel_renders_local_preview_and_keeps_final(qapp, monkeypatch):
    from echobridge.ui.panel import ControlPanel, SegmentItem

    cfg = AppConfig.from_dict({"asr": {"provider": "google"}, "mt": {"provider": "llamacpp"}})
    panel = ControlPanel(cfg)
    painted = []
    set_target = SegmentItem.set_target

    def record(item, text, **kwargs):
        painted.append(text)
        return set_target(item, text, **kwargs)

    monkeypatch.setattr(SegmentItem, "set_target", record)
    try:
        source = "We will discuss coronary artery disease."
        panel.apply_event(Event("final", 1, source, meta={"rev": 1, "seq": 1}))
        preview = Event("draft_translation", 1, "我们将讨论", meta={
            "stream_preview": 1, "seq": 2, "src_rev": 1, "cover_text": source,
        })
        panel.apply_event(preview)
        panel._flush_dirty()
        assert painted[-1] == "我们将讨论"
        assert 1 not in panel._dst_raw

        final = "我们将讨论冠状动脉疾病。"
        panel.apply_event(Event("translation", 1, final, meta={"rev": 1, "seq": 3}))
        panel.apply_event(Event("draft_translation", 1, "", meta={"stream_end": 1}))
        panel.apply_event(preview)
        panel._flush_dirty()
        assert painted[-1] == final
    finally:
        panel.close()

@pytest.mark.parametrize("asr", ["google", "rumble2_flash", "qwen3_asr"])
def test_local_mt_hy_keeps_a_multisentence_preview_until_its_replacement(qapp, asr):
    from echobridge.ui.overlay import Overlay
    from echobridge.ui.panel import ControlPanel

    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider, cfg.mt.provider = asr, "llamacpp"
    cfg.ui.motion = "off"
    panel, overlay = ControlPanel(cfg), Overlay(cfg)
    source = "Pressure is rising. Close the valve."
    coverage = {"cover_text": source, "src_rev": 1}

    def send(kind, text, **meta):
        for view in (panel, overlay):
            view.apply_event(Event(kind, 1, text, meta=meta))
            view._flush_dirty()

    def check(expected):
        for view in (panel, overlay):
            texts = [row.dst.text() for row in view._blocks[1]]
            assert "".join(t for t in texts if t != "…") == expected

    try:
        send("final", source, rev=1)
        send("draft_translation", "压力正在", seq=2, stream_preview=1, **coverage)
        check("压力正在")
        send("draft_translation", "压力正在上升", seq=3, stream_preview=1, **coverage)
        send("draft_translation", "", stream_end=1)
        check("压力正在上升")
        assert 1 not in panel._dst_raw and 1 not in overlay._dst_raw
        send("draft_translation", "气压", seq=4, stream_preview=2, **coverage)
        check("压力正在上升")
        send("draft_translation", "压力正在上升。请关", seq=5, stream_preview=2, **coverage)
        assert [r.dst.text() for r in panel._blocks[1]] == ["压力正在上升。", "请关"]
        assert [r.caption[2] for r in overlay._blocks[1]] == ["压力正在上升。", "请关"]
        send("draft_translation", "压力正在上升。请关", seq=6, **coverage)
        send("draft_translation", "请", seq=7, stream_preview=2, **coverage)
        check("压力正在上升。请关")
        final = "气压在上升。请关闭阀门。"
        send("translation", final, seq=8, **coverage)
        send("draft_translation", "", stream_end=2)
        send("draft_translation", "旧草稿", seq=6, stream_preview=2, **coverage)
        check(final)
        send("final", "Open the valve.", rev=2)
        assert panel._blocks[1][0].dst.text() == ""
        assert overlay._blocks[1][0].caption[2] == "…"
    finally:
        panel.close()
        overlay.close()


@pytest.mark.parametrize("asr", ["google", "rumble2_flash", "qwen3_asr"])
def test_local_mt_corrected_source_and_translation_change_together(qapp, asr):
    from echobridge.ui.overlay import Overlay
    from echobridge.ui.panel import ControlPanel

    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider, cfg.mt.provider = asr, "llamacpp"
    panel, overlay = ControlPanel(cfg), Overlay(cfg)
    old, new = "Pressure is rising.", "Pressure is falling."

    def send(kind, text, **meta):
        for view in (panel, overlay):
            view.apply_event(Event(kind, 1, text, meta=meta))
            view._flush_dirty()

    def check_pair(source, target):
        for view in (panel, overlay):
            row, = view._blocks[1]
            assert row.src.text() == source
            assert row.dst.text() == target

    try:
        send("partial", old, vid=1)
        send("draft_translation", "气压上升", stream_preview=1, seq=1, cover_text=old)
        send("partial", new, vid=2)
        check_pair(old, "气压上升")
        send("draft_translation", "气压下降", stream_preview=2, seq=2, cover_text=new)
        check_pair(new, "气压下降")
        send("final", old, rev=1, vid=3)
        check_pair(new, "气压下降")
        for view in (panel, overlay):
            view._draft_handoff.expire(1)
            assert view._blocks[1][0].src.text() == old
            assert view._blocks[1][0].dst.text() in ("", "…")
    finally:
        panel.close()
        overlay.close()


def test_google_hy_overlapping_rows_keep_their_previews(qapp):
    from echobridge.ui.overlay import Overlay
    from echobridge.ui.panel import ControlPanel

    cfg = AppConfig.from_dict({"asr": {"provider": "google"}, "mt": {"provider": "llamacpp"}})
    panel, overlay = ControlPanel(cfg), Overlay(cfg)
    a, b = "The deadline is Friday.", "The doors are open."

    def send(kind, row, text, **meta):
        for view in (panel, overlay):
            view.apply_event(Event(kind, row, text, meta=meta))
            view._flush_dirty()

    def check(row, src, dst):
        for view in (panel, overlay):
            block, = view._blocks[row]
            assert (block.src.text(), block.dst.text()) == (src, dst)

    try:
        send("partial", 1, a, seg=10)
        send("draft_translation", 1, "截止日期", stream_preview=1, seq=1, cover_text=a)
        send("draft_translation", 1, "", stream_end=1)
        send("partial", 2, b, seg=11)
        send("draft_translation", 2, "大门", stream_preview=2, seq=1, cover_text=b)
        check(1, a, "截止日期")
        check(2, b, "大门")
        send("draft_translation", 1, "旧", stream_preview=3, seq=2, cover_text="The price is higher.")
        check(1, a, "截止日期")
        send("final", 1, a, rev=1, seg=10)
        send("translation", 1, "截止日期是周五。", cover_rev=1, seq=3, cover_text=a)
        corrected = "The deadline is Thursday."
        send("final", 1, corrected, rev=2, seg=10)
        check(1, a, "截止日期是周五。")
        send("translation", 1, "截止日期是周四。", cover_rev=2, seq=4, cover_text=corrected)
        check(1, corrected, "截止日期是周四。")
        send("retract", 1, "")
        send("draft_translation", 1, "旧", stream_preview=4, seq=5, cover_text=a)
        assert 1 not in panel._blocks and 1 not in overlay._blocks
        check(2, b, "大门")
    finally:
        panel.close()
        overlay.close()


@pytest.mark.parametrize("streaming", [False, True])
def test_google_repunctuation_preserves_hy_translation(qapp, streaming):
    from echobridge.ui.overlay import Overlay
    from echobridge.ui.panel import ControlPanel

    cfg = AppConfig.from_dict({"asr": {"provider": "google"}, "mt": {"provider": "llamacpp"}})
    before = "Northwind Capital raised its Series, be at a 1.2 billion"
    after = "Northwind Capital raised its Series. Be at a 1.2 billion dollar valuation"
    target = "北风资本融资"
    meta = {"cover_text": before, "seq": 1}
    if streaming:
        meta["stream_preview"] = 1
    for view in (ControlPanel(cfg), Overlay(cfg)):
        try:
            view.apply_event(Event("partial", 1, before, meta={"seg": 1}))
            view.apply_event(Event("draft_translation", 1, target, meta=meta))
            view._flush_dirty()
            view.apply_event(Event("partial", 1, after, meta={"seg": 1}))
            view._flush_dirty()
            assert after == " ".join(r.src.text().replace("\n", " ").strip() for r in view._blocks[1])
            assert target == "".join(r.dst.text().strip() for r in view._blocks[1])
        finally:
            view.close()


def test_google_interim_sentence_break_does_not_move_the_live_tail(qapp):
    from echobridge.ui.overlay import Overlay
    from echobridge.ui.panel import ControlPanel

    cfg = AppConfig.from_dict({"asr": {"provider": "google"}, "mt": {"provider": "llamacpp"}})
    cfg.ui.motion = "off"
    for view in (ControlPanel(cfg), Overlay(cfg)):
        try:
            view.apply_event(Event("final", 1, "Previous sentence.", meta={"rev": 1}))
            for text in ("The price fell. If sales recover", "The price fell, if sales recover",
                         "The price fell. If sales recover tomorrow"):
                view.apply_event(Event("partial", 2, text, meta={"seg": 2}))
                view._flush_dirty()
                assert len(view._blocks[2]) == 1
                assert view._blocks[2][0].src.text().replace("\n", " ") == text
            view.apply_event(Event("final", 2, text, meta={"seg": 2, "rev": 1}))
            assert len(view._blocks[2]) == 2
        finally:
            view.close()


def test_hy_overlay_shorter_final_keeps_translation_in_place(qapp):
    from PySide6.QtCore import QPoint
    from echobridge.ui.overlay import Overlay

    cfg = AppConfig.from_dict({"asr": {"provider": "google"}, "mt": {"provider": "llamacpp"}})
    cfg.ui.overlay_width, cfg.ui.overlay_height, cfg.ui.motion = 850, 420, "off"
    view = Overlay(cfg)
    try:
        view.show()
        qapp.processEvents()
        source = "Check the readings."
        view.apply_event(Event("final", 1, source, meta={"rev": 1}))
        heights, positions = [], []
        for seq, (kind, target) in enumerate((
            ("draft_translation", "核对"), ("draft_translation", "请逐项核对设备上显示的读数。" * 6),
            ("translation", "请核对读数。"),
        ), 1):
            view.apply_event(Event(kind, 1, target, meta={"seq": seq, "cover_text": source}))
            view._flush_dirty()
            view._flush_layout()
            qapp.processEvents()
            row, = view._visible_rows()
            heights.append(row.dst.height())
            positions.append(row.dst.mapTo(view, QPoint()).y())
        assert heights[1] > heights[2]
        assert positions[2] <= positions[1] <= positions[0]
        assert row.dst.text() == "请核对读数。"
    finally:
        view.close()


def test_google_hy_live_panel_follows_wrapping_unless_reading_history(qapp):
    from echobridge.ui.panel import ControlPanel

    cfg = AppConfig.from_dict({"asr": {"provider": "google"}, "mt": {"provider": "llamacpp"}})
    cfg.ui.motion = "soft"
    panel = ControlPanel(cfg)
    try:
        panel.resize(900, 620)
        panel.show()
        qapp.processEvents()
        for row in range(1, 25):
            panel.apply_event(Event("final", row, "Previous sentence.", meta={"rev": 1}))
            panel.apply_event(Event("translation", row, "先前的会议字幕。", meta={"seq": 1}))
            qapp.processEvents()
        bar = panel.scroll.verticalScrollBar()
        assert bar.maximum() > 0 and bar.value() == bar.maximum()
        panel.apply_event(Event("partial", 25, "This sentence continues."))
        panel._flush_dirty()
        qapp.processEvents()
        maximum = bar.maximum()
        panel.apply_event(Event("partial", 25, "This sentence continues. " * 6))
        panel._flush_dirty()
        assert bar.maximum() > maximum and bar.value() == bar.maximum()
        bar.setValue(0)
        panel.apply_event(Event("partial", 25, "This sentence continues. " * 8))
        panel._flush_dirty()
        qapp.processEvents()
        assert bar.value() == 0
    finally:
        panel.close()
