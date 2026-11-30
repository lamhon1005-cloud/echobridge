"""P4-04-V2：固定到达时间表下的上下文预算 A/B（0 vs 400）。

与上一版的区别（A 的 CHANGES_REQUIRED）：
1. 任务按事先写好的相对时刻投递，两组用同一张表；落盘计划/实际偏差。
2. 逐任务对账：`(row, rev, draft)` 对齐投递、未调用、调用结果、定稿发布。
3. 先结清本轮（工作线程退出 + 队列排空）再出报告；未结清则标记未完成、不比较。

    # 替身验账（不联网）
    PYTHONPATH=src .venv/Scripts/python.exe tools/eval_context_ab.py --stub --rows 8

    # 同表实测（需真实 provider）
    PYTHONPATH=src .venv/Scripts/python.exe tools/eval_context_ab.py --provider tencent_mt --rows 6
"""

from __future__ import annotations

import argparse
import json
import math
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

from echobridge import bench
from echobridge.config import AppConfig
from echobridge.engine import Engine
from echobridge.events import Event


# ---------------------------------------------------------------- 轨迹
@dataclass
class Job:
    row: int
    draft: bool
    text: str
    t: float                 # 相对开场的投递时刻（秒）
    rev: int = -1            # 投递时 line.rev
    status: str = "pending"  # ok/empty/timeout/error/not_called


def make_trajectory(rows: int, gap: float = 1.2) -> list[Job]:
    """固定时间表：每行 3 个槽位（草稿、草稿、定稿），行间距 gap。

    槽位偏移：0 / gap/3 / 2gap/3，下一行在 gap。定稿之后仍留 gap/3 给消费线程；
    两组投递完全一致，慢 provider 会让队列堆积，这正是同负载要看的部分。
    """
    lengths = [90, 120, 150, 180, 200, 170, 140, 110, 190, 160, 130, 100]
    jobs: list[Job] = []
    seen: set[str] = set()
    for i in range(rows):
        n = lengths[i % len(lengths)]
        base = (
            f"Row {i + 1:02d} reviews the quarterly budget, clinical dosage, "
            "system latency and risk controls in detail. "
        )
        text = (base * 8)[:n].rstrip(" ,")
        if not text.endswith("."):
            text += "."
        t0 = i * gap
        parts = [
            (True, text[: max(8, int(len(text) * 0.6))], t0),
            (True, text[: max(8, int(len(text) * 0.85))], t0 + gap / 3),
            (False, text, t0 + 2 * gap / 3),
        ]
        for draft, body, when in parts:
            assert body not in seen, "轨迹文本必须唯一，才能按文本对账"
            seen.add(body)
            jobs.append(Job(row=i + 1, draft=draft, text=body, t=round(when, 3)))
    return jobs


class _RowsById:
    """行号即段号；这条轨迹不经过 VAD/断句。"""

    def __init__(self) -> None:
        self.seen: dict[int, int] = {}

    def preview(self, seg_id: int, text: str) -> tuple[int, str]:
        self.seen[seg_id] = seg_id
        return seg_id, text

    def row_of(self, seg_id: int) -> int | None:
        return self.seen.get(seg_id)


# ---------------------------------------------------------------- 翻译器
def _is_timeout(exc: BaseException | None) -> bool:
    """沿异常链认超时：provider 常把 TimeoutError 包成自己的错误类型。"""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, TimeoutError):
            return True
        if "timeout" in type(exc).__name__.lower():
            return True
        exc = exc.__cause__ or exc.__context__
    return False


class RecordingTranslator:
    """记录每次调用属于哪个任务、结果类别与耗时；支持按调用序号注入失败。"""

    glossary_mode = "prompt"
    supports_context = True

    def __init__(self, inner, jobs: list[Job], plan: dict[int, str] | None = None) -> None:
        self.inner = inner
        self.name = getattr(inner, "name", "stub")
        self.by_text = {j.text: j for j in jobs}
        self.plan = plan or {}
        self.calls = 0
        self.in_flight = 0
        self.log: list[dict] = []
        self._lock = threading.Lock()

    def translate(self, text, context=None, *, terms=None):
        job = self.by_text.get(text)
        with self._lock:
            self.calls += 1
            n = self.calls
            self.in_flight += 1
        t0 = time.perf_counter()
        status = "ok"
        out = ""
        try:
            action = self.plan.get(n, "")
            if action == "timeout":
                raise TimeoutError("injected timeout")
            if action == "error":
                raise RuntimeError("injected error")
            if action == "empty":
                out = ""
            else:
                out = self.inner.translate(text, context, terms=terms)
            if not (out or "").strip():
                status = "empty"
        except Exception as exc:
            status = "timeout" if _is_timeout(exc) else "error"
            raise
        finally:
            with self._lock:
                self.in_flight -= 1
                self.log.append(
                    {
                        "n": n,
                        "row": job.row if job else -1,
                        "draft": job.draft if job else None,
                        "status": status,
                        "ms": round((time.perf_counter() - t0) * 1000, 1),
                    }
                )
            if job is not None:
                job.status = status
        return out


class StubTranslator:
    """可控替身：默认 40ms；可让第 1 次调用更慢，制造排队窗口。"""

    name = "stub"
    glossary_mode = "prompt"
    supports_context = True

    def __init__(self, ms: float = 40.0, first_ms: float | None = None) -> None:
        self.ms = ms
        self.first_ms = first_ms
        self.n = 0
        self._lock = threading.Lock()

    def translate(self, text, context=None, *, terms=None):
        with self._lock:
            self.n += 1
            n = self.n
        wait = self.first_ms if (n == 1 and self.first_ms is not None) else self.ms
        if wait:
            time.sleep(wait / 1000.0)
        return "译" * max(1, len(text) // 2)


# ---------------------------------------------------------------- 单轮
@dataclass
class RoundResult:
    report: dict
    records: list[dict]
    complete: bool
    runner_alive: bool
    arrivals: list[dict] = field(default_factory=list)
    thread: threading.Thread | None = None


def run_round(
    *,
    budget: int,
    jobs: list[Job],
    provider: str,
    stub: bool,
    outdir: Path,
    timeout_s: float,
    drain_timeout: float,
    gap: float,
    plan: dict[int, str] | None = None,
    inner=None,
    join_timeout: float = 5.0,
) -> RoundResult:
    outdir.mkdir(parents=True, exist_ok=True)
    # 同一份投递计划给每组一套独立状态：上一轮写过的 status/rev 不能带进本轮
    jobs = [replace(j, rev=-1, status="pending") for j in jobs]
    path = outdir / "run.jsonl"
    bench.close()
    bench.bind(path, tool="eval_context_ab", probe="v2", budget=budget, provider=provider)

    cfg = AppConfig.load()
    cfg.mode = "interp"
    cfg.mt.provider = provider
    cfg.mt.source_lang = "en"
    cfg.mt.target_lang = "zh"
    cfg.mt.context_mode = "snapshot"
    cfg.mt.context_turns = 2
    cfg.mt.context_budget_chars = budget
    cfg.mt.glossary_enabled = False
    cfg.mt.timeout_s = timeout_s

    if inner is None:
        if stub:
            inner = StubTranslator()
        else:
            from echobridge.mt.factory import build_translator

            inner = build_translator(cfg)
    recorder = RecordingTranslator(inner, jobs, plan=plan)

    events: list[Event] = []
    eng = Engine(cfg, events.append)
    eng._translate = True
    eng._mt = recorder
    eng._build_context()
    if eng._ctxw is None:
        raise SystemExit("上下文快照没建起来：检查 provider 是否支持上下文")
    eng._new_session()
    eng._rows = _RowsById()

    mt = threading.Thread(target=eng._mt_loop, name="mt-v2", daemon=True)
    mt.start()

    arrivals: list[dict] = []
    t0 = time.perf_counter()
    try:
        for job in jobs:
            while True:
                delay = t0 + job.t - time.perf_counter()
                if delay <= 0:
                    break
                time.sleep(min(delay, 0.05))
            actual = time.perf_counter() - t0
            eng._rows.preview(job.row, job.text)
            line = eng._book.get(job.row)
            line.apply_source(job.text)
            job.rev = line.rev
            eng._seg = type("Seg", (), {"id": job.row})()
            if job.draft:
                eng._enqueue_draft(job.row, job.text, seg_id=job.row)
            else:
                eng._enqueue_mt(job.row, job.text, seg_id=job.row)
                # 本工具只起 MT 线程、不起 feeder：手动把定稿从 inbox 转进 `_mtq`。
                eng._feeder_step()
            arrivals.append(
                {
                    "row": job.row,
                    "rev": job.rev,
                    "draft": job.draft,
                    "planned_s": round(job.t, 3),
                    "actual_s": round(actual, 3),
                    "dev_ms": round((actual - job.t) * 1000, 1),
                }
            )

        # 结清本轮：队列空 + 没有在途调用，才允许收尾
        deadline = time.perf_counter() + drain_timeout
        while time.perf_counter() < deadline:
            eng._feeder_step()
            if (
                eng._mtq.empty()
                and not eng._mt_inbox
                and eng._feeder_held is None
                and recorder.in_flight == 0
            ):
                break
            time.sleep(0.01)
        drained = (
            eng._mtq.empty()
            and not eng._mt_inbox
            and eng._feeder_held is None
            and recorder.in_flight == 0
        )
    finally:
        eng._stop.set()
        mt.join(timeout=join_timeout)
        alive = mt.is_alive()
        bench.close()
        status = bench.status()  # 关闭后才能拿到刷盘结果

    records = [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip() and json.loads(line).get("kind") == "mt"
    ]
    for rec in records:
        rec.pop("t", None)
        rec.pop("kind", None)

    evidence_ok = bool(status.get("ok")) and bool(records)
    evidence_error = str(status.get("error") or "")
    if not evidence_error and not records:
        evidence_error = "no-mt-records"
    complete = bool(drained and not alive and evidence_ok)
    published = {
        (e.seg_id, e.meta.get("rev"))
        for e in events
        if e.kind == "translation" and (e.text or "").strip()
    }
    finals = [j for j in jobs if not j.draft]
    finals_ok = sum(1 for j in finals if (j.row, j.rev) in published)
    not_called = [j for j in jobs if j.status == "pending"]
    for j in not_called:
        j.status = "not_called"

    def pct(values: list[float], q: float) -> float | None:
        if not values:
            return None
        ordered = sorted(values)
        k = max(0, min(len(ordered) - 1, math.ceil(q / 100 * len(ordered)) - 1))
        return round(ordered[k], 1)

    ok = [r for r in records if r.get("ok")]
    cold = records[0] if records else None
    # 先剥离首条**调用**（可能是失败），再筛暖成功；不要从 ok[1:] 里再剥一次
    warm = [r for r in records[1:] if r.get("ok") and not r.get("timing_error")]

    def seg(name: str) -> dict:
        vals = [float(r[name]) for r in warm]
        return {
            "n": len(vals),
            "p50": pct(vals, 50),
            "p95": pct(vals, 95) if len(vals) >= 20 else None,
        }

    model = "stub" if stub else getattr(inner, "model", "")
    if not stub and not model:
        model = cfg.tencent.model if provider == "tencent_mt" else cfg.mt.model
    report = {
        "budget": budget,
        "provider": provider,
        "model": model,
        "complete": complete,
        "drained": drained,
        "thread_alive": alive,
        "evidence_ok": evidence_ok,
        "evidence_error": evidence_error,
        "rows": len({j.row for j in jobs}),
        "jobs": len(jobs),
        "finals_enqueued": len(finals),
        "finals_published": finals_ok,
        # 未结清时不给“丢失”结论：任务可能只是还没跑完
        "lost_finals": (len(finals) - finals_ok) if complete else None,
        "reconcile": {
            "called": len(jobs) - len(not_called),
            "not_called": len(not_called),
            "by_status": {
                s: sum(1 for j in jobs if j.status == s)
                for s in ("ok", "empty", "timeout", "error", "not_called")
            },
            "not_called_finals": sum(1 for j in not_called if not j.draft),
            "not_called_drafts": sum(1 for j in not_called if j.draft),
        },
        "arrivals": {
            "n": len(arrivals),
            "max_dev_ms": max((abs(a["dev_ms"]) for a in arrivals), default=0.0),
            "over_50ms": sum(1 for a in arrivals if abs(a["dev_ms"]) > 50),
        },
        "counts": {
            "records": len(records),
            "ok": len(ok),
            "failed": len(records) - len(ok),
            "timing_error": sum(1 for r in records if r.get("timing_error")),
        },
        "cold_start": cold,
        "timings_ms": {
            "wait": seg("wait_ms"),
            "prepare": seg("prepare_ms"),
            "overhead": seg("overhead_ms"),
            "call": seg("call_ms"),
            "total": seg("total_ms"),
        },
        "context": {
            "states": {
                s: sum(1 for r in records if r.get("context_state") == s)
                for s in ("legacy", "ok", "empty", "scope_mismatch", "unsupported")
            },
            "sent_total": sum(int(r.get("context_sent", 0)) for r in records),
            "sent_max": max((int(r.get("context_sent", 0)) for r in records), default=0),
            "trimmed_total": sum(int(r.get("context_trimmed", 0)) for r in records),
            "trimmed_records": sum(1 for r in records if int(r.get("context_trimmed", 0)) > 0),
        },
        "config": {
            "context_mode": cfg.mt.context_mode,
            "context_turns": cfg.mt.context_turns,
            "context_budget_chars": cfg.mt.context_budget_chars,
            "timeout_s": cfg.mt.timeout_s,
            "glossary_enabled": cfg.mt.glossary_enabled,
            "concurrency": "single-mt-thread",
            "arrival_gap_s": gap,
            "drain_timeout_s": drain_timeout,
        },
        "errors": [e.text for e in events if e.kind == "error"][:20],
    }
    (outdir / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    tasks = [
        {
            "row": j.row,
            "rev": j.rev,
            "draft": j.draft,
            "status": j.status,
            "chars": len(j.text),
            "planned_s": round(j.t, 3),
        }
        for j in jobs
    ]
    (outdir / "tasks.jsonl").write_text(
        "\n".join(json.dumps(t, ensure_ascii=False) for t in tasks) + "\n",
        encoding="utf-8",
    )
    (outdir / "arrivals.jsonl").write_text(
        "\n".join(json.dumps(a, ensure_ascii=False) for a in arrivals) + "\n",
        encoding="utf-8",
    )
    return RoundResult(
        report=report, records=records, complete=complete,
        runner_alive=alive, arrivals=arrivals, thread=mt,
    )


# ---------------------------------------------------------------- 汇总
def summarize(reports: list[dict], outdir: Path, *, write_compare: bool = False) -> None:
    """只写 SUMMARY；新实测由调用方显式写 compare.json，离线重生成不碰输入。"""
    if write_compare:
        (outdir / "compare.json").write_text(
            json.dumps(reports, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    a = reports[0]
    b = reports[1] if len(reports) > 1 else reports[0]
    # 列名必须来自各列自己的 budget：反序跑（400→0）时不能固定写成 0/400
    lines = [
        f"# P4-04-V2 同轨迹 A/B（预算 {a['budget']} vs {b['budget']}，按执行顺序）",
        "",
        "> 固定：provider / 模型 / 单线程 / 超时 / 术语关闭 / **到达时间表**；唯一变量=上下文预算。",
        "> 只用于账目与分段耗时对照，不代表质量改善。",
        "",
        f"| 指标 | 预算 {a['budget']} | 预算 {b['budget']} |",
        "|---|---|---|",
    ]

    def row(name: str, getter) -> None:
        lines.append(f"| {name} | {getter(a)} | {getter(b)} |")

    lines.append(f"| provider / 模型 | {a['provider']} / {a['model']} | {b['provider']} / {b['model']} |")
    row("本轮结清", lambda r: "是" if r["complete"] else "否（未完成）")
    row("日志证据", lambda r: "完整" if r["evidence_ok"] else f"不完整：{r['evidence_error']}")
    row("任务 / 已调用 / 未调用", lambda r: f"{r['jobs']} / {r['reconcile']['called']} / {r['reconcile']['not_called']}")
    row("调用结果 (ok/empty/timeout/error/未调用)",
        lambda r: " / ".join(str(r["reconcile"]["by_status"][k]) for k in ("ok", "empty", "timeout", "error", "not_called")))
    row("有效定稿发布 / 丢弃", lambda r: f"{r['finals_published']} / {r['lost_finals']}")
    row("到达偏差 max / >50ms", lambda r: f"{r['arrivals']['max_dev_ms']} ms / {r['arrivals']['over_50ms']}")
    row("冷启动 call ms", lambda r: (r["cold_start"] or {}).get("call_ms"))
    row("call P50 / P95 ms", lambda r: f"{r['timings_ms']['call']['p50']} / {r['timings_ms']['call']['p95']}")
    row("total P50 / P95 ms", lambda r: f"{r['timings_ms']['total']['p50']} / {r['timings_ms']['total']['p95']}")
    row("wait / prepare / overhead P50", lambda r: " / ".join(
        str(r["timings_ms"][k]["p50"]) for k in ("wait", "prepare", "overhead")))
    row("上下文条数 / 裁剪", lambda r: f"{r['context']['sent_total']} / {r['context']['trimmed_total']}")
    row("上下文状态", lambda r: json.dumps({k: v for k, v in r["context"]["states"].items() if v}, ensure_ascii=False))
    lines += [
        "",
        "## 归因口径",
        "",
        "- 只有 `state=empty` 且 `context_trimmed>0` 才算**预算裁空**；",
        "- `scope_mismatch` 单列，不并入预算统计；",
        "- 未结清的一轮不产出“丢失定稿”结论。",
        "",
        "`P95=null` 表示暖样本 <20；冷启动为第一条**调用**，不进暖样本。",
    ]
    (outdir / "SUMMARY.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--stub", action="store_true", help="用可控替身（默认）")
    ap.add_argument("--provider", default="tencent_mt")
    ap.add_argument("--rows", type=int, default=8)
    ap.add_argument("--budgets", default="0,400")
    ap.add_argument("--gap", type=float, default=1.2, help="行间到达间隔（秒）")
    ap.add_argument("--timeout", type=float, default=12.0)
    ap.add_argument("--drain", type=float, default=30.0, help="收尾排空上限（秒）")
    ap.add_argument("--out", default="")
    ap.add_argument("--inject", default="", help="按调用序号注入失败，如 1=timeout,3=empty")
    ap.add_argument("--first-ms", type=float, default=0.0, help="让第 1 次调用更慢（制造排队）")
    ap.add_argument("--resummarize", default="", help="只按已有 compare.json 重生成 SUMMARY")
    args = ap.parse_args()

    if args.resummarize:
        root = Path(args.resummarize)
        reports = json.loads((root / "compare.json").read_text(encoding="utf-8"))
        summarize(reports, root)
        print(f"已按 compare.json 重生成：{root / 'SUMMARY.md'}")
        return 0

    stub = args.stub or args.provider == "stub"
    plan: dict[int, str] = {}
    for part in args.inject.split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            plan[int(k)] = v.strip()
    budgets = [int(x) for x in args.budgets.split(",") if x.strip()]
    jobs = make_trajectory(max(1, args.rows), gap=max(0.05, args.gap))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    root = Path(args.out) if args.out else Path("test video/eval_out") / f"v2-{stamp}"
    root.mkdir(parents=True, exist_ok=True)

    print(
        f"轨迹：{args.rows} 行 / {len(jobs)} 任务，gap={args.gap}s  "
        f"预算={budgets}  provider={'stub' if stub else args.provider}"
    )
    reports: list[dict] = []
    for budget in budgets:
        inner = None
        if stub:
            inner = StubTranslator(
                ms=40.0,
                first_ms=(args.first_ms or None),
            )
        res = run_round(
            budget=budget,
            jobs=jobs,
            provider="stub" if stub else args.provider,
            stub=stub,
            outdir=root / f"budget-{budget}",
            timeout_s=args.timeout,
            drain_timeout=args.drain,
            gap=args.gap,
            plan=plan,
            inner=inner,
        )
        reports.append(res.report)
        print(
            f"  budget={budget}: complete={res.complete} 任务={res.report['jobs']}"
            f" 调用={res.report['reconcile']['called']} 未调用={res.report['reconcile']['not_called']}"
            f" 定稿发布={res.report['finals_published']} 丢失={res.report['lost_finals']}"
            f" 上下文={res.report['context']['sent_total']} 裁剪={res.report['context']['trimmed_total']}"
        )
        if not res.complete:
            why = "未结清" if not (
                res.report["drained"] and not res.report["thread_alive"]
            ) else "日志证据不完整"
            print(f"  本轮{why}：中止比较，不生成 SUMMARY（避免把未完成判成丢失）")
            return 2
    summarize(reports, root, write_compare=True)
    print(f"产物：{root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
