# 静态 review 三项修复 · 审校包（R1 / R2 / R3）

> 执行 Agent B · 2026-11-03 · 提交见文末
> 范围：只修这三处；去重仍**默认关闭、仅阿里命令行可启用**；未进 GUI、未动其它 provider、未碰 D-01。

---

## R1 · 模糊对齐的结束位置歧义

### 根因
`_align()` 在多个结束位置同分时按"多吞字符"取更大者：

```python
for j in range(n, max(1, m - tol) - 1, -1):
    if prev[j] < best_d:      # 从大到小遍历 + 严格小于 → 同分时留下更大的 j
        best_d, best_j = prev[j], j
```

"删除旧末字"与"把旧末字换成新输入的第一个字"编辑距离相同，后者会把新内容的
第一个字一起吃掉。改前实测：锚点 `甲乙丙丁戊己庚辛` + 新输入
`甲乙丙丁戊己庚不保证收益。` → 切在 `不` 之后，新内容变成 `保证收益。`。

### 修改
- `_align()` 返回 `(距离, **全部**同分结束位置)`，不再做同分取舍。
- `plan()` 的模糊分支：起点的相邻聚簇**保留**（那是同一个锚点的对齐抖动），
  但每簇挑出最优距离后，**还要检查它的结束位置是否多于一个**；多于一个即
  `fuzzy_end_ambiguous`，不切，Engine 退回原路径。
- 判据新增第三种"不确定"：`fuzzy_end_ambiguous`（此前只有 `*_ambiguous` 的起点歧义）。

关键 diff（`src/echobridge/dedupe.py`）：

```python
-    best_j, best_d = 0, 10**9
-    for j in range(n, max(1, m - tol) - 1, -1):
-        if prev[j] < best_d:
-            best_d, best_j = prev[j], j
-    return best_d, best_j
+    best_d, ends = 10**9, []
+    for j in range(max(1, m - tol), n + 1):
+        if prev[j] < best_d:
+            best_d, ends = prev[j], [j]
+        elif prev[j] == best_d:
+            ends.append(j)
+    return best_d, tuple(ends)
```

```python
+    chosen = [min(g, key=lambda x: x[1]) for g in groups]
+    if any(len(c[2]) > 1 for c in chosen):
+        return Plan("fuzzy_end_ambiguous", None, anchor, ..., unique=False)
```

### 测试
| 测试 | 断言 | 旧实现 |
|---|---|---|
| `test_align_reports_all_tied_end_positions` | 同分结束位置 ≥2 | **红**（旧实现只回一个） |
| `test_end_tie_with_negation_is_refused` | `甲乙丙丁戊己庚` + `不保证收益。` 不切 | **红**（旧实现吞掉"不"） |
| `test_end_tie_with_number_is_refused` | `…庚8` + `9000万。` 不切 | **红**（旧实现吞掉"9"） |
| `test_end_ambiguity_falls_back_and_keeps_new_content` | Engine 发布路径退回首路，三种新内容逐字保留 | **红** |
| `test_fuzzy_unique_tolerates_middle_revision` | 句中改写仍可切 | 绿 |
| `test_last_char_revision_is_end_ambiguous` | 末字改写判歧义 | **红**（旧实现会切） |

**与新保全规则的冲突（按要求说明）**：旧测试
`test_fuzzy_unique_tolerates_one_char_revision` 断言"末字被换掉时也能切"，
用的正是"同分多吞"。R1 之后该形状一律判歧义，因此改名为
`test_last_char_revision_is_end_ambiguous` 并反转断言；**新内容逐字保留的断言没有放宽**。

### 行为变化与保留的不确定性
- 措辞：云端改写**末字**时不再去重（宁可留重复）；改写发生在句中时仍照常去重。
- 真实样本（`dedupe_shadow_aliyun.jsonl` 六条）重放结果**未变**：
  `#2` 仍 `fuzzy_ok`（同分结束位置唯一）、`#6` 仍 `exact_ok`。
- 未证明：末字改写占真实改写的比例，本轮无样本可测。

---

## R2 · 旁路日志的并发与故障隔离

### 根因
`Session.write()` 无锁：`_buf.append` → `_subscribers` → `flush()` 三段都可能被
另一个线程插进来；`flush()` 先 `write()` 后 `clear()`，一旦 `write` 阻塞，
另一线程会把**尚未清空的同一批**再写一遍。关闭与写入也无互斥，且写盘异常会
直接抛给调用方（识别/final/MT 路径）。

### 修改（`src/echobridge/bench.py`）
- 会话级 `threading.Lock`：`write` / `flush` / `close` 共用；`ENABLED=False` 时
  `note()` 在取锁之前就返回（保持"关掉等于不存在"）。
- **订阅者移到锁外**调用：订阅者可能回头打点（重入），锁内调用会自锁。
- 失败即停用：`_fail_locked()` 记 `error`、清缓冲、关文件；`write` 里 `json.dumps`
  失败也只是丢这一条。`close()` 不抛。
- 新增 `bench.status()` → `{enabled, ok, error, records}`；`bench.close()` 把失败原因
  留到模块级 `_last_error`，会话关掉后仍可解释。
- `session_end.records` 改为累计条数（旧值取的是刷盘后已清零的 `pending`）。
- `tools/bench_e2e.py`：摘要写 `evidence_ok` / `log_error`，并在控制台打印
  "⚠ 观测失败…本轮日志不完整，不作为有效基准"。

### 测试（`tests/test_bench_logging.py`）
| 测试 | 断言 | 旧实现 |
|---|---|---|
| `test_two_writers_cross_flush_boundary_without_loss` | 两线程同时跨 64 条刷盘，128 条各出现一次 | **红**：同一交错下复算得 **192 条 / 128 唯一 / 重复 64** |
| `test_session_end_reports_total_not_pending` | `records` = 累计条数 | **红**（旧值是 0） |
| `test_write_and_close_interleave_without_exception` | 写入卡在刷盘时 close，两边都不抛 | 旧实现可抛 |
| `test_write_failure_is_recorded_and_swallowed` | 磁盘失败不外抛、`status.error` 有原因 | **红**（旧实现直接抛） |
| `test_final_still_published_when_log_fails` | 日志坏了仍出 2 条 final，且证据被标记 | **红** |
| `test_disabled_bench_does_not_touch_session` | 关闭态不建会话、不取锁 | 绿 |

并发用例用**可控阻塞的文件替身**（第一次 `write` 卡住，另一线程此时到达刷盘点），
不靠 sleep 等竞态；旧实现下是确定性变红（上文 192/128 就是它跑出来的）。

---

## R3 · 离线重算的合成钟零点

### 根因
`tools/rescore.py` 用 `a0_abs = frame_clock − audio_end` 恢复零点。而
`Engine.push()` 对**最后不足一块**的音频仍推进一个完整 `block_ms`，于是
合成钟走过的时长 = `blocks × block_ms` ≠ 音频时长，差值就是尾块：

| 样本 | 音频 | 块数 | 合成钟推进 | 尾块差 |
|---|---:|---:|---:|---:|
| `zh_smoke` 12.168s | 12.168 | 609 | 12.180 | **12 ms** |
| `smoke_en` 32.485s | 32.485 | 1625 | 32.500 | **15 ms** |

这 12/15ms 被算进了零点，随后又被 `ClockMap` 的斜率放大（斜率 2 时变成 24ms），
**20ms 的容差正好能把它盖住**，所以不能用容差兜底。

### 修改
- `tools/bench_e2e.py`：`feed()` 返回推进块数；`feed_done` 直接记
  `frame_zero`（合成钟原点，由 `frame_clock − blocks×block_ms` 反推，
  **不是另取一个 perf_counter**），并存 `frame_blocks` / `block_ms` /
  `frame_advance_s` / `tail_block_ms`。
- `tools/rescore.py`：新增 `origin_from_feed()`，优先级
  `frame_zero` → `frame_blocks×block_ms` → `audio_end`（标 `approx`，**不猜**）；
  摘要新增 `clock_origin{mode, tail_block_ms, note}`，产物版本号 `v3`。
- Engine 与 VAD 的计时行为未动。

### 测试（`tests/test_bench_clock.py`）
| 测试 | 断言 |
|---|---|
| `test_tail_block_is_kept_out_of_origin[12.16/608/0]` | 整块音频尾块 0 |
| `…[12.168/609/12.0]` | 中文样本尾块 12ms，零点精确回到原点 |
| `…[32.485/1625/15.0]` | 英文样本尾块 15ms |
| `test_explicit_origin_is_preferred` | 有 `frame_zero` 就不反推 |
| `test_old_log_without_blocks_is_marked_approx_not_guessed` | 旧产物标 `approx`，误差正好 12ms，尾块差记 `None` |
| `test_non_identity_clockmap_round_trips_exactly` | 斜率 2 的映射下，`a_on=1.0s`、`L4=4000ms`、`L5=2000ms`，与现场分析同值（±0.05ms） |
| `test_old_formula_would_be_off_by_more_than_20ms` | 旧公式 12ms 零点误差 → 时间差 24ms > 20ms |

**尾块偏移与映射残差分开说明**：`clock_origin.tail_block_ms` 是尾块（本轮修掉的
**固定偏移**）；`map_divergence_ms` 仍是"离线插值 vs 现场映射"的残差，两者不再混在一起。

### 行为变化与保留的不确定性
- 旧产物（含 v1.0 冻结件）**只能标 `approx`**：没有块数就无法精确恢复，按要求不猜。
  实测两份旧产物的 L4 数字未变（3779.4 / 4895.0），只是多了 `approx` 标注。
- 新产物走 `explicit`。采样点之间的插值误差仍未测量，本轮不声明上界。

---

## 全量测试

```
PYTHONPATH=src .venv/Scripts/python.exe -m pytest tests -q
375 passed, 2 xfailed in 19.8s
```

（xfail 仍是阶段 2 遗留的两条根因红测试，与本次三项无关。）

## 改动文件

| 文件 | 改动 |
|---|---|
| `src/echobridge/dedupe.py` | `_align` 返回全部同分结束位置；`plan` 增加结尾歧义分支；删掉已无用的 `_skel_pos` |
| `src/echobridge/bench.py` | 会话级锁、订阅者锁外回调、失败即停用、`status()`、`session_end.records` |
| `tools/bench_e2e.py` | `feed()` 返回块数；`feed_done` 记 `frame_zero`/`frame_blocks`/`tail_block_ms`；摘要标 `evidence_ok` |
| `tools/rescore.py` | `origin_from_feed()`；`clock_origin` 摘要；产物版本 `v3` |
| `tools/dedupe_shadow.py` | 新增判定名 `fuzzy_end_ambiguous` 的中文标签 |
| `tests/test_dedupe_shadow.py` / `test_dedupe_publish.py` | R1 反例与断言调整 |
| `tests/test_bench_logging.py`（新） | R2 三条要求 |
| `tests/test_bench_clock.py`（新） | R3 零点与现场/离线对照 |

## 额外发现（只登记，本轮不改）

- **E-01**：`feed()` 的"块数"与 `Engine.push()` 的块数在 `block != block_frames` 时
  不等价。当前调用点传的就是 `block_frames`，成立；将来若允许自定义块长，
  需要改成返回 `eng._push_seq` 的增量。
- **E-02**：`map_divergence_ms` 的符号说明（"与延迟差相反"）只有一处文字解释，
  没有测试钉住。属阶段 1 口径遗留。
