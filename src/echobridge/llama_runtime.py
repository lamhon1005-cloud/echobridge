"""llama.cpp 运行时：一个模型一个 `llama-server` 进程，识别与翻译共用。

为什么单独成一个模块：改完 Rumble 之后本地还剩两条 llama.cpp 链路——Qwen3-ASR
（认领 `/v1/audio/transcriptions`）和 Hy-MT3 翻译（认领 `/v1/chat/completions`）。
它们启动参数、健康检查、停机顺序完全一样，差别只有"带不带 mmproj"和"用哪个端点"。
再各写一遍就会变成"Rumble 改了 `-c`、翻译没改"这种对不齐。

**进程按 spec 复用**，不是按调用方。界面会在启动前预热一次本地翻译
（`ui/app.py::_sync_mt_light`），预热对象用完就 `close()`；如果 close 直接杀进程，
真正开跑时又要冷启一次（1–2 s），预热等于白做。所以这里用"释放 + 闲置回收"：
引用计数归零后留 `IDLE_STOP_S` 秒，期间任何一方 `acquire()` 都直接拿回同一个进程。

识别和翻译是两个模型，**两个进程**：llama-server 一个进程只加载一份权重
（b12811 的 router 模式要 `--models-dir`，是给多 LLM 切换用的，带不上 mmproj）。
"""
from __future__ import annotations

import atexit
from dataclasses import dataclass, field
import json
from pathlib import Path
import socket
import subprocess
import threading
import time
import urllib.request

#: 本机回环一律绕开系统代理：公司网关把 HTTP_PROXY 设成远端时，
#: `urlopen("http://127.0.0.1:...")` 会被转发出去，健康检查永远不就绪。
_LOCAL = urllib.request.build_opener(urllib.request.ProxyHandler({}))

#: 模型加载实测 1–2 秒（Rumble 1.07 s / Hy-MT3 1.8B 1.07 s）；给冷盘留足余量。
READY_TIMEOUT_S = 120.0
#: 引用归零后再留这么久。界面预热 → 用户点开始通常远小于这个间隔。
IDLE_STOP_S = 45.0


def server_bin(cfg) -> Path:
    """`llama-server.exe` 的位置：显式配置优先，否则 `<模型根目录>/llamacpp-ab/llama-bin`。"""
    configured = str(getattr(cfg.local_inference, "llama_bin", "") or "").strip()
    if configured:
        return Path(configured)
    return Path(cfg.asr.local_model_root) / "llamacpp-ab" / "llama-bin" / "llama-server.exe"


def model_root(cfg) -> Path:
    return Path(cfg.asr.local_model_root) / "llamacpp-ab"


def resolve_path(cfg, configured: str, default_name: str) -> Path:
    """GGUF 路径：显式配置优先，否则落在 `<模型根目录>/llamacpp-ab/<默认文件名>`。"""
    text = str(configured or "").strip()
    return Path(text) if text else model_root(cfg) / default_name


@dataclass(frozen=True)
class ServerSpec:
    """一个 llama-server 进程的完整身份。同一份 spec = 同一个进程。"""

    bin: Path
    model: Path
    mmproj: Path | None = None
    ctx: int = 4096
    threads: int = 0
    port: int = 0
    #: 追加参数（当前只有测试用得到）。
    extra: tuple[str, ...] = field(default=())
    #: 引用归零后再留多久。翻译常驻（15 分钟，和原来 Ollama 的 keep_alive 对齐），
    #: 识别用完就收（45 秒够界面预热与"停止后立刻重开"接手）。
    idle_s: float = IDLE_STOP_S

    def missing(self) -> list[str]:
        paths = [self.bin, self.model] + ([self.mmproj] if self.mmproj else [])
        return [str(p) for p in paths if not Path(p).is_file()]

    def key(self) -> tuple:
        return (str(self.bin), str(self.model), str(self.mmproj or ""),
                int(self.ctx), int(self.threads), int(self.port), self.extra, self.idle_s)

    def args(self, port: int) -> list[str]:
        args = [
            str(self.bin), "-m", str(self.model),
            "-c", str(int(self.ctx)), "--jinja",
            # **单槽位**：两个链路都是一个请求一个请求地发（识别 `_pool` 只有 1 个
            # 线程、翻译是单线程串行），llama.cpp 默认却开 4 个槽，每个槽各 8192
            # 上下文。多槽带来两个坏处：KV 内存翻四倍；请求按 LRU/LCP 轮转槽位，
            # **前缀缓存命中变得不确定**——同一句翻译一会儿 0.70 秒、一会儿 1.19 秒
            # （实测 Q4 档 6 次中位数差 0.49 秒），差的那 0.5 秒全花在重复预填充
            # 固定指令上。钉成 1 个槽后，固定前缀稳定命中，时延也不再抖。
            "--parallel", "1",
            # 转写端点不传采样参数；聊天端点每次请求自带，这里只是兜底。
            "--temp", "0",
            "--host", "127.0.0.1", "--port", str(int(port)),
        ]
        if self.mmproj:
            args[3:3] = ["--mmproj", str(self.mmproj)]
        if self.threads:
            args += ["-t", str(int(self.threads))]
        args += list(self.extra)
        return args


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _log_dir() -> Path:
    from .config import LOG_DIR

    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        return LOG_DIR
    except OSError:
        import tempfile

        return Path(tempfile.gettempdir())


class LlamaServer:
    """一个已启动（或正在启动）的 `llama-server`。不要直接 new，走 `acquire()`。"""

    def __init__(self, spec: ServerSpec):
        missing = spec.missing()
        if missing:
            raise RuntimeError("找不到 llama.cpp 运行文件：" + "、".join(missing))
        self.spec = spec
        self.port = int(spec.port or _free_port())
        self._proc: subprocess.Popen | None = None
        self._stop_timer: threading.Timer | None = None
        self._log_path = _log_dir() / f"llama-server-{self.port}.log"

    # ---- 生命周期 ----
    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "LlamaServer":
        if self._proc is not None and self._proc.poll() is None:
            return self
        log = open(self._log_path, "wb", buffering=0)
        try:
            self._proc = subprocess.Popen(
                self.spec.args(self.port), cwd=str(Path(self.spec.bin).parent),
                stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        finally:
            log.close()
        try:
            self._wait_ready(READY_TIMEOUT_S)
        except Exception:
            self.stop()
            raise
        return self

    def _wait_ready(self, timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self._proc is not None and self._proc.poll() is not None:
                raise RuntimeError(
                    f"llama-server 启动失败（退出码 {self._proc.returncode}），日志：{self._log_path}"
                )
            try:
                with _LOCAL.open(f"{self.base}/health", timeout=1) as resp:
                    if json.loads(resp.read()).get("status") == "ok":
                        return
            except Exception:
                pass
            time.sleep(0.2)
        raise RuntimeError(f"llama-server {timeout_s:.0f} 秒内没有就绪，日志：{self._log_path}")

    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def stop(self) -> None:
        if self._stop_timer is not None:
            self._stop_timer.cancel()
            self._stop_timer = None
        proc, self._proc = self._proc, None
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    # ---- 复用 ----
    def hold(self) -> None:
        """有人要用了：取消闲置回收。"""
        if self._stop_timer is not None:
            self._stop_timer.cancel()
            self._stop_timer = None

    def release(self) -> None:
        """调用方放手：留一段窗口给下一个调用方接手，再关。"""
        if not self.alive() or self._stop_timer is not None:
            return
        timer = threading.Timer(self.spec.idle_s, self._idle_stop)
        timer.daemon = True
        self._stop_timer = timer
        timer.start()

    def _idle_stop(self) -> None:
        with _lock:
            if _servers.get(self.spec.key()) is self:
                _servers.pop(self.spec.key(), None)
        self.stop()


_servers: dict[tuple, LlamaServer] = {}
_lock = threading.RLock()


def acquire(spec: ServerSpec) -> LlamaServer:
    """拿到 spec 对应的进程（没有就起一个）。同一个 spec 永远只有一份。"""
    with _lock:
        server = _servers.get(spec.key())
        if server is not None and server.alive():
            server.hold()
            return server
        server = LlamaServer(spec).start()
        _servers[spec.key()] = server
        return server


def peek(spec: ServerSpec) -> LlamaServer | None:
    """只看有没有活着的进程，不启动、不改变闲置计时。"""
    with _lock:
        server = _servers.get(spec.key())
        return server if server is not None and server.alive() else None


def release(server: LlamaServer | None) -> None:
    if server is not None:
        server.release()


def shutdown_all() -> None:
    with _lock:
        servers = list(_servers.values())
        _servers.clear()
    for server in servers:
        server.stop()


atexit.register(shutdown_all)
