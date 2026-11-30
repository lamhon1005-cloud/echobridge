# Rumble-2-Flash 接入 EchoBridge：识别效果实测（2026-11-27）

**一句话结论**：接线是通的（启动 → 落句 → 本地翻译 → 停机全过），准确率够用（中文 CER 3.15%、
英文 WER 2.84%），**但出字延迟 3.9–4.1 s 超标，且根因不是模型慢，是段长被 12 秒硬上限撑满**。
已按语种拆开（见第四节）：英文收到 7.5 秒，延迟 4.10 → **2.37 s**（WER +0.29 pp）；
中文保持不变（4.07 s），因为 7.5 秒会把词劈开、还带假句号。

## 一、被测对象

| 项 | 值 |
|---|---|
| 模型 | Reson8 Rumble-2-Flash（0.5B，Qwen3-ASR 蒸馏），fp32 CPU，权重 1.0 GB |
| 目录 | `F:\ollama model\rumble-2-flash`（自带 venv + `asr_core.py`） |
| 接入点 | `src/echobridge/asr/local.py`（每段写临时 wav → `asr_core.transcribe`）+ `local_worker.py` |
| 注册 | `providers.py` 注册 `rumble2_flash`；`capabilities.ASR_CAPS` 里 `streaming=False` |
| 机器 | i3-12100（4C/8T，无独显），torch 4 线程 |
| 素材 | `samples/zh_60s.wav`（59.6 s，222 字参考）、`test video/quality_samples/eng_医学.wav`（304.3 s，703 词参考） |
| 断句 | 全局配置：中文 800 ms / 英文 1050 ms（引擎为英文覆盖成 `rumble_english_silence_ms=700`），`max_segment_s=12.0` |

方法：`tools/run_provider.py` 按实时节奏喂音频，取 `final` 事件的 `dur_s` / `finalize_ms`，
文本按行去重后与参考文本做字级/词级编辑距离。全部为 `--no-mt`（纯识别）跑法。

## 二、结果

### 1. 中文 60 s（同一段 VAD，与火山同素材对照）

| 引擎 | 段落 | 段长 | 出字延迟（段尾→字幕） | CER |
|---|---|---|---|---|
| Rumble-2-Flash | 6 | 6.88–10.42 s | 均值 **3.91 s**（2.83–4.87） | **3.15%**（7 错） |
| 火山引擎 · 豆包实时 | 11 行 | — | 均值 **0.90 s**（0.88–0.92） | **1.35%**（3 错） |

Rumble 的 7 处错：`跟进中→根茎中`（2 字）、`销号→消耗`（2 字）、`危大→微大`、`遏制→克制`、`三→3`（digits 正常转换）。
除 `三→3` 外全是同音术语，和模型厂商标注的短板一致。火山同素材只错 `销号→消耗`、`危大→微大`。

### 2. 英文 304 s：段上限 12 s vs 7.5 s（同一音频、同一 VAD，只改上限）

| 段上限 | 段数 | 平均段长 | 顶到上限的段 | RTF | 延迟 mean / p90 / max | WER |
|---|---|---|---|---|---|---|
| 12.0 s（现配置） | 26 | 11.69 s | **25/26** | 0.351 | 4.10 / 6.21 / 8.52 s | **2.84%**（20 错） |
| 7.5 s | 41 | 7.41 s | **40/41** | 0.306 | **2.27 / 2.65 / 3.57 s** | 3.13%（22 错） |

延迟几乎与段长线性：段砍 37%，延迟砍 45%，WER 只多 0.29 pp（多出的错是 `supply→?`、`breath`、`see changes`
这类边界处的漏/多词）。

### 3. 全离线同传（Rumble + Ollama `hy-mt3:1.8b`，zh→en）

- 6 行原文全部拿到译文，无丢译、无积压，`drain_ok`。
- 落句 → 译文首字 0.75–2.37 s（均值 1.83 s），译文按字增量推送（190 条 `译·临时`），观感正常。
- **端到端「说完 → 译文首字」约 5.5–7.2 s**（ASR 3.9 + 翻译 1.8）。

## 三、发现

**F1 段长是延迟的唯一杠杆。** 12 s 段在 4 核 CPU 上要 3.7–7.1 s 解码；7.5 s 段只要 1.4–3.6 s。
模型本身不慢（RTF 0.31–0.46），是"等一段说完再整段解码"的结构决定的。

**F2 英文素材根本没有可用的静音停点。** `eng_医学.wav` 的句间停顿能量约 −55 dB，
正好压在 VAD 的 `floor_db=-55` 上：整段 96.5% 的帧在门限以上，**最长连续静音只有 380 ms**，
到不了 700/1050 ms。所以 25/26 段全靠 `max_segment_s` 硬切。
把 `floor_db` 抬到 −50/−48 再扫一遍，仍有 36/43、35/43 段顶上限——**这类带底噪的成片素材靠调能量门限救不回来**。

**F3 `rumble_english_silence_ms=700` 在这类素材上等于没设。** 参数确实生效（临时 VAD 副本），
但 VAD 判不出静音，700 与 1050 的分段结果逐段相同。

**F4 线程数别调。** 同一段 20 s 音频：4 线程 9.58 s、8 线程 10.03 s（慢 5%）。
`local_inference.rumble_threads=0`（走 torch 默认 4 线程）就是本机最优。

**F5 没有中间结果 → 说话期间屏幕完全不动。** `streaming=False`，只有整段结束才出原文；
配上 12 s 段就是"最长 8 秒空白、p90 6.2 秒"。这是本地引擎和云端引擎最大的观感差距，不是准确率问题。

**F6 没有热词入口。** `asr_core` 支持 `prompt`，`LocalAsr` 没往下传。厂商实测：英文医学热词 0.85%→0.43% 有效，
中文加 prompt 反而变差（2.06%→2.58%）——**要做只能对英文开**。

**F7 冷启动 9.6 s，停机 1.2 s。** `warmup()` 里同步加载 1.0 GB 权重，点"开始"到能出字要等约 10 s；
停止时排空 1.2 s（若有一段正在解码，最多再等一整段）。

**F8 自动语种不脏。** `language=None` 时输出没有 `language Chinese，` 前缀（worker 层实测），
整段文本干净。

## 四、优化（已实施，2026-11-27 晚）

### 4.1 改了什么

`capabilities.SubtitlePolicy` 新增 `max_segment_s_cjk`（中文/日韩的段上限，0 = 沿用
`max_segment_s`），并给本地引擎加了一条独立策略：

```python
RUMBLE_SENTENCE = SubtitlePolicy(max_segment_s=7.5, max_segment_s_cjk=float("inf"))
# 挂到 ASR_CAPS["rumble2_flash"].subtitle
```

引擎在 `prepare()` 里按语种取上限（`engine.py`），中文/日韩回到全局兜底 12 秒。
单测：`tests/test_engine_policies.py` 新增两条（策略取值 + 中英语种分叉），全量 47 passed。

### 4.2 优化前后（同一素材、同一台机器）

| 场景 | 改前 | 改后 | 结论 |
|---|---|---|---|
| 英文 304 s | 26 段 / 4.10 s / p90 6.21 / WER 2.84% | **41 段 / 2.37 s / p90 2.84 / WER 3.13%** | 延迟 −42%，错误率 +0.29 pp |
| 英文 60 s 复核 | — | 8 段（全部 7.5 s）/ 2.71 s / 最大 3.76 s | 策略确实生效 |
| 中文 60 s | 6 段 / 3.91 s / CER 3.15% | 6 段（6.9–10.4 s）/ 4.07 s / CER 3.15% | **保持不变**（见下） |

**中文为什么不收**：7.5 秒那一刀把"全覆盖"劈成 `…开展了全。/ 覆盖的检查评价。`——
模型还给半句补了句号。中文没有空格兜着，字幕上就是错字，译文两半都废。
实测中文 7.5 秒：2.90 s，但 8 块里有 2 块断在词中，CER 3.15%→3.60%。
所以英文收、中文不收；如果愿意接受断词换 1 秒，把 `max_segment_s_cjk` 改成 `7.5` 即可。

### 4.3 试过但不采用

| 手段 | 实测 | 结论 |
|---|---|---|
| int8 动态量化（`quantize_dynamic`, Linear） | 20 s 音频 6.62→4.00 s（**1.65×**） | 文本退化：`责任制→责任`、`全覆盖→全复盖`、多补句号——厂商当初也是这个理由弃用 |
| 线程 2 / 3 / 4 / 6 | 3194 / 3000 / **2934** / 3037 ms（7.5 s 英文） | 4 线程已最优，`rumble_threads=0`（torch 默认）保持 |
| `transcribe_array` 替代落盘 wav | 3013 vs 2987 ms（path 更快 25 ms，属噪声） | 现有"落临时 wav"不多花时间，不改 worker 协议 |
| 抬 VAD `floor_db` 到 −48 | 35/43 段仍顶上限 | 成片素材没真静音，调门限救不回来 |

### 4.4 还剩的提速空间（都不便宜）

1. **CTC 草稿**：厂商副头 0.28 s 出字（CER 26%，只能当草稿）。现接线是"整段 wav 送
   worker"，用不上；要接得走 `realtime.py` 的 WS 协议。
2. **冷启动 9.6 s**：在 `prepare()` 的 boot 线程里，界面不冻（显示"正在启动…"），
   但第一次点开始要等；要再快只能在应用启动时预热模型（会白占 1 GB 内存）。
3. 热词：`asr_core` 支持 `prompt`，`LocalAsr` 没往下传。英文医学 0.85%→0.43% 有效，
   中文加 prompt 反而变差——要做只能对 en 开。

## 五、复现

```bash
# 中文纯识别（自然停顿，段长 6.9–10.4 s）
PYTHONPATH=src .venv/Scripts/python.exe tools/run_provider.py rumble2_flash \
  "F:/ollama model/rumble-2-flash/samples/zh_60s.wav" --lang=zh --no-mt

# 英文纯识别（7.5 s 上限由 RUMBLE_SENTENCE 提供）
PYTHONPATH=src .venv/Scripts/python.exe tools/run_provider.py rumble2_flash \
  "test video/quality_samples/eng_医学.wav" --lang=en --no-mt

# 全离线同传
PYTHONPATH=src .venv/Scripts/python.exe tools/run_provider.py rumble2_flash \
  "F:/ollama model/rumble-2-flash/samples/zh_60s.wav" --lang=zh --mt=ollama --ollama-model=hy-mt3:1.8b
```

改前的 12 s / 7.5 s A/B 用的是临时脚本（`run_provider.py` 复制一份、加一行
`cfg.vad.max_segment_s = float(_opt("max-seg", str(cfg.vad.max_segment_s)))`），跑完已删除，未进仓库。

## 六、其它

- `tests/test_local_models.py` + `tests/test_engine_policies.py`：47 passed（含"定稿跨段存活/停机"契约）。
- 参考文本自带：`samples/zh_60s.ref.txt`、`samples/eng_med.ref.txt`。
- 火山英文的事件流按段累积（同一行反复改写），从事件流直接拼全文会重复计数，
  **本次没有给出火山英文 WER**，只做了中文对照。要比英文得另用离线文件接口。

## 七、llama.cpp（GGUF）对照：同段提速 2.2–2.6×（2026-11-27 晚）

厂商 README 说"没有 GGUF"，那是 11-19 之前的状况。现在有两套第三方转换，
llama.cpp 自 **b8769** 起支持 Qwen3-ASR。实测用 b12811 + `AtomicChat/Rumble-2-Flash-GGUF`：

| 项 | 配置 |
|---|---|
| 运行时 | `llama-server.exe`（Windows CPU x64，build 12811），`-t 4 -c 4096 --jinja` |
| 权重 | `Rumble-2-Flash-AD-Q5_K_M.gguf`（283 MB）+ `mmproj-Rumble-2-Flash-Q8_0.gguf`（214 MB），sha256 已校验 |
| 素材 | 与第五节同一批 VAD 分段（中文 6 段 / 英文 40 段），两个引擎吃**完全相同**的 wav |
| 目录 | `F:\ollama model\llamacpp-ab\`（模型与二进制留在本机，脚本可复跑） |

### 结果

| 素材 | llama.cpp Q5_K_M | Transformers fp32 | 差异 |
|---|---|---|---|
| 中文 6 段 / 56.8 s | **0.99 s**（p90 1.28 / max 1.28） | 2.56 s（p90 3.08 / max 3.08） | **2.6× 快** |
| 英文 40 段 / 301 s | **0.95 s**（p90 1.07 / max 1.16） | 2.08 s（p90 2.68 / max 3.20） | **2.2× 快** |
| 中文 CER | 3.60%（8 错） | 3.15%（7 错） | +0.45 pp |
| 英文 WER | 4.98%（35 错） | 4.84%（34 错） | +0.14 pp |

> 这里的 CER/WER 比第二节高，是因为这批分段的切点与生产不同（preroll 300 ms、
> 段尾含完整静音），**两列是同段对比，横向可比**；纵向不要和第二节的 3.15%/2.84% 混。

换成推理链路后的估算（段尾静音确认 + 解码）：

- 英文 7.5 s 段：**≈1.0 s** 出字（原 2.4 s）
- 中文 9–11 s 段：**≈1.8 s**（1.0 s 解码 + 0.8 s 静音确认，原 4.0 s）

### 四个必须知道的坑

1. **`language` 必须传 ISO 码**。传 `Chinese` 会被忽略，输出变成
   `language Chinese<asr_text>第一，关于…`；传 `zh` / `en` 才是纯文本。
   （模型卡说两种都行，这版 server 上只认 ISO 码。）
2. **<1.5 s 的碎片会出残字**：0.5 s 给 `D。`、0.8 s 给 `T。`。但这是模型特性——
   torch 同段给的是 `地。` / `T。`，两个引擎一致，不是 llama.cpp 的退步。
   生产上 VAD 段一般 ≥1 s，需要的话加一条"段长 <1.2 s 且无标点就不落句"。
3. **纯静音不幻觉**：1.5 s 数字静音 → 空文本。模型卡警告的"尾部零填充被当声音"
   在这版 build + 我们的分段上没有复现。
4. **内存没变省**：llama-server 常驻 1.31 GB（4 slots、4096 ctx）。
   权重从 1.0 GB 降到 0.28 GB，但 mmproj 0.21 GB + KV/compute buffer 又吃回去；
   `-c 2048 --parallel 1` 可降到 ~0.8 GB。
   另外 **CTC 副头在 llama.cpp 里没有运行时**，草稿层这条路仍然不存在。

### 落地成本

引擎、字幕、翻译链路一行不用改，只换 `local_worker.py` 的解码实现：
从"进程内 `asr_core.transcribe(path)`"改成 HTTP POST 到 `llama-server`
（`/v1/audio/transcriptions`，ISO 语种 + `temperature 0`），每段多 10–20 ms，
换来 1.1–1.6 s 的延迟下降。`local.py` 里加一个 server 模式（读 base_url）即可。

复跑：

```bash
cd "F:/ollama model/llamacpp-ab"
python make_segments.py <wav> segs_x <max_seg> <silence_ms> 300   # 用 echobridge 的 VAD 切段
./llama-bin/llama-server.exe -m AD-Q5_K_M.gguf --mmproj mmproj-Q8_0.gguf -c 4096 -t 4 --port 8181 --jinja
python bench_llamacpp.py segs_zh zh llama_zh http://127.0.0.1:8181 dummy
python compare.py segs_zh zh <ref.txt>
```

## 八、接入 llama-server（已落地）

### 改了什么

| 文件 | 内容 |
|---|---|
| `asr/local.py` | 抽出 `_SegmentAsr` 骨架（攒帧/提交/线程池/迟到定稿）；`LlamaServerAsr` 专供 Rumble，`LocalAsr` 只剩 Qwen3-ASR |
| `asr/local_worker.py` | 删掉 Rumble 分支（不再走 `asr_core`） |
| `config.py` | 删 `rumble_backend` / `rumble_verbatim` / `rumble_digits` / `rumble_filler`；保留 `llama_bin` / `llama_model` / `llama_mmproj` / `llama_ctx` / `llama_port` |
| `tests/test_local_models.py` | 后端选择（auto 的两种落点 + 显式覆盖）、转写端点的字段与 `language` 前缀剥离（本地假服务，不加载模型） |

行为：

- **只有 llama.cpp 一条路**：fp32 分支已删。`<local_model_root>/llamacpp-ab/` 三件套缺一个就
  在启动时报错，不悄悄换回慢 2.4 倍的 fp32——同一台机两套都在，静默降级只会让人以为"今天怎么这么慢"。
- 起服务：`llama-server -m <Q5_K_M> --mmproj <Q8_0> -c 4096 -t 4 --temp 0 --jinja --port <空闲端口>`，
  `warmup()` 里等 `/health` 就绪（实测 1–1.5 s，原来是 9.6 s 的权重加载）。
- 每段：写临时 wav → `POST /v1/audio/transcriptions`（`language=<ISO 码>`、`temperature=0`）→ 剥
  `language X<asr_text>` 前缀 → 交给原有落句链路。
- 停机：`terminate()` → 5 s 未退则 kill；`drain_ms` 从 1.2 s 降到 **0.24 s**。

### 应用内实测（完整链路，不是 bench）

| 场景 | 改后 | 改前（Transformers） |
|---|---|---|
| 中文 60 s / 6 段 | **2.31 s**（2.05–2.48） | 4.07 s |
| 英文 60 s / 8 段（全 7.5 s） | **0.97 s**（0.84–1.08） | 2.71 s |
| 中文 CER | **3.15%**（7 错，同音字） | 3.15% |
| 起停 | 启动 ~1 s / 停机 0.24 s | 启动 9.6 s / 停机 1.2 s |

质量上只差一处同音字（`跟进中 → 根径中`，fp32 是 `根茎中`，本来就错）；文本无前缀、标点齐全。

### 还没做的

- 三个"转写格式"开关（逐字稿/阿拉伯数字/语气词）随 fp32 一起删了：llama-server 的转写端点
  只认 `language`，这些参数没有暴露。当前默认值（数字转阿拉伯、去口头语、逐字稿）就是模型默认。
- `LlamaServerAsr` 沿用 `rumble_threads` 作为 `-t`；按实测 4 线程最优，保持 0 即可。
- llama-server 的 `/v1/audio/transcriptions` 忽略 `temperature` 表单字段，靠服务端 `--temp 0` 保证贪心。


