"""P4-04-V2 工具的本地验收：固定到达、逐任务对账、轮次隔离。

全部用替身 + 压缩时间表（gap 0.05–0.12s），不联网、不依赖云端。
"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import eval_context_ab as v2  # noqa: E402


class _BlockingTranslator:
    name = "block"
    supports_context = True
    glossary_mode = "prompt"

    def __init__(self, gate: threading.Event) -> None:
        self.gate = gate
        self.started = threading.Event()

    def translate(self, text, context=None, *, terms=None):
        self.started.set()
        self.gate.wait(5.0)
        return "译" * 3


def _run(tmp_path, name, jobs, *, inner, **kw):
    return v2.run_round(
        budget=0,
        jobs=jobs,
        provider="stub",
        stub=True,
        outdir=tmp_path / name,
        timeout_s=5.0,
        drain_timeout=kw.pop("drain_timeout", 5.0),
        gap=kw.pop("gap", 0.06),
        inner=inner,
        **kw,
    )


def test_fixed_schedule_holds_for_fast_and_slow_stub(tmp_path) -> None:
    """同一个 gap 下，快/慢替身的投递偏差都在约定范围内（<100ms）。"""
    jobs = v2.make_trajectory(2, gap=0.06)
    for name, ms in (("fast", 1.0), ("slow", 20.0)):
        res = _run(tmp_path, name, jobs, inner=v2.StubTranslator(ms=ms), gap=0.06)
        assert res.complete
        assert len(res.arrivals) == len(jobs)
        assert res.report["arrivals"]["max_dev_ms"] < 100, f"{name} 投递偏差过大"
        assert res.report["arrivals"]["over_50ms"] == 0


def test_timeout_is_classified_not_error(tmp_path) -> None:
    """provider 包装的超时按异常链识别成 timeout；暖样本从 records[1:] 筛，n=2。"""
    jobs = v2.make_trajectory(1, gap=0.06)
    res = _run(tmp_path, "timeout", jobs, inner=v2.StubTranslator(ms=5), plan={1: "timeout"})
    assert res.complete
    status = res.report["reconcile"]["by_status"]
    assert status["timeout"] == 1
    assert status["error"] == 0
    assert res.report["lost_finals"] == 0
    # 首调失败；后两条成功都算暖样本（不能先筛 ok 再剥第一条）
    assert res.report["timings_ms"]["call"]["n"] == 2


def test_each_round_has_independent_job_state(tmp_path) -> None:
    """同一份投递计划跑两轮：每轮 called 等于本轮记录数，状态不跨轮泄漏。"""
    # 单行：先快跑（三条都调用），再慢跑（首调 150ms）。
    # **草稿不再为排队的定稿让路**（否则屏幕上要等 1–2 秒才有译文），
    # 所以慢跑也会把草稿调用掉；这条用例只盯"状态不跨轮泄漏"。
    # 共享状态时，慢跑会把快跑留下的 "ok" 当成“已调用”，called 就会大于记录数。
    jobs = v2.make_trajectory(1, gap=0.12)
    first = _run(tmp_path, "fast", jobs, inner=v2.StubTranslator(ms=1), gap=0.12)
    second = _run(
        tmp_path, "slow", jobs,
        inner=v2.StubTranslator(ms=5, first_ms=150), gap=0.12,
    )

    for name, res in (("fast", first), ("slow", second)):
        rc = res.report["reconcile"]
        assert rc["called"] == len(res.records), f"{name}: called 必须等于实际调用记录数"
        assert rc["called"] + rc["not_called"] == res.report["jobs"]
        assert sum(rc["by_status"].values()) == res.report["jobs"]

    assert first.report["reconcile"]["not_called"] == 0, "快替身应调用全部任务"
    assert second.report["reconcile"]["not_called"] == 0, "草稿不再为定稿让路"
    assert second.report["reconcile"]["called"] == len(second.records), (
        "慢替身不能继承上一轮的 ok 状态把未调用算成已调用"
    )


def test_flush_failure_blocks_comparison(tmp_path, monkeypatch) -> None:
    """日志刷盘失败：本轮证据不完整，不得判为可比较。"""
    from echobridge import bench

    def boom(self):
        raise OSError("disk full")

    monkeypatch.setattr(bench.Session, "_flush_locked", boom)
    jobs = v2.make_trajectory(1, gap=0.05)
    res = _run(tmp_path, "flush", jobs, inner=v2.StubTranslator(ms=1), gap=0.05)

    assert res.report["evidence_ok"] is False
    assert res.complete is False
    assert res.report["lost_finals"] is None
    assert "disk full" in res.report["evidence_error"] or "OSError" in res.report["evidence_error"]


def test_cli_exits_2_when_evidence_incomplete(tmp_path, monkeypatch, capsys) -> None:
    """CLI 收尾提示读报告里的 thread_alive，不得再抛 KeyError；退出码必须是 2。"""
    from echobridge import bench

    def boom(self):
        raise OSError("disk full")

    monkeypatch.setattr(bench.Session, "_flush_locked", boom)
    monkeypatch.setattr(
        sys,
        "argv",
        ["eval_context_ab.py", "--stub", "--rows", "1", "--gap", "0.05",
         "--out", str(tmp_path / "cli")],
    )
    assert v2.main() == 2
    out = capsys.readouterr().out
    assert "日志证据不完整" in out
    assert "KeyError" not in out


def _fake_report(budget: int, call_p50: float, trimmed: int, sent: int) -> dict:
    return {
        "budget": budget,
        "provider": "stub",
        "model": "stub",
        "complete": True,
        "evidence_ok": True,
        "evidence_error": "",
        "jobs": 18,
        "reconcile": {
            "called": 9,
            "not_called": 9,
            "by_status": {"ok": 9, "empty": 0, "timeout": 0, "error": 0, "not_called": 9},
        },
        "finals_published": 6,
        "lost_finals": 0,
        "arrivals": {"max_dev_ms": 1.0, "over_50ms": 0},
        "cold_start": {"call_ms": 900.0},
        "timings_ms": {
            "wait": {"p50": 0.1, "p95": None},
            "prepare": {"p50": 0.0, "p95": None},
            "overhead": {"p50": 0.0, "p95": None},
            "call": {"p50": call_p50, "p95": None},
            "total": {"p50": call_p50, "p95": None},
        },
        "context": {
            "sent_total": sent,
            "trimmed_total": trimmed,
            "states": {"ok": 6, "empty": 3},
        },
    }


def test_summary_columns_follow_report_budget_order(tmp_path, monkeypatch, capsys) -> None:
    """400→0 的执行顺序：列名与数值必须按各自 budget 对应，不能固定标成 0/400。"""
    import json

    reports = [_fake_report(400, 931.7, 1, 7), _fake_report(0, 865.7, 0, 10)]
    # 故意用非工具默认缩进：离线重生成不得改动输入字节
    compare = tmp_path / "compare.json"
    compare.write_text(json.dumps(reports, ensure_ascii=False, indent=4), encoding="utf-8")
    before = compare.read_bytes()
    v2.summarize(reports, tmp_path)
    text = (tmp_path / "SUMMARY.md").read_text(encoding="utf-8")

    assert "| 指标 | 预算 400 | 预算 0 |" in text
    call_row = next(line for line in text.splitlines() if line.startswith("| call P50"))
    cells = [c.strip() for c in call_row.split("|")[1:-1]]
    assert cells[1].startswith("931.7"), cells
    assert cells[2].startswith("865.7"), cells

    ctx_row = next(line for line in text.splitlines() if line.startswith("| 上下文条数"))
    cells = [c.strip() for c in ctx_row.split("|")[1:-1]]
    assert cells[1] == "7 / 1", cells
    assert cells[2] == "10 / 0", cells

    # CLI 只重生成摘要，不重跑，也不改写输入
    monkeypatch.setattr(sys, "argv", ["eval_context_ab.py", "--resummarize", str(tmp_path)])
    assert v2.main() == 0
    assert "已按 compare.json 重生成" in capsys.readouterr().out
    assert compare.read_bytes() == before, "离线重生成不得改写 compare.json"


def test_uncalled_draft_is_counted_not_lost(tmp_path) -> None:
    """被“已有定稿”跳过的草稿计入未调用，不能算到丢失定稿里。"""
    jobs = v2.make_trajectory(2, gap=0.12)
    res = _run(
        tmp_path, "skip", jobs,
        inner=v2.StubTranslator(ms=5, first_ms=150), gap=0.12,
    )
    assert res.complete
    rc = res.report["reconcile"]
    assert rc["not_called_drafts"] >= 1, "第一条慢调用期间，第二版草稿应被跳过"
    assert rc["not_called_finals"] == 0
    assert res.report["lost_finals"] == 0
    assert res.report["finals_published"] == 2


def test_wrapped_timeout_is_recognised() -> None:
    class Boom(RuntimeError):
        pass

    timeout = Boom("provider wrapped")
    timeout.__cause__ = TimeoutError("read timed out")
    assert v2._is_timeout(timeout)

    other = Boom("nope")
    other.__cause__ = ValueError("bad payload")
    assert not v2._is_timeout(other)
    assert not v2._is_timeout(None)


def test_incomplete_round_not_reported_as_lost_and_isolated(tmp_path) -> None:
    """收尾被阻塞时：本轮标记未完成、不产出丢失结论；线程退出后下一轮日志干净。"""
    gate = threading.Event()
    blocker = _BlockingTranslator(gate)
    jobs = v2.make_trajectory(1, gap=0.05)
    res = v2.run_round(
        budget=0,
        jobs=jobs,
        provider="stub",
        stub=True,
        outdir=tmp_path / "blocked",
        timeout_s=5.0,
        drain_timeout=0.2,
        gap=0.05,
        inner=blocker,
        join_timeout=0.2,
    )
    assert blocker.started.is_set()
    assert res.complete is False, "有在途调用时不能判为已结清"
    assert res.report["lost_finals"] is None, "未结清不得给出丢失数"
    assert res.runner_alive is True

    gate.set()
    assert res.thread is not None
    res.thread.join(2.0)
    assert not res.thread.is_alive(), "放行后线程必须能退出"

    jobs2 = v2.make_trajectory(1, gap=0.05)
    res2 = _run(tmp_path, "clean", jobs2, inner=v2.StubTranslator(ms=1), gap=0.05)
    assert res2.complete
    assert len(res2.records) <= len(jobs2)
    assert {r["row"] for r in res2.records} <= {j.row for j in jobs2}
