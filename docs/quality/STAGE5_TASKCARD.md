# 阶段 5 · 任务卡：引擎方案与默认体验收敛

> 2026-11-05 · 执行 Agent B
> 状态：**A 2026-11-05 裁定 CHANGES_REQUIRED；已按 §5 固定计划复测；D5-01 复测后不批准（L1/成本）；R2 离线修订完成；运行时默认行为未改。**
>
> 本阶段只回答三件事：
> 1. 在**同音频、同语种、同网络、同 VAD 基准**下，各 ASR+MT 组合到底差多少；
> 2. 哪些差异足以支撑改默认，哪些只是单轮噪声；
> 3. 如果改，怎么改、怎么回滚、怎么证明没有动到既有用户的选择。

## 0. 边界（先钉死）

| 决策 | 内容 |
|---|---|
| D1 默认变更 | **本轮不修改** `config.py` 的 provider / MT / VAD 默认值，也不改用户 `config.json`。只交推荐表与回滚设计，等 A 与负责人批准。 |
| D2 界面 | **不新增日常下拉项、不加档位开关**。三档方案只落在文档与 `config.example.json` 的建议里，界面仍是「模式 → 引擎 → 语言」四级联动。 |
| D3 样本 | 中文用 `zh-fin-120s.wav`（真实会议，120s）；英文用 `en-fin-110s.wav`（真实连续讲话，110s）+ `stage5_tts/en.wav`（12 句固定文本，100.6s，用于行级可比）。 |
| D4 准确率 | 真实会议样本**没有逐字稿**，不报 CER/WER；CER/WER 只在 TTS 固定文本上算，明确标注「干净语音、不代表真实会议」。 |
| D5 iTour | 本机存在 `D:\iTourTranslator\iTourTranslator.exe`，但本轮**未做**同条件录屏；原因与未验证项见 scorecard §8。**不写对方任何性能数字。** |
| D6 结论强度 | 单轮、单样本；P95 只在 n≥20 时当参考，n<20 只报中位数并标样本不足。 |

## 1. 基准配置（所有引擎共用）

复制用户配置到临时目录，只归一化这些**会影响断句/翻译节奏**的字段：

```json
{
  "vad": {"min_silence_ms": 650, "min_silence_ms_en": 1050, "max_segment_s": 12.0, "soft_break_ms": 200},
  "interim": {"enabled": true, "after_s": 0.6, "interval_s": 0.45, "min_chars": 4, "grow_chars": 3},
  "ui": {"history_lines": 1, "stream_font_px": 18, "stream_block_lines": 2}
}
```

- 用户现值 `vad.min_silence_ms=900` **不用于基准**：它会让火山/阿里的中文断句从 650 变 900，和文档基线不可比。
- 各引擎的 `SubtitlePolicy` 仍然生效（百度中文 500、Azure/Google 300、Qwen 1200），这是引擎设计的一部分，不是本次自变量。
- 每次跑都写临时 `ECHOBRIDGE_HOME`，跑完核对 `config.json` 未被改写。

## 2. 采集矩阵

| 组 | 方向 | 素材 | provider | MT | 说明 |
|---|---|---|---|---|---|
| A | zh→en | `zh-fin-120s.wav` | volc / aliyun / baidu / google / azure_translate / qwen_translate | baidu 或自带 | 真实会议，行级指标 |
| B | en→zh | `en-fin-110s.wav` | 同上 | 同上 | 真实连续讲话，行数少，只作形态与异常证据 |
| C | en→zh | `stage5_tts/en.wav` | 同上 | 同上 | 固定 12 句，行级可比；volc 补 `tencent_mt` |
| D | ASR only | `stage5_tts/zh.wav` / `en.wav` | 6 家 | 无 | CER/WER，同音频 |
| E | MT only | `p4-eval-v1.0` 120 句 | — | baidu / tencent_mt | 术语、数值、延迟、失败分母 |

## 3. 复现命令

```bash
# 0) 统一基准配置（临时 home；不碰 config.json）
#    见 STAGE5_SCORECARD.md §9，或直接复用 tools/bench_e2e.py 的隔离副本

# 1) 端到端
PYTHONPATH=src .venv/Scripts/python.exe tools/bench_e2e.py \
  "test video/quality_samples/zh-fin-120s.wav" \
  --provider volc --lang zh --dst en --tag s5_zh_volc \
  --out docs/quality/results_stage5

# 2) 同音频 CER/WER（先合成固定文本语料）
PYTHONPATH=src .venv/Scripts/python.exe tools/stage5_tts.py
PYTHONPATH=src .venv/Scripts/python.exe tools/stage5_asr_text.py \
  --home <临时home> --out docs/quality/results_stage5/asr_text

# 3) 翻译层固定集
PYTHONPATH=src .venv/Scripts/python.exe tools/stage5_mt.py \
  --providers baidu,tencent_mt --out docs/quality/results_stage5/mt

# 4) 汇总
PYTHONPATH=src .venv/Scripts/python.exe tools/stage5_collect.py
```

## 4. 验收口径

- 默认推荐必须**同时**满足：`L1 P50 ≤ 800ms`、`L4 P50 ≤ 3000ms`、`L4 P95 ≤ 6000ms`、`R1 改写率 ≤ 20%`、`行节奏 6–16 行/分钟`、单轮致命错误 ≤ 1、`成本 ≤ ¥10/小时`。
- **P95 只在有效样本 n≥20 时判**；n<20 一律「待验证」。本轮默认候选（火山+百度）两个方向的有效 L4 是 11/18，均 <20，因此**没有组合被判为默认**（A 2026-11-05 裁定）。其他组合中火山+腾讯 25、Azure 中文 27 已达到 20，但分别受 RPM 60 / 行节奏与成本限制，不在默认候选内。
- 不满足的组合只能进「可选高精」或「离线/低成本」，不得进默认。
- 任何默认变更必须给出：改哪个文件、改前/改后值、对既有 `config.json` 的影响、回滚命令、回归结果。

---

## 5. D5-01 复测计划（开跑前固定）

> 只测 `volc + baidu`；D5-01 仍待结果审议，D5-07 仅登记。
> 目标：两个方向各 **2 个有效端到端轮次**，同口径合计 **≥20 条成功 L4**，再从逐行数据算 P95。

### 5.1 固定项

| 项 | 固定值 |
|---|---|
| 素材 | 中→英：`test video/quality_samples/zh-fin-120s.wav`（120.00s）；英→中：`test video/stage5_tts/en.wav`（100.56s） |
| 引擎 | `volc` + `baidu`（独立 MT，非自带译文） |
| 配置 | 临时 `ECHOBRIDGE_HOME`；VAD 650/1050ms；`max_segment_s=12`；`interim 0.6/0.45/4/3`；`context_mode=legacy`、`glossary_enabled=false` |
| 生效值（volc） | 中文 `min_silence_ms=900`、英文 `1050`；`max_segment_s=30.0`（由 `preferred_*` 覆盖配置；报告必须用生效值） |
| 轮数 | 每方向 2 轮；任一轮 `clock_ok=false` / `evidence_ok=false` / 有效 L4 <10，补第 3 轮 |
| 节奏 | `--pacing realtime`，不加速、不跳过尾静音 |
| 输出 | `results_stage5_retest/`（不覆盖旧 `results_stage5/`） |

### 5.2 首行 / 后续行定义（先定死，避免事后解释）

- **每轮首个成功 L4 行**：该轮**第 1 条成功 L4 的行**，单独记账。
  这不是冷启动指标——每轮重建引擎，**没有单独测冷启动**。
- **后续成功行**：同一轮**第 2 条成功 L4 起**的行。反映连接建立后的稳态。
- 两轮各自保留首行/后续行；**汇总 P95 同时给两个口径**：
  ① 全部成功 L4（含首行）；② 仅后续行。首行样本只有 2 条/方向，不单独报 P95。

### 5.3 有效性 / 失败记账

| 类别 | 规则 |
|---|---|
| 有效轮 | `clock_ok=true`、`evidence_ok=true`、`dropped_frames=0`、日志可读 |
| 无效轮 | 任一项不满足 → 单列「故障轮」，不参与 P95；保留原因（丢帧/时钟/日志） |
| L4 失败 | `no_translation` / `no_readable` 分别计数；失败行不进 P95 |
| MT 失败 | 每次 `ok=false` 记一条；`call_ms>3000` 记「慢请求」；重试单独计数，不混入成功耗时 |
| 超时 | 按 provider 超时上限单列，不填成成功耗时 |

### 5.4 费用

- 从 `mt` JSONL 的 `in_len` 累加**成功发出的草稿 + 定稿字符数**；
- 失败/重试的 `in_len` 单独记，不计入成功费用；
- 用与 scorecard 相同的牌价快照折算，并标「按实发字符、未含重试」。

### 5.5 交付

- `docs/quality/STAGE5_RETEST.md`：逐轮成功/适用/失败、首行/后续行、按方向汇总 P95、实际用量；
- `results_stage5_retest/` 原始 JSONL/CSV；
- 复测包交 A 审 D5-01；D5-07 仍仅登记。
