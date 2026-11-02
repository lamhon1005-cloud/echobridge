# Azure 语音接入（三条路，选一条）

> 结论先说：**原版 iTour 用的是 Speech SDK 的连续识别**，不是 Fast Transcription。
> 两条路我都实现了，按你的取舍选一条即可。

## 零、原版到底用的什么

从反编译产物 `F:\rea_itour\decomp_cs\TranslateBLL.cs` 能直接读出来：

```csharp
using Microsoft.CognitiveServices.Speech;            // SDK 根
using Microsoft.CognitiveServices.Speech.Audio;      // PushAudioInputStream
using Microsoft.CognitiveServices.Speech.Translation; // TranslationRecognizer

public class MicrosoftAsrService : IAsrTranslate {
    public void AddPhraseListGrammar(List<LivePhrase> livePhrases)  // ← 热词表
    public void SendAudioData(byte[] audio, bool isFinal)           // ← 推 PCM
    public Task RefreshTranslateToken(string newToken)              // ← token 刷新
    public void AddLanguage / RemoveLanguage / UpdateLanguage       // ← 会话内切语言
    public void Reconnect()
}
```

这套签名逐一对应 SDK 的 `TranslationRecognizer` + `PushAudioInputStream` + `PhraseListGrammar`。
`Translation` 命名空间说明它用的是**识别+翻译一体**的接口（原版直接把译文也交给 Azure）。

我们保持「识别」和「翻译」分开（翻译用百度/大模型，可控性更好），所以用的是同一 SDK 的
`SpeechRecognizer`（纯识别），其余部分——流式推送、热词表——完全一致。

## 一、四条路的区别

| provider | 技术 | 译文来源 | 中间结果 | 需要填 | 适用 |
|---|---|---|---|---|---|
| **`azure_translate`** | **TranslationRecognizer（识别+翻译一体）** | **Azure，同一次调用** | ✅ | **Key + 区域** | **原版同款，中译英/英译中** |
| `azure_speech` | SpeechRecognizer（只识别） | 由 mt 层翻译 | ✅ | Key + 区域 | 要中文字幕，或想换大模型翻译 |
| `azure_fast` | Fast Transcription REST | 由 mt 层翻译 | ❌ | 端点 + Key | 视频/录音，要准且省 |
| `mai_batch` | 同上 + `enhancedMode` | 由 mt 层翻译 | ❌ | 端点 + Key | 同上，MAI 模型 |
| `azure_mai` | MAI Streaming WebSocket | 由 mt 层翻译 | ✅ | 端点 + Key + 部署名 | 需先部署，一般不必 |

**`azure_translate` 就是原版的形态**：服务端一次完成识别和翻译，客户端只推音频、收两路结果。
好处是译文和原文在同一事件里到达，天然对齐、不会串句，也少一次链路往返；
代价是译文质量由 Azure 决定，换不成大模型，而且语言方向必须事先指定。

两条 REST 路（`azure_fast` / `mai_batch`）**共用同一份代码**，只在 `definition` 里差一个
`enhancedMode` 字段——这就是为什么"标准语音"和"MAI"的接口地址一模一样。

## 二、要填什么，在哪取

Azure 门户 → 你的 Speech / Foundry 资源 → **Keys and endpoint**（或「密钥和终结点」）：

| 字段 | 长什么样 | 给谁用 |
|---|---|---|
| KEY 1 | 32 位十六进制 | 全部 |
| 位置 / Location | `swedencentral`、`eastasia`、`eastus` … | **只有 `azure_speech` 用** |
| 终结点 / Endpoint | `https://xxx.cognitiveservices.azure.com/` | `azure_fast`、`mai_batch`、`azure_mai` |

> 常见误解：以为 SDK 也要 endpoint。**SDK 要的是 region**，它自己拼
> `wss://{region}.stt.speech.microsoft.com`。填端点进去会连不上。

## 三、基础用法：识别+翻译一体（默认）

这是**原版 iTour 的形态**，也是本项目现在的默认配置。

| 设置项 | 填什么 | 说明 |
|---|---|---|
| 引擎 | Azure 语音（识别+翻译一体，原版同款） | — |
| Azure API Key | 门户的 KEY 1 | — |
| 区域 | `swedencentral` 等 | **必填**，SDK 靠它拼连接地址 |
| 语言 | 源语言，如 `zh` | 留空则按 `zh` 处理（翻译接口不支持自动检测源语言） |
| 热词 | 格力电器、隐患整改… | `PhraseListGrammar` |
| 面板的**目标语言** | 如 `英文` | 与「语言」不能相同 |

**引擎侧怎么接的**：识别器声明 `provides_translation = True`，引擎落句时直接取它给的译文，
不再往翻译队列塞任务。否则同一句话会被译两遍（一遍 Azure、一遍百度）。

所以选了一体模式后，设置页「翻译」那张卡会整块置灰，并注明"这里的配置不会生效"。

**一个必须注意的限制**：Azure 翻译接口要求明确的源语言，所以：

| 你想要 | 该选哪个引擎 |
|---|---|
| 中文字幕（中文会议看字幕） | `azure_speech`（只识别，不需要翻译） |
| 中译英字幕（给外国人看 / 对方要听懂） | `azure_translate`，源 `zh` → 目标 `en` |
| 英译中字幕（听外语会） | `azure_translate`，源 `en` → 目标 `zh` |

配成源=目标时，Azure 会拒绝或原样返回，代码在构造阶段就拦下并提示。

---

## 四、进阶：流式做草稿 + 分段做定稿

```json
"asr": {
  "provider": "ensemble",
  "members": [
    {"provider": "azure_speech", "role": "draft"},
    {"provider": "azure_fast",   "role": "final"}
  ]
}
```

- `azure_speech` 让屏幕 0.2–0.5 s 就有字（流式中间结果）
- `azure_fast` 在落句时用整段音频重识别，带标点、更准，覆盖草稿
- 两者共用同一份 Key，只是 region 和 endpoint 各填一个

如果不想要两倍成本，就单选 `azure_speech`——它自身也会给 final。

## 五、验证（不花什么钱）

```bat
:: 识别+翻译一体（原版同款），每句同时打印原文和译文
run.bat probe-translate
run.bat probe-translate --source zh --target en

:: 只识别（流式），按实时节拍灌音频，能看到中间结果逐条刷新
run.bat probe-speech

:: 也可以临时试别的凭据，不改配置
run.bat probe-speech --key <KEY> --region eastasia
```

`probe-speech` 的正常输出长这样：

```
样本 samples/speech_zh.mp3  12.2s
区域 swedencentral  语言 (自动检测)
热词 格力电器、隐患整改、GB 50016

    0.86s  ~ 各位同事
    1.42s  ~ 各位同事今天上午我们讨论三件事
    3.10s  ~ 第一第三季度的安全检查结果
  12.30s
✓ 总耗时 12.31 ms（含实时灌音 12.2s）
  定稿 各位同事，今天上午我们讨论三件事……
```

## 六、热词（这是选 Azure 的主要理由）

三条路都支持，填在设置页「热词」一行，逗号或顿号分隔：

```
格力电器、隐患整改、GB 50016、三一重工、李建国
```

实现方式不同但效果一致：

| provider | 落地方式 |
|---|---|
| `azure_speech` | `PhraseListGrammar.from_recognizer(rec).addPhrase(...)` |
| `azure_fast` / `mai_batch` | `definition.phraseList.phrases` |

**只放真正的专有名词**（公司名、型号、人名、法规编号），20–50 条以内。
这是偏置不是强制，放常用词只会互相干扰。

对比：百度短语音**不支持**内联热词（只能去「语音自训练平台」训模型），
所以"公司名识别错"这个问题，Azure 是当前唯一能立刻解决的方案。

## 七、协议/实现要点（排障用）

### Speech SDK 流式（`asr/azure_speech.py`）

```
SpeechConfig(subscription=key, region=region)
PushAudioInputStream()                    # 默认 16k/16bit/单声道 PCM
SpeechRecognizer(speech_config, audio_config)
PhraseListGrammar.from_recognizer(rec)
rec.start_continuous_recognition()
  recognizing → 中间结果（替换当前假设）
  recognized  → 定稿（追加）
  canceled    → 错误（CancellationReason.Error）
```

三个已处理的细节：

| 细节 | 不处理会怎样 | 做法 |
|---|---|---|
| 不指定语言时 SDK 默认 `en-US` | 中文全错 | 传 `AutoDetectSourceLanguageConfig(["zh-CN","en-US",...])` |
| 我们自己的 VAD 和 SDK 的静音断句并存 | 句子边界打架 | `result()` 优先取 SDK 的 final，等不到再用 partial 兜底 |
| 中文句子之间不能加空格 | 变成"安全 检查 结果" | 按字符 CJK 比例决定用 `""` 还是 `" "` 拼接 |

### Fast Transcription（`asr/fast_transcribe.py`）

```
POST {endpoint}/speechtotext/transcriptions:transcribe?api-version=2025-10-15
Ocp-Apim-Subscription-Key: <KEY>
multipart: audio=<wav>   definition=<json>
```

`definition` 的三档：

```jsonc
// 标准 Azure 语音（最省）
{"locales": ["zh-CN"], "profanityFilterMode": "None", "phraseList": {"phrases": ["格力电器"]}}

// MAI-Transcribe-2
{"locales": ["zh-CN"], "profanityFilterMode": "None",
 "phraseList": {"phrases": ["格力电器"]},
 "enhancedMode": {"enabled": true, "model": "MAI-Transcribe-2",
                  "modelOptions": {"transcribeStyle": "clean"}}}
```

- `profanityFilterMode` 默认是 `Masked`（脏话打成星号），字幕要原文所以显式设 `None`
- 不指定语言时**不要传 `locales`**，让多语言模型自动识别；传了就是强提示，容易带偏
- 端点若是 `xxx.services.ai.azure.com`，代码会自动换成 `xxx.cognitiveservices.azure.com`

## 八、常见报错

| 报错 | 原因 | 处理 |
|---|---|---|
| SDK 连不上 / 1006 | region 写错，或填成了 endpoint | 填 `swedencentral` 这种区域名 |
| `401 Unauthorized` | Key 与区域/资源不匹配 | 确认 Key 和区域来自同一个资源 |
| REST `404` | 端点域名写错 | 应为 `https://<资源名>.cognitiveservices.azure.com` |
| REST `429` | 限流 | 官方建议指数退避重试（2/4/8/16/32 s） |
| `InvalidAudioFormat` | 音频不是 16k 单声道 PCM | 我们内部统一转 16k，一般不会遇到 |
| 中文识别成英文 | 没设语言也没开自动检测 | 设置页「语言」填 `zh`，或留空走自动检测 |
