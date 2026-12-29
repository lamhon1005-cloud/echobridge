"""宿主停机的统一入口：发起 `stop()` 后按**绝对 deadline** 等本场排空。

P4-07-A 只保证 `Engine.stop()` 内部不丢定稿、超时只报 `draining`；
`stop()` 的返回**不代表排空完成**（`asr.close()` 可能阻塞）。宿主如果调完
`stop()` 就退出/关日志，队列里的定稿仍然会丢。

所以 GUI / CLI / 基准都走这里，只做两件事：
1. 在**发起停止之前**算好一个总预算的绝对 deadline；
2. 等结果，拿不到就明确结案（调用方打印 `drain_timeout` / 写 `drain_ok=false`）。
"""

from __future__ import annotations

import inspect
import threading
import time


def stop_and_wait(eng, budget_s: float = 12.0) -> dict:
    """发起停止并等**本场**排空，返回结案账。

    `deadline` 只算一次，覆盖生产者等待、`asr.close()`、MT 排空和收尾；
    不在这里按段再叠超时，否则总时长会翻倍。`stop()` 放后台线程执行，
    这样 `close()` 卡住时宿主仍能按 deadline 拿回结果。
    """
    budget = max(0.0, float(budget_s))
    started = time.monotonic()
    deadline = started + budget
    run = getattr(eng, "run_no", None)
    stop_kwargs: dict = {"run": run}
    try:
        sig = inspect.signature(eng.stop)
        if "deadline" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        ):
            stop_kwargs["deadline"] = deadline
    except (TypeError, ValueError):
        pass
    # **stop() 必须在后台跑**：`asr.close()` 可能阻塞，同步调用会把宿主的
    # 总预算变成“等 close 的超时”，到期也拿不回控制权。
    # 绑定场次：等待线程可能先超时返回、用户又开了新一场，这个后台 stop
    # 才真正被调度到——不带 run 就会把第 2 场停掉。
    threading.Thread(
        target=eng.stop, kwargs=stop_kwargs, name="host-stop", daemon=True
    ).start()
    ok = bool(eng.wait_drained(deadline, run=run))
    elapsed = (time.monotonic() - started) * 1000
    pending = dict(eng.pending)
    report_fn = getattr(eng, "last_stop_report", None)
    stop_rep = dict(report_fn(run)) if callable(report_fn) else {}
    mt_drain_ok = stop_rep.get("mt_drain_ok")
    if mt_drain_ok is None:
        mt_drain_ok = bool(ok and pending.get("queued_finals", 0) == 0)
    unfinished = list(stop_rep.get("unfinished_tasks") or ())
    unconfirmed_rows = dict(stop_rep.get("unconfirmed_rows") or {})
    all_latest_settled = stop_rep.get("all_latest_settled")
    if all_latest_settled is None:
        all_latest_settled = bool(ok and mt_drain_ok and not unfinished)
    delivery_complete_ok = stop_rep.get("delivery_complete_ok")
    if delivery_complete_ok is None:
        delivery_complete_ok = bool(
            ok and mt_drain_ok and all_latest_settled and not unfinished and not unconfirmed_rows
        )
    return {
        "run": run,
        "drain_ok": ok,
        "thread_exited": ok,
        "mt_drain_ok": bool(mt_drain_ok),
        "delivery_complete_ok": bool(delivery_complete_ok),
        "all_latest_settled": bool(all_latest_settled),
        "unfinished_tasks": unfinished,
        "unconfirmed_rows": unconfirmed_rows,
        "ui_caption_confirmed": bool(stop_rep.get("ui_caption_confirmed", False)),
        "drain_ms": round(elapsed, 1),
        "budget_ms": round(budget * 1000, 1),
        **pending,
    }


def timeout_note(res: dict) -> str:
    """超时结案的一行说明：CLI/日志共用，字段名固定，便于事后 grep。"""
    return (
        "drain_timeout: 仍在排空"
        f"（queued={res.get('queued', 0)}"
        f" queued_finals={res.get('queued_finals', 0)}"
        f" inbox={res.get('inbox', 0)}"
        f" inflight={res.get('inflight', 0)}"
        f" elapsed={res.get('drain_ms', 0)}ms"
        f" budget={res.get('budget_ms', 0)}ms）"
    )
