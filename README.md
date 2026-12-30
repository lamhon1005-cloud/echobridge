# EchoBridge 同传台

**Windows 桌面实时同声传译** —— 采系统声音或麦克风 → 流式识别 → 翻译 → 悬浮字幕条。
开会、看视频、听讲座，边听边出原文和译文。

[![版本](https://img.shields.io/github/v/release/lamhon1005-cloud/echobridge?label=%E7%89%88%E6%9C%AC&color=2f6fed)](https://github.com/lamhon1005-cloud/echobridge/releases/latest)
[![平台](https://img.shields.io/badge/Windows-x64-0078D4?logo=windows&logoColor=white)](#30-秒上手)
[![本地模型](https://img.shields.io/badge/%E6%9C%AC%E5%9C%B0%E6%A8%A1%E5%9E%8B-%E7%A6%BB%E7%BA%BF%E5%8F%AF%E7%94%A8-2ea44f)](#本地识别与翻译)
[![更新](https://img.shields.io/badge/%E6%9B%B4%E6%96%B0-%E4%B8%80%E9%94%AE%E5%8D%87%E7%BA%A7-8a63d2)](#自动更新)

👉 **[下载最新版安装包](https://github.com/lamhon1005-cloud/echobridge/releases/latest)** ·
[30 秒上手](#30-秒上手) · [功能一览](#功能一览) · [引擎](#引擎) · [账号与凭证包](#账号与凭证包) · [文档](#文档)

![主控面板](docs/shot_panel.png)

| 悬浮字幕条（上一句 + 当前句） | 设置 · 字幕条 |
| --- | --- |
| ![悬浮字幕](docs/shot_overlay.png) | ![设置-字幕条](docs/shot_settings_overlay.png) |

---

## 这是什么

装在自己电脑上用的同传台：不注册 EchoBridge 账号、不计费、不做云端协作。
用**本地模型**时完全离线；用**云端引擎**时，音频只发给你自己选的那家服务商。

- **边说边出字**：原文流式上屏，译文跟着走，不用等整句说完。
- **三种模式**：只识别 / 同声传译 / 专业术语，一键切换，互不干扰。
- **引擎随便换**：云端十家 + 本地两套识别、本地/云端五种翻译，下拉一选就切。
- **专业术语模式**：不翻整句，只把听到的专业术语和专有名词逐条「原文 → 译名」上屏，支持词表匹配、AI 实时抽取和独立悬浮窗。
- **字幕条浮在桌面上**：双行对照，字号、宽高、透明度、段数都能调，右键就能改。
- **不用逐项填账号**：一整套账号可以打包成一个文件，一键导入（见[账号与凭证包](#账号与凭证包)）。
- **装一次就够**：之后有新版本，顶栏点一下自动升级。

## 30 秒上手

1. 从[正式发布页](https://github.com/lamhon1005-cloud/echobridge/releases/latest)下载文件名以 `Windows-x64-Internal-Setup.exe` 结尾的安装包，双击安装（装在用户目录，不需要管理员权限）。
2. 首次安装会弹出「本地模型配置」：指定 GGUF 所在目录，或先跳过。
3. 打开「设置」：填云服务账号、导入凭证包，或者什么都不填——默认就是**本地识别 + 本地翻译**。
4. 主面板选「同声传译」→ 选语言方向 → 点「开始同传」；只要术语就选「专业术语」。
5. 右上角「悬浮字幕」把字幕条放到屏幕上，拖到合适的位置。

从源码跑：

```bat
.venv\Scripts\python.exe -m pip install -r requirements.txt   :: 只需一次
run-debug.bat doctor                                          :: 自检
run.vbs                                                       :: 日常启动，全程无黑框
```

| 启动入口 | 控制台窗口 | 用途 |
| --- | --- | --- |
| `run.vbs` | **完全不出现** | 日常使用，双击即开 |
| `run.bat` | 一闪而过（约 100ms） | 习惯用 bat 的话 |
| `run-debug.bat` | 保留，退出后 `pause` | 排查问题，能看 traceback |

无窗口模式下 `print` 不会丢：`cli._ensure_streams()` 把 `stdout/stderr` 重定向到 `logs/app.log`
（pythonw 下这两个是 `None`，不兜底的话任何一句 `print` 都会直接崩）。

想先验证链路（不需要麦克风、不需要说话）：

```bat
run-debug.bat transcribe samples\speech_zh.mp3 --realtime
```

## 功能一览

| 能力 | 说明 |
| --- | --- |
| 只识别 / 同声传译 / 专业术语 | 主面板三选一：只出原文、双语同传，或只出专业术语词条 |
| 专业术语模式 | 词表（L1）+ AI 实时抽取（L2）双路；原文行内高亮，右侧伴随术语框/独立悬浮窗逐条显示「原文 → 译名」 |
| 悬浮字幕条 | 原文译文双行对照；可缩放、可拖动、可点击穿透；右上角就地换模式/语向/起停 |
| 会议记录 | 打开「会议管理 → 启用」后按场留存，可回放（带进度条、定位与高亮） |
| 账号凭证包 | 导出成一个文件发给同事，对方一键导入；导出时可设口令 |
| 自动更新 | 启动约 3 秒后查一次新版本，确认后静默覆盖安装并自动回到程序 |
| 离线可用 | 本地识别（Rumble / Qwen3-ASR）+ 本地翻译（HY-MT3）不需要任何账号 |
| 外观 | 浅色 / 深色 / 按时间自动切换 |
| 参数可调 | 断句阈值、字号、分块行数、段间距等都在设置里，改完即生效 |

## 引擎

识别引擎全部是**流式**的（有中间结果、能边讲边出字）。

| 识别引擎 | 协议 | 能听 | 账号 | 备注 |
| --- | --- | --- | --- | --- |
| **本地 Rumble-2-Flash**（默认） | llama.cpp | 9 语种 | 不需要 | 中文约 2.3s、英文约 1.0s 落句 |
| 本地 Qwen3-ASR 1.7B | llama.cpp | 9 语种 | 不需要 | 更准但更慢（6.6 / 4.9s） |
| 火山引擎 · 豆包实时 | v3 双向流式 | 中 / 英 | API Key 或 AppID+Token | 中文延迟低，术语场景强 |
| 阿里云实时 NLS | WebSocket | 中 / 英 / 粤 | AccessKey + AppKey | 语种绑项目，中英各一个 AppKey |
| 百度实时 | WebSocket | 中 / 英 / 粤 | AppID + API Key | 全小写无标点，改写率最高 |
| Azure 识别+翻译一体 | Speech SDK | 9 语种 | Key + 区域 | 服务端一次出原文+译文 |
| Azure 语音 · 只识别 | Speech SDK | 9 语种 | Key + 区域 | 译文走翻译层 |
| Azure MAI 流式 | Speech SDK | 9 语种 | MAI Key + 区域 | 只识别，译文走翻译层 |
| Google 实时 | v2 gRPC | 9 语种 | 服务账号 JSON | 国内需代理 |
| **Gemini Transcribe Live 1** | Live API | 9 语种 | Gemini API Key | 推荐；VERBATIM / SMART 两种整理模式，长会话自动续接 |
| **千问 3.1 流式识别** | DashScope | 9 语种 | 百炼 Key | 长句不丢句、译文不回缩 |
| Qwen3.8 实时翻译 | WebSocket | 8 语种 | 百炼 Key | 自带译文；行数/首字不过关，只作诊断 |
| 多引擎并行（实验） | — | 成员交集 | — | 快引擎出草稿、准引擎出定稿 |

| 翻译引擎 | 账号 | 备注 |
| --- | --- | --- |
| **本地混元翻译 HY-MT3**（默认） | 不需要 | 1.8B Q4（实时档）/ 1.8B Q8 / 7B |
| 腾讯混元翻译 | TokenHub Key | 专用翻译模型 |
| DeepSeek Flash | DeepSeek Key | 同传时默认启用顺句口译 |
| 百度翻译 | AppID + 密钥 | 与百度语音是两套独立账号 |
| 大模型翻译 | OpenAI 兼容接口 | 通用兜底 |
| 不翻译 | — | 只出原文 |

引擎能力的唯一事实源是 `src/echobridge/capabilities.py`：每个引擎声明能听哪些语言、
是否自带译文。界面只按它渲染——**下拉里选不到的东西就是做不到的东西**。

每家要什么、去哪拿，见 [docs/凭证清单.md](docs/凭证清单.md)。

## DeepSeek 顺句口译

选择独立语音识别引擎，在翻译栏选择 DeepSeek。主面板和悬浮窗按意群续写，临时句号可以稍后补上。已出译的文字保留首读版本，数字例外。识别服务明确修正阿拉伯数字后，程序在原位置同步更新跟读原文和译文，无需等待下一句或整句重译。未说完整的数值会先等单位、后续文字或定稿。首次出译也会核对数字与原文是否一致。识别服务始终报错、数值无法唯一对应或译文采用其他数量级时，仍需人工核对。还未出译的原文会等相邻两次识别一致或意群完整后再显示，未稳定部分仍可能变化。识别器撤销的错误预览行仍会移除。会议记录保留识别服务的定稿，可能与实时跟读原文不同。

在设置中打开 DeepSeek，选择「会议术语表」。支持 UTF-8 编码的 [CSV](docs/quality/examples/glossary.example.csv) 和 [JSON](docs/quality/examples/glossary.example.json)。CSV 至少需要 `source` 和 `target` 两列。领域留空时只用 `general`，填入 `finance` 等领域可同时使用通用词条和该领域的词条。强制词条标为 `mandatory=true`，多个别名用 `|` 分隔。独立意群完整命中单条强制术语时，直接采用指定译法。较长句子中强制词未命中会重试一次。译文中出现单独的「【术语】」提示时，请核对该处指定译法。

术语表默认在本机匹配。选中「同时用会议术语辅助识别」后，程序还会将当前方向和领域的术语原文、别名发送到 Gemini Transcribe 或 Azure Speech。识别热词优先保留手工配置，随后按强制、普通的顺序补足至 1000 条。此选项不适用于 MAI、千问等其他识别服务。送往 DeepSeek 的内容包括本次正文、有限的原译文上下文和命中词条。切换会议前请检查所选文件。取消「顺句口译」可恢复原有翻译流程。

## 专业术语模式

主面板模式切到「专业术语」后，程序不再翻译整句，只输出听到的专业术语和专有名词：每条显示为
「原文 → 译名」，同时可叠加在字幕原文里做行内高亮。语言下拉与识别模式一样只选一个语种，
输出方向沿用已记住的中英方向；整句翻译下拉自动禁用。

- **术语引擎独立**：主面板「翻译引擎」下方的「术语引擎」单独选择 DeepSeek（独立密钥）、
  LLM（跟随当前翻译配置）或自定义 OpenAI 兼容接口，切换不影响识别与翻译引擎。
- **两路来源**：L1 本地词表（UTF-8 CSV / JSON，与 DeepSeek 会议术语表同一格式）即时命中；
  L2 由 AI 在说话过程中按稳定前缀提前抽取（默认每句最多 8 条，可在设置里调到 1–12），
  不等整句定稿。AI 提示词面向全行业（医学、金融、科技、工程、法律、体育等），
  只收专业术语与专有名词，日常口语和残词会被质量门禁拦下。
- **显示方式**：设置 →「专业术语」里可选行内高亮（单色 / 多色调色板、加粗、字号缩放）、
  右侧伴随术语框或独立悬浮窗；长术语会吞并短残片，右侧框默认 45 秒内同词跨行不重复刷屏。
  伴随术语窗右上角的「专业术语」胶囊可直接打开术语设置。
- **审计**：每次抽取摘要写入 `logs/app.log`，明细在 `logs/terms-audit-*.jsonl`（不含密钥）；
  鉴权失败会立即停用本场术语 AI，瞬时错误分级退避，不影响识别与字幕。

### Azure 实时语音翻译的术语辅助

同声传译时，短句可在同一版 Azure 译文到达后补做术语抽取。一个回合包含多句时，AI 定稿仍只请求一次，按每句设置分配名额，单次合计最多 12 条。伴随窗中的术语译名不会改写整句字幕。

如需给 Azure 提供额外识别提示，请在「设置 → 专业术语」选择术语表文件及领域，再勾选「Azure 热词」。此开关默认关闭，下一次启动 Azure 实时语音翻译同传时生效。开启后，即使关闭术语显示，程序也会把所选方向和领域的原词及别名发送给 Azure。手工热词优先，随后按强制、普通词条的顺序补至 1000 条。程序不发送表内译名和备注，也不自动选用其他引擎的会议词表。更换会议时请核对所选文件和开关。

## 账号与凭证包

![设置-凭证包](docs/shot_settings.png)

- 账号只写在本机的 `config.json`，不写日志、不上传；界面默认遮蔽，点「显示」才明文。
- 每个区块都有「测试」按钮，填错了当场能看出来，不用等到开会。
- **凭证包**：把一台已经配好的机器上的整套账号导出成**一个**文件，发给同事，
  对方在「设置 → 凭证包」里点「导入凭证包…」即可——先预览（只显示字段名和掩码）再确认。
  导出时填了口令就是加密包；服务账号文件会自动落到对方机器上，路径不用手改。

## 自动更新

安装版启动约 3 秒后会向 GitHub 查一次最新正式版。发现新版本时，顶栏出现「新版本 vX.Y.Z」，
点开确认后自动下载、按 sha256 校验、静默覆盖安装并重新打开——**不需要再手动下载安装包**。

- 正在同传时不会弹更新提示；结束这场会议后再点顶栏入口即可。
- 「设置 → 更新」可以关掉「启动时自动检查更新」，也可以手动检查。
- 升级只替换程序文件，**你的配置和账号原样保留**。
- 从 0.3.5 起，更新器会提示可用的最新正式版。0.3.4 及更早的版本需要手动安装一次正式版。
- 自建镜像：把 `config.json` 的 `update.feed_url` 改成自己的 Release JSON 地址。

发版流程见 [docs/发布与自动更新.md](docs/发布与自动更新.md)。

## 常用参数

`config.json` 里真正影响手感的只有这几个：

| 参数 | 默认 | 调大 | 调小 |
| --- | --- | --- | --- |
| `vad.min_silence_ms` | 650 | 句子更完整，落句更慢 | 更跟手，但容易把一句话切断 |
| `vad.min_speech_ms` | 180 | 更抗噪，短词会漏 | 更灵敏，咳嗽也会触发 |
| `vad.max_segment_s` | 12 | 少切句，单条字幕更长 | 连续讲话时字幕滚动更快 |
| `mt.provisional_after_s` | 2.0 | 少发临时译文（更稳） | 长句更早看到译文（可能跳字） |
| `audio.block_ms` | 20 | CPU 更省，延迟 +N ms | 更细粒度，开销略增 |
| `aliyun.max_sentence_silence` | 0 | 服务端更晚断句，句子更完整 | 更早定稿，正常停顿时会被切碎 |

## 目录

```
AGENTS.md                       工程手册（给改代码的人/agent：架构、不变量、引擎脾气）
docs/DEVLOG.md                  开发史（每日变动、失败方案、阈值来历）
docs/凭证清单.md                 每家云服务要什么、去哪拿
docs/发布与自动更新.md            发版与自更新流程
src/echobridge/capabilities.py  引擎能力表——界面唯一事实源
src/echobridge/engine.py        管线编排（断句、提交、翻译调度）
src/echobridge/subtitle.py      句界与装行（唯一事实源）
src/echobridge/term_watch.py    专业术语匹配与 AI 抽取（L1 词表 + L2）
src/echobridge/audio/           采集、设备、VAD
src/echobridge/asr/             识别适配器 + 建连治理
src/echobridge/mt/              翻译
src/echobridge/update.py        客户端自更新
src/echobridge/credential_pack.py  凭证包导出/导入
src/echobridge/ui/              面板、悬浮字幕、设置、分块
tools/                          构建、发布、基准与回归脚本
```

## 文档

| 想知道 | 看 |
| --- | --- |
| 每家云服务要什么、去哪拿 | [docs/凭证清单.md](docs/凭证清单.md) |
| 一条字幕从开口到上屏的完整链路与实测数字 | [docs/同传链路.md](docs/同传链路.md) |
| Azure 语音三条路怎么选 | [docs/Azure-语音-接入.md](docs/Azure-语音-接入.md) · [docs/Azure-MAI-接入.md](docs/Azure-MAI-接入.md) |
| 各引擎横向对比与成本 | [docs/quality/STAGE5_SCORECARD.md](docs/quality/STAGE5_SCORECARD.md) |
| 某个阈值/写法为什么是这样、哪些方案试过不行 | [docs/DEVLOG.md](docs/DEVLOG.md) |
| 要改代码 | [AGENTS.md](AGENTS.md) |

## 已知限制

- 仅 Windows（WASAPI 环回是核心能力）。
- 本机离线模型的中文准确率不够（会出现叠字），需要更准时换云端识别。
- 百度识别全小写无标点，靠本地 6 秒硬切，中文改写率偏高。
- 火山冷启动偶发丢首句，未见稳定复现。
- 百度翻译偶发 SSL/ReadTimeout；腾讯混元翻译有 RPM 上限。
- 机器上只有 HDMI 显示器音频时，息屏会导致音频端点消失，需先接耳机或唤醒显示器。
- 不提供语音播报，也不做虚拟麦克风驱动（不重签任何第三方驱动）。

---

<details>
<summary><b>字幕条是怎么分块、怎么跟随的（原理）</b></summary>

**分块只发生在界面，不碰识别和翻译。** 模型那边仍是一整段（译文也只翻一次），
界面按字号和可用宽度算出每行放得下多少字，装满 N 行就开下一个块。
已经封口的块永远不会被改写（块边界只取决于前缀），所以中间结果不断刷新时，
屏幕上半部分不会跟着抖。

为什么不在识别层按句切（做过，已回退）：云端不按句子给结果——百度连续朗读 24 秒
只回一条 `FIN_TEXT`，中间结果里连标点都没有；Google 的假设又会被反复补句号。
按句切只能靠猜，实测会切出"各。""上。"这种碎块，或者把后半句吞掉。

一个例外：英文译文通常比中文长，所以**块数按原文算**，译文跟着往里填；
装不下的译文会落在最后一块多出的那一两行，而不会单独开一个"只有译文"的空块。

**字幕流会自动跟随新内容**：滚动条范围一变就贴到底；用户往上翻看历史时不抢视口，
翻回底部后自动恢复跟随。这里不能用 `setValue(bar.maximum())` 自己贴底——刚加完控件
布局还没算，`maximum()` 还是旧值；正确做法是等 `rangeChanged` 信号。

**悬浮字幕条默认显示两段（上一句 + 当前句）**，段数随高度走：压到最矮只剩一段，
拉高就多显示几段（上限六段）。每句的译文在对应原文下更新；上一句的译文晚到时，
字幕条会短暂多留一会儿。拖动边缘或四角可实时缩放，手动设定的宽高在换句时保持固定。

</details>

<details>
<summary><b>Azure 语音：三条路怎么选</b></summary>

| provider | 技术 | 译文来源 | 中间结果 | 要填 |
| --- | --- | --- | --- | --- |
| **`azure_translate`** | TranslationRecognizer | **Azure 同一次调用** | ✅ | Key + 区域 |
| `azure_speech` | SpeechRecognizer（只识别） | 翻译层 | ✅ | Key + 区域 |
| `azure_mai_sdk` | SpeechRecognizer（MAI-Transcribe-2-Streaming） | 翻译层 | ✅ | MAI Key + 区域 |

**语言方向**：一体模式下，源语言由主面板选，目标语言由面板的第二个下拉选。
两者相同时 Azure 不会翻译，代码会直接拦下并提示；只想要中文字幕就用 `azure_speech`。

进阶配置（流式做草稿、另一家做定稿，共用一份 Key）：

```json
"asr": { "provider": "ensemble",
         "members": [{"provider": "azure_speech",  "role": "draft"},
                     {"provider": "azure_translate", "role": "final"}] }
```

三条路都支持**热词**（`PhraseListGrammar`），填在设置页「热词」一行；百度做不到这一点。

验证：

```bat
run.bat probe-translate     :: 一体模式，每句同时打印原文和译文
run.bat probe-speech        :: 只识别，能看到中间结果逐条刷新
```

> **长文本朗读为什么会"整句读完才一起出现"（2026-10-30 复测结论）** —— 两个独立成因，都已修：
>
> 1. `accept()` 原来只回当前句的 partial。Azure / Google 会把一段连续讲话切成多个 utterance，
>    每定稿一个 `_partial` 就清空，字幕于是从整段缩成几个字。现在返回
>    **已定稿片段 + 当前临时结果**，文本只增不减。
> 2. Azure SDK 在收到 final 之后不再发 `recognizing`。现在两个引擎都在 `_on_recognized`
>    里记时间戳，由 `accept()` 在 **0.3s 后、没有并发写入时** stop/start 一次，
>    stop 只要 0.2–0.4s，音频留在采集队列不丢。

</details>

<details>
<summary><b>本地识别与翻译（llama.cpp）</b></summary>

本地识别与本地翻译都跑在 llama.cpp 上（一套 `llama-server`，不需要 Python 模型环境，也不需要 Ollama）。
可执行文件与 GGUF 统一放在「识别部署目录 / llamacpp-ab」下：

```
llamacpp-ab/
├── llama-bin/llama-server.exe
├── Rumble-2-Flash-AD-Q5_K_M.gguf  + mmproj-Rumble-2-Flash-Q8_0.gguf
├── Qwen3-ASR-1.7B-Q8_0.gguf       + mmproj-Qwen3-ASR-1.7B-Q8_0.gguf
└── ../Hy-MT3-1.8B-GGUF/Hy-MT3-1.8B-Q8_0.gguf   （翻译模型，相对路径按部署目录解析）
```

`llama-server` 由程序按需拉起（约 1–2 秒），识别结束即回收，翻译常驻 15 分钟；
点「开始」前界面会把当前本地翻译预热好。识别可选 Qwen3-ASR 1.7B 或 Rumble-2-Flash，
翻译可选 `hy-mt3:1.8b-q4`（实时档）、`hy-mt3:1.8b` 或 `hy-mt3:7b`。

Rumble 会在说话过程中先识别已采集的音频：第一轮约取 1.6 秒音频，后续约每新增 1.8 秒更新一次。
启用增量翻译（`interim.enabled`，默认开启）后，HY-MT3 可以提前翻译原文前半句；
句末按完整音频重新识别并定稿。

在设置左侧展开「本地识别」或「本地翻译」，点击模型名即可编辑专属参数；
识别部署目录、`llama-server` 路径和并发在「本地运行设置」中调整。

</details>

<details>
<summary><b>当前状态与阶段 5 端到端实测（2026-11-05）</b></summary>

| 项 | 状态 |
| --- | --- |
| 百度实时识别（流式） | ✅ 已通（中英粤） |
| 百度翻译 | ✅ 已通（与语音账号分开注册） |
| Azure 语音 / 翻译识别 | ✅ 已通 |
| 阿里 NLS 实时 | ✅ 已通（需 RAM 授权 AliyunNLSFullAccess） |
| 火山流式 2.0 | ✅ 已通 |
| 腾讯混元翻译 | `hy-mt3-pro` |
| Qwen3.8 实时翻译 | ✅ 已通，但行数/首字不过关，只作诊断 |
| 本机环回采集 | ✅ 已通 |

一条命令看全部状态：`run-debug.bat doctor`

**端到端横向对比**（中文 `zh-fin-120s.wav` 真实会议 120s；英文 12 句固定 TTS 100.6s。
`L1`=首字、`L4`=首译、`L5`=终译、`R1`=非前缀改写）：

| 组合 | 方向 | 行/分 | L1 P50 | L4 P50 / P95 | L5 P50 | R1 改写 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 火山 + 百度翻译 | 中→英 | 8.0 | 621ms | 2655 / 13284ms | 1352ms | 9.2% |
| 火山 + 百度翻译 | 英→中 | 10.7 | 610ms | 2330 / 4970ms | 844ms | 8.9% |
| 阿里 + 百度翻译 | 中→英 | 13.0 | 600ms | 3766 / 6087ms | 2878ms | 24.0% |
| 百度 + 百度翻译 | 中→英 | 10.5 | 560ms | 2410 / 3402ms | 499ms | 32.8% |
| Google + 百度翻译 | 中→英 | 9.0 | 90ms | 3400 / 34231ms | 2427ms | 16.2% |
| Azure 一体 | 中→英 | 29.5 | 1841ms | 1956 / 4960ms | 524ms | 5.9% |
| 阿里 + 百度翻译 | 英→中 | 13.1 | 461ms | 1715 / 3965ms | 646ms | 13.9% |
| Azure 一体 | 英→中 | 16.1 | 823ms | 1042 / 2805ms | 280ms | 12.3% |

结论（限定）：火山 + 百度在固定计划复测里把 L4 P95 补到 4.25/5.14s（过门槛），
但 L1 P50 980.1/880.6ms 与实发字符成本 11.04/12.02 元/小时两项不过，**不批准**成新用户模板。
Google 首字最快但翻译一抖 L4 P95 就到 34s；Azure 译文最快最稳但中文切得碎。
**这些数字不改变默认值**：默认仍是本机识别（Rumble-2-Flash）+ 本地翻译（HY-MT3 Q4）。

完整复测见 [docs/quality/STAGE5_RETEST.md](docs/quality/STAGE5_RETEST.md)，
全表见 [docs/quality/STAGE5_SCORECARD.md](docs/quality/STAGE5_SCORECARD.md)。

</details>

<details>
<summary><b>扩展：加一家新供应商</b></summary>

内置多家识别供应商与翻译全部走注册表，工厂里没有 if/elif。加一家只要实现一个函数，然后二选一：

```python
# a) 代码注册
from echobridge.providers import register_asr
register_asr("aliyun", "my_pkg.asr_aliyun", "build")

# b) 把模块丢进 src/echobridge/plugins/，启动自动加载（模板见 plugins/_template.py）
```

```python
def build(cfg, on_error=None):
    return MyAsr(cfg, on_error)      # 实例实现 reset / accept / result 即可
```

`run.bat providers` 查看当前注册了哪些。

**多引擎并行**（`asr.provider = "ensemble"`）：快引擎出草稿、准引擎出定稿，屏幕立刻有字，
落句时用准确结果覆盖。

```json
"asr": { "provider": "ensemble",
         "members": [{"provider": "baidu", "role": "both"}] }
```

</details>

<details>
<summary><b>回归测试与便携版</b></summary>

改完代码想确认"没把别处改坏"，跑一遍全功能回归（约 40 秒）：

```bat
.venv\Scripts\python.exe tools\regress_all.py            :: 全部，含云端
.venv\Scripts\python.exe tools\regress_all.py --quick    :: 跳过联网项
```

39 项覆盖配置读写、供应商构造、引擎生命周期与降级、用量额度、界面按钮/方向/字幕条/
设置页/额度对话框/滚轮、本机与云端两条链路、`doctor` 与 `providers`。
它**不会改写 `config.json`**（界面用例会点下拉，落盘已在测试里掐断）。

在源码环境中生成便携 ZIP：

```bat
.venv\Scripts\python.exe tools\build_portable.py EchoBridge-Portable-win64.zip
```

</details>
