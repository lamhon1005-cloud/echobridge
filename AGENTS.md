# AGENTS.md — EchoBridge 工程手册

> 给接手这份代码的 agent。**读完这一份就能开工**，不必通读 `docs/` 里 20 份改动记录。
> 历史决策、失败方案、每日变动见 [`docs/DEVLOG.md`](docs/DEVLOG.md)（按需查，不要一次读完）。
>
> 基线：2026-11-05 · git `4ba0ee9`（阶段 4 未提交）· 609 passed / 2 xfailed · src 18.5k + tests 9.3k 行

---

## 1. 这是什么

Windows 桌面实时同传。采系统声音（WASAPI 环回）或麦克风 → 流式识别 → 翻译 → 主面板字幕流 + 悬浮字幕条。
自用工具：无账号、无计费、不联网协作。唯一平台是 Windows。

**核心设计取舍**：延迟由「chunk 大小 + 断句阈值」决定，不由算力决定（RTF 0.05–0.06，余量 16 倍）。
所以本工程 90% 的复杂度在**断句**，不在识别。

---

## 2. 跑起来 / 验证

日常修改直接在 `echobridge` 项目文件中完成并验证。仅在用户明确要求生成便携版或安装包时执行打包。程序版本号维护在 `src/echobridge/__init__.py` 的 `__version__` 中。

```bash
# 全部命令都在 echobridge/ 下执行。venv 未安装为包，必须带 PYTHONPATH=src
PYTHONPATH=src .venv/Scripts/python.exe -m pytest tests -q        # 单元测试，609 passed / 2 xfailed / ~28s
PYTHONPATH=src .venv/Scripts/python.exe tools/regress_all.py --quick   # 界面回归，约 40s
```

| 命令 | 用途 |
|---|---|
| `run.vbs` | 启动界面（无黑框，日常用） |
| `run-debug.bat doctor` | 环境自检，出问题先跑这个 |
| `run-debug.bat transcribe <wav> --realtime` | 不起界面，跑完整管线看字幕流 |
| `run-debug.bat probe-engine <provider> <wav>` | 单引擎验收，最常用于改完某家之后 |
| `tools/run_provider.py <provider> "<wav>" [--no-mt] [--lang=zh] [--mt=baidu]` | 同上，更细的参数控制 |
| `PYTHONPATH=src .venv/Scripts/python.exe tools/compare_views.py` | 各引擎字幕形态对比 |

**测中英方向必须显式给 `--lang=zh`**：断句阈值（中文 650、百度 500；英文 1050）和面板 interp 都由它推。
**回归脚本必须跑在临时配置上**：它会点界面下拉，旧版把 `config.json` 写成测试末态（`mode=asr`、`ko→ko`）。

测试音频在 `test video/`（不进 git）：`eng-ch test.wav`（英中）、`zh-jiebian test.wav`（中文辩论 556s）。
`tools/ffmpeg.exe` 是本地工具（不进 git），用于转码。

### 发布与客户端自更新

版本事实源只有 `src/echobridge/__init__.py` 的 `__version__`；安装包文件名与 tag 都从它派生。
客户端查公开仓库 `lamhon1005-cloud/echobridge` 的 `releases/latest`（`src/echobridge/update.py`），
因此**仓库必须保持公开**，且 Release 资产名必须以 `-Setup.exe` 结尾。

```bash
GITHUB_TOKEN=... PYTHONPATH=src .venv/Scripts/python.exe tools/release_github.py --build
```

一条命令完成：升版本 → 构建 → 打 tag → 推 main → 建 Release → 上传安装包。完整步骤与回滚见
[`docs/发布与自动更新.md`](docs/发布与自动更新.md)。

---

## 3. 架构：三条工作线程 + 八事件

```
[采集线程]  soundcard/WASAPI loopback → Frame(seq, t, pcm) → queue
     ↓
[管线线程]  Engine._loop
              ├─ VAD 切段（能量自适应：本底 +9dB，180ms 起，650/1050ms 止，预录 300ms）
              ├─ asr.accept(pcm)  → 本段到目前为止的完整文本
              ├─ RowAssembler    → 文本装行（句界判定、去前缀、去重复）
              ├─ final 落句      → 翻译队列
              └─ _emit(Event)    → GUI 线程
     ↓
[翻译线程]  _mtq（12 格）→ mt.translate → 译文事件
     ↓
[GUI 线程]  panel / overlay，只消费 events.py 的契约，不碰引擎内部
```

事件契约（`events.py`）只有 8 种：
`partial` / `final` / `draft_translation` / `translation` / `sealed` / `status` / `error` / `metric`

`sealed` = 这一行不再接受任何改写（静默 1.5s 后由 `_sweep_awaiting` 发一次）。

### 文件职责

| 文件 | 管什么 | 改动频率 |
|---|---|---|
| `capabilities.py` | **唯一事实源**：引擎能听哪些语言、是否自带译文、每家字幕策略 `SubtitlePolicy` | 加引擎时才动 |
| `engine.py` (1905) | 管线编排：断句、落句、装行、翻译调度、收尾 | 最常改，也最容易改坏 |
| `subtitle.py` (840) | **句界唯一事实源**：`SENT_END`、`punct_end_index`、`strip_head`、`extends`、`sentence_state`、`RowAssembler` | 改文本判据只改这里 |
| `asr/*.py` | 9 个识别适配器，每个只负责协议与"本段全文" | 按引擎隔离 |
| `asr/link.py` | 建连治理：`warmup()` 后台建连、`PendingAudio` 有界缓存、`owner_of()` 按音频偏移归属 | 很少动 |
| `asr/punct_rule.py` | `RulePunctuatedAsr`：给无标点引擎补句号/大写（partial **绝不补**） | 很少动 |
| `mt/*.py` | 翻译：`llama`（本地 HY-MT3，默认）/ `llm`（OpenAI 兼容）/ `baidu` / `tencent`（混元）/ `passthrough` | 少动 |
| `llama_runtime.py` | 本地 `llama-server` 进程池：按 `ServerSpec` 复用、单槽位（`--parallel 1`）、闲置回收 | 少动 |
| `update.py` | 客户端自更新：查 `releases/latest`、版本比较、下载校验、静默安装（不碰 Qt） | 少动 |
| `audio/` | 采集、设备、VAD、`Frame` | 少动 |
| `ui/textflow.py` | 字幕分块：一句一块、`align_blocks` 译文对齐 | 中 |
| `ui/panel.py` / `overlay.py` | 主面板 / 悬浮条；`_queue_reflow` 攒批重排 | 中 |

---

## 4. 一条字幕的旅程

改任何一步之前，先在这里定位它属于哪一层：

1. **采集**：`audio/capture.py` 出 `Frame`，带采集时刻（不是处理时刻，否则延迟算不准）。
2. **切段**：`audio/vad.py` 判开口/句尾。阈值按语种分流：`_resolve_silence()`，中文 500–650、英文 1050。
3. **取文本**：`asr.accept(pcm)` 返回**本段到目前为止的完整文本**（已定稿片段 + 当前 partial）。
   这是硬契约，所有适配器都遵守。
4. **装行**：`subtitle.RowAssembler._ensure()` 决定这段文本是「续写同一行 / 追加 / 新起一行」。
   判据顺序固定：同段 → 续写 → 硬收口必换行 → 小写并回 → 未收口追加 → 新行。
5. **落句**：`_finalize_async`（云端）/ `_finalize_sync`；真 final 迟到时 `bind_final_sink()` 改写。
6. **交翻译**：`_enqueue_mt` 进 `_mtq`；定稿必进队（先挤草稿，再丢最旧），草稿覆盖式（同段只留最新）。
7. **上屏**：`subtitle.caption_unit_sentences(cfg)` → **英文本两句一块、中文一句一块**；
   译文按句数分配（2 句块 ↔ 2 句译文），凑不齐才按顺序/比例分配。

---

## 5. 不变量（每条都是踩过的坑，违反必出 bug）

### A. 管线

1. **`accept()` 的返回值 = 本段到目前的全文本**，不是增量。用 `asr/base.join_text()` 拼，不要自己 `+`。
   自己拼字符串会在句号后粘连（`record.It`），界面就切不出句。
2. **不在识别层按句/按秒切段**。云端不给句中定稿（百度 24s 只回一条 `FIN_TEXT`），
   Google 的假设会改写。切段只在 VAD 层做。
3. **建连不许在 `accept()` 里**。用 `link.warmup()` 后台建，未就绪的音频进 `PendingAudio`（现在是 3s 有界）。
   1s 的旧值会让火山/阿里开头的字被丢（建连要 1–2s）。
4. **`stop` 必须排空**：停生产者 → 排空队列 → `_flush_on_stop()` → 退线程。否则最后一句永远没有 final。
5. **静音期要保活**：`_keepalive()` 每 15s 送 0.5s 静音。不发，Google 30s 断流（409）、百度 -3101，
   表现为「说话时没字、停止后全冒出来」。
6. **落句非阻塞**：`take_final()` 立即返回 + `bind_final_sink()` 接受迟到改写。
   同步等云端会把管线卡住（百度 0.5s、阿里 0.8s、火山 1.3s）。
7. **回放测试必须用合成时钟**（按 `block_ms` 推进）。真实 sleep 会让 12s 文件几毫秒灌完，VAD 时序全错。

### B. 文本拼接（`subtitle.py`）

8. **拼接只有一份 `merge_overlap()`**。判据是 `tail in head` 才算重复，`head in tail` 不算。
9. **`strip_head` 必须忽略标点/空白比较**（`_skeleton`）。云端在停顿处插句号、下一包又吃掉，
   字面 `startswith` 永远匹配不上 → 整段被当新内容重发（症状：同一句七行、每行带全文）。
10. **句末白名单**只认 `。！？!?…` 和不受缩写干扰的英文句点（`_dot_is_sentence`）。
    `、：；,` **一律不算**——iTour 用 `IsPunctuation` 判断，所以它会把一句话切碎，这是我们要避开的反例。
11. **假句号是断句头号杀手**。云端在 VAD 停顿处补标点，两条判据必须同时在场：
    ① `open_tail()` 尾词黑名单（`the/a/an/of/to/and/is/have/that…`；**不含** `here/there/more/only`）；
    ② `starts_new_sentence()` 英文新段小写开头一律并回，并用 `trim_fake_end()` 吃掉假句号。
12. **一行 = 连续句子流，一块 = 一句**。换行只在 `STRONG` 发生。长度/时长只是内存兜底
    （`max_chars=800 / max_s=120`；旧值 120 字 / 18 秒等于每 7 秒劈一句）。
13. **`Row.tail_from` 不能省**。一行由多段拼成时，同段的 final 只能替换 `full[:tail_from]` 之后那截。
    不要整行覆盖，会吞掉前几段。
14. **中文 `cjk=True` 时不查 `open_tail`**：`…的。` 是完整句。查了会把两句并成一行 → 译文整行翻 →
    `align_blocks` 句数不等 → 整排错位。
15. **落句交付云端全文，不 `cut_at_sentence`**。切掉半句会让字幕「缩回去再长出来」。
16. **不要往识别流里补静音**（试过，已回退）。每段前补 0.3–0.7s 能让百度吐带逗号的重写版，
    但它 FIN 之后 0.6s 音频被当上一句尾巴丢掉 → 段首「第一是」「第二是」凭空消失。
    **改阈值，别动音频流。**

### C. 翻译与版本

17. 每次改写 `rev` 单调递增；`final` / `translation` 都带 `rev` + `seq`；译文带 `src_rev`，
    `src_rev < mt_rev` 的丢弃。
18. **片段续写要重翻**：`_on_asr_final` 里原文版本变了就补一条定稿翻译，否则「原文一直长、译文不动」。
19. **定稿是终态**：panel 和 overlay 都要挡「迟到草稿把定稿改回灰字」。
20. `_mtq` 12 格，元素是 6 元组 `(row_id, text, draft, t_enq, rev, seg_id)`。定稿必进队、草稿覆盖式，
    `_prune_obsolete_mt` 清理被新版本取代的旧任务。

### D. 界面

21. **一块几句只看 `caption_unit_sentences(cfg)`**（`subtitle.py` 唯一事实源）：
    **英文 2 句、中文 1 句**。`textflow.BLOCK_SENTENCES`（=1）只是乘数，
    主面板、字幕条、`live_caption_units`、本地 MT 的 `local_caption_groups` 全部派生。
    `_sentences()` 也吃 `open_tail` 过滤假句末，**但中文 `…的。` 必须切**（只有句末是英文句点才查 `open_tail`）。
    **正在说的那句并进当前组**：它收口时组不变（屏幕上不跳），下下句才另起一块。
    **译文只落在它覆盖到的块上**（`align_blocks(covered=...)`）：行还在长时多出来的块留空；
    草稿比原文短就按块内句数往前发，**只有终稿**（模型合句）才按比例摊开。
    原文被识别器改了个把字（"Kapetsky"→"Kepetsky"）时，悬浮条仍按当前正文重新分块摊开
    （`cover_ok=False` 时跳过逐块前缀核对）——整行 `…` 是 bug，不是保护。
22. **`_split_sentence_blocks` 里完整句是原子单位**，多高都不拆。只有无标点长串按行拆，
    另有「超过 cap*4 行按行拆」（Azure/百度会把 510 字符报成一句）。
23. **`fit_height` 必须用 `heightForWidth` 钉死**（`SegmentItem` 与 `SubtitleRow` 都要）。`sizeHint()` 会低估，末行被裁。
24. **字幕流只在贴底时自动跟随**：接 `scrollBar().rangeChanged`。
    不能用 `setValue(maximum())`——刚加完控件布局还没算，`maximum()` 是旧值，设过去等于没设，
    下一次判断会认为「用户不在底部」，从此再也不跟随。
25. **partial 走 50ms 攒批重排**，final / 译文 / sealed 即时。
26. **字幕条字号优先**。窗口几何给出段数上限（`overlay.auto_rows`，1–6 段），
    实际按设定字号量高，从最新段向前排。单段超高时显示最新行，保留完整字幕供重排。
    段数变了要同步 `ROWS_KEEP`（至少留 6 段），否则拉高窗口变不出旧句子。
27. **字幕条右上角五个按钮自己摆位**（`_place_btns`，不走布局管理器），
    窄窗口按 `_btn_level` 收起其他按钮文字，保留语向；`_top_floor()` 取整排按钮下沿，
    否则加按钮就会把第一行字压到按钮底下。控制类按钮（模式/语向/设置）都要
    走面板的 `toggle_mode()` / `swap_languages()`，两边状态必须一致。
28. **`AppConfig.save()` 有护栏**：覆盖前留 `config.json.bak`；旧档有凭证而新档一个都不剩时
    拒绝写入。写配置别绕开它（`Overlay` 用 `_save_cfg()` 包了异常）。

---

## 6. 引擎脾气表

改某一家之前必看这一行。**每家一套 `SubtitlePolicy`，改一个不影响别人**——这是硬要求，
共用实例就等于「改一处、两家一起变」，之前火山和阿里就是这么绑在一起的。

| provider | 断句来源 | 标点 | 关键坑 |
|---|---|---|---|
| `volc` 火山 | 云端 `definite` 分句优先，标点兜底 | 有 | `result_type=single` 段尾一律补标点，**假句号最多**；`end_window_size` 800 必须 **< 本地 900**，否则我们先切它后判停，定稿落到下一段 |
| `aliyun` 阿里 | 云端 `SentenceEnd` | 有 | 给的是**本段累积全文**，行会一路长到底；`max_sentence_silence=0` 表示跟随语种（写死 2000 会让英文覆盖率掉到 93%） |
| `baidu` 百度 | **本地 VAD**（云端连续讲话时一条 FIN 都不回） | 无 | 全小写无标点，6s 硬切就是句界；中文必须 500ms（280 会切在词中）；交付水位按**文本** `strip_head` 剥，按字符下标会切在词中 |
| `azure_translate` / `azure_speech` | **本地 VAD** + final 补标点 | 无 | SDK 的 `recognizing`/`recognized` 都不带标点；`RequestPunctuationBoundary` **实测无效**；服务端断句极慢（32s 首条 final 在 20.1s）；`azure_translate` 的 `recognized.translations` 常为空，要按 key 找 |
| `google` | 本地停顿与有界长句窗口 | 云端标点会修订 | 每段独立流式识别，同包连续结果依序拼接，迟到定稿回原段。普通话 Short 出现缺口时可触发同模型慢速复核，额外音频计入用量。Google + 混元中英互译按可见句块发草稿。 |
| `qwen_translate` | **服务端**（`server_vad` 500ms） | 服务端 | 源语言自动检测，左栏只影响 VAD 节奏；`session.update` **必须显式传 voice**（默认 Chelsie 不支持）；整句下发要 `reveal_cps=40` 缓释；段号对不上要 `_effective_seg` 回退 |
| `qwen_cloud_asr` | **服务端 `sentence_end`**（800ms） | 服务端 | 走 `uses_server_turns`：一句 = 一个回合 = 一段一行，**不碰 `RowAssembler`**。`begin_time` 比本地段标记早 480–1610ms，**绝不能拿它判归属**（第 2 段起 partial 全丢）。`punct_end=False`：按真句末切会有 15.9% 的字被服务端随后改写，切了就是永久错字。中文 `min_silence_ms_cjk=900` 必须晚于服务端 800ms |
| `azure_mai_sdk` | SDK `recognized` | 云端标点会修订 | 中间结果可以改写，以 SDK 定稿确认句段 |
| `ensemble` / `null` | — | — | `ui=False`，只在 config/命令行可切 |

翻译层：`llamacpp`（本地 HY-MT3，**出厂默认**）/ `passthrough`（不翻）/ `llm`（OpenAI 兼容）/ `baidu` /
`tencent_mt`（默认 `hy-mt3-pro`，端点只有 `tokenhub.tencentmaas.com/v1`）。
本地这条的 `context_turns` 在 `local_mt` 分节（默认 0），和云端 `mt.context_turns`（2）不是一回事。

**自带译文的引擎（`translation="builtin"`）绕过翻译层**，面板的翻译下拉置灰。
`qwen_translate` / `azure_translate` 属此类。

### 阶段 5 实测（2026-11-05，按轮次见 `docs/quality/STAGE5_SCORECARD.md`）

样本：中文 `zh-fin-120s.wav` 真实会议；英文 `stage5_tts/en.wav` 12 句固定 TTS
（真实 `en-fin-110s` 只有 1–5 行，行级指标不够）。VAD 基准 650/1050ms。

| provider | 中文 CER | 英文 WER | zh→en L1 / L4 / R1 / 行每分 | en→zh L1 / L4 / R1 / 行每分 | 一句话 |
|---|---:|---:|---|---|---|
| `volc` | **1.87%** | **12.37%** | 621 / 2655 / 9.2% / 8.0 | 610 / 2330 / 8.9% / 10.7 | 两个方向 L1/L4 中位数在门槛内；P95/冷启动待验证 |
| `aliyun` | 13.13% | 14.52% | 600 / 3766 / 24.0% / 13.0 | 461 / 1715 / 13.9% / 13.1 | 中文弱；en 连续讲话并成一行；作业量 1.6× |
| `baidu` | 9.06% | 18.28% | 560 / 2410 / 32.8% / 10.5 | 321 / 2647 / 27.3% / 7.8 | 终译最快，改写最多 |
| `google` | 8.75% | 38.17%（`long`）/ 30.11%（`chirp_3`） | 90 / 3400 / 16.2% / 9.0 | 320 / 1912 / 38.8% / 6.6 | 首字最快；MT 一抖 L4 P95 到 34s |
| `azure_translate` | 21.25% | 30.11% | 1841 / 1956 / 5.9% / **29.5** | 823 / 1042 / 12.3% / 16.1 | 译文最稳最快，但切得太碎 |
| `qwen_translate` | 15.00% | 54.84% | 985(n=1) / 1025 / 1.8% / 1.0 | 3680 / 3700 / 2.9% / 6.6 | 行数/首字不过关，仅诊断 |

**翻译层**（`p4-eval-v1.0` 120 句，60/方向）：

| provider | en→zh P50/P95 | zh→en P50/P95 | 强制术语 | 数值保留 | 坑 |
|---|---|---|---|---|---|
| `baidu` | 536 / 3130ms | 493 / 1719ms | 68.1% / 69.4% | 94.0% / 100% | 偶发 SSL/ReadTimeout（本轮 1/60） |
| `tencent_mt` | 970 / 1124ms | 957 / 1107ms | **85.1%** / 71.4% | **98.0%** / 85.1% | **RPM 60**；本轮 zh→en 5/60 次 429 |

**`volc` + `baidu` 不是已批准的默认**：主矩阵单轮中文 L4 P95 **13.28s（n=11）**、
英文 **4.97s（n=18）**，都没到 n≥20；固定计划复测（2 轮/方向，逐行 n=20/39）
把 L4 P95 补到 **4.25/5.14s（过）**，但 L1 **980.1/880.6ms**、
实发字符成本 **11.04/12.02 元/h**，L1/成本两项不过，**D5-01 复测后不批准**。
**英→中同一 TTS 上阿里+百度的 L1/L4 中位数是 461/1715ms，比火山+百度的 610/2330ms 更低**；
火山+百度的优势在行节奏/改写率，不是所有指标第一。`tencent_mt` 只作 en→zh 高精登记项：
术语/数值更好，但 **RPM 60** 未限流，且 `interval_s=1.0` 只约束草稿、定稿仍发，不能保证合规。
`azure_translate` 只适合「单连接、译文优先」，18 元/小时且中文切得碎；
`google` 的 `long` 比 `chirp_3` 快但专名更差。

---

## 7. 现象 → 根因速查

| 你看到的 | 真正的原因 | 去看 |
|---|---|---|
| 说话时没字，停止后一次性全冒出来 | 静音期没保活，云端断流；或 `accept()` 只回当前 partial | `_keepalive` / `*_display_locked` |
| 同一句出现多行、每行带全文 | `strip_head` 字面匹配失败（云端插了标点） | `subtitle._skeleton` |
| 每块少最后一个词，词跑到下一块开头 | 硬切没等识别器追上 | `_ready_to_cut` / `cut_grace_ms` |
| 一句话占满整屏、四刀并成一块 | 硬切没封行 | `cut_is_boundary` |
| 中文断在词中（「讨论三。」/「事第一是」） | 用了英文阈值 280 | `min_silence_ms_cjk=500` |
| 原文一直长、译文不动 | 片段续写没重翻 | `_on_asr_final` 的版本比较 |
| 译文错一格 / 整排错位 | 句数不等还硬走句对齐 | `textflow.align_blocks`（严格相等才对） |
| 定稿后又变回灰字 | 迟到草稿覆盖终态 | panel/overlay 的 `src_rev` 守卫 |
| 字幕块高度不够、末行被裁 | 用了 `sizeHint()` | `fit_height` 必须 `heightForWidth` |
| 滚动条不再跟随 | 用 `setValue(maximum())` 贴底 | 改接 `rangeChanged` |
| 开头 1–2 秒的字丢了 | `PendingAudio` 太小，建连期间的最旧音频被丢 | `asr/link.py`（火山已调 3s） |

---

## 8. 改码流程

1. **先看 git**：`git log --oneline`、`git diff`。基线之外的改动都是未提交的。
2. **改之前先定位层**：是协议（`asr/`）、策略（`capabilities.SubtitlePolicy`）、文本判据（`subtitle.py`）、
   还是界面（`ui/`）。**只改该层**，不要为了一个引擎的症状去动公共判据。
3. **一次只改一个引擎**。给新行为加字段（默认值 = 现状），而不是改默认值——这样其它引擎一个字都不变。
4. **跑测试**：`pytest tests -q`。改界面再加 `regress_all.py --quick`。
5. **实跑**：`tools/run_provider.py <provider> "test video/zh-jiebian test.wav" --lang=zh`。
6. **写记录**：在 `docs/DEVLOG.md` 顶部加一条（日期 / 现象 / 根因 / 改法 / 结论）。
   如果方案被回退，**必须记下来**——这一条比成功的记录更值钱。
7. **提交**：`git commit`。commit message 说清「改了什么层、为什么」。

### 三个"必须先想清楚"的问题

- 这个判据是**引擎特性**还是**通用规律**？前者进 `SubtitlePolicy`，后者进 `subtitle.py`。
- 这个改动会不会让**另一个引擎**的字幕变形？会，就加字段隔离。
- 这个阈值调了，是**修症状**还是**修根因**？调阈值只能改节奏，改不了「云端没给标点」这个事实。

---

## 9. 未完成 / 已知限制

| 项 | 状态 |
|---|---|
| Qwen 译文块整体错一位 | 服务端会拆句（1 句英文 → 2 句中文），本地无信号。**正解：Qwen 只识别、翻译走本地层** |
| 百度词中切 | 没有标点模型，只能靠 6s 硬切。出路是随包带 `online-punct-en`（~80MB onnx），接口已留 |
| 阿里/Qwen 一行到底 | `SentenceEnd` 给累积全文，`extends` 一路续写。**`qwen_cloud_asr` 已改回合制，不再如此** |
| 阿里 `PendingAudio` 仍 1s | 和火山同样的问题，未调（`qwen_cloud_asr` 是 3s） |
| 千问 3.1 一行 8–27 秒 | 服务端 `sentence_end` 粒度就这粗。要更细只能等服务端给句级 `sentence_end`：按真句末自行切会有 15.9% 的字被服务端随后改写（实测），切了就是永久错字 |
| 千问 3.1 中间结果「粘连」 | `Kapetskycardiologist` → 约 1 秒后整句重解码纠正。模型行为，适配器只如实交出纠正后的版本 |
| 自带译文引擎的「重译开关」 | 未实现 |
| 火山冷启动偶发丢首句 | 阶段 5 **ASR-only** 英文 TTS 首轮：前 10s 无 partial/final，首条 final 在 13.6s；复测 WER 12.37%。端到端故障轮另有丢 895 帧记录。未定位是建连、`PendingAudio` 还是服务端首包，**不当成稳定结论** |
| 腾讯 MT RPM 60 | 阶段 5 观测：zh→en 5/60 次 429。是否需要限流、如何同时约束草稿与定稿，留待 P4-07 + V1；不能靠 `interval_s` 或减少草稿保证合规 |
| MT 队列满（P4-07-A） | 定稿被挤掉/未入队会发 `error(scope=mt, reason=queue_full_*, row, rev)`；草稿丢弃不记。满队仍会丢定稿（B/C 未做） |
| 停机排空（P4-07-A） | start/stop 用 `_state_lock` 认领，停止固定本场 `_StopCtx`（run/asr/mt/cap/线程）；超时只发 `status=draining`（带 run），`asr.close()`/排空完成前 `draining=True`、`start()` 拒绝重开；ASR 回调入口先判 run+`_accept_finals`；采集帧 `_frame_lock` 内验场+入队，收尾先关闸再排帧后 flush；降级安装用 `_state_lock` 复核场次、实例只关一次；宿主统一走 `echobridge.drain.stop_and_wait`（stop 后台执行 + 绝对 deadline，`stop(run=…)` 绑场次）；`wait_drained` 按本场 `_stop_completed_at <= deadline` 判；GUI 关窗三态 idle/draining/authorized；C 已验收通过（PASS） |
| 百度翻译 SSL 抖动 | 阶段 5 多次 `UNEXPECTED_EOF_WHILE_READING` / `ReadTimeout`；同一网络下腾讯端点未出现同类错误。不是代码 bug，但会影响 L4 尾长 |
| 翻译字符账跨进程丢失 | `UsageTracker.load()` 只读 `days/total/quota`，不读 `chars`；新进程保存时会把上一次的字符数覆盖。只影响成本展示，不影响翻译 |
| 双路混音 / TTS / AEC | **明确不做**。无播报 → 无回声源，AEC 是无对象优化 |
| 适配器 `take_sentences()` 重构 | 未开始。当前走引擎层 `RowAssembler` |
| 热词表 / 全局快捷键 | 未做 |
| 粤语、日韩断句 | 只有逻辑归组（归中文组），未实测 |
| iTour 同条件对标 | 本机有 `D:\iTourTranslator\iTourTranslator.exe`，但本轮没做同源录屏；**不写对方数字**，方案见阶段 1 §7 |

---

## 10. 文档地图

| 要什么 | 去哪 |
|---|---|
| **每日改动、失败方案、阈值来历** | `docs/DEVLOG.md` ← 排查历史问题时先看这个 |
| **阶段 5 引擎横向对比、推荐组合、成本** | `docs/quality/STAGE5_SCORECARD.md` |
| **阶段 5 推荐决策表与回滚** | `docs/quality/STAGE5_DECISION_TABLE.md` |
| 一条字幕的完整链路规格、五个延迟指标 | `docs/同传链路.md` |
| 引擎凭证怎么申请 | `docs/凭证清单.md` |
| 原版 iTour 怎么分级、为什么选这些引擎 | `docs/原版分级分类.md` |
| Azure 三条路怎么选 | `docs/Azure-语音-接入.md` / `Azure-MAI-接入.md` |
| 要不要做 AEC | `docs/AEC评估_是否纳入_20261031.md` |
| 某一天的原始改动记录（DEVLOG 的出处） | `docs/changes/改动记录_*.md` |
| 事故复盘（字幕译文流回退、为何不实时） | `docs/reviews/复盘_*.md` |
| 用户侧使用说明、参数含义 | `README.md` |
| 逆向依据（iTour 协议、字幕事件号） | `../research/`（工程不依赖） |

> `docs/changes/` 里 `改动记录_*.md` 是历史原始记录，已被 DEVLOG 归纳。**不要通读**，
> 只在 DEVLOG 指向某一天时去翻原始上下文。
