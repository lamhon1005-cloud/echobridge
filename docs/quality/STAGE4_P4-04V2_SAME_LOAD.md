# P4-04-V2 · 同轨迹 A/B（上下文字符预算 0 vs 400）

> 2026-11-05 · 执行 Agent B · 状态：**已复核（A：PASS）**；本批确认预算触发，延迟影响无法判定
> 唯一变量是 `mt.context_budget_chars`；数据只证明账目与分段耗时，**不代表译文质量**。
> 阶段 4 未整体验收。

## 1. 本轮改了什么（针对 A 的三项）

| A 的问题 | 修法 |
|---|---|
| 两组入队节奏不同：脚本等上一行终译才投下一行，`wait≈0` 是投递方式造成的 | 每个任务带**相对到达时刻**（`Job.t`），两组按同一张表投递；落盘 `arrivals.jsonl`（planned / actual / dev_ms），报告给 `max_dev_ms`、`>50ms` 条数 |
| 调用账缺"未调用"任务；超时被归 error；唯一暖成功被 `ok[1:]` 排除 | 逐任务按 `(row, rev, draft)` 对账：`ok/empty/timeout/error/not_called` 五类；超时沿异常链识别；冷启动=第一条**调用**，暖样本=`records[1:]` 中 `ok` 且无 `timing_error` |
| 慢请求可串入下一轮：线程未退出就出报告，旧调用写进下一轮日志 | 先等**队列空 + 在途调用 0**，再停线程并 join；未结清则 `complete=false`、`lost_finals=null`，主程序中止比较、不生成 SUMMARY |

其它：定稿以 `translation` 事件的 `(seg_id, meta.rev)` 与投递时的 `rev` 匹配结算；
上下文按 C2 表分类（`empty + trimmed>0` 才算预算裁空，`scope_mismatch` 单列）。

## 2. 本地验收（替身，不联网）

测试：`tests/test_eval_context_ab.py`（8 条，压缩时间表 gap 0.05–0.12s）。

| 用例 | 结果 |
|---|---|
| 快/慢替身同一时间表 | `gap=0.06`、1ms vs 20ms：两轮 `max_dev_ms=0.5`、`>50ms=0`、均结清 |
| **每组独立记账** | 同一计划先快跑、再慢跑：两轮都满足 `called == len(records)`、`called+not_called == jobs`、`sum(by_status)==jobs`；旧共享状态时慢跑 `called=3` 而 records=2 |
| 首调超时 | `by_status={ok:2, timeout:1}`、`error:0`；定稿已发布、`lost_finals=0`；**暖样本 `n=2`**（旧 `ok[1:]` 会得 1） |
| 第二版草稿被跳过 | `not_called_drafts>=1`、`not_called_finals=0`、`lost_finals=0` |
| provider 包装超时 | `__cause__=TimeoutError` 判 timeout；`ValueError` 不误判 |
| 阻塞定稿 | `complete=false`、`lost_finals=null`、线程放行后退出；下一轮日志只含本轮记录 |
| **刷盘失败** | `bench.status().ok=false`、MT 记录 0 → `evidence_ok=false`、`complete=false`、`lost_finals=null`；旧实现会给出 `complete=true` |
| CLI 收尾 | 刷盘失败时 `main()` 返回 2、提示“日志证据不完整”，不再因字段名读错抛 `KeyError` |

旧实现反例（临时回退对应三行后实跑）：共享任务状态 → `assert 3 == 2`；
`ok[1:]` 暖样本 → `assert 1 == 2`；去掉证据门槛 → `assert True is False`（`complete` 仍为真）。

CLI 演示（产物 `v2-20261105-144753`、`v2-20261105-144754`）：

- `--stub --rows 1 --gap 0.1 --inject 1=timeout`：任务 3 / 调用 3 / 未调用 0，
  `timeout=1 error=0`，定稿发布 1、丢失 0，暖样本 2；
- `--stub --rows 2 --gap 0.12 --first-ms 150`：任务 6 / 调用 4 / 未调用 2
  （都是草稿）、定稿发布 2、丢失 0；投递偏差 0.3ms。

固定到达的替身整轮（`--stub --rows 8`，gap 1.2s，产物 `v2-20261105-144718`）：
24 任务全部调用、8 条定稿全部发布、丢失 0；上下文 39→24、裁剪 0→15、两轮都结清。

## 3. 腾讯同负载实测（两对，2026-11-05）

固定：`tencent_mt / hy-mt2-pro`，en→zh，单 MT 线程，`timeout=12`，术语关，
`context_mode=snapshot`，每预算组 **6 行 / 18 任务**，`gap=1.2s`，两对各自新目录。

| 对 / 顺序 | 预算 | 调用 / 未调用 | 暖 n | call P50 | 上下文条数 | 裁剪 | 定稿发布 / 丢失 |
|---|---|---|---|---|---|---|---|
| A（0→400） | 0 | 8 / 10 | 7 | 1130.6 ms | 9 | 0 | 6 / 0 |
| A | 400 | 9 / 9 | 8 | 903.8 ms | 8 | 2 | 6 / 0 |
| B（400→0） | 400 | 8 / 10 | 7 | 931.7 ms | 7 | 1 | 6 / 0 |
| B | 0 | 9 / 9 | 8 | 865.7 ms | 10 | 0 | 6 / 0 |

其它核对项（四组一致）：

- 到达偏差 max **0.6 / 0.6 / 1.0 / 1.4 ms**，>50ms 均为 0；
- 未调用**全部是草稿**（`not_called_finals=0`），定稿 6/6 发布、丢失 0；
- 超时 / 空 / 错误 = 0 / 0 / 0；`timing_error=0`；`evidence_ok=true`、四组都结清；
- 冷启动（首条调用，多为草稿）：1460.7 / 934.8 / 918.6 / 858.2 ms；
- 上下文状态：`ok 5–6`、`empty 3`（**第 1 行两条、第 2 行一条**；`trimmed=0`，
  抓快照时上一行的终译还没入账），无 `scope_mismatch`；
- 预算 400 组都出现裁剪（2 条、1 条），预算 0 的两组均为 0；上下文条数 0 组多于 400 组。

**读法**：

- 预算是**确实触发**的：A 对裁掉 1 条的记录落在第 5、6 行，B 对落在第 6 行；
  预算 0 的两组全部 `trimmed=0`；
- 延迟差值按 `400 − 0` 计：A 为 **−226.8 ms**，B 为 **+66.0 ms**，方向相反；
  暖样本只有 7–8 条，**本批无法判定预算会加快还是拖慢翻译**，也不能把差值
  归因为轮次漂移（漂移本身没有独立测量）；
- 因 `gap=1.2s`、单次调用约 0.9–1.1s，每组有 9–10 条草稿**未调用**；工具只把它们
  记为 `not_called`，日志不足以逐条确认原因（可能是有定稿在队列、被新草稿覆盖或
  队列挤出）。有效定稿 6/6 全部发布，丢失 0；
- 每预算组仅 6 行，上下文最多两句，裁剪幅度小；A/B 两对裁剪数为 2 / 1，受"哪些草稿
  被调用"影响，不能当作稳定常数。

旧工具的三轮"逐行等终译"数据（`v2-20261105-143544` 等）只作低负载观测，已被本表取代，
不再作为同负载证据。B 对的 `SUMMARY.md` 曾按旧固定表头把预算列标反，已按各报告
`budget` 重新生成（`--resummarize`），数值与上表一致。

## 4. 尚未做

- 暖样本只有 7–8 条，P95 仍无法给出，只报中位数与样本量；
- 未测质量（合成句、无参考译文），质量抽检归 V1；
- 只覆盖单 provider/单方向；绝对耗时不具代表性；
- 裁剪量随"草稿是否被跳过"变化，尚未做更长轨迹或多轮均值。

## 5. 复跑

```bash
# 本地验收（5 条，约 2 秒）
PYTHONPATH=src .venv/Scripts/python.exe -m pytest tests/test_eval_context_ab.py -q

# 固定时间表替身整轮
PYTHONPATH=src .venv/Scripts/python.exe tools/eval_context_ab.py --stub --rows 8

# 对账演示：首调超时 / 草稿跳过
PYTHONPATH=src .venv/Scripts/python.exe tools/eval_context_ab.py --stub --rows 1 --gap 0.1 --inject 1=timeout
PYTHONPATH=src .venv/Scripts/python.exe tools/eval_context_ab.py --stub --rows 2 --gap 0.12 --first-ms 150

# 复核通过后再补实测（顺序可换）
PYTHONPATH=src .venv/Scripts/python.exe tools/eval_context_ab.py --provider tencent_mt --rows 6
```

产物：`test video/eval_out/v2-<时间戳>/`（已 gitignore），含 `arrivals.jsonl` /
`tasks.jsonl` / `run.jsonl` / `report.json` / `compare.json` / `SUMMARY.md`。

## 4. P4-06 变更后的待复跑（2026-11-09）

这一轮改了三处，**旧的同负载数字不能直接当"变更后"用**：

1. **满队先替换同行旧版**：`_enqueue_mt` 在容量判断前，按版本号把 inbox/held/`_mtq`
   里的同一行旧版原地换掉。条件从句加在句首（`extends()` 判不出）也不会再被拒。
2. **发布前核对原文版本**：译文回来时若当前原文已更长，旧版译文记 `mt_drop_stale`
   不上屏。首译可能比旧表更晚出现（等到最新版本译完），这是拿"旧内容不上屏"换的。
3. **会话边界清上下文**：`_new_session` 现在清空 legacy deque；跨会话/语向/供应商的
   第一个请求不再带上一场原文与译文。

待复跑（相同到达轨迹、同素材、同模型）：

| 项 | 旧值（P4-04V2） | 复跑要核 |
|---|---|---|
| 首译时间 | 表格 A/B 四组 | 是否因"旧版不上屏"变晚；晚多少 |
| 终译时间 / 丢失 | 6/6 发布、丢失 0 | 替换后是否仍 0 丢失；条件句场景必须发 rev2 |
| 字幕改写次数 | 未单独统计 | 用阶段 1 的 `display_src/dst` 口径重算 |
| 上下文状态 | `ok 5–6 / empty 3` | 跨会话首条必须 `empty`，不得沿用上一场 |
| 暖调用数 | 7–8 | 每组仍不足 20，P95 仍不可判定 |

条件句反例（单测级）已过：28 条积压时 rev2「仅当警报解除…」替换 rev1 并上屏；
发布阶段旧版记 `mt_drop_stale`。真实 provider 的到达轨迹回归**未跑**。

## 5. 并发定稿修正后（2026-11-09）

P4-06 收口改了两处会**改变到达顺序下可见结果**的地方，旧表更要重跑：

1. **定稿入队用提交时锁定的 `rev`**：`apply_source` 在行锁内返回本次分配的版本号，
   事件与队列都用它。回调被挂起、期间来了更新版本时，旧正文不会再贴上新的 `rev`。
2. **版本核对与受理同一把行锁**：`Line.try_accept_translation(..., source_text=)`
   在锁内比较"当前原文是否就是这条译文对应的原文"，再决定写不写。原文在核对之后
   续写的那一版不会再上屏。

对复跑的影响：单测级已验（`test_p4_06_context_queue.py` 三条：挂起放行、行锁占用、
满队迟到旧译文），**真实 provider 的到达轨迹仍未跑**。复跑时除了 §4 的四项，
再加一项：

| 项 | 要核 |
|---|---|
| 旧译文被拦的比例 | 满队/慢接口轮次里 `mt_drop_stale` 计数；这些行最终是否都出现了新版译文 |
