# 阶段 4 · 待办与未验收项

> 2026-11-04 · **P4-04 接线通过（PASS_WITH_NOTES），不等于阶段 4 整体验收。**
> 本表只登记尚未交付的能力，避免把"接线测试通过"写成"翻译质量已改善"。

| ID | 项 | 状态 | 说明 |
|---|---|---|---|
| P4-04-T1 | 计时边界 | **已复核（A：PASS_WITH_NOTES）** | 直接记录入队/出队/准备完成/调用起止；四段与总耗时闭合，负值报异常不截零。**草稿入队也取 `self._clock()`**（调用方节流时间不写进队列）；`overhead_ms` 暂不拆。可用于同负载分段观测；`timing_error` 非空的记录单列，不混入正常分位数 |
| P4-04-C1 | 上下文快照 | **已复核（A：PASS）** | `mt.context_mode="snapshot"` 才启用；默认 legacy 走旧 deque。入队快照带 `scope`（出队核对，失配用空上下文但不丢任务）、水位只在真实边界建立且 `scope/floor` 成对发布（`ContextWindow._lock`）、候选 `floor<行号<当前行`、行状态短锁保证一致读取；诊断 `context_sent/context_state`。见 `STAGE4_P4-04C1_CONTEXT.md` |
| P4-04-C2 | 上下文预算 | **已复核（A：PASS_WITH_NOTES）** | `mt.context_budget_chars`（默认 400，0=不限）是**上文原译文字符合计上限**，不含正文/系统提示/术语块，也不是费用上限；超限从最旧整条丢，单条超预算也整条丢；**待译正文永不截断**；仅 snapshot 模式生效；`ContextSnapshot.trimmed` 随本次快照返回。V2 按 `state=empty 且 trimmed>0` 判预算裁空，`scope_mismatch` 单列。见 `STAGE4_P4-04C2_BUDGET.md` |
| P4-04-V1 | 真实模型遵守率 | 待办 | 只验证了"请求里有术语约束"，未验证模型是否照译；需固定集 + 人工裁定 |
| P4-04-V2 | 同负载延迟 | **已复核（A：PASS）** | 腾讯 6 行 / gap 1.2s，0→400 与 400→0 各一对：四组均结清、`evidence_ok=true`、定稿 6/6、丢失 0、未调用全是草稿；到达偏差 ≤1.4ms；预算 400 裁 2/1 条（A 第 5、6 行；B 第 6 行），预算 0 全 0；`400−0` call P50：A −226.8ms、B +66.0ms，暖 n 7–8，方向相反，**无法判定延迟影响**；摘要列名按各报告 `budget` 生成，B 对已用 `--resummarize` 重生成。P95 缺样本，质量归 V1。见 `STAGE4_P4-04V2_SAME_LOAD.md` |
| P4-05 | 保真检查 | 未开始 | 术语、数字、货币、百分比、单位、否定；首轮只报告，不自动重译。阶段 5 只做了术语/数值**疑似项**统计，不是 P4-05 的 confirmed error |
| P4-06 | Azure 双路径 / Qwen | 未开始 | Azure 先比较 `azure_speech + MT` 与内置译文；Qwen 仅诊断。阶段 5 有 `azure_translate`/`qwen_translate` 端到端初步数据，不替代本项 |
| P4-07 | 队列 / 超时 / 取消 | **P4-07-A 已通过；P4-07-C 已验收通过；P4-07-B 本地实现与并发验收已完成、待 A 审 B；四格采样待启动** | 满队定稿发 `error(scope=mt,row,rev,reason)`；`_prod_done` 门控 MT 退出；`_state_lock` + `_StopCtx` 认领本场，收尾不再读当前值；ASR 回调入口判 run+闸门，在途计数挡 MT 退出；采集帧 `_frame_lock` 内验场+入队、收尾先关闸再排帧后 flush；设备错误带 run；降级安装用 `_state_lock` 复核、实例只关一次。探针 6 组 silent=0，17 条定向单测。C 已验收通过（`wait_drained` 按完成时刻判 + `stop(run=…)` 绑场次；GUI 三态关窗；CLI/基准超时结案），结论见 `STAGE4_P4-07C_TASKCARD.md` §5。真机预算校准已完成（15/12/20 维持，见 `STAGE4_P4-07C_BUDGET.md`）；B 卡见 `STAGE4_P4-07B_TASKCARD.md`（16+12 瞬时未结、Gate 0 已跑）。见 `STAGE4_P4-07_PROBE.md` |
| D-02 | 重叠命中面 | 延期 | `yield` 与 `yield curve` 不因包含关系判冲突 |
| D-03 | 大小写提示 | 延期 | 源词匹配不区分大小写、目标译法保留大小写；随设置页/错误提示补 |

## 已确认的边界（不再扩展）

- 日志指纹沿用 `bench.digest()` 的 8 位 SHA1，仅用于诊断比对，**不作唯一标识或匿名化保证**。
- 同一术语命中多个别名时合并为 `A / B → 目标`；发送数量按术语条目计，不按别名数计。
- P4-04 只对**定稿**注入；草稿保持旧请求。
- 默认关闭；关闭时请求与旧版逐字节一致，原有 2 轮上下文行为不变。
- 冲突时整句跳过术语注入、继续正常翻译，只写诊断记录。
