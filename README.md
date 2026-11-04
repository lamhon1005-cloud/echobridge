# EchoBridge 同传台

Windows 桌面实时同传。采系统声音或麦克风 → 流式识别 → 翻译 → 悬浮字幕。  
自用工具，无账号、无计费、无联网协作。

> **接手改代码？先看 [`AGENTS.md`](AGENTS.md)**——架构地图、不变量、各引擎脾气、改码流程。
> 想知道某个阈值/写法为什么是这样、哪些方案试过不行，看 [`docs/DEVLOG.md`](docs/DEVLOG.md)。
> 本 README 面向使用者，讲的是「怎么用」。

![主控面板](docs/shot_panel.png)

![悬浮字幕](docs/shot_overlay.png)

## 跑起来

```bat
:: 1. 装依赖（只需一次）
.venv\Scripts\python.exe -m pip install -r requirements.txt

:: 2. 下模型（约 200MB，只需一次；用云端识别可跳过）
.venv\Scripts\python.exe tools\fetch_model.py

:: 3. 自检
run-debug.bat doctor

:: 4. 启动
run.vbs          ← 推荐：双击，全程无黑框
```

三个启动入口的区别：

| 文件 | 界面 | 控制台窗口 | 用途 |
|---|---|---|---|
| `run.vbs` | ✓ | **完全不出现** | 日常使用，双击即开 |
| `run.bat` | ✓ | 一闪而过（约 100ms） | 习惯用 bat 的话 |
| `run-debug.bat` | ✓ | 保留，退出后 `pause` | 排查问题，能看 traceback |

无窗口模式下 `print` 的输出不会消失——`cli._ensure_streams()` 会把
`sys.stdout/stderr` 重定向到 `logs/app.log`（pythonw 下这两个是 `None`，
不兜底的话任何一句 `print` 都会抛 `AttributeError` 直接崩）。

想先验证链路（不需要麦克风、不需要说话）：

```bat
run-debug.bat transcribe samples\speech_zh.mp3 --realtime
```

改完代码想确认"没把别处改坏"，跑一遍全功能回归（约 40 秒）：

```bat
.venv\Scripts\python.exe tools\regress_all.py            :: 全部，含云端
.venv\Scripts\python.exe tools\regress_all.py --quick    :: 跳过联网项
```

28 项覆盖配置读写、供应商构造、引擎生命周期与降级、用量额度、界面按钮/方向/字幕条/
设置页/额度对话框/滚轮、本机与云端两条链路、`doctor` 与 `providers`。
它**不会改写 `config.json`**（界面用例会点下拉，落盘已在测试里掐断）。

## 换密钥 / 换供应商

点主面板右下角「设置」，一页搞定三件事，保存后引擎自动重启（1–2 秒），不用退出程序。

![设置](docs/shot_settings.png)

| 能力 | 可选                         | 需要什么                        |
| -- | -------------------------- | --------------------------- |
| 识别 | 本机 sherpa-onnx / 百度实时 / 关闭 | 百度：AppID + API Key          |
| 翻译 | 大模型（OpenAI 兼容）/ 百度翻译 / 不翻译 | 大模型：base_url + key；百度复用同一账号 |

- 密钥只存在本机 `config.json`，不写日志、不上传；界面默认遮蔽，点「显示密钥」才明文。
- 每个区块都有「测试」按钮，填错了当场能看出来，不用等到开会。
- 百度账号申请：`console.bce.baidu.com` → 语音技术 → 创建应用（个人实名有免费额度）。

## 加供应商 / 多引擎并行

内置多家识别供应商、3 个翻译，全部走注册表，工厂里没有 if/elif。

加一家新供应商只要实现一个函数，然后二选一：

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

**多引擎并行**（`asr.provider = "ensemble"`）：快引擎出草稿、准引擎出定稿，屏幕立刻有字，
落句时用准确结果覆盖。默认成员就是本机模型（草稿）+ 百度实时（定稿），不用配。

```json
"asr": { "provider": "ensemble",
         "members": [{"provider": "sherpa_online", "role": "draft"},
                     {"provider": "baidu",         "role": "final"}] }
```

`run.bat providers` 查看当前注册了哪些。

## 工作模式（主面板第一块）

面板上只有三件事要选，而且**后两件由前一件决定**：

| 层级 | 选什么 | 说明 |
|---|---|---|
| 模式 | 语音识别 / 同声传译 | 识别只出原文；同传再加译文 |
| 引擎 | 火山 / 阿里 / 百度 / Azure / Google / 本机 | 下拉项后面直接标能力，如「百度实时（中/英/粤）」「Google 实时（9 语种）」「Azure 识别+翻译一体（自带译文）」 |
| 语言 | 识别模式：一种语言<br>同传模式：源 → 目标 | **只列当前引擎听得懂的语言**；目标语言只列当前译文来源能译成的 |

能力的唯一事实源是 `src/echobridge/capabilities.py`：每个引擎声明 `langs`（能听哪些）、
`translation`（是否自带译文）、`native`（内部短码 → 该家的 locale / dev_pid）。
界面只负责按它渲染，所以**下拉里选不到的东西就是做不到的东西**，不再靠红字放行。

选完之后这些字段会一起改掉，不用再进设置页对：
`mt.source_lang` / `mt.target_lang` / `azure.language` / `volc.language` / `google.language`
/ `aliyun.language`（外加百度的 `asr.dev_pid`）。

> 以前这些散落在设置页的「语言」和「翻译方向」两处，漏改一处就会
> "识别成中文、VAD 按英文 1050ms 断句"，或者反过来——这是最难自查的一类错。
>
> 更早的问题是「语言下拉固定 4 项、引擎能力表另写一份」：阿里选了日文会拿中文项目去识别，
> 结果一片空白却没有任何报错。现在换引擎时若旧语言不被支持，会自动落回该引擎的默认语言
> 并在「本引擎可听：…」那行说明。

设置页的「语音识别」现在只负责**选哪家引擎 + 填账号**，语言与方向不在这里。

## 界面显示（底部工具栏 / 字幕条）

| 位置 | 控件 | 作用 |
|---|---|---|
| 主界面底部 | 字幕流字号 | 右侧字幕流 11–30px，原文按 88% 跟随 |
| 主界面底部 | 每段 N 行 | 每个字幕块最多几行（1–6），超出的自动接到下一块 |
| 主界面底部 | 字幕条字号 | 悬浮字幕条 14–72px，与字幕流互不影响 |
| 字幕条右上角 | 开始 / 暂停 | 不用切回主界面就能起停同传 |
| 字幕条右键 | 字号 / 透明度 / 点击穿透 / 开始暂停 | 会议中不改主界面也能调 |

两项设置存在 `config.json` 的 `ui.stream_font_px` / `ui.stream_block_lines`，
拖滑块后延时 0.4s 落盘，重开程序仍在。改完立刻重排，不用重启识别器。

> **分块只发生在界面，不碰识别和翻译。** 模型那边仍是一整段（译也只翻一次），
> 界面按字号和可用宽度算出每行放得下多少字，装满 N 行就开下一个块。
>
> 为什么不在识别层按句切（做过，已回退）：云端不按句子给结果——百度连续朗读
> 24 秒只回一条 `FIN_TEXT`，中间结果里连标点都没有；Google 的假设又会被反复补句号。
> 按句切只能靠猜，实测会切出"各。""上。"这种碎块，或者把后半句吞掉。
> 按行切是能算准的，而且**已经封口的块永远不会被改写**（块边界只取决于前缀），
> 所以中间结果不断刷新时，屏幕上半部分不会跟着抖。
>
> 一个例外：英文译文通常比中文长，所以**块数按原文算**，译文跟着往里填；
> 装不下的译文会落在最后一块多出的那一两行，而不会单独开一个"只有译文"的空块。
>
**字幕流会自动跟随新内容**：滚动条的范围一变就贴到底；用户往上翻看历史时不抢视口，
翻回底部后自动恢复跟随。

> 这里有个坑：不能用 `setValue(bar.maximum())` 自己贴底——刚加完控件，布局还没算，
> `maximum()` 还是旧值，设过去等于没设；而下一次判断会认为"用户不在底部"，
> 从此再也不跟随。正确做法是等 `rangeChanged` 信号（Qt 算完范围才发）。

**悬浮字幕条是"一句一块"**（与主面板共用 `textflow.BLOCK_SENTENCES=1`）：
一句话显示在同一块里，只在折行（`wrap_lines`）时换行；这句话说完、下一句开始，才换到下一块。
理由是观众主要看内容，把一句话切到两个块里读起来像断了半截；而一句话里再按行切，
中间结果不断刷新时上半屏会跟着抖。

> 更早的版本这里按"一段一块"（VAD 切出来的一段）分，段里常有两三句，读起来像一坨。
> 改成按句分的代价是必须先把「段」拆成「句」——这就是 `subtitle.RowAssembler` 存在的原因。

设置页的「保留块数」（`ui.history_lines`）决定字幕条上最多留几个**展示块**；
窗口高度不够时先淘汰最旧的一块，不切半个块。
一个 UI 行（`seg_id`）可能摊成多个展示块，所以"留 2 块"不保证是"两条不同的字幕"，
也不等于"两句话"——展示块内部还会折成若干视觉文本行。

**手动拖过高度时**（`ui.overlay_height > 0`），这个高度是**下限而不是上限**：
只剩一个展示块可见、译文又很长时，`_trim_rows()` 没有更旧的块可淘汰，
窗口会临时长高把这一块的末行显示全，内容变短再回到用户定的高度。
**仍受高度预算约束**——窗口很窄、译文又特别长时，需要的高度超过预算，
窗口会停在预算上限，末行照样会被裁（见 W-01）。
`EB_UI_FIT_CLIP=0` 可回到旧行为（硬钉高度、多出来的行直接裁掉）。

## 支持的识别引擎

**全部为流式**（有中间结果、能边讲边出字）。分段的三条——百度短语音、Azure 全文
（Fast Transcription）、MAI 全文——已从工程移除：同传用不上，留着只会让人误选。

| provider | 协议 | 能听 | 凭证 | 备注 |
|---|---|---|---|---|
| `baidu` | 百度 WebSocket 实时 | 中 / 英 / 粤 | AppID + API Key | 中英最快（实测首字 720ms） |
| `azure_translate` | Speech SDK `TranslationRecognizer` | 中英日韩粤法德西俄 | Key + 区域 | 识别+翻译一体，原版同款 |
| `azure_speech` | Speech SDK `SpeechRecognizer` | 中英日韩粤法德西俄 | Key + 区域 | 只识别，译文走 mt 层 |
| `aliyun` | NLS WebSocket（JSON 帧） | 中 / 英 | AccessKeyId + Secret + AppKey | 语种绑项目，中英各一个 AppKey |
| `volc` | 火山 v3 双向流式（二进制帧） | 中 / 英 | API Key 或 AppID+Token | 豆包 2.0；25 语种属另一个端点 |
| `google` | **v2** gRPC StreamingRecognize | 中英日韩粤法德西俄（9） | 服务账号 JSON 或 token | chirp_3 中文准但首条约 4s；国内需代理 |
| `qwen_translate` | Qwen3.8 Realtime（WebSocket） | 中英日韩法德西俄（8） | DashScope Key | 识别+翻译一体；**源语言由服务端自动检测**；整句下发，靠 `reveal_cps` 逐字上屏 |
| `sherpa_online` | 本机 sherpa-onnx | 中 / 英 | 无（模型文件） | 不联网、零费用 |
| `azure_mai` | MAI Streaming WebSocket | 同 azure_speech | 端点 + Key + 部署名 | 预览版，**界面已收起** |
| `ensemble` | 多引擎并行 | 取成员交集 | — | draft 出草稿，final 出定稿（**界面已收起**） |

设置页的下拉只列**开箱能用**的 8 家。`azure_mai` / `ensemble` / `null` 仍可从
config.json 或命令行切，但不摆在界面上——它们要么需要额外部署，要么只是调试开关。

**每家要什么、去哪拿，见 [docs/凭证清单.md](docs/凭证清单.md)。**
**原版怎么给这些引擎分档、哪个适合同传，见 [docs/原版分级分类.md](docs/原版分级分类.md)。**
**一条字幕从开口到上屏的完整链路、可调参数、实测数字，见 [docs/同传链路.md](docs/同传链路.md)。**


## Azure 语音

**原版 iTour 用的是 `TranslationRecognizer`——识别和翻译在服务端一次完成**
（反编译可见 `using Microsoft.CognitiveServices.Speech.Translation` 与
`AddPhraseListGrammar`）。这就是当前默认配置。

| provider | 技术 | 译文来源 | 中间结果 | 要填 |
|---|---|---|---|---|
| **`azure_translate`** | **TranslationRecognizer（原版同款）** | **Azure 同一次调用** | ✅ | **Key + 区域** |
| `azure_speech` | SpeechRecognizer（只识别） | mt 层翻译 | ✅ | Key + 区域 |
| `azure_mai` | MAI Streaming WebSocket | mt 层翻译 | ✅ | 端点 + Key + 部署名 |

**要点：SDK 要的是「区域」（如 `swedencentral`），MAI 要的是「端点」**
（`https://xxx.services.ai.azure.com`）。填错就 401 / 连不上。

**语言方向**：一体模式下，源语言由主面板选（`zh`），目标语言由面板的第二个下拉选。
两者相同时 Azure 不会翻译，代码会直接拦下并提示。只想要中文字幕就用 `azure_speech`。

进阶配置（流式做草稿、另一家做定稿，共用一份 Key）：

```json
"asr": { "provider": "ensemble",
         "members": [{"provider": "azure_speech",  "role": "draft"},
                     {"provider": "azure_translate", "role": "final"}] }
```

Azure 三条路都支持**热词**（`PhraseListGrammar`），填在设置页「热词」一行。
百度做不到这一点——它只能去「语音自训练平台」训模型。

验证：

```bat
run.bat probe-translate                   :: 一体模式，每句同时打印原文和译文
run.bat probe-speech                      :: 只识别，能看到中间结果逐条刷新
```

详见 **[docs/Azure-语音-接入.md](docs/Azure-语音-接入.md)**。

> **长文本朗读为什么会"整句读完才一起出现"（2026-10-30 复测结论）**
>
> 两个独立成因，都已修：
>
> 1. **`accept()` 只回了当前句的 partial。** Azure / Google 会把一段连续讲话切成多个
>    utterance，每定稿一个，`_partial` 就清空；下一次 partial 只有新片段，字幕于是从
>    整段缩成几个字——看起来就是"不断闪现"。现在 `accept()` 返回
>    **已定稿片段 + 当前临时结果**（`*_display_locked()`），文本只增不减。
> 2. **Azure SDK 在收到 final 之后不再发 `recognizing`。** 实测：`azure_translate`
>    首个 final（12.4s）之后 15 秒内 0 条中间结果，只有整段结束才来一条 final。
>    `azure_speech` 同样如此（老代码在 `result()` 里重启，只覆盖了句尾）。
>    现在两个引擎都在 `_on_recognized` 里记一个时间戳，由 `accept()` 里的
>    `_maybe_rearm()` 在 **0.3s 后、没有并发写入时** stop/start 一次：
>    这样 stop 只要 0.2–0.4s（在 SDK 回调里做会卡十几秒），音频留在采集队列不丢。
>
> Google 没有第 2 个问题（gRPC 流一直活着），只需要修第 1 个。
> 实测 36 秒连续朗读：Google 每段 26–34 条 partial、段内最大停顿 0.9s；
> Azure 每段 14–18 条、最大停顿 1.5–2s（后者是英文识别本身的出字节奏）。

## 常用参数





`config.json` 里真正影响手感的只有这几个：

| 参数                       | 默认    | 调大              | 调小                          |
| ------------------------ | ----- | --------------- | --------------------------- |
| `vad.min_silence_ms`     | 650   | 句子更完整，落句更慢      | 更跟手，但容易把一句话切断               |
| `vad.min_speech_ms`      | 180   | 更抗噪，短词会漏        | 更灵敏，咳嗽也会触发                  |
| `vad.max_segment_s`      | 12    | 少切句，单条字幕更长      | 连续讲话时字幕滚动更快                 |
| `mt.provisional_after_s` | 2.0   | 少发临时译文（更稳）      | 长句更早看到译文（可能跳字）              |
| `audio.block_ms`         | 20    | CPU 更省，延迟 +N ms | 更细粒度，开销略增                   |
| `asr.dev_pid`            | 15372 | —               | 百度模型号，由语言自动决定：中文 15372 / 英文 17372 / 粤语 15376 |
| `aliyun.max_sentence_silence` | 0 | 服务端更晚断句，句子更完整，落句更慢 | 更早定稿，但正常停顿时会被切碎 |

> 阿里的 `max_sentence_silence` 填 0 表示跟随语种自动取值（中文 1000ms / 英文 1100ms），
> 与本地 VAD（650 / 1050ms）对齐。写死 2000ms 时收句早于服务端定稿，只能拿到半成品，
> 英文覆盖率从 100% 掉到 93%。

## 目录

```
AGENTS.md                    工程手册（给改代码的人/agent：架构、不变量、引擎脾气）
docs/DEVLOG.md               开发史（每日变动、失败方案、阈值来历）
src/echobridge/capabilities.py  引擎能力表（能听哪些语言 / 是否自带译文 / 字幕策略）——界面唯一事实源
src/echobridge/engine.py     管线编排（断句、提交、翻译调度）
src/echobridge/subtitle.py   句界与装行（唯一事实源）
src/echobridge/audio/        采集、设备、VAD
src/echobridge/asr/          识别适配器 + 建连治理（link.py）
src/echobridge/mt/           翻译（LLM / 百度 / 腾讯混元 / 直通）
src/echobridge/ui/           面板、悬浮字幕、设置、分块
logs/latency_*.csv           每句话的延迟实测
docs/工程方案.md              设计决策、法务边界、路线图
```

## 悬浮窗操作（右键菜单）

字号（译文 / 原文分开调）、透明度、点击穿透、**开始 / 暂停同传**、清空、隐藏。
拖动窗口任意位置可移动；八个方向都能拉边框改大小。

## 当前状态（2026-10-28 实测）

| 项 | 状态 |
|---|---|
| 百度 token | ✅ 已通 |
| 百度实时识别（流式） | ✅ 已通（中英粤） |
| 百度翻译 | ⏳ 需在 fanyi-api.baidu.com 单独注册（与语音账号不通用） |
| Azure 语音 / 翻译识别 | ✅ 已通（eastasia，英文 100%） |
| 阿里 NLS 实时 | ✅ 已通（需 RAM 授权 AliyunNLSFullAccess） |
| 火山流式 2.0 | ✅ 已通（资源 `volc.seedasr.sauc.duration`） |
| 本机环回采集 | ⏳ 本机当前无音频端点，待接耳机后验证 |

一条命令看全部状态：`run.bat probe-baidu`

### 纯识别延迟（只跑 ASR，不接翻译）

`tools/bench_asr_only.py`，10.85s 英文 / 12.17s 中文单段音频，实时节奏灌入，3 轮取稳态。
首字＝开口到屏幕出字；落句＝停止说话到定稿（末尾补 1.5s 静音，给服务端断句）。

| 引擎 | 首字 英 | 落句 英 | 首字 中 | 落句 中 | 覆盖率 英 |
|---|---|---|---|---|---|
| 本地 sherpa-onnx | **0.59s** | **0.24s** | **0.53s** | **0.13s** | 100% |
| Azure 语音（SDK 流式） | 1.01s | 1.18s | 0.89s | 1.34s | 100% |
| Azure 翻译识别 | 1.19s | 1.27s | — | — | 100% |
| 阿里 NLS 实时 | 1.33s | 1.46s | 0.55s | 1.25s | 100% |
| 火山流式 2.0 | 1.44s | 1.94s | 1.00s | 1.93s | 100% |

结论：本地模型出字最快但中文会叠字、无标点；英文场景 Azure 语音综合最优
（首字 1.0s、落句 1.2s、准确率满分）。

## 已知限制

- 仅 Windows（WASAPI 环回是核心能力）。
- 本机离线模型的中文准确率不够（会出现叠字），已接入云端识别作为替代，见 `docs/工程方案.md` §8.3。
- 百度识别链路已写完，但尚未用真实账号跑过——第一次用请先点「测试账号」。
- 机器上只有 HDMI 显示器音频时，息屏会导致音频端点消失，需先接耳机或唤醒显示器。
- 不提供语音播报，也不做虚拟麦克风驱动（不重签任何第三方驱动）。
