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
