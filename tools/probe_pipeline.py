"""管线探针：量化三个「日志第 21 节」提到的时序问题，不依赖任何网络与模型。

跑法：
    PYTHONPATH=src .venv/Scripts/python.exe tools/probe_pipeline.py

输出三行 JSON，便于改前改后逐项对照：
  stop_flush   点停止时，最后一句有没有落句
  cold_start   识别器首帧阻塞时，主循环积压多少毫秒
  drop_visible 队列溢出后，有没有可观测的丢帧计数
"""

from __future__ import annotations

import json
import threading
import time

import numpy as np

from echobridge.config import AppConfig
from echobridge.drain import stop_and_wait
from echobridge.engine import Engine


def tone(ms: int, amp: float = 0.12, sr: int = 16000) -> np.ndarray:
    n = int(sr * ms / 1000)
    t = np.arange(n) / sr
    return (amp * np.sin(2 * np.pi * 440 * t)).astype(np.float32)


class EchoAsr:
    """同步识别器：收到 0.3 秒音频后开始吐同一段文本。"""

    name = "echo"

    def __init__(self) -> None:
        self.heard = 0
        self._text = ""

    def reset(self) -> None:
        self._text = ""

    def set_segment(self, _seg_id: int) -> None:
        pass

    def accept(self, samples: np.ndarray) -> str:
        self.heard += samples.size
        if self.heard > 16000 * 0.3:
            self._text = "这是一句测试文本"
        return self._text

    def result(self) -> str:
        return self._text

    @property
    def last_decode_ms(self) -> float:
        return 0.0


class SlowOpenAsr(EchoAsr):
    """旧形状：第一次 accept 里同步建连，1 秒。"""

    def __init__(self) -> None:
        super().__init__()
        self._opened = False

    def accept(self, samples: np.ndarray) -> str:
        if not self._opened:
            self._opened = True
            time.sleep(1.0)
        return super().accept(samples)


class WarmOpenAsr(EchoAsr):
    """新形状：warmup 在后台建连，accept 永不阻塞（未就绪就入缓存）。"""

    def __init__(self) -> None:
        super().__init__()
        self._ready = False
        self.queued = 0

    def warmup(self, seconds: float = 0.0) -> float:
        def work() -> None:
            time.sleep(1.0)
            self._ready = True

        threading.Thread(target=work, daemon=True).start()
        return 0.0

    def accept(self, samples: np.ndarray) -> str:
        if not self._ready:
            self.queued += samples.size
            return ""
        return super().accept(samples)


class SlowFinalAsr(EchoAsr):
    """旧形状：落句时同步等 1.3 秒定稿（result() 里空转）。"""

    def result(self) -> str:
        time.sleep(1.3)
        return ""


class AsyncFinalAsr(EchoAsr):
    """新形状：take_final 立刻返回 None，真定稿后来回调改写。"""

    def bind_final_sink(self, cb) -> None:
        self._sink = cb

    def take_final(self, seg_id: int):
        return None          # 这一刻还没有定稿，但绝不阻塞主循环

    def result(self) -> str:
        raise AssertionError("有 take_final 时不该再走同步等待")


def _run_finalize_wait(asr_factory) -> dict:
    cfg = AppConfig()
    cfg.asr.provider = "null"
    cfg.mt.provider = "passthrough"
    eng = Engine(cfg, lambda e: None)
    eng.prepare()
    eng._asr = asr_factory()
    eng._translate = False
    eng.start(capture=False)

    peak = 0
    done = threading.Event()

    def monitor() -> None:
        nonlocal peak
        while not done.is_set():
            peak = max(peak, eng._q.qsize())
            time.sleep(0.01)

    threading.Thread(target=monitor, daemon=True).start()

    sig = np.concatenate([tone(700), np.zeros(int(16000 * 0.9), dtype=np.float32), tone(700)])
    n = cfg.audio.block_frames
    t0 = time.perf_counter()
    for i in range(0, sig.size, n):
        eng.push(sig[i : i + n])
        time.sleep(n / 16000)
    fed = time.perf_counter() - t0
    deadline = time.perf_counter() + 4
    while time.perf_counter() < deadline and eng._q.qsize() > 0:
        time.sleep(0.02)
    drained = time.perf_counter() - t0
    done.set()
    stop_and_wait(eng)
    return {
        "fed_ms": round(fed * 1000),
        "drained_ms": round(drained * 1000),
        "peak_backlog_ms": peak * cfg.audio.block_ms,
        "lag_max_ms": round(eng.lag_ms_max),
    }


def probe_finalize_wait() -> dict:
    return {
        "sync_wait": _run_finalize_wait(SlowFinalAsr),
        "async_take": _run_finalize_wait(AsyncFinalAsr),
    }


def probe_azure_finalize() -> dict:
    """Azure 只识别：同一个状态，两种落句方式各花多久。

    这一家原来还有个硬 bug：result() 结尾返回未定义的 `out`，每次落句都 NameError，
    等于从来没成功交付过。修完顺便把 1.6 秒的空等换成非阻塞取件。
    """
    from echobridge.asr.azure_speech import AzureSpeechAsr

    def bare():
        a = object.__new__(AzureSpeechAsr)
        a._lock = threading.Lock()
        a._partial = ""
        a._finals = []
        a._samples = 0
        a._decode_ms = 0.0
        a._closed = False
        a._rearm_at = 0.0
        a._sdk = type("S", (), {"ResultReason": type("R", (), {"RecognizedSpeech": "r", "NoMatch": "n"})})()
        a.on_error = lambda m: None
        a._seg = 0
        a._sent_ms = 0.0
        a._offset_base = 0.0
        a._last_offset_ms = -1.0
        a._seg_marks = {}
        a._closed_segs = set()
        a._late = {}
        a._sink = None
        a._stream = type("W", (), {"write": lambda self, b: None})()
        return a

    a = bare()
    a.set_segment(1)
    a._partial = "各位同事"
    t0 = time.perf_counter()
    got = a.take_final(1)
    async_ms = (time.perf_counter() - t0) * 1000

    b = bare()
    b.set_segment(1)
    b._partial = "各位同事"
    t1 = time.perf_counter()
    b.result()
    sync_ms = (time.perf_counter() - t1) * 1000

    return {
        "take_final_ms": round(async_ms, 1),
        "take_final_text": got[0] if got else "",
        "old_result_ms": round(sync_ms, 1),
    }


def probe_stop_flush() -> dict:
    cfg = AppConfig()
    cfg.asr.provider = "null"
    cfg.mt.provider = "passthrough"
    events = []
    eng = Engine(cfg, events.append)
    eng.prepare()
    eng._asr = EchoAsr()          # 装配完后换成会吐字的假识别器
    eng._translate = False
    eng.start(capture=False)

    sig = tone(1200)
    n = cfg.audio.block_frames
    for i in range(0, sig.size, n):
        eng.push(sig[i : i + n])
    time.sleep(0.3)               # 说话中，但远没到 VAD 的静音阈值
    t_stop = time.perf_counter()
    stop_and_wait(eng)
    stop_ms = (time.perf_counter() - t_stop) * 1000

    finals = [e for e in events if e.kind == "final"]
    return {
        "finals": len(finals),
        "last_text": finals[-1].text if finals else "",
        "partials": len([e for e in events if e.kind == "partial"]),
        "stop_ms": round(stop_ms),
    }


def _run_first_utterance(asr_factory) -> dict:
    cfg = AppConfig()
    cfg.asr.provider = "null"
    cfg.mt.provider = "passthrough"
    eng = Engine(cfg, lambda e: None)
    eng.prepare()
    asr = asr_factory()
    eng._asr = asr
    eng._translate = False
    if hasattr(asr, "warmup"):
        asr.warmup()
    eng.start(capture=False)
    eng._translate = False
    eng.start(capture=False)

    peak = 0
    stop_mon = threading.Event()

    def monitor() -> None:
        nonlocal peak
        while not stop_mon.is_set():
            peak = max(peak, eng._q.qsize())
            time.sleep(0.01)

    threading.Thread(target=monitor, daemon=True).start()

    sig = tone(1200)
    n = cfg.audio.block_frames
    t0 = time.perf_counter()
    for i in range(0, sig.size, n):
        eng.push(sig[i : i + n])
        time.sleep(n / 16000)     # 按实时节奏喂，模拟采集线程
    fed = time.perf_counter() - t0
    deadline = time.perf_counter() + 3
    while time.perf_counter() < deadline and eng._q.qsize() > 0:
        time.sleep(0.02)
    drained = time.perf_counter() - t0
    stop_mon.set()
    stop_and_wait(eng)

    block_ms = cfg.audio.block_ms
    out = {
        "fed_ms": round(fed * 1000),
        "drained_ms": round(drained * 1000),
        "extra_ms": round((drained - fed) * 1000),   # 多花的时间 = 主循环被占住
        "peak_backlog_ms": peak * block_ms,
        "lag_max_ms": round(eng.lag_ms_max),         # 采集 → 消费的最大滞后
    }
    if hasattr(asr, "queued"):
        out["buffered_ms"] = round(asr.queued / 16)
    return out


def probe_cold_start() -> dict:
    return _run_first_utterance(SlowOpenAsr)


def probe_warm_start() -> dict:
    return _run_first_utterance(WarmOpenAsr)


def probe_drop_visible() -> dict:
    cfg = AppConfig()
    cfg.asr.provider = "null"
    cfg.mt.provider = "passthrough"
    eng = Engine(cfg, lambda e: None)
    eng.prepare()
    eng._asr = EchoAsr()
    eng._translate = False
    eng.start(capture=False)
    eng._stop.set()               # 让消费者停手，人为把队列灌满
    time.sleep(0.2)

    sig = tone(20)
    dropped = 0
    for _ in range(eng._q.maxsize + 100):
        before = eng._q.qsize()
        eng.push(sig)
        if eng._q.qsize() == before and before >= eng._q.maxsize:
            dropped += 1
    visible = getattr(eng, "dropped_frames", None)
    eng._stop.set()
    return {"overflow_pushes": dropped, "dropped_frames_reported": visible}


if __name__ == "__main__":
    out = {
        "stop_flush": probe_stop_flush(),
        "cold_start": probe_cold_start(),
        "warm_start": probe_warm_start(),
        "finalize_wait": probe_finalize_wait(),
        "azure_finalize": probe_azure_finalize(),
        "drop_visible": probe_drop_visible(),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
