# P4-07-B 任务卡：满队不丢定稿 + L1 对照

> 2026-11-07 · 执行 Agent B · 状态：**本地实现完成：`_mt_inbox(16)` + `mt-feeder` 已接入；§1.3 六用例与 B1a/B1b/B2/B3 并发验收全绿，待 A 审 B；四格采样待启动**
> 前置：P4-07-A 已通过；P4-07-C 已通过（15/12/20 秒预算维持）。
> 基线：git 工作区 C 通过版（`stop_and_wait` + `_stop_done` + 三态关窗 + 基准失败分支）。
> **A 已认可**：容量 **inbox 16 + `_mtq` 12**；两档各自做同负载 B−C 配对。
> 本轮按 A 的三条改：① feeder 退出改成 `_feeder_stop`（close 之后才置）+ inbox/held/在途，
> 补「close 未交尾包、暂时没有在途回调」反例；转交与取件都在同一短锁成对提交；
> ② **单段判定改按真实 `meta.seg`**（不再用 `segments=len(clocks)`），保留 clocks 供 L3/L5 配对；
> ③ 满队主统计窗冻结 **0–75s**，`queued_finals≥8`（76.7s）与 `_mtq==12`（53.5s）分开记，
> 按主窗 n 重新算轮对（满队需 10 对），P95 尾部线当前素材不判。
> **基准工具、离线重算与 C 版 Gate 0 已完成，见 §3.3。**
>
> **本轮文件复核（A「复审结论维持」后，仍是第五轮、仍未改运行时）**：
> ① §2.3 B3 第③步计数订正为 `queued_finals=27 / inflight=1`（inbox 15 + `_mtq` 12），
> 尾包入队后才回到 28，再核 `published` 先于 `stopped`；B3 与 5a 的分界保持通过。
> ② `tools/l1_recheck.py` 补证改为**逐条**补齐所有缺段号 final，只收同轮、同
> `(row, rev)`、`draft is False` 且段号唯一的定稿 MT 记录；已确认跨段记 `cross`，
> 其余仍缺段号记 `unknown`。
> ③ 覆盖判定抽到 `tools/l1_common.py`，现场/离线共用原始采样端点 + 显式 `None`；
> 满队轮仅 `win_coverage_ok is True` 纳入。回归：`0.0s` 通过、`0.42s < 0.44s` 失败。
> 用原 Gate 0 产物复算，核心字段与留档逐项一致（未重跑 Gate 0）。
>
> **A 已放行 B3，进入本地实现与并发验收。四格采样前再补两条工具回归（本轮已完成）**：
> ① **单段判定统一**：`seg_state` 收进 `tools/l1_common.py`，现场 `_seg_state` 由
> 「只看首条」改为「看全部条目」。`partial=[7], final=[7, None]` 两边都记 `unknown`；
> 已确认跨段（≥2 个段号）仍优先记 `cross`。口径同步 §3.1。
> ② **配对入口只认关账后证据**：`should_admit_round` 增加硬门槛
> `evidence_complete is True`；新增 `load_final_summary` / `admit_round_file`，
> 配对必须读最终 `*_summary.json`。`evidence_complete=False` 与 JSONL 里
> `summary_scope=pre_close` 的关账前快照都拒绝纳入。口径同步 §3.5-4。
> 封存产物复算不变：常态 4 条 / 1460.7ms、满队 3 条 / 1200.2ms，补证 6 / 8 条 final。

---

## 1. 满队验收（行为与账本）

### 1.1 基线（C 版实测）

复用 `tools/p4_07_probe.py` 的 `full` 场景：阻塞翻译替身，先占住 1 条在飞，再连投
14 条定稿（`row 2..15`，`rev=1`）。C 版结果：

| 指标 | C 版 |
|---|---:|
| 应译定稿 | 15 |
| published | **13** |
| 满队显式失败 | **2**（row 2/3，`queue_full_final_dropped`） |
| silent | 0 |
| provider 调用 | 13 |

### 1.2 B 的目标

翻译替身**全部成功**时：

| 指标 | B 目标 |
|---|---:|
| 应译定稿 | 15 |
| published | **15** |
| 满队失败 | **0** |
| silent | **0** |
| 取代 | 只允许“同 row 更新 rev”造成的实际移除，且有 `_mt_superseded` 记录 |

**对账口径**：从「应译定稿」集合开始，按 `(run, row, rev)` 三元组逐条记账，
终态只能是 `published` / `superseded`（必须能在 `_mt_superseded` 找到 `row/rev/by_rev`）
/ `failed`（必须有一条带 `reason` 的 `error`）。三元组不许丢、不许重复发布。
账本沿用 `p4_07_probe.py` 的优先级：published > failed > superseded > silent。

**B 版实测（本轮实现后，`p4_07_probe.py` 九组场景）**：

| 场景 | published | failed | overflow | silent | superseded |
|---|---:|---:|---:|---:|---:|
| full（15 连发） | **15** | 0 | 0 | 0 | 0 |
| stop（1 在飞 + 4 排队） | 5 | 0 | 0 | 0 | 0 |
| supersede（同 row 两版） | 2 | 0 | 0 | 0 | 1 |
| full_then_revise（满队后补 rev2） | 16 | 0 | 0 | 0 | 0 |
| supersede_then_empty（rev2 空） | 1 | 1 | 0 | 0 | 1 |
| republish（两版都发布） | 3 | 0 | 0 | 0 | 0 |
| overflow（第 30 条） | **29** | 0 | **1** | 0 | 0 |
| tail（有空位尾包） | 3 | 0 | 0 | 0 | 0 |
| drafts_full（12 草稿占满） | **16** | 0 | 0 | 0 | 0 |

- `stop` 场景：`draining(timeout=True)` 先到，返回时 `queued=4 / queued_finals=4 / inbox=0`，
  `thread_alive=True`、`draining=True`、`stopped_before_release=False`；放行后才 `stopped`。
- 所有场景 `silent=0`；同 row 取代只在 `_mt_superseded` 有实际移除记录时记 `superseded`。

### 1.3 必须覆盖的用例（按 A 的要求拆开）

| # | 场景 | 断言 |
|---|---|---|
| 1 | **15 条连发 + 暂停 feeder**：先确认第 1 条已进入 `translate()`（替身 `entered` 信号），再暂停 feeder，投余下 14 条，最后放行 | 15 条全部被接纳（14 ≤ inbox 16）；放行后 15 published、0 failed、0 silent；provider 调用 15 |
| 2 | **草稿占满**：`_mtq` 12 格全是草稿，再来定稿 | 定稿进 inbox 不被挤掉；草稿可丢；终态 15 published、0 failed |
| 3 | **同一行版本替换**：row 2 的 rev1/rev2 先后入队 | rev1 `superseded`（有实际移除记录），rev2 `published`；不重复计费 |
| 4 | **满队时停止** | 关闸后排空：已接纳定稿全部结案，`stopped` 在最后一条之后；超预算按 C 报 `draining`/宿主超时 |
| 5a | **满载拒收**：16 待转交 + 12 待 MT + 1 在译**同时占满**，再投 1 条 | 这一条（第 30 条）立即 `error(queue_overflow_final_dropped)`；**已接纳的 29 条一条不被挤掉**，最终全部结案 |
| 5b | **尾包成功（有空位）**：已获准的 ASR 尾包回调，入口先腾出 1 个 inbox 槽再放行 | 入队成功、不被拒、最终 `published`；`_mt_stale_dropped` 不变 |

> - 29 条是**瞬时未结上限**：`16 待转交 + 12 待 MT + 1 在译`。结案一条就释放一格，
>   所以一场里可以处理远超 29 条，只是**同一瞬间**不会超过 29 条未结。
> - 5a 与 5b 必须分开：5a 验“满了就明确失败”，5b 验“接纳后不会被容量反悔”。
>   把两者合成一条，会掩盖“先接纳、后挤掉”这类错误。

### 1.4 验收命令

```bash
PYTHONPATH=src .venv/Scripts/python.exe tools/p4_07_probe.py --out <tmp>/p4_07_probe.json
# 期望：full 场景 15/0/0；其余五组 silent=0
PYTHONPATH=src .venv/Scripts/python.exe -m pytest tests/test_p4_07_final_queue.py -q
# 期望新增：15 条全发布、满载拒收、尾包成功、满队停止、同 row 替换
```

---

## 2. 负载边界（本卡的核心承诺）

### 2.1 方案：有界入站缓冲 + 专用 feeder 线程

**不改 `_mtq`（12 格）的消费模型**，在它前面加一层**容量 16** 的入站缓冲：

```
采集线程 ──帧──> _q ──> loop(识别/VAD) ──定稿──┐
ASR 回调 ──────────────定稿──────────────────┤──> _mt_inbox(16) ──> mt-feeder ──阻塞 put──> _mtq(12) ──> mt 线程
```

- **等待只发生在 `mt-feeder` 线程**：只有它会因为 `_mtq` 满而阻塞。
- 采集线程与 `loop`（识别/VAD）**永不因翻译积压而阻塞**：`_enqueue_mt` 只做
  「同 row 旧 rev 移除 + 追加到 inbox」，O(1)、不等待。
- ASR 回调同理，只追加，不等待。
- **接纳 = 入队，同一步**：在 `_mt_gate_lock` 内一次完成「判场次 + 判闸门 + 查占用 +
  追加」，不存在“已获准但没位置”的中间态。

### 2.2 定量边界：瞬时未结，按排空时间定规模

| 项 | 上限 | 计数口径 | 超界行为 |
|---|---:|---|---|
| `_mtq`（已交付、待 MT 取） | **12** | put 成功、MT 未取 | feeder 阻塞等待；**不再挤掉已接纳定稿** |
| `_mt_inbox`（已接纳、待转交） | **16** | 含 feeder 已取出、尚未 put 成功的那 1 条 | 入口按实际占用拒收 |
| 等待总量 | **28**（16 + 12） | 两级相加 | — |
| 在译 | **1** | `_mt_busy` | — |
| **瞬时未结上限** | **29** | 28 等待 + 1 在译 | 第 30 条立即 `error(queue_overflow_final_dropped)` |
| 草稿 | 每 row 至多 1 条（同段覆盖） | 直接进 `_mtq`、**不占 inbox 额度**；满则丢 | 草稿可丢，不记账（与 C 一致） |
| 估算内存 | 29 ×（正文 ≤ ~1KB + 上下文快照 ≤ ~2KB）≈ **≤ 0.1MB** | 定稿结案即释放 | 不随会话时长增长 |

**为什么是 16 而不是 512/524。** 524 条按单线程 300ms/条算，光翻译就要
**157.2 秒**——远超任何宿主预算（12/15/20 秒），等于承诺一段永远结不了案的积压。
16 格覆盖验收里的 **14 条连发**（余 2 格），即使 feeder 当时还没获调度。

| MT 每条 | 29 条**翻译服务时间** | 结论 |
|---:|---:|---|
| 300ms（替身口径） | **8.7s** | 服务时间本身落在 12/15/20s 预算内 |
| 600ms | 17.4s | 超 CLI/GUI；基准 20s 仍够 |
| 800ms（本机实测慢端） | 23.2s | 三个预算都超 → 宿主按 C 超时结案并报 `queued_finals` |

> **8.7s 只是替身的翻译服务时间，不是“宿主一定按时结案”的证据。**
> 宿主是否按时结案，一律看完整停机计时 `drain_ms`（含生产者等待、`asr.close()`、
> 两级排空、收尾），并按 C 的 `stop_and_wait` 口径判定。

### 2.3 停机交接（写到交接点）

顺序（`stop()` 内部）：

1. 停生产者：采集 `join ≤ 2s`，宽限期内继续收尾帧。
2. 关 ASR：`close()` 可能阻塞；**此期间 `_accept_finals` 仍开**，允许它刷尾包入队。
3. 关接收闸：`_accept_finals=False`、`_accept_frames=False`。此后新回调拒收；
   **闸关之前已获准的回调继续完成入队**（接纳=入队，无中间态）。
4. **`close()` 返回之后**才置 `_feeder_stop`（它代表“本场接收闸已关、ASR 不会再交尾包”）。
   feeder 把**手里那条 + inbox 剩余**全部 put 进 `_mtq`。
   - **容量等待放在共享锁外**：feeder 取件（短临界区）→ 释放锁 → 再 `put()`；
     `_mt_gate_lock` 是生产者/回调共用的，拿着它等容量会直接死锁。
5. **feeder 的退出条件**（不是“交付完就退”，也不能只看 `_stop`）：
   **`_feeder_stop`（close 之后才置）** **且** `inbox 空` **且** `无 held`
   **且** `_asr_inflight == 0`。
   - **只看 `_stop` 会提前退**：停止刚发起、`close()` 还没交尾包时，「inbox 空 + 无 held +
     在途 0」可能同时成立，但尾包就在下一刻到——退了就没人转交。
   - 退出前置 `_feeder_done=True`。
6. MT 退出条件（全部满足）：
   `_stop` **且** `_mt_exit_ok` **且** `_feeder_done` **且** inbox 空 **且** 无 held
   **且** `_mtq` 空 **且** `_asr_inflight == 0`。
   **不依赖哨兵腾位置**：哨兵可能因 `_mtq` 满被丢/排队，改用 `get(timeout=0.1)` +
   条件轮询，哨兵只作尽力唤醒。
7. `_finish_stop` → `_stop_done[run] = now` → `stopped`（带 `run`）。

**转交的原子计数（`held → _mtq → inflight`）**：三处转移都要在同一把短锁里成对提交：

1. **feeder 转交**：`put_nowait()` 成功与 `held` 清除**同一次提交**——否则会出现
   「`put` 已可见、held 还没清」的窗口，`pending` 把同一条算两次。
2. **MT 取件**：从 `_mtq` 摘取与 `_mt_busy=True` 同一次提交——否则「已出队、未计入 inflight」
   的窗口里，`queued_finals + inflight` 会少一条。
3. **`pending` 读取**：在同一把锁下取快照，`queued` 与 `inflight` 才互斥。

规则：

| 字段 | 组成 | 备注 |
|---|---|---|
| `queued` | `len(_mt_inbox) + held + _mtq 条数` | 宿主要看到**两级等待合计** |
| `queued_finals` | 上式中定稿的部分（草稿不计） | `queued` 的子集 |
| `inflight` | `1 if _mt_busy` | MT 开始调用即转入，不再计入 `queued_finals` |

- 一条定稿的生命周期单次计数：`inbox → (held) → mtq → inflight → 结案`；
  每次转移都在同一把短锁里「从上一级摘除 + 计入下一级」。
- 收发的总口径：**锁外等容量，锁内非阻塞收发并记账**——等容量（`_mtq` 满）绝不在锁内，
  锁内只做 `put_nowait` / `get_nowait` 与计数。
- `drain.timeout_note` 增加 `inbox=` 字段。

**必须覆盖的交接交错**：

| # | 交错 | 断言 |
|---|---|---|
| B1a | **close 未交尾包、且暂时没有在途回调**：`_stop` 已置、inbox 空、held 空、在途 0，但 `close()` 尚未返回（闸还开着） | feeder **不得**置 `_feeder_done`（因为 `_feeder_stop` 还没置）；随后 close 交出一条尾包 → 必须被接纳并 published，`stopped` 在它之后 |
| B1b | **空 inbox 仍有已获准回调**：inbox 已空，但一条已获准的 ASR 尾包还在入队路上，暂停它 | `_asr_inflight` 挡住 feeder 与 MT；放行后该条入队并 published，`stopped` 在它之后 |
| B2 | **转交瞬间取 `pending`**：在 `put` 成功与 held 清除之间取一次 `pending` | 该条**只出现一次**（要么算 held，要么算 mtq），`queued` 不因转交而跳增 |
| B3 | **满队 + feeder 等待 + 尾包入队**（四步，**不能**与 5a 混成一条） | ① 29 条占满（inbox 16 + `_mtq` 12 + 1 在译）时：`queued_finals=28`、`inflight=1`；② feeder 阻塞在 put 期间，测试线程能**立刻拿到 `_mt_gate_lock`**（证明等容量不占共享锁）；③ 让 feeder 完成一次转交 → inbox 腾出 1 格，断言 **`queued_finals=27`、`inflight=1`**（inbox 15 + `_mtq` 12 = 27）；④ 此时才放行已获准的尾包 → 入队成功（不触发超界），**尾包入队后 `queued_finals` 回到 28**；再核对尾包先 `published`、后 `stopped` |
| 5a 与 B3 的分界 | 5a 是“**满格时新来的**定稿”必须拒；B3 是“**先腾出格再放行**”的已获准尾包必须成 | 两条都过，才说明“超界显式失败”和“接纳不反悔”同时成立 |

### 2.4 明确不做

- 不做无界队列（内存不可控）。
- 不让采集/识别线程等队列（会把 MT 积压传回识别链路，直接伤 L1）。
- 不做 MT 限流（D5-07 单独登记）。
- 不改草稿策略（草稿仍可丢）。
- 不为腾容量挤掉**已接纳**的定稿（C 的 `get_nowait()` 挤最旧定稿路径在 B 里删除）。

---

## 3. L1 对照（同负载下 B−C 配对）

### 3.1 口径

- 指标：`L1_first_char_ms` = **首个 partial 的时刻 − 本行开口**（`BASELINE.md` §4 口径）。
- **单段判定按真实 `meta.seg`**，分三态（现场与离线共用 `tools/l1_common.py` 的 `seg_state`）：
  - `single`：只涉及一个音频段，且**所有 partial 与 final 的段号都存在且相同** → 进主样本；
  - `cross`：出现 ≥2 个不同段号 → 进 `l1_all_*`，不进主判定（`a_on` 属于首段，会造 10s 级伪影）。
    **`cross` 优先**：只要已确认跨段，即使还有条目缺段号也记 `cross`；
  - `unknown`：未确认跨段，且**仍有任何一条** partial / final 缺段号 → **不进主样本**
    （缺段号不等于同段；只看首条会把 `partial=[7], final=[7, None]` 误判成单段）。
    旧产物可用同轮同 `(row, rev)` 的非草稿定稿 MT 记录**逐条**补证；补不到就留 `unknown`。
- 报告：有效 `n`、缺测（`born_by=final` + `cross` + `unknown`）、`dropped_frames`、`clock_ok`、P50、差值区间。
- **本条对照测的是「同一负载下 B 相对 C 的增量」**，不是「满队相对常态」。跨档比较测到的全是负载。

### 3.2 两档 × 两版本（四格）

| 档位 | C 版 | B 版 | 该格条件 |
|---|---|---|---|
| 常态 | C-normal | B-normal | 不预填、不阻塞；`queued_finals` 峰值 <8 |
| 满队 | C-full | B-full | **预填 12 条合成定稿 + MT 阻塞窗 0–75s**；窗内 `queued_finals ≥ 8` |

- **同一档位内 C 与 B 交替跑**（C,B,C,B…），两轮紧邻；两档各自出 B−C 差值。
- **满队为什么用预填而不是“按自然到达堆满”**：这段素材的云端分段常是 15–20s 一条
  （0.05–0.07 条/s）。实测按 40s 压力窗自然堆积，峰值只到 **6 条**（见 §3.3 旧尝试），
  均匀到达假设不成立。预填把“满队”变成**与语音密度无关的确定条件**：
  - 12 条合成定稿（`row = -1…-12`，不计入分析）先把 `_mtq` 占满；
  - 替身在 `[0, 75s]` 音频窗内阻塞，队列保持满；窗尾释放，按 300ms/条排空（12 条 ≈ 3.6s）；
  - 真实定稿在整段窗口内都走“满队路径”，L1 才是真的在满队下测的。
- **积压必须被证明，而且要覆盖主窗**：按 0.2s 采样 `pending`，分别记 `queued_finals≥8` 与
  `_mtq==12` 两段时长；**主窗内每一条入样行的 `a_on` 都必须落在 `queued_finals≥8` 的观测区间内**。
  峰值 <8、主窗内单段 L1 为空、或有入样行落在积压区间之外 → 该轮作废（**不换窗、不改窗口上限**）。
- **两档都关草稿**（`--no-draft`）：草稿也走 `translate()`，会抢占槽位、让压力时序不可复现；
  关掉不影响 L1（L1 取 ASR 侧首个 partial）。

### 3.3 素材与 Gate 0（C 版实测，已完成）

素材：`test video/zh-l1-120s.wav`——从 `test video/zh-jiebian test.wav`（556.4s）的
**60–180s** 截取（16k/mono/16bit，wav 头截取，不重采样）；`test video/` 不入 git。
ASR `volc`、VAD 配置不变、`--pacing realtime`、MT 用确定性替身。

| 格 | 行数 | 有 L1 行 | 单段有效 n | 单段 P50 / P95 | **主窗 0–75s n / P50** | `_mtq` 峰值 | `queued_finals` 峰值 | `queued_finals≥8` | **`_mtq==12`** | MT 丢弃 | `drain_ms` |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| C-normal | 22 | 6 | **6** | 1460.7 / 2800.5 | **4 / 1460.7** | 4 | 4 | 0s | 0s | 0 | 1303.9 |
| C-full | 22 | 7 | **7** | 900.5 / 1872.3 | **3 / 1200.2** | **12** | **12** | **76.7s** | **53.5s（22.0–75.5）** | 5 | 651.4 |

- 证据：`results_p4_07/gate0_normal2_*`、`gate0_full4_*`（summary / rows / pending / recheck.json）；
  离线重算工具 `tools/l1_recheck.py`（只读现有产物，不调供应商）。
- **两段时长不能混写**：76.7s 是 `queued_finals≥8`（含 feeder 手里的与在译前的积压），
  真正 `_mtq==12` 只有 **53.5s（22.0–75.5s）**。压力覆盖要看这两段与主窗是否重叠。
- **单段判定按真实 `meta.seg`**：`seg_ids == 1` 且首个 partial 与首个 final 同段。
  `segments = len(clocks)` 只是“定稿/时钟条数”，同一段发两次定稿会变成 2——
  旧实现因此把一条 500ms 的有效行误判为“合并行”（A 的反例，已修并加回归）。
- **单段行数很紧**：整轮 6–7 条，主窗内只有 **3（full）/ 4（normal）** 条。
  六对**不能**算成 36 条；按 3 条/轮，满队档要 **10 对**才够 30 条（见 §3.5）。
- **缺段号的补证**：两轮的 final 事件都没带段号。**逐条**补齐（同轮、同 `(row, rev)`、
  `draft is False` 的定稿 MT 记录，且该键下段号唯一）后 `cross=0 / unknown=0`，
  主窗 n 与 P50 不变（补证行数 6 / 7，补证 final 条数 6 / 8）。同一行发多次定稿要
  各查各的 `rev`；草稿记录与段号有歧义的键一律不采信，仍缺段号记 `unknown`。
- **覆盖检查**：full 主窗 3 条全部落在 `queued_finals≥8` 的原始采样端点区间
  （`win_outside=0`，`win_coverage_ok=true`）；normal 无积压，覆盖记 `N/A`（不是失败）。
- 5 条 MT 丢弃是 **C 版基线行为**（`queue_full_final_dropped`），B 的目标是 0。
- 旧结论“合并行一律是伪影”作废：跨段行仍进 `l1_all_*`，只是不进主判定。

### 3.4 现有 12.2s 基线（只解释“为什么单轮不可判”，已被 §3.3 取代）

C 版、zh 12.2s、ASR-only、5 轮 realtime：

| 轮 | 行数 | L1 有效 n | 轮内 P50 (ms) |
|---|---:|---:|---:|
| 1 | 4 | 1 | 2100.2 |
| 2 | 4 | 1 | 2020.2 |
| 3 | 5 | 2 | 1250.9 |
| 4 | 4 | 1 | 2160.4 |
| 5 | 4 | 1 | 2481.0 |

- 六条有效单行值：324.2 / 2020.2 / 2100.2 / 2160.4 / 2177.6 / 2481.0ms，单行 sd≈709ms。
- 这组是**独立样本**下的单行离散度，只能说明「单轮 P50 不可判」；
  由此推的 183ms 是**均值差**标准误，**不能给 P50/P95 定通过线**（A 的纠正）。

### 3.5 采样与判定（预先约定，不再改）

1. **主统计窗冻结为 0–75s**：C/B 都按行的 `a_on ∈ [0,75]` 选样，整轮 L1 另报，不混算。
   `a_on` **显式判 `None`**：恰好从 `0.0s` 开口的行是有效样本，不能被 `a_on or -1` 丢掉。
1b. **覆盖前置**：满队轮要求主窗内每条入样行的开口都落在 `queued_finals≥8` 区间；
   只有“全轮峰值 ≥8”不算数（积压可能全在 75s 之后）。覆盖不足 → **该轮作废**，不换窗。
   - 判定统一：`tools/l1_common.py` 是唯一事实源，现场（`bench_e2e.py`）与离线
     （`l1_recheck.py`）都用它。端点取**原始采样值**（`audio_pos`），报告里取整到 0.1s
     的 `pending_saturated_spans` 只供展示；`a_on` **显式判 `None`**，`0.0s` 是有效开口。
     反例：`0.42s` 的行不能被 `0.44s` 起点的积压（展示成 `0.4s`）判为已覆盖。
   - **满队轮仅在 `win_coverage_ok is True` 时纳入**；`False`（有行在区间外）与
     `None`（常态档无积压 / 未采到 pending）都不纳入。常态档覆盖记 N/A，不按满队条件卡。
2. **配对**：同一档位内 C/B 紧邻成对（C,B,C,B…），每档**至少 6 个有效轮对**。
3. **每格主窗累计 `n ≥ 30`**（单段行的 L1）。按 §3.3 的 3–4 条/轮：
   - 满队档约需 **10 对**（10 × 3 = 30）；
   - 常态档约需 **8 对**（8 × 4 = 32）；
   - **上限 10 对**；到上限仍 <30 → 该档「未判定」，不加判定线、不换窗口。
4. **轮对差值**：`d_i = P50(B_i) − P50(C_i)`（用**主窗内**的单段 L1 算）。
   配对**只读关账后的 `*_summary.json`**：`evidence_complete is not True`（超时、日志失败、
   或误读了 JSONL 里 `summary_scope=pre_close` 的关闭前快照）→ **该轮拒绝纳入**。
   其余 `clock_ok=false` / 丢帧 / 主窗内单段 n=0 / 满队轮峰值 <8 → 该对**作废并计数**。
   现场入口 `bench_e2e.admit_round_file(path, full_queue=…)` 已把这两层串起来。
5. **统计量**：主判定用 **`mean(d_i)`**；对轮对做 **10000 次 bootstrap**，
   取**单侧 95% 上界**（bootstrap 分布的 95 分位）。
6. **判定**：
   - 常态档、满队档**各自**要求 `mean(d) 的单侧 95% 上界 ≤ +200ms` → 该档通过；两档都通过才算 L1 通过。
   - **尾部线（+400ms）**：**当前素材不判**。主窗内每轮只有 3–4 条，轮内 P95 只是描述量；
     不得因为“累计 n≥30”就把它当通过。要判尾部线，须换更长素材使**每轮主窗 n≥10**，
     再按 `mean(p_i)` 的单侧 95% 上界 ≤ +400ms 判；否则一律记「P95 未判定」。
   - 上界跨线、样本不足、`n<30`、或满队轮没有真实积压 → **「未判定」**，不得写通过。
6. **硬红线**（命中即不通过，不看区间）：
   - 任一组 `dropped_frames` 比同档 C 版增加；
   - B 版单段有效行数比同档 C 版少 20% 以上（B 引入了新的缺测）；
   - 满队轮 `queued_finals` 峰值 <8，或该窗口内单段 L1 = 0（压力脚本失效）。
   > 方向性说明：满队档里 **C 版会因满队丢定稿**（§3.3 实测 5 条），可能出现 C 的有效行少于 B。
   > 这不算 B 的问题（红线只罚“B 更差”），但报告必须写明 C-full 的丢弃条数。
7. **报告**：四格的 n / 缺测（`born_by=final` + 合并行）/ 丢帧 / P50 / P95 /
   每对 `d_i`、`p_i` / 单侧上界 / 结论；C-full 丢弃条数单列。

### 3.6 预期与噪声

B 的等待只在 feeder 线程，采集/loop 不阻塞，因此 **同一负载下 B 与 C 的 L1 应当无差**。
但主窗内只有 3–4 条/轮，轮间 P50 本身就有数百毫秒噪声（§3.3 两轮 1200.2 vs 1460.7），
所以**必须靠轮对与区间**，不能看单轮数字。若上界越过 +200ms，先查实现里是否有隐藏同步点
（`_enqueue_mt` 等锁、`pending` 采样拿 `_mtq.mutex` 等），再复测；**不动判定线**。

---

## 4. 改动范围

| 文件 | 改动 |
|---|---|
| `src/echobridge/engine.py` | **已完成**：`_mt_inbox(16)` / `_feeder_held` / `_feeder_stop` / `_feeder_done` / `mt-feeder`；`_enqueue_mt` 只做「判闸门+查占用+追加」，满 16 显式 `queue_overflow_final_dropped`；删满队挤定稿路径；`_feeder_step` 转交与 held 清除同锁提交；`pending` 加 `inbox` 与合计口径；`stop`/`_signal_mt_stop` 在 close 之后置 `_feeder_stop`；MT 退出条件加 `_feeder_done`/inbox/held/在途 |
| `src/echobridge/drain.py` | **已完成**：`timeout_note` 增加 `inbox=`；结果透传 |
| `tools/p4_07_probe.py` | **已完成**：`Probe(feeder=…)` 可暂停转交；full 改 15 连发全接纳；新增 `overflow` / `tail` / `drafts_full`；`states` 加 `overflow`；九组场景 `silent=0` |
| `tools/bench_e2e.py` | **已完成**：`--mt-stub` / `--stub-fast-ms` / `--stub-block` / `--prefill-finals` / `--no-draft` / `--sample-pending` / `--l1-window`；Collector 存真实 `meta.seg`；CSV 增 `seg_ids` / `l1_valid_seg`；输出 `l1_single_*`、`l1_win_*`、`mtq_full_s`、`pending_saturated_s`、`_pending.csv`；配对入口 `admit_round_file`（只读关账后 `_summary.json`，要求 `evidence_complete is True`） |
| `tools/l1_recheck.py` | **已完成**：从 JSONL+CSV 离线重算（真实段判定、逐条补证且只收同轮同 `(row, rev)` 的非草稿记录、冻结窗与覆盖检查），不调供应商 |
| `tools/l1_common.py` | **唯一事实源**：`seg_state` 三态（现场/离线共用）、覆盖判定（原始采样端点 / 显式 `None` / 三态 / 满队轮严格纳入） |
| `tests/test_p4_07_final_queue.py` | **已完成，27 条**：15 条全发布（feeder 暂停）、草稿占满、同 row 替换、满队停止、满载拒收、尾包成功、B1a/B1b/B2/B3 并发交错 |
| `docs/quality/STAGE4_P4-07B_L1.md` | 四格对照报告（每对 `d_i`/`p_i`、bootstrap 单侧上界、积压峰值、结论） |

**不改**：`_mtq` 容量 12、草稿策略、D5-07 限流、宿主预算（15/12/20 秒）、用户配置。
**测试素材**（不入 git）：`test video/zh-l1-120s.wav`（120.0s，16k/mono/16bit）。

---

## 5. 风险与回退

| 风险 | 处理 |
|---|---|
| inbox 追加与 stop 竞争 | 与 `_mt_gate_lock` 同一把锁；feeder 退出前复查 inbox/held/在途 |
| feeder 阻塞在 `_mtq.put` 时 stop | 阻塞前释放共享锁；MT 用 0.1s 轮询 + 条件退出，不依赖哨兵 |
| feeder 先于尾包回调退出 | §2.3-5：等 `_asr_inflight==0` 且 inbox 空、无 held 才置 `_feeder_done` |
| 转交瞬间重复计数 | `put` 成功与 held 清除同一短临界区提交；B2 交错回归 |
| feeder 卡死导致 `stopped` 永不到达 | 保留 C 的宿主预算：超时发 `draining` 并报 `queued_finals`（含 inbox） |
| 内存估算偏差 | 实测 29 条 RSS 增量；inbox 不得低于 14（14 连发必须全接纳） |
| L1 噪声 / 样本不足 | 每格 n≥30、≥6 轮对；不足记「未判定」，不改判定线 |
| 回退 | 关闭 inbox 即回到 C 行为；保留 C 的 stop/drain 语义 |

---

## 6. 排期

1. ~~本卡 A 复审 → 通过后实现运行时。~~ **已完成**（A 已放行）。
2. ~~实现 → §1.3 六个用例 + §2.3 B1a/B1b/B2/B3~~ **已完成**（27 条定向全绿，探针九组
   `silent=0`，全量 641 passed / 2 xfailed，GUI 37/0/1）→ 待 A 审 B →
   §3.2 四格配对（≥6 对/档，按主窗 n 加到 ≤10 对）。
3. B 通过后再评估 D5-07（限流）与模板。
