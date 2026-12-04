import json
import threading

import numpy as np
import pytest

from echobridge.asr.factory import build_asr
from echobridge.config import AppConfig


@pytest.mark.parametrize("old,new", [
    ("hy-mt2:1.8b", "hy-mt3:1.8b"), ("hy-mt2:1.8b-fast", "hy-mt3:1.8b"),
    ("hy-mt2:7b", "hy-mt3:7b"), ("custom:latest", "custom:latest"),
])
def test_local_config_migration(tmp_path, old, new):
    """旧 Ollama 档原样加载：分节改名、标签升级、`-1` 哨兵丢掉。"""
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "ollama": {"model": old, "temperature": -1.0, "top_k": 20,
                   "profiles": {old: {"temperature": -1.0, "num_ctx": 8192, "think": False}}},
        "mt": {"provider": "ollama"},
        "google": {"access_token": "example"},
    }))
    cfg = AppConfig.load(path)
    assert cfg.local_mt.model == new
    assert cfg.mt.provider == "llamacpp"
    assert cfg.local_mt.temperature == 0.7, "旧档的 -1 = 模型默认，应落到模型卡推荐值"
    assert cfg.local_mt.top_k == 20
    params = cfg.local_mt.parameters(old)
    assert params.temperature == 0.7, "档案里的 -1 也要退回默认，别发给 llama.cpp"
    assert params.ctx == 8192
    assert cfg.google.access_token == "example"


def test_homepage_routes_and_local_settings(monkeypatch, tmp_path):
    from PySide6.QtWidgets import QApplication
    from echobridge.ui.panel import ControlPanel
    from echobridge.ui.settings import SettingsDialog
    from echobridge.mt.llama import build

    app = QApplication.instance() or QApplication([])
    cfg = AppConfig.from_dict({"asr": {"provider": "google"}, "mt": {"provider": "baidu"}})
    panel = ControlPanel(cfg)
    assert not panel.cmb_engine.model().item(panel.cmb_engine.findText("本地")).isEnabled()
    for combo in (panel.cmb_engine, panel.cmb_mt):
        for label in ("本地", "云端"):
            assert not combo.itemIcon(combo.findText(label)).isNull()
    assert panel.cmb_mt.findData("llamacpp") < 0
    assert panel.cmb_engine.findData("qwen3_asr") >= 0

    def choose(combo, value):
        assert combo.isEnabled()
        pos = combo.findData(value)
        assert pos >= 0
        combo.setCurrentIndex(pos)

    assert not panel.lab_engine.isHidden() and "百度翻译" in panel.lab_engine.text()
    choose(panel.cmb_mt, "local/hy-mt3:1.8b")
    assert panel.lab_engine.isHidden() and not panel.lab_engine.text()
    assert (cfg.asr.provider, cfg.mt.provider, cfg.local_mt.model) == ("google", "llamacpp", "hy-mt3:1.8b")
    assert panel.cmb_mt.currentData() == "local/hy-mt3:1.8b"
    choose(panel.cmb_engine, "rumble2_flash")
    choose(panel.cmb_mt, "local/hy-mt3:7b")
    assert (cfg.asr.provider, cfg.mt.provider, cfg.local_mt.model) == ("rumble2_flash", "llamacpp", "hy-mt3:7b")
    choose(panel.cmb_engine, "qwen3_asr")
    choose(panel.cmb_mt, "deepseek")
    assert (cfg.asr.provider, cfg.mt.provider) == ("qwen3_asr", "deepseek")
    assert panel.cmb_mt.currentData() == "deepseek"
    assert panel.cmb_engine.currentData() == "qwen3_asr"
    choose(panel.cmb_engine, "qwen_translate")
    assert not panel.cmb_mt.isEnabled()
    choose(panel.cmb_engine, "google")

    dlg = SettingsDialog(cfg)
    dlg.show()
    from PySide6.QtCore import Qt, QPoint
    from PySide6.QtTest import QTest

    group = dlg._nav_items["local_mt", cfg.local_mt.model].parent()
    dlg.navigation.scrollToItem(group)
    app.processEvents()
    rect = dlg.navigation.visualItemRect(group)
    arrow = QPoint(rect.left() - dlg.navigation.indentation() // 2, rect.center().y())
    for pos in (rect.center(), rect.center(), arrow, arrow):
        expanded = group.isExpanded()
        QTest.mouseClick(dlg.navigation.viewport(), Qt.LeftButton, pos=pos)
        assert group.isExpanded() != expanded

    def open_page(page, model=""):
        item = dlg._nav_items[page, model]
        if item.parent():
            item.parent().setExpanded(True)
        dlg.navigation.scrollToItem(item)
        QTest.mouseClick(dlg.navigation.viewport(), Qt.MouseButton.LeftButton,
                         pos=dlg.navigation.visualItemRect(item).center())
        assert dlg.navigation.currentItem() is item

    open_page("shared")
    dlg.local_parallel.setCurrentIndex(1)
    open_page("qwen3_asr")
    assert dlg.qwen_threads.isVisible() and not dlg.rumble_threads.isVisible()
    dlg.qwen_threads.setValue(3)
    dlg.ed_qwen_model.setText("custom/qwen.gguf")
    open_page("rumble2_flash")
    assert dlg.rumble_threads.isVisible() and not dlg.qwen_threads.isVisible()
    dlg.rumble_threads.setValue(2)
    dlg.ed_rumble_model.setText("F:/models/rumble.gguf")
    open_page("local_mt", "hy-mt3:7b")
    assert dlg.mt_threads.isVisible() and not dlg.local_parallel.isVisible()
    dlg.mt_threads.setValue(3)
    dlg.mt_temperature.setValue(0.25)
    dlg.ed_mt_gguf.setText("F:/models/mt7b.gguf")
    open_page("local_mt", "hy-mt3:1.8b")
    dlg.mt_temperature.setValue(0.45)
    dlg.mt_k.setValue(20)
    dlg.mt_p.setValue(0.60)
    dlg.mt_penalty.setValue(1.05)
    open_page("mt", "deepseek")
    assert dlg.ed_deepseek_key.isVisible() and not dlg.mt_threads.isVisible()
    open_page("asr", "aliyun")
    assert dlg.ed_ali_ak.isVisible() and not dlg.ed_deepseek_key.isVisible()
    open_page("local_mt", "hy-mt3:7b")
    assert dlg.mt_temperature.value() == 0.25
    assert dlg.ed_mt_gguf.text() == "F:/models/mt7b.gguf"
    dlg._collect(cfg)
    assert (cfg.asr.provider, cfg.mt.provider) == ("google", "deepseek")
    path = tmp_path / "config.json"
    cfg.save(path)
    cfg = AppConfig.load(path)
    assert (cfg.local_inference.qwen_threads, cfg.local_inference.rumble_threads) == (3, 2)
    assert cfg.local_inference.llama_qwen_model == "custom/qwen.gguf"
    assert cfg.local_inference.llama_model == "F:/models/rumble.gguf"
    assert cfg.local_mt.model == "hy-mt3:7b"
    assert cfg.local_mt.files["hy-mt3:7b"] == "F:/models/mt7b.gguf"
    assert cfg.local_mt.parameters("hy-mt3:1.8b").temperature == 0.45
    assert cfg.local_inference.parallel
    mt = build(cfg)
    try:
        payload = mt.chat_payload("Hello.")
        assert payload["model"] == "hy-mt3:7b"
        assert payload["max_tokens"] == 4096
        assert payload["temperature"] == 0.25
        assert payload["top_k"] == 20
    finally:
        mt.close()
        cfg.local_mt.model = "hy-mt3:1.8b"
        small = build(cfg)
        try:
            request = small.chat_payload("Test.")
            assert request["temperature"] == 0.45
            assert (request["top_k"], request["top_p"], request["repeat_penalty"]) == (20, 0.6, 1.05)
        finally:
            small.close()
        dlg.close()
        panel.close()


@pytest.mark.parametrize("provider", ["qwen3_asr", "rumble2_flash"])
def test_final_survives_next_segment_and_stop(tmp_path, monkeypatch, provider):
    """两条本地路线共用同一套"晚到定稿也不能丢"的契约。"""
    _fake_llamacpp(tmp_path)
    cfg = AppConfig.from_dict({"asr": {"provider": provider, "local_model_root": str(tmp_path)}})
    errors, finals = [], []
    asr = build_asr(cfg, errors.append)
    gate = threading.Event()

    def decode(frames):
        assert gate.wait(3)
        return str(int(frames[0][0]))

    monkeypatch.setattr(asr, "_decode", decode)
    asr.bind_final_sink(lambda *args: finals.append(args))
    try:
        for seg in (1, 2):
            block = np.array([seg], dtype=np.float32)
            assert asr.accept(block) == ""
            block.fill(0)
            assert asr.take_final(seg) is None
            asr.reset()
            asr.end_segment(seg)
        assert asr.pending_final_ids() == {1, 2}
    finally:
        gate.set()
        asr.close()
    assert not errors
    assert finals == [(1, "1", ""), (2, "2", "")]
    assert asr.pending_final_ids() == set()


# ---------------------------------------------------------------- llama-server 后端
def _fake_llamacpp(tmp_path):
    """三件套 + Qwen 两个 GGUF（空文件即可，只有文件存在性检查会看它们）。"""
    root = tmp_path / "llamacpp-ab"
    (root / "llama-bin").mkdir(parents=True)
    (root / "llama-bin" / "llama-server.exe").touch()
    for name in ("Rumble-2-Flash-AD-Q5_K_M.gguf", "mmproj-Rumble-2-Flash-Q8_0.gguf",
                 "Qwen3-ASR-1.7B-Q8_0.gguf", "mmproj-Qwen3-ASR-1.7B-Q8_0.gguf"):
        (root / name).touch()
    return root


def test_local_asr_is_llama_cpp_only(tmp_path):
    """本地识别只走 llama.cpp：缺一个文件直接报错，不悄悄退回 fp32。

    fp32 那条路同段慢 2.4 倍（4.07 s vs 2.31 s），而且 Qwen 要常驻 4.4 GB。
    留一条静默降级只会让人以为"今天怎么这么慢"，所以宁可启动失败。
    """
    from echobridge.asr.local import LlamaServerAsr

    for provider in ("rumble2_flash", "qwen3_asr"):
        cfg = AppConfig.from_dict({"asr": {"provider": provider, "local_model_root": str(tmp_path)}})
        with pytest.raises(RuntimeError, match="llama.cpp"):
            LlamaServerAsr(cfg, None)

    _fake_llamacpp(tmp_path)
    rumble = LlamaServerAsr(AppConfig.from_dict(
        {"asr": {"provider": "rumble2_flash", "local_model_root": str(tmp_path)}}), None)
    qwen = LlamaServerAsr(AppConfig.from_dict(
        {"asr": {"provider": "qwen3_asr", "local_model_root": str(tmp_path)}}), None)
    try:
        assert rumble.model_path.name == "Rumble-2-Flash-AD-Q5_K_M.gguf"
        assert rumble.mmproj_path.name == "mmproj-Rumble-2-Flash-Q8_0.gguf"
        assert qwen.model_path.name == "Qwen3-ASR-1.7B-Q8_0.gguf"
        assert qwen.mmproj_path.name == "mmproj-Qwen3-ASR-1.7B-Q8_0.gguf"
        assert qwen.spec.mmproj is not None
        assert qwen._iso in ("zh", "en", ""), "语种要落成 ISO 码（或空 = 自动）"
    finally:
        rumble.close()
        qwen.close()


def test_llama_server_decode_strips_language_prefix(tmp_path):
    """转写端点回的 `language Chinese<asr_text>…` 必须剥掉，且语种传 ISO 码。

    实测 b12811：`language=Chinese` 会被忽略（前缀留在正文里），`language=zh` 才是纯文本。
    这里连的是本地假服务，只验协议：字段名、ISO 码、前缀清理。
    """
    import http.server
    import json as _json

    from echobridge.asr.local import LlamaServerAsr

    seen = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length).decode("utf-8", "replace")
            seen["path"] = self.path
            seen["fields"] = {k: v for k, v in (("language", "zh"), ("temperature", "0")) if f'name="{k}"' in body}
            payload = _json.dumps({"text": "language Chinese<asr_text>你好，世界。"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    class FakeServer:
        base = ""

        @staticmethod
        def alive():
            return True

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _fake_llamacpp(tmp_path)
    cfg = AppConfig.from_dict({"asr": {"provider": "rumble2_flash", "local_model_root": str(tmp_path)}})
    cfg.mt.source_lang = "zh"
    asr = LlamaServerAsr(cfg, None)
    fake = FakeServer()
    fake.base = f"http://127.0.0.1:{server.server_port}"
    try:
        asr._server = fake
        text = asr._decode([np.zeros(16000, dtype=np.float32)])
    finally:
        asr._server = None
        asr.close()
        server.shutdown()
    assert text == "你好，世界。"
    assert seen["path"] == "/v1/audio/transcriptions"
    assert seen["fields"].get("language") == "zh", "语种必须按 ISO 码传"


def test_rumble_streams_before_response_ends_and_discards_old_tokens(tmp_path, monkeypatch):
    from email.message import Message
    from types import SimpleNamespace
    from echobridge.asr import local

    _fake_llamacpp(tmp_path)
    cfg = AppConfig.from_dict({"asr": {"provider": "rumble2_flash", "local_model_root": str(tmp_path)}})
    cfg.mt.source_lang = "en"
    asr = build_asr(cfg)
    asr._server = SimpleNamespace(base="http://127.0.0.1:12345")
    received, release = threading.Event(), threading.Event()
    finals = []

    class Response:
        headers = Message()
        headers["Content-Type"] = "text/event-stream"

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def __iter__(self):
            yield b'data: {"type":"transcript.text.delta","delta":"First pass"}'
            received.set()
            assert release.wait(3)
            yield b'data: {"type":"transcript.text.delta","delta":" stale"}'

    def open_request(request, timeout):
        assert b'name="stream"\r\n\r\ntrue' in request.data
        assert b"RIFF" in request.data
        return Response()

    monkeypatch.setattr(local._LOCAL, "open", open_request)
    monkeypatch.setattr(asr, "_decode", lambda frames: f"final {sum(len(f) for f in frames)}")
    asr.bind_final_sink(lambda *args: finals.append(args))
    size = round(asr.rate * asr.first_preview_s)
    try:
        asr.accept(np.zeros(size))
        assert received.wait(3)
        assert asr.accept(np.zeros(1)) == "First pass"
        asr.take_final(1)
        asr.reset()
        asr.end_segment(1)
        release.set()
        asr._preview_job.result(timeout=3)
        assert asr.accept(np.zeros(1)) == ""
    finally:
        release.set()
        asr._server = None
        asr.close()
    assert finals == [(1, f"final {size + 1}", "")]
