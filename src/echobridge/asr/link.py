"""连接旁路的两个小工具：未就绪音频的有界缓存、重连退避。

日志第 21.3 节反复强调的坑只有一个：**服务未就绪时怎么办**。
原版是在音频回调里直接 `return`——开头静默丢失，且没有任何痕迹；
而把建连塞进回调、让它同步等待，问题更大：整条消费主循环会被按住，
队列越堆越高，用户看到的是"开口半秒后字幕才动"。

这里给第三种做法：
  - 回调只做「记账 + 入有界缓存」，永不阻塞；
  - 建连放在后台线程，失败按 2/4/8/16/30 秒退避；
  - 连上后先把缓存按序补发，再转为直发。

缓存必须有界：断网几分钟还留着全部音频，补发时服务端要按实时速度消化，
反而是灾难。超出上限就丢最旧的，并把丢掉的字节数记下来（换算成毫秒）。
"""

from __future__ import annotations

import threading
import time
from collections import deque


class PendingAudio:
    """未连接时暂存待发音频。满了丢最旧的，丢掉的量可查。"""

    def __init__(self, max_bytes: int = 32000, bytes_per_ms: float = 32.0) -> None:
        # 32 字节/毫秒 = 16 kHz × 16 bit × 单声道
        self.max_bytes = max(1, int(max_bytes))
        self.bytes_per_ms = float(bytes_per_ms or 32.0)
        self._items: deque[bytes] = deque()
        self._bytes = 0
        self.dropped_bytes = 0
        self._lock = threading.Lock()

    def push(self, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            self._items.append(data)
            self._bytes += len(data)
            while self._bytes > self.max_bytes and self._items:
                old = self._items.popleft()
                self._bytes -= len(old)
                self.dropped_bytes += len(old)
                if self._items and not self._items[0]:
                    self._items.popleft()

    def mark_end(self) -> None:
        """Queue a stream boundary behind buffered audio (an empty bytes entry)."""
        with self._lock:
            if not self._items or self._items[-1]:
                self._items.append(b"")

    def take(self) -> list[bytes]:
        with self._lock:
            items = list(self._items)
            self._items.clear()
            self._bytes = 0
        return items

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._bytes = 0

    @property
    def dropped_ms(self) -> float:
        return self.dropped_bytes / self.bytes_per_ms

    @property
    def queued_ms(self) -> float:
        return self._bytes / self.bytes_per_ms


class Backoff:
    """重连退避：连不上时不要每帧都握手，也别一失败就永远不试。"""

    def __init__(self, base: float = 2.0, cap: float = 30.0, max_retries: int = 5) -> None:
        self.base = base
        self.cap = cap
        self.max_retries = max_retries
        self._next = 0.0
        self._retries = 0
        self._lock = threading.Lock()

    def ready(self) -> bool:
        with self._lock:
            if time.perf_counter() < self._next:
                return False
            self._retries = min(self._retries + 1, self.max_retries)
            self._next = time.perf_counter() + min(self.cap, self.base ** self._retries)
            return True

    def fail(self) -> None:
        pass  # ready() 已经记过账，失败不额外加罚

    def ok(self) -> None:
        with self._lock:
            self._retries = 0
            self._next = 0.0


def owner_of(marks: dict[int, float], key_ms: float, preroll_ms: float = 300.0) -> int:
    """这段音频属于哪一句？`marks` 是 {seg_id: 该段开始时的已送音频毫秒}。

    段与段之间是**按时间划分的区间**：key 落在哪一段的区间里就归哪一段。
    只有第一段要留 preroll 余量——引擎开新句时会把开口前约 300ms 的音频
    补喂进来，那部分音频的时间戳比第一段的标记小，但仍属于第一段。

    不能用「最大的 mark ≤ key + 300」来判：新段刚开始时，这个算法会把
    上一句的尾巴判给新段，字幕就会串行。
    """
    if not marks:
        return 0
    ordered = sorted(marks.items(), key=lambda kv: kv[1])
    first_seg, first_mark = ordered[0]
    owner = first_seg if key_ms >= first_mark - preroll_ms else 0
    for seg, mark in ordered:
        if seg == first_seg:
            continue
        if key_ms >= mark:
            owner = seg
        else:
            break
    return owner or first_seg
