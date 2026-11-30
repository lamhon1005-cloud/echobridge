# 阶段 5 · 交 A 的关键风险审查包（第一轮，已驳回）

> **A 2026-11-05 裁定：CHANGES_REQUIRED。本文件是第一轮审查包，结论已作废。**
> D5-01 暂不批准，D5-07 仅登记。修订后的重算表与文档 diff 见
> `STAGE5_ROUNDS.md` 与 `STAGE5_REVIEW_A2.md`。

> 2026-11-05 · 执行 Agent B
> 审查对象：`STAGE5_SCORECARD.md`、`STAGE5_DECISION_TABLE.md`、
> `AGENTS.md` / `README.md` 的本轮文档改动。
> **运行时默认值、用户 `config.json`、界面下拉均未改。**

---

## 1. 本轮实际改了什么

| 文件 | 类型 | 内容 | 是否影响运行 |
|---|---|---|---|
| `docs/quality/STAGE5_SCORECARD.md` | 新增文档 | 同音频对比、CER/WER、MT、成本、档位判定、iTour 未测说明 | 否 |
| `docs/quality/STAGE5_TASKCARD.md` | 新增文档 | 口径、矩阵、复现命令 | 否 |
| `docs/quality/STAGE5_DECISION_TABLE.md` | 新增文档 | 8 条提议（D5-01～08），全部「待批准」 | 否 |
| `AGENTS.md` | 文档更新 | 基线/测试数、引擎脾气表补阶段 5 数据、已知限制补 4 条 | 否 |
| `README.md` | 文档更新 | 当前状态（11-05）、端到端性能表、过期描述修正 | 否 |
| `tools/stage5_*.py` | 新增离线工具 | TTS 语料、CER/WER、MT 固定集、汇总 | 否（不被运行时 import） |
| `tools/bench_e2e.py` | 修打印 bug | n=0 指标 p50/p95 为 None 时不再崩在打印阶段 | 否（只影响控制台输出） |
| `config.example.json` | **未改** | D5-01 提议改，等批准 | — |
| `src/echobridge/config.py` | **未改** | 默认 provider/MT/VAD 保持原值 | — |
| 用户 `config.json` | **未改** | mtime 仍为 2026-11-04 08:50，md5 `0fa533c0…` | — |

---

## 2. 结论摘要（给 A 的 30 秒版）

1. **默认候选 = `volc` + `baidu`**：中→英、英→中两个方向都过七项门槛
   （L1≤800、L4≤3000、L4 P95≤6000、R1≤20%、行 6–16/分、错误≤1、成本≤¥10/h）。
2. **不批准改 `config.py` 默认值**：首次启动没有云端 key，改 volc 会直接不可用；
   用户现值 `google+baidu+vad900` 也不应被自动迁移。
3. **唯一提议的行为面改动是 D5-01**：只改 `config.example.json`（新用户模板），
   把 `aliyun+280ms` 改成 `volc+650ms`，并补 `soft_break_ms`。改不到任何现有用户。
4. **腾讯 MT 只作 en→zh 高精选项**：术语 +17.0pp、数值 +4.0pp、P95 1.1s，
   但 RPM 60 与 0.45s 草稿节奏冲突，未做限流前不能进默认。
5. **iTour 零数字**：本机有 exe，但没做同源录屏；不写对方算法/性能。

---

## 3. 关键风险

| 风险 | 等级 | 事实/推测 | 缓解 |
|---|---|---|---|
| 文档把单轮 TTS 数字写成「准确率」 | **中** | 事实：样本 n=1 轮、TTS 干净语音 | 每张表都标 n/素材；结论用「候选」不用「最优」 |
| `config.example.json` 改动被当成「默认已换」 | 中 | 推测：新用户可能不填 key 就跑 | 模板里保留空 key + README 明写「推荐组合需自己配 key」 |
| 火山冷启动丢首句是稳定缺陷 | 中 | 事实：观察到 1 次（英文 TTS 首轮），复测正常；推测：建连/PendingAudio/服务端首包 | 登记为「未定位」，不据此否决默认；建议后续加首包日志 |
| 腾讯 MT 429 被忽略 | **高**（若直接用） | 事实：zh→en 5/60 429；推测：草稿 0.45s 必超 60 RPM | 只写进「可选高精」；限流与定稿/草稿统一计数留待 P4-07，不写进默认 |
| 百度 MT SSL 抖动被判成引擎慢 | 中 | 事实：多次 `UNEXPECTED_EOF`/ReadTimeout；推测：出口网络/对端 | 端到端表用中位数，P95 单独标；不据此换 ASR |
| 现有用户配置被覆盖 | 低 | 事实：本轮未写 `config.json`，mtime 未变 | 回滚设计 + 后续任何默认改动都禁止迁移 |
| 新工具污染仓库/密钥 | 低 | 事实：产物在 `docs/quality/results_stage5/`，TTS 在 gitignore 的 `test video/` | 不写密钥；`config.json` 仍 ignore |

---

## 4. 验证证据

| 项 | 命令 | 结果 |
|---|---|---|
| 单元测试 | `PYTHONPATH=src .venv/Scripts/python.exe -m pytest tests -q` | **573 passed, 2 xfailed**（28.0s） |
| GUI 回归 | `QT_QPA_PLATFORM=offscreen ... tools/regress_all.py --quick` | **35 项：34 通过 / 0 失败 / 1 跳过（云端）** |
| 用户配置未改 | `stat config.json` / `md5sum` | mtime `2026-11-04 08:50:29`，md5 `0fa533c0…`（跑前跑后一致） |
| 默认值未改 | `git diff src/echobridge/config.py` | 本轮无新增 diff（阶段 4 的未提交改动仍在，与本轮无关） |
| 新工具语法 | `py_compile tools/stage5_*.py` | OK |
| 端到端可复现 | `results_stage5/*_summary.json` + `stage5_rows.json` | 12 组主矩阵 + 2 组 volc 复测 |

---

## 5. 回滚

- 文档：`git checkout -- AGENTS.md README.md docs/quality/STAGE5_*.md`
- 工具：删除 `tools/stage5_*.py`；运行时不 import，删了不影响程序
- 若批准 D5-01：`git checkout -- config.example.json`
- 若未来改 `config.py` 默认：先打 tag，`git revert` 回滚，不碰用户 `config.json`
- 回归三件套：`pytest tests -q` + `regress_all.py --quick` + 一条真实 WAV 的 `bench_e2e` 冒烟

---

## 6. 请 A 决策（第一轮问题，已被 A 2026-11-05 驳回，保留历史）

1. **D5-01 是否批准？** 只改 `config.example.json`（新用户模板，`volc+baidu/650ms`，
   补 `soft_break_ms`，UI 值回中性），**不动** `config.py` 默认值和任何现有 `config.json`。
2. **D5-07 是否排期？** 腾讯 MT 的术语/数值/P95 更好，但 RPM 60 与现有草稿节奏冲突；
   是先做「按 provider 限流 + 高精档」，还是只写文档、默认继续用百度？

> 若两项都不批，本轮交付即为「只出数据与文档，不改任何行为」；这也满足
> 「默认选择可解释、可回滚」的验收，但「默认体验收敛」只收敛到文档层。
