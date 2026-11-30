# P4-07-C 任务卡：正常退出 / CLI / 基准等待排空

> 2026-11-07 · 执行 Agent B · 状态：**A 已验收通过（PASS）**；下一步真机预算校准，然后开 B
> 前置：P4-07-A 四轮反例闭合；A 2026-11-06 13:58 通过，C 启动，顺序 A → C → B。
> 本轮实现：`Engine.wait_drained(deadline, run=None)` / `Engine.pending`、宿主统一入口
> `echobridge.drain.stop_and_wait`，接入 GUI 关窗、`run_provider`、`bench_e2e` 及其余 tools。
> **未改**默认引擎/阈值/用户配置。

## 0. 为什么单独做

P4-07-A 只修了 `Engine.stop()` 内部：生产者与 MT 各有等待上限，超时只发 `draining`，线程退出后才 `stopped`。
**`stop()` 的返回不代表排空完成**：`asr.close()` 可能阻塞，超时后 `stop()` 返回但 `draining=True`。
但**宿主**仍可能在 `stop()` 返回时直接退出或关闭日志：

- GUI 关窗 / `aboutToQuit`；
- `tools/run_provider.py`、`tools/bench_e2e.py` 等 CLI；
- 任何“调完 `stop()` 就 `sys.exit()`”的脚本。

它们不会等 `stopped`，排空中的定稿仍会丢。C 的目标是让这些入口**等到排空结果，或有界超时后明确结案**。

## 1. 范围

| 入口 | 现状 | C 要做的 |
|---|---|---|
| GUI 关窗 | `Application` 关闭时未统一等 `engine.stop()` | 关窗先进「排空中…」，`stopped` 或超时后才真正 `quit`；超时要写日志/提示 |
| CLI `run_provider.py` | `finally: engine.stop()` 后直接退出 | `stop()` 后等 `draining` 结束；超时打印明确结案（退出码/原因） |
| `tools/bench_e2e.py` | 每轮 `stop()` 后立刻写摘要/关日志 | 等 `stopped` 或超时；超时在摘要标 `drain_timeout`，不把未结案当成功 |
| 其他 `tools/*.py` | 各自 `stop()` | 统一走一个 `wait_drained(deadline)` 帮助函数 |

**不在 C 范围**：满队不丢定稿（B）；限流（D5-07）；翻译质量（V1）。

### 1.1 A 追加的两条约束

1. **总等待预算**：宿主从**发起停止**起只给一个总预算，覆盖生产者等待、`asr.close()`、
   MT 排空和收尾；不能每段各给一个超时导致总时长翻倍。`wait_drained(deadline)` 用绝对
   deadline，不是“再等 N 秒”。GUI 在后台线程等待，不阻塞事件循环。
2. **基准超时中止**：基准某轮 `drain_ok=false` 时，该轮证据标不完整，并**中止后续轮次**；
   旧线程还在跑时不能开下一轮，否则旧线程会把日志/队列写进下一轮。

### 1.2 A 第二轮复审的三处阻断

| 阻断 | 修法 |
|---|---|
| 完成时刻晚于 deadline，等待仍报 `drain_ok=True`；旧场的后台 `stop()` 延迟到新场执行，把第 2 场停掉 | `stop(run=…)` 在锁内校验场次；`_finish_stop` 记本场 `_stop_completed_at`，`wait_drained` 用 **`completed_at <= deadline`** 判，不再“现在看到完成就算成功” |
| 排空中第二次点关闭直接关窗；超时选「仍要退出」又触发关窗、重新排空 | 关窗改三态 `idle / draining / authorized`：`draining` 下重复关闭继续 `ignore()`；`authorized` 才 `accept`；`_finish_quit` 先放行关窗再 `quit()`；`aboutToQuit` 复用 `_quit_result` |
| `bench_e2e` 缺 `stop_and_wait` 导入（实际轮次 NameError）；迟到 MT 记录让汇总 `dictionary changed size`；`transcribe` 仍同步 `stop()` | 补导入；收工即 `col.frozen=True`（`__call__` 与 `_route` 都判），先封存证据再写 `drain_ok=false`；`cli.cmd_transcribe` 接入 `stop_and_wait`，超时打印并返回 3 |

### 1.3 A 第三轮复审的三处交错

| 交错 | 修法 |
|---|---|
| 同一场、同一个已过期 deadline：第 2 场开始停止前返回 False，认领停止后却返回 True | 完成记录改 `_stop_done: {run: completed_at}`，**按场保留**（只留最近 8 场），`stop()` 不再清上一场；`wait_drained` 查目标场自己的记录 |
| 关窗时已有待重开请求：旧场 `stopped` 启动第 2 场，应用却凭旧场排空结果退出 | `start()` 与 `_on_stopped` 在 `_close_state != "idle"` 时一律不开新场，并清空 `_start_pending/_restart_pending`；关窗期间只恢复界面 |
| 基准超时摘要仍可能读正在写入的账本（记录越过 `frozen` 检查后才落笔），抛 `dictionary changed size`，失败摘要没落盘 | 超时走独立分支 `_drain_failure_summary`：不读 Collector，写 `rows=0 / metrics={} / drain_ok=false / evidence_complete=false`，落盘摘要后返回；main 看到 `drain_ok=false` 不再开下一轮 |

### 1.4 A 第四轮复审的退出兜底

| 交错 | 修法 |
|---|---|
| 第 1 场关窗超时后选「继续等待」，重开第 2 场，再从字幕条 `app.quit()`：`aboutToQuit` 复用了第 1 场的 `_quit_result`，第 2 场带着 1 条在译 + 1 条排队退出，ASR 未关 | `stop_and_wait` 结果带 `run`；选「继续等待」时清空 `_quit_result`；`_on_quit` 只在 **`_close_state == "authorized"` 且 `result["run"] == 当前 run`** 时复用，否则为当前场重新结案 |

## 2. 建议接口

```python
# engine.py（实际实现）
def wait_drained(self, deadline: float | None = None, run: int | None = None,
                 poll: float = 0.02) -> bool:
    """等**本场**排空。判据是「not running and _stop_complete」；
    两个字段在 _state_lock 里一起读，认领的中间态看不到。"""
```

- `stop()` **不承诺总时长**：它内部各段仍各有上限，但 `close()` 可能阻塞，
  返回时可能仍在排空（`draining=True`）。宿主不能把“`stop()` 返回”当作已停止。
- 新增 `wait_drained(deadline)` 只做等待，不改变状态；`deadline` 是绝对时刻，
  由宿主在**发起停止时**一次算好（`time.monotonic() + 预算`），覆盖 close/排空/收尾。
- 事件侧已有 `status=stopped`，也可用事件；函数接口给没有事件循环的 CLI 用。
- 宿主统一入口 `echobridge.drain.stop_and_wait(eng, budget_s) -> dict`：
  **`stop()` 在后台线程执行**（`close()` 可能阻塞），主线程按绝对 deadline 等；
  返回 `drain_ok / drain_ms / budget_ms / queued / queued_finals / inflight`。
- `Engine.pending` 暴露同一份账，供超时结案时打印。

## 3. 明确结案

超时后不能假装成功：

- CLI：打印/返回 `drain_timeout`，退出码非 0（或明确的 warning 码），并列出 `queued_finals`；
- 基准：摘要写 `drain_ok=false`、`drain_timeout_ms`、`queued_finals`，该轮证据标不完整；
- GUI：保持「排空中…」，不静默退出；用户可再等或确认强制退出，强制退出要记日志。

## 4. 验收（本轮结果）

| # | 验收项 | 结果 |
|---|---|---|
| 1 | 初值不能误读：运行中 `_stop_complete=True`，`wait_drained(+0.2s)` 必须超时返回 False | `test_wait_drained_does_not_misread_initial_complete`：≥150ms 后才 False |
| 2 | `asr.close()` 阻塞超预算：按 0.3s deadline 返回 False、`drain_timeout` 有字段、`draining` 仍为 True | `test_stop_and_wait_times_out_when_close_blocks`：250–1500ms 返回，释放后 `wait_drained` True |
| 3 | 正常路径：预算内排空、`queued/queued_finals=0` | `test_stop_and_wait_normal_path_is_true` |
| 4 | 新场已开：等旧场返回 True，不卡在新场 | `test_wait_drained_returns_true_after_new_run_started` |
| 5 | 基准超时轮：`drain_ok=false`、证据不完整、**中止后续轮次** | `should_abort_rounds` 单测；摘要写 `drain_ok/drain_timeout_ms/queued_finals/evidence_complete` |
| 6 | GUI 关窗：运行/排空中 `ignore()` + 转后台排空；空闲直接放行 | `t_ui_close_defer`（36/0/1 通过） |
| 7 | CLI 超时：打印 `drain_timeout`（含 queued/queued_finals/inflight）、退出码 3 | 实跑 `run_provider.py … --drain-timeout=0.001`：`drain_timeout: 仍在排空（queued=0 queued_finals=0 inflight=0 elapsed=21.3ms budget=1.0ms）`，exit=3 |
| 8 | 完成晚于 deadline 不算成功 | `test_completion_after_deadline_is_not_reported_as_drained`：close 释放于 deadline 后，`wait_drained` 仍 False |
| 9 | 旧场迟到 `stop` 不停新场 | `test_late_stop_for_old_run_does_not_stop_new_run`：`stop(run1)` 后第 2 场仍 running |
| 10 | GUI 重复关窗 / 继续等待 / 确认强退 | `t_ui_close_defer`：真实 `QCloseEvent`，重复关闭被拦、No 回 idle、Yes 先 close 再 quit |
| 11 | 基准实际入口：首轮超时写失败摘要并中止 | 实跑 `bench_e2e … --rounds 2 --drain-timeout 0.001`：只出第 1 轮，摘要 `drain_ok=false / drain_timeout_ms=20.6 / evidence_complete=false`，打印中止提示 |
| 12 | 正式 CLI 超时非零退出 | `test_transcribe_cli_reports_drain_timeout`：`cmd_transcribe` 打印 `drain_timeout`、返回 3 |
| 13 | 旧场过期结论不随下一场停止翻转 | `test_expired_result_does_not_flip_when_next_run_stops`：第 2 场启动后与认领停止后都仍为 False |
| 14 | 关窗期间旧场 stopped 不启动第 2 场 | `t_ui_close_defer` 增段：`_start_pending=True` + 真实 `QCloseEvent` 后调 `_on_stopped`，`start` 未被调用、`run_no` 不变 |
| 15 | 基准超时摘要不依赖账本 | 实跑 `--rounds 2 --drain-timeout 0.001`：只 1 份摘要，`rows=0 / clock_reason=drain_timeout / evidence_complete=false`，无第 2 轮 |
| 16 | 退出兜底只复用同场结果 | `t_ui_quit_same_run`：缓存 run=1、当前 run=2 时 `_on_quit` 为第 2 场单独结案；同场已授权只等一次 |
| 17 | 全量 + GUI 回归；默认配置不变 | **601 passed / 2 xfailed**；GUI **38 项 37/0/1**；`config.json` 未写 |

> 其余 `tools/*.py`（`bench_pipeline`、`probe_overlay`、`probe_pipeline`、`smoke_multiturn`）
> 的 `eng.stop()` 已统一替换为 `stop_and_wait(eng)`，默认预算 12s。

## 5. 结论

**A 2026-11-07 验收通过。** 关键证据：跨场退出路径中第 2 场单独结案（1 条在译 + 1 条排队定稿均发布、ASR 已关、队列为空）；同场强退只等一次；28 条定向测试通过。
延期项：基准超时仍按摘要字段判定，接入自动化时再评估非零退出码。

**真机预算校准已完成**：见 `STAGE4_P4-07C_BUDGET.md`。19 次真实停机（volc + baidu）
全部在预算内结案，最坏 8220.7ms（英→中），12s CLI 预算余 3.8s、15s GUI 余 6.8s、
20s 基准余 19.3s；**15 / 12 / 20 维持不变**，超时积压为 0。

## 6. 排期

**C 先于 B。** B（满队不丢定稿）需要评估有界等待对 L1 的影响，等 C 的排空语义稳定后再单独开卡。
