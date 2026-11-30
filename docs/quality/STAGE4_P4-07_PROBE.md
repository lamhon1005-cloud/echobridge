# P4-07-A 验收报告：满队显式失败 + 停机排空

> 2026-11-06 · 执行 Agent B · 状态：**四轮反例已修，待 A 复审**
> 变更范围：`engine.py`（队列失败事件、停机排空状态、启动/停止认领、ASR 回调闸门、采集帧隔离）、
> `ui/app.py`（等 `stopped` 才允许重开、忽略旧场通知）、`tools/p4_07_probe.py`（确定性探针）、
> `tests/test_p4_07_final_queue.py`。
> **未改**默认引擎、阈值、用户 `config.json`、`config.example.json`。

---

## 1. 本轮修的两个洞

| # | 原现象 | 修法 |
|---|---|---|
| 1 | 满队且全是定稿时，最旧定稿被 `get_nowait()` 静默丢弃，没有事件、没有失败账 | 被挤掉/未能入队的定稿发 `Event("error")`，`meta` 带 `scope=mt`、`row`、`rev`、`reason`；入队仍非阻塞 |
| 2 | `stop()` 2 秒 join 到点就发 `stopped`，队列里还有定稿，线程仍活，界面允许重开 | 超时改发 `status=draining`（带排队/在途/`timeout`）；线程退出后才发 `stopped`；`start()` 在 `draining` 时拒绝重开，界面按钮保持禁用 |

**正常的新版取代**仍由 `_prune_obsolete_mt` 处理，不记失败事件；**队列拒绝不计 provider 调用**：
字符计量从“入队时”移到 `_mt_loop` 真正调用 `translate()` 前，被挤掉的定稿不再进翻译字符账。

### 1.1 失败事件契约

```python
Event(
    "error",
    row_id,
    "翻译队列已满，定稿被丢弃",
    meta={
        "scope": "mt",
        "reason": "queue_full_final_dropped" | "queue_full_enqueue_failed",
        "row": row_id,
        "rev": rev,
    },
)
```

- `queue_full_final_dropped`：队列满、无草稿可挤，`get_nowait()` 挤掉的是一条定稿；
- `queue_full_enqueue_failed`：挤掉一条后仍放不进去，新定稿未能入队；
- 草稿不走这个事件：草稿丢一条只是慢一拍，不算有效定稿。

### 1.2 停机状态契约

| 事件 | 时机 | `meta` |
|---|---|---|
| `status=draining` | 等生产者/等 MT 期间每 0.25s，以及各自超时那一刻 | `queued`、`queued_finals`、`inflight`、`producer_alive`、`timeout` |
| `status=stopped` | 生产者结束、ASR 关闭、MT 线程退出、用量落盘全部完成后，只发一次 | `summary`、`drained=True` |

`Engine.draining` = `not running and not _stop_complete`；`Engine.start()` 在 `draining` 时
抛 `RuntimeError`，界面不启用按钮，等 `stopped` 后自动执行排空期间点过的开始/重启。
`_stop_complete` 在阻塞的 `asr.close()` 期间仍为 False，所以 close 没返回前不能重开。

---

## 2. 确定性探针

`tools/p4_07_probe.py` 不再用固定 `sleep`：

- `BlockingMT.entered` 在进入 `translate()` 时同步置位，主线程 `entered.wait(2.0)` 后才继续；
- 账本读取 `translation` 事件（按 row+rev 全量记录，不再只留最高版本）、
  `error(scope=mt, reason=queue_full_*)` 事件，以及 `_mt_superseded` 的**实际移除记录**；
- 优先级：同 rev 已发布 → published；同 rev 已失败 → failed；实际被移除 → superseded；
  都没有才算 silent；
- **旧版本已发布时，后续更高 rev 不能把它改写成 `superseded`**；
- **旧版本已明确失败、新版后来发布时，旧版仍是 failed**。

```bash
PYTHONPATH=src .venv/Scripts/python.exe tools/p4_07_probe.py \
  --out docs/quality/results_p4_07/p4_07_probe.json
```

---

## 3. 证据

### 3.1 满队：2 条明确失败，13 条发布

1 条在飞 + 14 条定稿入队（队列 12 格）：

| 状态 | 条数 | 说明 |
|---|---:|---|
| published | **13** | row 1（在飞）+ row 4–15 |
| failed | **2** | row 2、row 3，`queue_full_final_dropped`，rev 1 |
| silent | **0** | — |
| superseded | 0 | — |

`calls=13`：只有 13 条真正进入 `translate()`；`UsageTracker.chars_total` 也等于这 13 条的字符数，
被拒的 2 条不计费。**旧版的 2 条 silent 已归零。**

### 3.2 停机：超时报「仍在排空」，释放后正常结案

1 条在飞阻塞 + 4 条排队：

| 观测 | 值 |
|---|---|
| `stop()` 返回耗时 | **约 2.0s（本次 2062ms，2s join 上限）** |
| 返回时队列 | 5 项（row 2–5 + 哨兵），`finals_left_at_return=[2,3,4,5]` |
| 返回时线程 | `alive=True`，`Engine.draining=True` |
| 返回前是否发 `stopped` | **False** |
| 释放替身后 | `stopped=True`，`draining=False` |
| 终态 | 5/5 published，silent=0 |

即：`stop()` 不再提前宣布停止；界面在这 2 秒内显示「排空中… 剩余 N」，按钮禁用；
线程退出后才发 `stopped` 并允许重开。

### 3.3 取代与重复发布

| 场景 | 结果 |
|---|---|
| 同队旧版 → 新版：rev 1 在队列里被 `_prune_obsolete_mt` 挤掉 | rev 1 **superseded**，rev 2 published |
| 旧版**先发布**，新版后发布 | rev 1 **published**（不改写），rev 2 **published**；superseded=0 |
| rev 1 满队失败、rev 2 后来发布 | rev 1 仍 **failed**，rev 2 published；不把 rev1 改写为 superseded |
| rev 1 被队列移除、rev 2 返回空 | rev 1 **superseded**（实际移除记录），rev 2 **failed**；不再记成 silent |

### 3.4 停机边界（A 的三个反例）

| 反例 | 修法 | 证据 |
|---|---|---|
| 阻塞旧识别器 `close()` 时，`draining` 变 False、`start()` 成功，旧收尾随后清掉新实例 | `_stop_finalized`（已认领）与 `_stop_complete`（已完成）分开；close 期间 `draining` 仍为 True；`invalidate()` 排空中只记 pending、不摘旧引用 | `test_start_blocked_while_asr_close_is_running`：start 抛「仍在排空」，旧 ASR 引用保留，close 完成才置空 |
| 音频线程超过 3s 仍在投递定稿，引擎先发 `stopped`，迟到定稿无消费者 | 新增 `_prod_done` + `_mt_exit_ok`：音频线程退出、ASR `close()` 完成前 MT 不退；等待超时只发 `draining(producer_alive=1)`，关 ASR、通知 MT、排空后才 `stopped` | `test_late_final_from_producer_is_translated_before_stopped`：超时后释放最后一条定稿，translation 事件先于 stopped |
| rev1 已失败/已被移除，rev2 发布或空结果导致账本错判 | 失败优先级高于「更新版本已发布」；取代只认 `_mt_superseded` 的实际移除记录 | 探针 `fail_then_publish`、`supersede_then_empty`；单测 `test_prune_records_removed_version` |

### 3.5 A 第二轮复审的三个新交错

| 反例 | 修法 | 证据 |
|---|---|---|
| 采集线程等待超时、队列首次为空仍在宽限期，`_stop` 让 `_loop` 直接退出，`_flush_on_stop()` 没执行 | `Queue.Empty` 分支只在「无宽限期」时才因 `_stop` 退出；宽限期内继续 `get`，最后一帧照常处理，到 `_drain_deadline` 才 flush | `test_loop_waits_grace_period_for_last_frame`：先经历一次空队列，再投入最后一帧，`processed=1` 且 `flushed` 非空 |
| MT 收到 `Queue.Empty` 后 `asr.close()` 同步提交 row 9，MT 已退出，row 9 留在队列；close 返回后的旧回调也会留下定稿 | 入队闸门 `_accept_finals` + `_mt_gate_lock`：close 期间闸门开着接纳尾包，close 返回后关闸；MT 退出前在闸门锁内**再查一次队列**；闸后旧回调计入 `_mt_stale_dropped` 并丢弃 | `test_close_enqueued_final_is_consumed_and_late_callback_rejected`：close 提交 row 9 被翻译；stop 后的 row 10 被隔离 |
| 摘要生成处暂停：`draining=False`，新场启动，事件顺序变成 `started → stopped` | `_stop_complete` 只在 `stopped` 事件发完后置真；`stopped` 带 `run` 场次号；`start()` 在摘要/事件期间仍被禁止；界面忽略 `run` 不匹配的旧通知 | `test_start_blocked_while_stop_summary_is_rendered`：摘要阻塞时 start 抛「仍在排空」；`ui/app.py` 对 `stopped.run` 做校验 |

### 3.6 A 第三轮复审的三个阻断

| 反例 | 修法 | 证据 |
|---|---|---|
| `stop()` 写 `running=False` 后、写 `_stop_complete=False` 前，`start()` 能开第 2 场；旧收尾随后关掉新场的 ASR，并发 `stopped(run=2)` | start/stop 用同一把 `_state_lock` 认领状态；停止时把**本场** `run`/`asr`/`mt`/`cap`/线程固定进 `_StopCtx`，收尾全程只用快照；锁外才做 `join()`/`close()`/通知 | `test_start_cannot_slip_into_stop_claim`：认领中 `run_no`/线程对象都不变，放开后 start 抛「仍在排空」；界面对 `run` 不匹配的 `stopped` 整条忽略（`t_ui_old_stopped`） |
| `stopped` 之后旧 ASR 的已绑定 sink 仍能发 `final` 和自带译文；已通过场次检查的回调暂停后能跨到新场发布 | 回调入口在**碰书稿/发事件之前**同时判 `run` 与 `_accept_finals`；已接纳回调计 `_asr_inflight`，`close()` 返回即关闸；MT 退出要求队列空**且**在途归零；已接纳回调的入队用 `_cb_state.accepted` 放行 | `test_asr_sink_rejected_after_stopped`：尾包零事件、`_mt_stale_dropped=1`；`test_accepted_callback_blocks_mt_exit_until_enqueued`：close 已返回仍不 `stopped`，放行后先出译文再 `stopped` |
| 旧设备在 `stopped` 后补交一帧，被第 2 场消费；旧设备错误也刷进新场 | 采集回调按场绑定（`_on_block_for` / `_on_error_for`）；`_accept_frames` 在收尾关闸，`_signal_mt_stop` 时清掉本场残留帧；宽限期内闸门仍开，尾帧照常进 flush | `test_loop_waits_grace_period_for_last_frame`（尾帧走带场次的入口，`_stale_frames=0`）；`test_capture_gate_isolates_old_run_frames_and_errors`：旧帧/旧错误被隔离，本场帧正常入队 |

### 3.7 A 第四轮复审的三处阻断

| 阻断 | 修法 | 证据 |
|---|---|---|
| `_stop` 先置位、`_drain_deadline` 后赋值：音频线程在中间处理 `Queue.Empty` 会直接退出，尾句不落稿、`flush=0` 却照样 `stopped`；`started` 还发了两遍 | 认领时**先设截止时间再置 `_stop`**（覆盖 `cap.join` 的 3s 上限）；`started` 收为每场一条 | `test_stop_sets_deadline_before_stop_signal_and_flushes_once`：屏障停在 `_stop.set()`，旧顺序结果 `['stopped']`（flush=0），新顺序 `flush → stopped` 且恰好一次 |
| 宽限期内已入队的帧在 flush 时还躺在队列里，随后被当残留清掉；旧回调验完场次后被暂停，恢复时帧落进第 2 场，设备错误也进了事件流 | `_frame_lock` 同时保护**验场 + 入队 + 关闸**；到点先关闸，再 `_consume_received()` 排完已收帧，最后 flush；设备错误带 `run`，界面按场过滤 | `test_frames_received_before_flush_are_processed`：判空与 flush 之间塞入 seq=7，顺序为 `frame → flush`、队列空、`_stale_frames=0`；`t_ui_old_stopped` 扩展旧场设备错误 |
| ASR 降级：预热在锁外阻塞，期间停止已认领；旧实例被关两次、候选一次没关，还被下一场复用 | 预热在锁外，**安装时用 `_state_lock` 复核 `run` 与 `running`**；停止已认领就关闭候选，安装先完成则由停止流程关闭；`_close_asr_instance` 按实例记账，每个只关一次 | `test_fallback_candidate_closed_when_stop_claimed_first`、`test_fallback_installed_then_stop_closes_it_once`：两种顺序下 old/new 各关闭 1 次 |

---

## 4. 代码位置

| 位置 | 改动 |
|---|---|
| `engine.py` `_enqueue_mt` | 入队闸门 + 满队失败事件；`_enqueue_mt_locked` 保留原逻辑；不再在入队时计字符 |
| `engine.py` `_fail_final` | 发 `error(scope=mt, reason=..., row=..., rev=...)` |
| `engine.py` `_loop` | 宽限期内 `_stop` 不再直接退出；等到 `_drain_deadline` 再 `_flush_on_stop()` |
| `engine.py` `_mt_loop` | `add_chars` 移到真正 `translate()` 前；退出前在 `_mt_gate_lock` 内复查队列与 `_asr_inflight` |
| `engine.py` `_on_asr_final_guarded` | 入口同时判 `run` + `_accept_finals`；在途计数挡住 MT 提前退出 |
| `engine.py` `_on_block_for/_on_error_for` | 采集帧/设备错误按场绑定；`_frame_lock` 内完成验场+入队；设备错误带 `run` |
| `engine.py` `_loop` | 到点先关帧闸门 → `_consume_received()` 排完已收帧 → `_flush_on_stop()` |
| `engine.py` `_fallback_asr` | 预热锁外；安装用 `_state_lock` 复核 `run`/`running`，停止已认领则关闭候选 |
| `engine.py` `_close_asr_instance` | 按实例记账，降级与停止不会把同一实例关两次 |
| `engine.py` `_signal_mt_stop` | 先关 `_accept_finals` 再放 `_mt_exit_ok`；close 后旧回调隔离 |
| `engine.py` `stop` / `_StopCtx` | `_state_lock` 内认领本场；收尾只用快照，不读届时的当前值；锁外 join/close/emit |
| `engine.py` `_await_producer_then_drain/_finish_after_producer` | 先等音频/ASR 生产者结束，再关 ASR、通知 MT、排空；超时只发 `draining`（带 `run`） |
| `engine.py` `_await_mt_drain/_drain_watch/_finish_stop` | MT 退出后 → `stopped`；`_stop_complete` 在 close/落盘后置真 |
| `engine.py` `draining` / `start` | `not running and not _stop_complete`；排空/close 期间禁止重开 |
| `engine.py` `invalidate` | 排空中只记 `_invalidate_pending`，不提前摘旧实例 |
| `engine.py` `_mt_superseded` | `_prune_obsolete_mt` 记录实际移除的 row/rev/by_rev |
| `engine.py` `_finish_stop` | 摘要算完才置 `_stop_complete`；`stopped` 带本场 `run`；只摘本场 ASR/MT 引用 |
| `ui/app.py` | `stop` 不再提前 `emit stopped`；`draining` 禁用按钮；`draining`/`stopped` 都校验 `run`，旧场通知直接忽略 |

---

## 5. 验证

| 项 | 结果 |
|---|---|
| 新增单测 | `tests/test_p4_07_final_queue.py` **17 passed**：满队、停机、阻塞 close、迟到定稿、取代、宽限尾帧、close 尾包、摘要交接、旧场 ASR 回调、认领窗口、sink 拒收、已接纳回调、采集隔离、截止时间顺序、flush 前排帧、降级两种顺序 |
| 旧红新绿 | 第四轮三处**逐项撤回修复**后分别失败于行为断言：`flush=0 → ['stopped']`、`('frame',7)` 不在顺序里、候选 `closed=0`；恢复后 17 条全绿 |
| 全量单测 | **591 passed / 2 xfailed**（32.8s） |
| GUI 回归 | **36 项：35 通过 / 0 失败 / 1 跳过**（新增「旧场 stopped 不覆盖新场状态」） |
| 探针 | 6 组场景：full 13/2/0/0、stop 5/0/0/0、supersede 2/0/0/1、fail_then_publish 14/2/0/0、supersede_then_empty 1/1/0/1、republish 3/0/0/0 |
| 用户配置 | md5 `0fa533c0…`、mtime `2026-11-04 08:50` 未变 |

---

## 6. 仍开放 / 风险

1. **C 优先于 B**：正常退出、CLI、基准工具仍可能在 `stop()` 返回时退出/关日志；
   先让它们等排空结果或超时后明确结案。满队不丢定稿（B）随后单独评估，避免把 MT 积压传回识别线程。
2. **两个硬上限**：生产者 3s、MT 2s。超时后 `stop()` 返回，界面保持「排空中」；
   若宿主在此刻强杀进程，剩余定稿仍会丢。要彻底闭合需 C。
3. **端到端未重跑**：本轮只证明“有效定稿终态可对账”，不证明 L1/成本改善；D5-01 维持不批准，
   D5-07 仅登记。
4. **P4-07 有效定稿门槛**：探针内 silent=0；真实会议仍需按同一账本跑一轮，才能作为默认替换依据。
