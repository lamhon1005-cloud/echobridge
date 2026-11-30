"""Pass results from a daemon worker back to the owning Qt window."""

from collections.abc import Callable
from queue import SimpleQueue
from threading import Thread
from typing import TypeVar

from PySide6.QtCore import QObject, QTimer

T = TypeVar("T")


def run_background(parent: QObject, work: Callable[[], T], done: Callable[[T], None]) -> None:
    result: SimpleQueue[T] = SimpleQueue()
    timer = QTimer(parent)

    def collect() -> None:
        if not result.empty():
            timer.stop()
            timer.deleteLater()
            done(result.get_nowait())

    def worker() -> None:
        result.put(work())

    timer.timeout.connect(collect)
    timer.start(35)
    Thread(target=worker, daemon=True).start()
