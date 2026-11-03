"""基准收尾顺序（R2 补充）：最终证据状态必须在**关闭之后**确定。

三个用例：
1. 顺序：写摘要 → 关闭 → 取状态（用注入替身钉死调用次序）；
2. JSONL 里那条 summary 标注为"关闭前快照"；
3. 真正的会话在关闭时才刷盘失败 → 外部摘要仍拿到 `evidence_ok=False` 与原因。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "src"))

import bench_e2e  # noqa: E402
from echobridge import bench  # noqa: E402


@pytest.fixture(autouse=True)
def _clean_bench():
    bench.close()
    yield
    bench.close()


def test_status_is_read_after_close():
    """调用次序必须是 note → close → status；状态取自 close 之后。"""
    order: list[str] = []
    state = {"error": ""}

    def note(*_a, **_k):
        order.append("note")

    def close():
        order.append("close")
        state["error"] = "OSError: disk full on close"     # 关闭时才坏

    def status():
        order.append("status")
        return {"ok": not state["error"], "error": state["error"], "records": 7}

    summary = bench_e2e.finish_round({"rows": 1}, note, close, status)

    assert order == ["note", "close", "status"]
    assert summary["evidence_ok"] is False
    assert "disk full" in summary["log_error"]
    assert summary["log_records"] == 7
    assert "summary_scope" not in summary


def test_jsonl_summary_is_marked_as_pre_close_snapshot():
    """JSONL 里那条是关闭前的快照，必须自带标记，别被当成最终状态。"""
    seen: dict = {}

    def note(_kind, **kw):
        seen.update(kw)

    bench_e2e.finish_round({"rows": 0}, note, lambda: None, lambda: {"ok": True, "records": 1})

    assert seen["summary_scope"] == "pre_close"
    assert "evidence_ok" not in seen        # 快照里不下结论


class _FailsOnFlush:
    """只在 flush 时炸——模拟"关闭才刷盘、刷盘才失败"。"""

    def __init__(self, fh):
        self.fh = fh

    def write(self, s):
        return self.fh.write(s)

    def flush(self):
        raise OSError("flush failed at close")

    def close(self):
        return self.fh.close()


def test_close_time_failure_still_marks_summary(tmp_path):
    """关闭时才失败：外部摘要必须 `evidence_ok=False` 且保留原因，函数正常返回。"""
    sess = bench.bind(tmp_path / "log.jsonl")
    sess._fh = _FailsOnFlush(sess._fh)
    bench.note("tick", rid=1)               # 未到 64 条，不刷盘

    summary = bench_e2e.finish_round({"rows": 0}, bench.note, bench.close, bench.status)

    assert summary["evidence_ok"] is False
    assert "flush failed at close" in summary["log_error"]
    assert bench.ENABLED is False            # 已关闭
