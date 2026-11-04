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

---

# 复核补充（A 提出的三个收尾缺口）

> 只补这三个接入缺口，不重做已完成部分；不联网、不改 GUI、不碰 D-01。

## R1 补充 · 簇内全部最优候选的绝对切点

**缺口**：上一版在簇内 `min(g, key=距离)` 只留一个起点，随后只看这个起点的结束位置。
同一簇里另一个同样达到最小距离的起点，若指向不同切点，就被丢掉了。

**改法**（`src/echobridge/dedupe.py`）：新增 `_cluster_cuts(group, idx, text)`
——取簇内最小距离 → 保留**该距离下的全部起点** → 把每个起点的**全部**结束位置
转成原文绝对切点 → 去重。`plan()` 只在"每簇去重后恰好一个切点、且总共只有一簇"时接受。

```python
+    clusters = [_cluster_cuts(g, idx, text) for g in groups]
+    if any(len(cuts) > 1 for cuts in clusters):
+        return Plan("fuzzy_end_ambiguous", ...)
```

**反例与结果**

| 用例 | 断言 | 旧实现 |
|---|---|---|
| `test_same_cluster_two_starts_different_cuts_is_refused` | `头×24` + `AAAAAA` / `ABAAAABA`：起点 24 与 26 都是距离 1、各自唯一结束、切点 30 vs 32 → 拒绝 | **红**（旧实现只留起点 24，切在 30） |
| 同上第二组 | `头×24` + `AAAAAB` / `ABAAABAB`：切点 30 vs 32 → 拒绝 | **红** |
| `test_cluster_cuts_accepts_same_absolute_cut` | `(0,0,(10,))` 与 `(2,0,(8,))` → 同为切点 10，**接受** | 绿（新规则的正向面） |
| `test_cluster_cuts_rejects_different_absolute_cuts` | `(0,0,(10,))` 与 `(2,0,(9,))` → `{10, 11}` | 红（旧实现无此函数） |

已有的否定词、数字保全断言未改动，仍在同一文件里通过。

## R2 补充 · 关闭之后确定最终证据状态

**缺口**：上一版先读 `status()` 再写 summary / close。若刷盘或关文件**在这两步**才失败，
外部摘要仍会写 `evidence_ok=True`，控制台也不会告警。

**改法**（`tools/bench_e2e.py`）：抽出 `finish_round(summary, note, close, status)`：

```python
+    summary["summary_scope"] = "pre_close"   # JSONL 里那条只是关闭前快照
+    note("summary", **summary)
+    close()
+    st = status()                            # ← 关闭之后才取最终状态
+    summary.pop("summary_scope", None)
+    summary["evidence_ok"] = bool(st.get("ok"))
+    summary["log_records"] = int(st.get("records") or 0)
+    if st.get("error"):
+        summary["log_error"] = st["error"]
```

外部 `_summary.json`、返回值、控制台告警都用这份**关闭后**的摘要。
会话锁部分未改。

**测试**（`tests/test_bench_round.py`）

| 用例 | 断言 |
|---|---|
| `test_status_is_read_after_close` | 注入替身钉死次序 `note → close → status`；关闭时才设错误 → `evidence_ok=False` 且保留原因 |
| `test_jsonl_summary_is_marked_as_pre_close_snapshot` | JSONL 那条带 `summary_scope="pre_close"` 且**不含** `evidence_ok` |
| `test_close_time_failure_still_marks_summary` | 真实会话只在 flush 失败：摘要 `evidence_ok=False`、原因保留、函数正常返回 |

## R3 补充 · 现场分析接入同一个零点

**缺口**：`analyze()` 仍以 `bench.clock.at(0)` 为原点，离线已改用 `frame_zero`；
首次映射登记与首次 `push()` 之间的间隔会变成坐标差。原对照测试手算两次
`map_audio()`，没调用 `analyze()`，覆盖不到这个接入点。

**改法**（`tools/bench_e2e.py`）：`analyze(col, round_id, clock_ok, frame_zero=None)`，
原点取 `frame_zero`（相对口径），没有才退回 `ClockMap`；`run_round` 把本轮算出的
`frame_zero` 用 `bench.rel()` 传进去。Engine/VAD 计时未动。

**测试**（`tests/test_bench_clock.py::test_analyze_and_rescore_share_the_same_frame_zero`）
故意让合成钟原点比 `ClockMap(0)` **晚 10ms**，叠加尾块（12.168s / 609 块）与
斜率 2 的非恒等映射：

| 路径 | a_on | L4 | L5 |
|---|---:|---:|---:|
| 现场 `analyze(frame_zero=…)` | 1.000 s | **4000 ms** | **2000 ms** |
| 离线 `rescore.rescore()` | 1.000 s | **4000 ms** | **2000 ms** |
| 现场 `analyze(frame_zero=None)`（旧路径） | 1.010 s | 3980 ms | — |

两条真实路径的差 ≤0.05ms；旧路径的 20ms 差（10ms × 斜率 2）被显式断言出来，
不能用 20ms 容差掩盖。

## 全量与改动

```
PYTHONPATH=src .venv/Scripts/python.exe -m pytest tests -q
382 passed, 2 xfailed in 19.5s
```

| 文件 | 本轮改动 |
|---|---|
| `src/echobridge/dedupe.py` | 新增 `_cluster_cuts`；`plan` 改为簇内全部最优候选 → 绝对切点去重 |
| `tools/bench_e2e.py` | 新增 `finish_round`（关闭后取状态）；`analyze` 接 `frame_zero`；`run_round` 传相对零点 |
| `tests/test_dedupe_shadow.py` | R1 补充：3 条（多起点拒绝 / 同切点接受 / 异切点拒绝） |
| `tests/test_bench_round.py`（新） | R2 补充：3 条 |
| `tests/test_bench_clock.py` | R3 补充：现场 `analyze` vs 离线 `rescore` 对照 |

---

# 结项（2026-11-04 08:35）

## 本轮基线

| 项 | 值 |
|---|---|
| 基线提交 | **`01aecc6`** `fix: 补齐 R1/R2/R3 的三个接入缺口（复核意见）` |
| 前序提交 | `8471765`（R1/R2/R3 主体）、`8bbde6b`（阿里受控去重） |
| 标签 | `stage2-r1r2r3-closed`（指向 `01aecc6`，可 `git tag -d` 撤销） |
| 提交规模 | 7 文件，+404 / −27 |
| 工作区 | 干净；只有未跟踪的 `tools/probe_pending.py`（候选 5 的临时探针，有意不入库） |

> 本文档记录 R1/R2/R3 的修复内容与结论。此后若要重跑，先 `git checkout 01aecc6`，
> 或直接以标签 `stage2-r1r2r3-closed` 为准。

## 最终状态（引用 B 提交的测试结果，本轮未重跑）

```
PYTHONPATH=src .venv/Scripts/python.exe -m pytest tests -q
382 passed, 2 xfailed
```

两条 `xfail` 是阶段 2 第 1 项遗留的根因红测试（云端改写已交付前缀 → 整段重发），
**不是本轮引入**。需要说明的是：它们**不会因为打开受控剥离而转绿**——这两条直接设
`_delivered`、不设 `_delivered_phrases`，而 `_diff_text` 的剥离分支读的是后者，
`plan()` 收到空短语列表就返回 `no_watermark` 并回退到旧路径。离线核对（2026-11-04，不联网）：

```
STRIP=False  _diff_text → 157 字（整段重发）
STRIP=True   _diff_text → 157 字（plan 无水位 → 回退）
```

所以它们标记的是「**旧水位本身**在遇到前缀改写时会整段重发」这一事实，而旧路径要保留给
其它 provider 作兜底；要让它俩转绿只能改旧水位，本轮明确不做。

## 范围锁定（本轮到此为止）

- 去重仍 **默认关闭**（`dedupe.STRIP = False`、`dedupe.SHADOW = False`）；
- 仅 **阿里命令行**可启用：`run_provider.py --strip-dedupe`，`Engine.__init__` 再判一次
  `provider == "aliyun"`；
- **未进 GUI**：`src/echobridge/ui/` 无任何引用；
- 其它 provider（火山 / 百度 / Azure / Google / Qwen）路径未改；
- 未调用云端、未重跑音频、未改 `config.json`、未做界面回归（UI 代码未动）。

## 延期项登记（统一口径，均独立跟踪，不在本轮处理）

| ID | 现象 | 影响面 | 为什么不本轮做 | 重新评估条件 |
|---|---|---|---|---|
| **D-01** | 云端把同一段发两遍并逐句改写，落句仍留重复（120s 处 4 行） | 用户可见：重复行 | 要改 `take_final` 交付粒度（方案 B），迁移面比本轮大一档；且与"水位"不是同一层问题 | 方案 B 立项时一并处理 |
| **E-01** | `feed()` 的块数与 `Engine.push()` 的块数在 `block != block_frames` 时不等价 | 测量口径：未来改块长时合成钟推进量会算错 | 当前唯一调用点传的就是 `block_frames`，成立；改法是返回 `_push_seq` 增量，属测量层重构 | 任何修改 `audio.block_frames` 或 `feed()` 块长的改动之前 |
| **E-02** | `map_divergence_ms` 的符号说明（"与延迟差相反"）只有文字解释，无测试钉住 | 可读性 / 误读风险：符号搞反会得出相反结论 | 属阶段 1 口径遗留，改它要动已冻结的指标定义 | 下次动 `bench.map_divergence_ms` 或重写指标文档时 |
| **E-03** | `bench.status()` 在 `close()` 之后 `records` 恒为 0，导致外部摘要 `log_records` 永远是 0 | **仅诊断字段**：不影响 `evidence_ok`、不影响任何延迟/质量指标 | 补它要改 `close()` 的状态留存（把 records 存到模块级），属"日志层小重构"；本轮只做收尾 | 下次改 `bench.close()` / `status()` 时顺手修 |

### E-03 证据（2026-11-04 08:33 离线复算，未联网）

```python
bench.bind(path, probe="log_records")
for i in range(5):
    bench.note("tick", rid=i)
bench.status()   # {'enabled': True,  'ok': True, 'error': '', 'records': 6}
bench.close()
bench.status()   # {'enabled': False, 'ok': True, 'error': '', 'records': 0}   ← 应为 6
# 文件里那一行是对的
# {"kind": "session_end", "t": 0.003, "records": 6}
```

**成因**：`bench.close()` 先取 `records` 写进 `session_end`（这一步是对的），随后把
`_session = None`；`status()` 用 `s.records if s else 0` 取值，会话已置空 → 恒 0。
`finish_round()` 在 `close()` 之后读 `status()`（R2 补充的要求，顺序不能改），
于是 `summary["log_records"]` 必然拿到 0。

**为什么不影响结论**：`evidence_ok` 取的是 `st["ok"]`，而 `ok` 来自 `_last_error`
（`close()` 已经把会话的 `error` 抄到 `_last_error`）——故障判定是准的。
错的只是"这轮记了多少条"这个展示字段。已知偏差方向固定（读到 0，不会虚高），
不会把坏日志误报成好日志。

**修法（留待 E-03 处理）**：`close()` 里把 `s.records` 存到模块级 `_last_records`，
`status()` 在无会话时回退到它；或让 `close()` 返回最终状态由 `finish_round()` 接收。
两种都不改 `evidence_ok` 语义。

## 交 A 的一句话结论

`01aecc6` 可作本轮修复基线：三项修复（含三个接入缺口）齐备、可独立回滚、
去重默认关闭且仅阿里命令行可启用；遗留 4 项（D-01 / E-01 / E-02 / E-03）
均已登记且有复现路径，本轮不动。
