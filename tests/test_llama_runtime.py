"""llama.cpp 运行时的进程复用与参数拼装（不启动真进程）。"""
from pathlib import Path

import pytest

from echobridge import llama_runtime
from echobridge.config import AppConfig
from echobridge.llama_runtime import ServerSpec


def _files(tmp_path):
    (tmp_path / "llama-server.exe").touch()
    (tmp_path / "model.gguf").touch()
    (tmp_path / "mmproj.gguf").touch()


def test_spec_reports_every_missing_file(tmp_path):
    spec = ServerSpec(bin=tmp_path / "nope.exe", model=tmp_path / "m.gguf", mmproj=tmp_path / "p.gguf")
    assert len(spec.missing()) == 3
    with pytest.raises(RuntimeError, match="找不到 llama.cpp 运行文件"):
        llama_runtime.LlamaServer(spec)


def test_args_cover_model_projection_context_and_threads(tmp_path):
    _files(tmp_path)
    spec = ServerSpec(bin=tmp_path / "llama-server.exe", model=tmp_path / "model.gguf",
                      mmproj=tmp_path / "mmproj.gguf", ctx=8192, threads=4, port=8123)
    args = spec.args(8123)
    assert args[0].endswith("llama-server.exe")
    assert args[args.index("--mmproj") + 1].endswith("mmproj.gguf")
    assert args[args.index("-m") + 1].endswith("model.gguf")
    assert args[args.index("-c") + 1] == "8192"
    assert args[args.index("-t") + 1] == "4"
    assert "--jinja" in args
    assert args[args.index("--port") + 1] == "8123"


def test_default_bin_and_model_root(tmp_path):
    cfg = AppConfig.from_dict({"asr": {"local_model_root": str(tmp_path)}})
    assert llama_runtime.server_bin(cfg) == tmp_path / "llamacpp-ab" / "llama-bin" / "llama-server.exe"
    assert llama_runtime.model_root(cfg) == tmp_path / "llamacpp-ab"
    assert llama_runtime.resolve_path(cfg, "", "x.gguf") == tmp_path / "llamacpp-ab" / "x.gguf"
    absolute = str(tmp_path / "elsewhere.gguf")
    assert llama_runtime.resolve_path(cfg, absolute, "x.gguf") == Path(absolute)


def test_same_spec_reuses_one_process_and_idles_out(tmp_path, monkeypatch):
    _files(tmp_path)
    started, stopped = [], []

    def start(self):
        started.append(self)
        self._proc = type("P", (), {"poll": staticmethod(lambda: None)})()
        return self

    monkeypatch.setattr(llama_runtime.LlamaServer, "start", start)
    monkeypatch.setattr(llama_runtime.LlamaServer, "stop",
                        lambda self: stopped.append(self) or setattr(self, "_proc", None))
    spec = ServerSpec(bin=tmp_path / "llama-server.exe", model=tmp_path / "model.gguf",
                      mmproj=tmp_path / "mmproj.gguf", idle_s=0.05)
    try:
        first = llama_runtime.acquire(spec)
        assert llama_runtime.acquire(spec) is first, "同一份 spec 只能有一个进程"
        assert len(started) == 1
        assert llama_runtime.peek(spec) is first
        llama_runtime.release(first)
        assert llama_runtime.acquire(spec) is first, "闲置窗口内应接回原进程"
        assert len(started) == 1
        llama_runtime.release(first)

        import time
        deadline = time.monotonic() + 2.0
        while llama_runtime.peek(spec) is not None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert llama_runtime.peek(spec) is None
        assert stopped, "闲置超时后应停掉进程"
    finally:
        llama_runtime.shutdown_all()


def test_release_never_starts_a_server(tmp_path):
    _files(tmp_path)
    spec = ServerSpec(bin=tmp_path / "llama-server.exe", model=tmp_path / "model.gguf")
    llama_runtime.release(None)  # 没起过服务时 close() 走到这里，不应报错
    assert llama_runtime.peek(spec) is None
