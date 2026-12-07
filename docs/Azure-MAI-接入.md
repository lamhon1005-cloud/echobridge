# Azure MAI-Transcribe-2-Streaming 接入指南

在 EchoBridge 中选择「Azure MAI 流式 · Speech SDK」。该引擎实时输出原文，同声传译模式下由选定的翻译引擎提供译文。

## 配置

1. 在 Azure 门户打开用于 MAI Speech 的资源，取该资源的 API Key 和区域。
2. 在 EchoBridge 的识别引擎设置中填入「MAI API Key」和「MAI Speech 区域」。当前应用支持 `eastus2`、`centralus`、`swedencentral`、`southeastasia`。
3. 保存后选择源语言。需要双语字幕时，选择「同声传译」、目标语言和翻译引擎。

## 验证

Speech SDK 需 1.52.0 或更高版本。可用 16 kHz 单声道 WAV 样本按实时节拍验证识别。

```bat
run-debug.bat probe-engine --provider azure_mai_sdk --wav path-to-sample.wav --language zh
```

界面会随识别结果更新草稿。收到 SDK 定稿后，EchoBridge 将对应话段确认为正式字幕。

## 中文标点与短句（本地补）

MAI 的中文定稿（`recognized`）**服务端不给标点**，同一段音频的英文定稿标点齐全。
没有句末标点，字幕层判不出句界（`sentence_state()` 恒为 `NONE`），一行会一直长到
141 字还不封口，译文按句对齐也凑不齐句数。

服务端开关逐个试过，**全部无效**：`OutputFormat.Detailed`、
`RequestPunctuationBoundary`、`RequestSentenceBoundary`、
`Speech_SegmentationStrategy=Semantic/Time`、`enable_dictation()`、
`PostProcessingOption`、词级时间戳。`mai-transcribe-2.5-streaming` 服务端不认
（`Unknown speech.context.model.name`）。换 region 也没用——`centralus` /
`swedencentral` / `southeastasia` 都是 401，凭证只对 `eastus2` 有效。

所以在适配层本地补两件事（`asr/azure_speech.py`）：

| 行为 | 规则 |
|---|---|
| 补句末标点 | 只给**中文定稿**补 `。`；已有句末标点、停在逗号/顿号上、英文一律不动 |
| 合并短碎片 | ≤20 字且末尾无句末标点的中文句段先挂起，等下一条来了并成一条再交；最多等 1.2 秒 |

英文不参与：MAI 英文句界可靠、标点自带，合并或补标点都会把 `everyone!` 变成 `everyone!.`。

合并只推迟**落句与送译**，挂起期间已定稿的碎片照常上屏，不会凭空消失。

