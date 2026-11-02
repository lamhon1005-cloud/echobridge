# Azure MAI-Transcribe-2 接入指南

> **2026-10-30 更新：非流式通道已从工程移除。**
> 同传不需要"讲完再出"的分段引擎，`mai_batch`（连同 `azure_fast`、`baidu_short`）已删除，
> `probe-mai` 命令一并撤掉。本文保留作为对照资料，**只有 `azure_mai`（Streaming，WebSocket）
> 仍然可用**，且不在界面下拉里（需手工改 `asr.provider`）。
> 下文凡是讲"非流式 / 不用部署 / 便宜 5 倍 / 支持内联热词"的部分，都已不适用于当前代码。

> **先分清两个模型。** 它们名字只差一个后缀，但调用方式、是否要部署、价格全都不一样。
> 在 Foundry 模型目录里看到的那个没有「部署」按钮，正是因为它是**非流式**版。

## 零、两个 MAI-Transcribe-2

| | **MAI-Transcribe-2**（非流式） | **MAI-Transcribe-2-Streaming** |
|---|---|---|
| 模型目录版本 | 2026-09-03 | 2026-08-06 |
| 调用方式 | `POST /speechtotext/transcriptions:transcribe` | WebSocket `/mai/v1/realtime` |
| **要不要部署模型** | **不需要** | **需要**（GlobalStandard） |
| 模型目录有没有「部署」按钮 | **没有** | 有 |
| 配置需要几项 | 端点 + Key（2 项） | 端点 + Key + 部署名（3 项） |
| 价格（音频小时） | **约 $0.10** | 约 $0.54 |
| 热词 / keyword biasing | ✅ `phraseList.phrases`，内联 | ❌ 协议里只有 model、language |
| 中间结果 | 无（整段返回） | 有（partial 边讲边出） |
| 本项目 provider 名 | `mai_batch` | `azure_mai` |

**结论：先用非流式。** 它不用部署、便宜 5 倍，而且**只有它支持热词**——公司名、型号、
人名识别错的问题，靠它解决最直接。流式版只在"必须边讲边出字"时才值得多付 5 倍价钱。

它在本项目里的定位是 `ensemble` 的 **final** 引擎：本机流式先出草稿，
MAI 非流式在落句时给出准确、带热词纠偏的定稿。这正是百度短语音做不到的
（百度要内联热词只能去「语音自训练平台」训模型）。

---

## 一、它和我们已有的东西是什么关系

| 供应商 | 首字延迟 | 准确率 | 费用 | 热词 | 备注 |
|---|---|---|---|---|---|
| 本机 sherpa-onnx | ~0.3 s | 中文一般（有叠字） | 免费 | ❌ | 断网可用，做草稿最合适 |
| 百度短语音 | 1.5–2 s | 中文极好 | 免费额度 | ❌ | 分段，无中间结果 |
| **MAI-Transcribe-2（非流式）** | 0.4–2.5 s | 很强 | **$0.10/小时** | ✅ | 免部署，推荐做定稿 |
| MAI-Transcribe-2-Streaming | 0.1–0.3 s | 很强 | $0.54/小时 | ❌ | 需部署，真流式 |

Streaming 版的协议是**仿 OpenAI Realtime 的 WebSocket**，不是老的 Speech SDK，
所以不需要装 `azure-cognitiveservices-speech`，用标准 WebSocket 就能接——已接好。

---

## 二、非流式版：三步就能用（推荐）

1. **建资源**：Azure 门户 → 创建 **Microsoft Foundry**（或 Azure AI Services）资源。
   区域建议 `swedencentral`。
2. **取两项**：资源 → **Keys and endpoint**，复制「端点」和「KEY 1」。
3. **填进程序**：设置 → 识别引擎选 **Azure MAI-Transcribe-2（非流式，无需部署）** →
   填端点与 Key → 保存。

验证（不产生部署、按量计费极低）：

```bat
run.bat probe-mai
```

正常输出示例：

```
样本 samples/speech_zh.mp3  12.2s
端点 https://xxx.cognitiveservices.azure.com/speechtotext/transcriptions:transcribe?api-version=2025-10-15
热词 格力电器、隐患整改、GB 50016

✓ 823 ms
  各位同事，今天上午我们讨论三件事，第一，第三季度的安全检查结果……
```

**热词怎么填**：设置页「热词」一行，逗号或顿号分隔。只放**真正的专有名词**
（公司名、产品型号、人名、法规编号），不要放常用词——`phraseList` 是偏置提示，
放太多反而会干扰。经验值 20–50 条以内。

> 端点会自动把 `xxx.services.ai.azure.com` 换成 `xxx.cognitiveservices.azure.com`，
> 因为 Fast Transcription 走的是后者的 REST 路径。你按门户上显示的原样填就行。

---

## 三、流式版：部署（Azure 门户，约 10 分钟）

### 1. 准备

- 一个 Azure 订阅（可免费创建）
- 一个 **Microsoft Foundry 资源**，建在下列**受支持区域**之一：

| 区域 | 标识符 |
|---|---|
| 瑞典中部 | `swedencentral` |
| 美国中部 | `centralus` |
| 美国东部 2 | `eastus2` |
| 东南亚 | `southeastasia` |

> 模型全球可访问，但**只能从这四个区域提供服务**。资源建在别的区域会部署不出来。

### 2. 部署模型

1. 打开 Foundry 门户，进入你的项目
2. 右上角菜单 → **Build**
3. 左侧 **Models** → **Deploy a base model**
4. 搜索 `MAI-Transcribe-2-Streaming` → 进模型页 → **Deploy**
5. 部署时起的名字就是**部署名**（例如 `mai-transcribe-2`），后面要填进程序

### 3. 取三样东西

在 Foundry 资源的 **Keys and endpoint**（或「概述」）页：

| 要什么 | 长什么样 | 填到程序哪里 |
|---|---|---|
| 端点 | `https://<资源名>.services.ai.azure.com` | 设置 → Azure 端点 |
| API Key | 32 位十六进制 | 设置 → Azure API Key |
| 部署名 | 你在第 2 步起的名字 | 设置 → 部署名 |

填完点「保存并应用」，识别引擎选 **Azure MAI-Transcribe-2-Streaming（需部署模型）**。

> 模型目录里搜 `MAI-Transcribe-2` 会同时命中两个条目，认准带 **Streaming** 的那个，
> 版本是 **2026-08-06**。不带 Streaming 的那个（2026-09-03）没有部署按钮，属正常。

---

## 四、验证（不产生计费）

```bat
run.bat probe-azure
```

它只做两件事：建立 WebSocket、发一次 `session.update`，**不发送任何音频**，所以不计时长。

正常输出：

```
✓ 连接成功，已收到 session.created
✓ 会话配置成功（模型、采样率、语言均已接受）
```

也可以临时试别的凭据、不改配置：

```bat
run.bat probe-azure --endpoint https://xxx.services.ai.azure.com --key <KEY> --deployment mai-transcribe-2
```

---

## 五、协议要点（已在本项目实现，供排障参考）

```
wss://<host>/mai/v1/realtime?intent=transcription
Header: api-key: <KEY>

→ session.update  {type:"transcription", audio.input.format:{audio/pcm,16000},
                   transcription:{model:<部署名>},   ← 自动语言时必须整个省略 language
                   turn_detection:null, noise_reduction:null}
→ input_audio_buffer.append  {audio: base64(PCM16)}
→ input_audio_buffer.commit               ← 我们的 VAD 判定这句话说完时发
← conversation.item.input_audio_transcription.delta        追加
← conversation.item.input_audio_transcription.intermediate 替换当前后缀
← conversation.item.input_audio_transcription.completed    本段定稿
```

三个必须遵守的约束，本项目的处理方式：

| 约束 | 后果 | 我们的做法 |
|---|---|---|
| **服务端没有 VAD**（`turn_detection` 只支持 null） | 不 commit 就永远不给你最终结果 | 用本地 VAD 断句，落句时发 `commit` 并等 `completed`（最多 3 s） |
| **首次 append 后配置不可改** | 每句重连会丢配置、多付握手 | 会话跨句复用，只在 `reset()` 时清本地文本 |
| **单会话最长 1 小时** | 长会议中途断流 | 55 分钟主动重建连接 |
| **`language` 传 null 会被拒**（网关报类型错误） | 自动检测模式连不上 | 自动语言时整个字段省略，不传 null |

---

## 六、费用与限制

- 计费：**$0.54 / 音频小时**（按送进去的音频计，静音也算，因为一直在推流）
- 预览版：**无 SLA**，不建议用于生产
- 语言：默认自动检测，支持 60 种；中文（`zh`）、粤语（`yue`）、英文（`en`）都在内
- **Streaming 版不支持热词**：协议里只有 `model` 和 `language` 两个可调项。
  要专有名词准确，用**非流式版**（`phraseList.phrases`），或换支持 phrase list 的方案

## 七、常见报错

| 现象 | 原因 | 处理 |
|---|---|---|
| 连接 401 / 403 | Key 不对，或资源不是 Foundry 类型 | 回 Keys and endpoint 页重新复制 |
| 连上了但收不到 `session.created` | 端点域名写错（比如填了 OpenAI 的 `*.openai.azure.com`） | 必须是 `*.services.ai.azure.com` |
| 收不到 `session.updated` | 部署名写错，或模型不在该区域 | 核对 Foundry 里的部署名；确认资源在那四个区域 |
| 有 `delta` 但迟迟没有 `completed` | 没发 `commit` | 本项目自动发；若自研请检查 |
| 跑一小时后断开 | 会话 1 小时上限 | 本项目 55 分钟自动重建 |
