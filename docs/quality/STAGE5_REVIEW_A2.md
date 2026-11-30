# 阶段 5 · 离线修订复核包（第二轮，交 A）

> **2026-11-05 22:53 更新：固定计划复测已完成，见 `STAGE5_RETEST.md`。**
> **23:30 更新：A 对 R2 提出 CHANGES_REQUIRED；分位数/生效参数/失败分母的修订见
> `STAGE5_REVIEW_A3.md`，本文保留为第二轮记录。**
> 本文的「P95 待验证」已被复测的 n=20/39、P95 4.25/5.14s 替换；
> 复测结论是 D5-01 复测后不批准（L1/成本不过）。本文保留为离线重算阶段的记录。

> 2026-11-05 · 执行 Agent B
> 触发：A 的 **CHANGES_REQUIRED**（D5-01 暂不批准；D5-07 仅登记）。
> 本轮**未重跑引擎**，只按现有产物离线重算；运行时默认/用户配置/UI 仍未改。

---

## 1. A 的三条 → 本轮修正

| A 的指出 | 修正 | 证据/位置 |
|---|---|---|
| 中文推荐行取自 pilot（2126/5121, n=10）；主矩阵是 2655/13283, n=11，且 1 次 MT 错误 | scorecard §2 主表改用**主矩阵**；pilot 单列 §2.1；两轮都标 P95「待验证」 | `STAGE5_SCORECARD.md` §2、§2.1；`STAGE5_ROUNDS.md` §1 |
| 英文复测不能覆盖首轮故障：TTS 首轮丢 895 帧、时钟失败、11 条适用 8 条无译文；复测 18 条仍 <20；13.6s 属 ASR-only 首轮 | scorecard §3 拆成「主表 / 故障轮 / 真实样本」；故障轮只记录不排名；13.6s 移到 §4 ASR-only 并标归属 | `STAGE5_SCORECARD.md` §3.2、§4；`STAGE5_ROUNDS.md` §1 |
| 腾讯 429 确认 RPM 风险；`interval_s=1.0` 只约束草稿，定稿仍发 | 撤下 README 的腾讯 1 秒 JSON；D5-07 改为「仅登记」，写明不能靠 `interval_s` 解决 | `README.md`（已删除 JSON）；`STAGE5_DECISION_TABLE.md` D5-07 |
| 行/分硬编码 110s，把 100.56s 的 10.7 算成 9.8 | `stage5_collect.py` 读同名 JSONL 的 `session.clip_dur`；重生成 `stage5_rows.json` | `tools/stage5_collect.py`；`stage5_rows.json` 新增 `clip_dur_s`/`clip_dur_source` |
| 成本上沿约 10.12 | 成本表改为 6.44–10.12，标「待验证」；门槛不判过 | `STAGE5_SCORECARD.md` §6.3、§7.1 |
| 撤回「双方向全过」「综合最优」 | README/AGENTS/scorecard/decision table 全部改为「中位数候选/优先复测候选」 | 见 §3 文档 diff |

---

## 2. 重算后的 volc 轮次（核心表）

| 轮次 | 方向/素材 | clip_dur | 行 | 行/分 | L4 n/适用/失败 | L4 P50/P95 | 时钟 | 判定 |
|---|---|---|---:|---:|---:|---|---|---|---|
| pilot | zh→en / 真实 | 120.00 | 16 | 8.0 | 10/10/0 | 2126 / 5121 | ok | 仅中位参考；P95 待验证 |
| 主矩阵 | zh→en / 真实 | 120.00 | 16 | 8.0 | **11/11/0** | **2655 / 13284** | ok | 主矩阵；P95 待验证 |
| 真实英文 | en→zh / 真实 | 110.68 | 5 | 2.7 | 5/5/0 | 1755 / 7958 | ok | 只作形态；行数 5 |
| 故障轮 | en→zh / TTS | 100.56 | 11 | 6.6 | **3/11/8** | 29970 / 62470 | **丢 895 帧** | **保留故障记录，不排名** |
| 复测（腾讯） | en→zh / TTS | 100.56 | 25 | 14.9 | **25/25/0** | 2454 / 3449 | ok | 单轮；n=25 达 P95 最低量 |
| 复测（百度） | en→zh / TTS | 100.56 | 18 | **10.7** | **18/18/0** | 2330 / 4970 | ok | P95 待验证（n=18） |

**结论**：`volc + baidu` 两个方向的中位数在候选范围，但中文 P95 13.28s、
英文 P95 4.97s 都因 n<20 不能判；成本上沿 10.12 超 ¥10。**不判默认，只列优先复测候选。**

---

## 3. 文档 diff（本轮实际改动）

| 文件 | 改动 |
|---|---|
| `docs/quality/STAGE5_SCORECARD.md` | §2 改用主矩阵；新增 §2.1 轮次对照；§3 拆故障轮/复测；§4 把 13.6s 归 ASR-only；§6 成本改 6.44–10.12；§7 取消 PASS/默认推荐，改「中位数候选/待验证」；§7.3 复测条件 |
| `docs/quality/STAGE5_ROUNDS.md` | 新增按轮次重算表（含 L4 成功/适用/失败、clip_dur、行/分） |
| `docs/quality/STAGE5_DECISION_TABLE.md` | D5-01 改「暂不批准/待复测」；D5-07 改「仅登记」；D5-04 不给 JSON；新增 D5-09；问题改为复核重算口径 |
| `docs/quality/STAGE5_TASKCARD.md` | 补「P95 只在 n≥20 判；本轮无组合判默认」 |
| `README.md` | 阶段 5 表改主矩阵；撤回「双方向全过」；删除腾讯 1 秒 JSON；volc 行改「L1/L4 中位数在候选门槛内，P95/冷启动待验证」 |
| `AGENTS.md` | 阶段 5 表改 621/2655/9.2/8.0 与 610/2330/8.9/10.7；撤回「唯一全过」；写明 A 裁定 |
| `docs/quality/STAGE5_REVIEW_A.md` | 顶部加「第一轮已驳回」横幅，保留历史 |
| `tools/stage5_collect.py` | 读 `session.clip_dur`；新增 `clip_dur_s`/`clip_dur_source`/`L4_eligible` |
| `tools/bench_e2e.py` | 摘要写 `clip_dur`（未来产物不再靠猜） |

**diff 规模**（`git diff --numstat`，本轮改动）：

```
42  6   AGENTS.md
56 21   README.md
25  1   docs/DEVLOG.md
 9  9   src/echobridge/capabilities.py   （只重排 Google/Azure 注释，无逻辑）
 9  2   tools/bench_e2e.py
+ docs/quality/STAGE5_ROUNDS.md（89 行）
+ docs/quality/STAGE5_REVIEW_A2.md（82 行）
```

完整补丁：`docs/quality/STAGE5_DOC_DIFF.patch`（362 行，含上述 5 个文件的 unified diff；复测后已重生成）。

> `src/echobridge/capabilities.py` 的 9/9 是注释块重排（把 Google 说明从 Azure 段里拆出来），
> 不改变任何 `SubtitlePolicy` 值；`py_compile` + 全量测试通过。

---

## 4. 验证

| 项 | 结果 |
|---|---|
| 阶段 5 指标单测 | **5 passed**（`tests/test_stage5_metrics.py`） |
| 冻结清单 | **通过**：`p4-eval-v1.0 · 120 句 / 3 歧义 · 6 项哈希` |
| 全量单测 | **573 passed / 2 xfailed** |
| GUI 回归 | **35 项：34 通过 / 0 失败 / 1 跳过（云端）** |
| 用户 `config.json` | 未改；mtime `2026-11-04 08:50`、md5 `0fa533c0…` |
| 运行时默认 | 未改；`config.py` 无本轮新增 diff |

---

## 5. 仍未验证（不在本轮下结论）

1. **P95**：火山+百度的两个判定轮有效 L4 是 11/18，均 <20；中文主矩阵 13.28s 是主矩阵观测，不是稳定尾。火山+腾讯（25）与 Azure 中文（27）已达到 20，但分别受 RPM 60 / 行节奏与成本限制，不能替火山+百度补样本。
2. **成本**：上沿 10.12 是 25 字/次估算；真实计费需按草稿+定稿字符记账（E-04 未修）。
3. **冷启动**：ASR-only TTS 首轮 13.6s/丢首句，端到端未做冷/热分离复测。
4. **腾讯限流**：RPM 60 未适配；`interval_s` 不能保证总请求量合规。
5. **iTour**：本机有 exe，未做同源录屏，零数字。

---

## 6. 请 A 复核

1. **重算口径**：按轮次并列、n<20 的 P95 标「待验证」、成本上沿 10.12 标「待验证」、
   不把 volc+baidu 判默认——是否接受？
2. **复测计划**：是否按 scorecard §7.3 五项执行（每方向 ≥20 条有效 L4、至少 2 轮、
   保留故障轮、按实际草稿+定稿字符计费、冷启动与 ASR-only 分开）？
