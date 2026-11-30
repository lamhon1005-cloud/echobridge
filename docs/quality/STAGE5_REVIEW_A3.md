# 阶段 5 · R2 离线修订复核包（第三轮，交 A）

> 2026-11-05 · 执行 Agent B
> 触发：A 对 R2 判 **CHANGES_REQUIRED**（分位数算法、生效参数、失败分母）。
> 本轮**未重跑引擎**，只读现有四轮 CSV/JSONL 离线重算；运行时默认、用户配置、
> `config.example.json`、UI 下拉均未改。
> 结论先说：**A 已接受 R2；D5-01 记为「复测后不批准」，D5-07 仅登记。
> P4-07-A 随后按 A 的指令实现：满队显式失败、停机等排空，见 §5。**

---

## 1. A 的三条 → 修订

| # | A 的指出 | 修订 | 证据 |
|---|---|---|---|
| 1 | `stage5_pool.py` 用最近秩，`bench.pct` 用线性插值 | 直接 `from echobridge.bench import pct`；用现有四轮 CSV 重生成 `retest_pool.json` 与全部文档 | `tools/stage5_pool.py`；`STAGE5_RETEST.md` §3 |
| 2 | 日志写 650ms，实际生效中文 900 / 英文 1050ms、硬切 30s | 报告分「配置值 / 生效值 / 首行观测」；写明日志打在 `prepare()` 之前；用火山参数替身跑 `prepare()` 复现 | `STAGE5_RETEST.md` §1；本文件 §3 |
| 3 | en-r1 共 20 行，1 行起于定稿、L4 不适用，应为 19/19/0 | 表格加 `†` 脚注，写明 `born_by=final`；删去无证据的 ReadTimeout/SSL 细分，只保留日志可见的 `百度翻译错误 30000` | `STAGE5_RETEST.md` §2 |

另外按 A 的口径把「冷/热」全部改称 **「每轮首个成功 L4 行 / 后续成功行」**；
这组数据每轮重建引擎，**没有单独测冷启动**，不能把首行观测写成冷启动 P95。

---

## 2. 分位数重算（`bench.pct` 线性插值）

旧值来自最近秩（`ceil(q/100*n)-1`）；新值直接调用 `echobridge.bench.pct`
（`numpy.percentile(..., method="linear")`），展示取 0.1ms。

| 方向 | 指标 | 旧（最近秩） | **新（bench.pct）** | 变化 |
|---|---|---:|---:|---:|
| 中→英 | L1 P50 (n=20) | 959.8 | **980.1** | +20.3 |
| 中→英 | L4 P50 (n=20) | 2570.4 | **2625.9** | +55.5 |
| 中→英 | L4 P95 (n=20) | 4114.1 | **4246.3** | +132.2 |
| 中→英 | L5 P50 | 1059.8 | **1108.3** | +48.5 |
| 中→英 | 后续行 L4 P95 (n=18) | 待验证 | **待验证** | — |
| 英→中 | L1 P50 (n=39) | 880.6 | **880.6** | 0 |
| 英→中 | L4 P50 (n=39) | 2326.3 | **2326.3** | 0 |
| 英→中 | L4 P95 (n=39) | 5193.1 | **5138.6** | −54.5 |
| 英→中 | L5 P50 | 1158.7 | **1189.8** | +31.1 |
| 英→中 | 后续行 L4 P95 (n=37) | 5132.5 | **4365.5** | −767.0 |

> `l1_p50` 的中→英变化最大：两轮各 10 条、P50 都落在同一位置，线性插值取两条之间的均值，
> 最近秩取上侧。两种算法都不改变「L1 > 800ms」的结论；L4 P95 也都在 6000ms 以内。
> JSON 里保留 `l1_p50`/`l4_p95`/`l5_p50`/`rest_p95` 与 `first_values`，便于逐项复核。

**判定不变**：

| 方向 | L1 P50 ≤800 | L4 P95 ≤6000 (n≥20) | 成本 ≤¥10/h | 结论 |
|---|---:|---:|---:|---|
| 中→英 | **980.1 FAIL** | 4246.3 PASS | **11.04 FAIL** | 不批准 |
| 英→中 | **880.6 FAIL** | 5138.6 PASS | **12.02 FAIL** | 不批准 |

---

## 3. 配置值 / 生效值 / 首行观测

### 3.1 三组值不能混写

| 层 | 中文 | 英文 | 来源 |
|---|---|---|---|
| 配置（临时 home） | `min_silence_ms=650` | `min_silence_ms_en=1050` | `config.json` |
| **生效（`prepare()` 后）** | **900ms** | **1050ms** | `_resolve_silence()` + `VolcAsr.preferred_min_silence_ms=900` 取 max |
| 硬切 | **30.0s** | **30.0s** | `VolcAsr.preferred_max_segment_s=30` 覆盖 `vad.max_segment_s=12` |
| 每轮首个成功 L4 行 | 6758.1 / 4114.1ms | 7074.1 / 4417.5ms | 逐行 CSV；**不是冷启动** |

### 3.2 替身复现

用与 `VolcAsr` 相同的 `preferred_*` 参数替身跑 `Engine.prepare()`（不建连、不联网）：

```
zh min_silence_ms= 900 max_segment_s= 30.0
en min_silence_ms= 1050 max_segment_s= 30.0
```

命令要点：`build_asr`/`build_vad` 替换为替身，`cfg.mode="asr"`，
`caps.apply_to(cfg, "volc", lang, dst)` 后 `eng.prepare()`。

> `bench_e2e` 的 `引擎 volc · zh→en · VAD 650ms` 打在 `prepare()` **之前**，是配置值；
> 两轮同方向的生效值一致，所以不是「两轮 VAD 不同」，而是「日志写的是配置值」。

---

## 4. 失败分母

| 轮次 | 行 | `born_by=final` | L4 成功/适用/失败 | 说明 |
|---|---:|---:|---|---|
| zh-r1 | 15 | 5 | 10/10/0 | 5 行起于定稿，不适用 L4 |
| zh-r2 | 15 | 5 | 10/10/0 | 同上 |
| **en-r1** | **20** | **1** | **19/19/0** | 1 行起于定稿，L1/L2 为空、L4 不适用 |
| en-r2 | 20 | 0 | 20/20/0 | — |

MT 失败：

| 轮次 | 次数 | 日志 | 是否草稿 | 失败字符 |
|---|---:|---|---:|---:|
| zh-r1 | 1 | `百度翻译错误 30000: text translate mt error` | 是 | 84 |
| en-r1 | 1 | 同上 | 是 | 70 |
| zh-r2 / en-r2 | 0 | — | — | 0 |

> JSONL 的 `error` 字段为空；A 要求的 `ReadTimeout` / SSL 细分**没有错误证据**，
> 已从文档删除。慢请求（`call_ms>3000`）：zh-r1 1 次、en-r1 1 次、en-r2 1 次。
> MT 层无自动重试，重试计数为 0。

---

## 5. P4-07-A：满队显式失败 + 停机排空（四轮反例已修，待复审）

按 A 的指令：满队按 row/rev 记真实失败；停机超时报「仍在排空」，
线程退出后才发 `stopped` 并允许重开；探针改用同步信号与按版本账本。
详见 `STAGE4_P4-07_PROBE.md`，原始结果 `results_p4_07/p4_07_probe.json`。

| 场景 | 结果 | 终态 |
|---|---|---|
| 满队：1 在飞 + 14 定稿 | 2 条 `error(scope=mt, reason=queue_full_final_dropped)`，row 2/3、rev 1 | **failed=2，published=13，silent=0**；calls=13，被拒 2 条不计费 |
| 停机：1 在飞阻塞 + 4 排队 | `stop()` 约 2.0s 返回，先发 `draining(timeout=True)`；返回时线程仍活、队列 4 条定稿 | 释放后发 `stopped`，5/5 published，silent=0 |
| 同队列取代 | rev 1 被 `_prune_obsolete_mt` 挤掉，rev 2 发布 | superseded=1 / published=1 |
| 旧版先发布 | rev 1 已发 `translation`，rev 2 后发布 | rev 1 仍 **published**，不改写为 superseded |
| rev1 失败、rev2 发布 | rev1 的 `queue_full` 失败账仍在 | rev1 **failed**，rev2 published；不改写为 superseded |
| rev1 被移除、rev2 空结果 | `_mt_superseded` 记录 rev1 的真实移除 | rev1 **superseded**，rev2 **failed**；不再是 silent |

**A 复审的三个反例**：

| 反例 | 修法 | 回归 |
|---|---|---|
| 阻塞 `asr.close()` 时 `draining=False`，start 成功后旧收尾清掉新实例 | `_stop_finalized`（认领）/`_stop_complete`（完成）分离；close 期间 draining=True；`invalidate` 排空中只记 pending | `test_start_blocked_while_asr_close_is_running` |
| 音频线程超时后仍投递定稿，引擎先 stopped | `_prod_done` + `_mt_exit_ok` 门控 MT 退出；超时只发 draining(producer_alive=1)，关 ASR、通知 MT、排空后才 stopped | `test_late_final_from_producer_is_translated_before_stopped` |
| 账本把已失败/已移除的 rev 错判 | 失败优先于“更高 rev 发布”；取代只认 `_mt_superseded` 实际移除 | 探针 `fail_then_publish` / `supersede_then_empty`；单测 `test_prune_records_removed_version` |

**A 第二轮复审的三个新交错**：

| 反例 | 修法 | 回归 |
|---|---|---|
| 采集超时后队列首次为空，`_stop` 让 `_loop` 直接退出，未执行 `_flush_on_stop()` | 宽限期内继续收帧；到 `_drain_deadline` 才 flush/退出 | `test_loop_waits_grace_period_for_last_frame` |
| MT 判空后 `asr.close()` 补交 row9；close 返回后的旧回调也留下定稿 | 入队闸门 + 闸门锁内复查队列；close 期间接纳尾包，close 后关闸，旧回调计 `_mt_stale_dropped` | `test_close_enqueued_final_is_consumed_and_late_callback_rejected` |
| 摘要生成处暂停导致 `started → stopped` | `_stop_complete` 在 stopped 发完后置真；事件带 `run`；界面忽略旧 run | `test_start_blocked_while_stop_summary_is_rendered`；`ui/app.py` 校验 `stopped.run` |

**A 第三轮复审的三个阻断**：

| 反例 | 修法 | 回归 |
|---|---|---|
| stop 写 `running=False` 后、`_stop_complete=False` 前 start 能开第 2 场；旧收尾关掉新场 ASR 并发 `stopped(run=2)` | start/stop 同一把 `_state_lock` 认领；停止固定本场 `run`/`asr`/`mt`/`cap`/线程进 `_StopCtx`；收尾只用快照，锁外 join/close/emit | `test_start_cannot_slip_into_stop_claim`；界面 `t_ui_old_stopped` 忽略旧 `run` |
| `stopped` 后旧 ASR 已绑定 sink 仍能发 final/自带译文；已通过场次检查的回调能跨场发布 | 回调入口先判 `run` + `_accept_finals`；已接纳回调计 `_asr_inflight`，MT 退出要求队列空且在途归零；已接纳回调的入队用 `_cb_state.accepted` 放行 | `test_asr_sink_rejected_after_stopped`、`test_accepted_callback_blocks_mt_exit_until_enqueued` |
| 旧设备 `stopped` 后补交一帧被第 2 场消费，旧设备错误刷进新场 | 采集回调按场绑定；`_accept_frames` 收尾关闸并在 `_signal_mt_stop` 清残留帧；宽限期内照常收 | `test_capture_gate_isolates_old_run_frames_and_errors`；宽限尾帧用例改走带场次入口 |

**A 第四轮复审的三处阻断**：

| 阻断 | 修法 | 回归 |
|---|---|---|
| 先置 `_stop` 后设截止时间：音频线程在中间遇空队列直接退出，尾句不落稿却照样 `stopped`；`started` 重复两遍 | 先设 `_drain_deadline` 再置 `_stop`；`started` 收为每场一条 | `test_stop_sets_deadline_before_stop_signal_and_flushes_once` |
| 宽限期内已入队的帧留在队列被清掉；旧回调验完场次后被暂停，帧/设备错误跨到新场 | `_frame_lock` 保护验场+入队+关闸；到点关闸→排完已收帧→flush；设备错误带 `run`，界面过滤 | `test_frames_received_before_flush_are_processed`；`t_ui_old_stopped` |
| ASR 降级预热阻塞期间停止已认领：旧实例关两次、候选一次没关还被复用 | 预热锁外，安装用 `_state_lock` 复核 `run`/`running`；`_close_asr_instance` 按实例只关一次 | `test_fallback_candidate_closed_when_stop_claimed_first` 等两条 |

**结论**：探针 6 组场景 silent=0；P4-07-A 四轮反例在替身下闭合。
C（正常退出/CLI/基准等排空）优先于 B（满队不丢定稿）；端到端未重跑，D5-01 维持不批准。

---

## 6. 文档 / 工具改动

| 文件 | 改动 |
|---|---|
| `tools/stage5_pool.py` | 复用 `bench.pct`；`L4_first`/`L4_rest` 替代 `cold`/`hot`；输出 `rest_p95`/`first_values` |
| `docs/quality/STAGE5_RETEST.md` | 新数值；配置/生效/首行分列；en-r1 分母脚注；删无证据的 SSL/ReadTimeout 细分；A 裁定 |
| `docs/quality/STAGE5_SCORECARD.md` | §7.4 新数值与口径；§7.2 状态改「复测后不批准」 |
| `docs/quality/STAGE5_TASKCARD.md` | §5.2 改「首行/后续行」；§5.1 补生效值 |
| `docs/quality/STAGE5_DECISION_TABLE.md` | D5-01 改「复测后不批准」；新增 §2.1 R2 修订；§4 改 A 裁定 |
| `README.md` / `AGENTS.md` / `docs/DEVLOG.md` | 同步 4.25/5.14s、980.1/880.6ms、复测后不批准 |
| `docs/quality/STAGE4_P4-07_PROBE.md` | 更新为 P4-07-A 验收报告（满队/停机/取代/重复发布） |
| `tools/p4_07_probe.py` | 确定性探针：`entered` 同步信号、按 row+rev 全量账本、读失败/取代事件 |
| `tests/test_p4_07_final_queue.py` | 新增 17 条：满队、停机、阻塞 close、迟到定稿、取代、宽限尾帧、close 尾包、摘要交接、旧场 ASR 回调、认领窗口、sink 拒收、已接纳回调、采集隔离、截止时间顺序、flush 前排帧、降级两序 |
| `src/echobridge/engine.py` | `_fail_final`、`_prod_done`/`_mt_exit_ok`、`_stop_complete`、`_mt_superseded`；入队闸门 `_accept_finals`/`_mt_gate_lock`；`_loop` 宽限期；**`_state_lock` + `_StopCtx` 认领**；**ASR 回调闸门 + `_asr_inflight`**；**`_on_block_for`/`_on_error_for` 按场隔离** |
| `src/echobridge/ui/app.py` | `stop` 不再提前 `emit stopped`；`draining` 禁用按钮；`stopped` 后才恢复/pending start |
| `docs/quality/STAGE4_PENDING.md` | P4-07 状态改「三反例已修，待复审；C 优先于 B」 |
| `docs/quality/STAGE4_P4-07C_TASKCARD.md` | 新增 C 任务卡（正常退出/CLI/基准等待排空） |

**R3 离线修订未改**：`src/echobridge/config.py`、`config.example.json`、用户 `config.json`、
UI 下拉。上一轮为计费加的 `_note_mt(in_len=...)` 仍在，只写基准旁路，不改事件契约。
**P4-07-A 随后按 A 的指令改了** `engine.py` 与 `ui/app.py`，见 §5 / §6。

---

## 7. 验证

| 项 | 结果 |
|---|---|
| 阶段 5 指标单测 | **6 passed**（`tests/test_stage5_metrics.py`，新增分位数同口径） |
| P4-07-A 单测 | **17 passed**（`tests/test_p4_07_final_queue.py`） |
| 旧红新绿 | 第四轮三处逐项撤回修复后均落在行为断言上（flush=0 / 帧丢失 / 候选未关），恢复后全绿 |
| 全量单测 | **591 passed / 2 xfailed** |
| GUI 回归 | **36 项：35 通过 / 0 失败 / 1 跳过（云端）** |
| 用户 `config.json` | 未改；mtime `2026-11-04 08:50`、md5 `0fa533c0…` |
| 复算可复现 | `PYTHONPATH=src .venv/Scripts/python.exe tools/stage5_pool.py` 输出 980.1/880.6、4246.3/5138.6 |
| P4-07 探针 | 6 组场景全部 `silent=0`；stop 返回时 `draining=True`、队列仍有 4 条定稿、释放后 5/5 published |

---

## 8. 请 A 复核

1. **R2 离线修订是否接受？** 分位数统一 `bench.pct`、配置/生效/首行分列、
   en-r1 分母 19/19/0、删无证据的 SSL/ReadTimeout 细分。
2. **P4-07 的下一步**：先做「显式失败记账」（A 方案，最小改动），
   还是直接做「不丢定稿 + 停机同步排空」（B/C）？D5-01 的拒绝决定无需重审。
