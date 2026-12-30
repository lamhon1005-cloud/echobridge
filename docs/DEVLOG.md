# DEVLOG — EchoBridge 开发史（2026-10-28 → 2026-12-15）

## 2026-12-30 · v0.5.2 · Azure 术语配对、停止重启和识别切换（离线）

- Azure 同传按行、原文和版本匹配迟到译文。多句定稿一次抽取，按句分配，单次最多 12 条。按实际交付的识别器选择规则，连接降级后本机识别沿用通用提示和词数限制。
- 术语停止时先停草稿，保留识别器关闭时的尾句，最终等待上限仍为 50 毫秒。隔离上场请求，按定稿撤回旧词、别名及对应的去重记录。放行“误差”对应的英文术语，保留服务报错过滤。
- 设置 → 专业术语新增默认关闭的“Azure 热词”。手动选表并开启后，从下次 Azure 同传会话起向识别器追加所选方向和领域的原词、别名。手工热词优先，配置副本只用于本次会话。
- 旧配置缺省关闭 Azure 热词，保存内容无变化时跳过落盘，避免仅为默认值轮换用户备份。回归期间发现一次配置重写，差异仅为该开关。原配置和备份均已按起始 SHA-256 恢复并复查，写入进程无法追溯。
- 新增 `test_azure_term_flow.py` 等。临时项目副本全量离线 2390 项通过，Qt 快测 37 项通过、2 项跳过。计时回放前处理旧窗口的延迟销毁，未调整断言或时限。本轮没有实机或云端对比，详见 `../_artifacts/evidence/caption-display-20261229/Azure术语离线修复验收.md`。

## 2026-12-30 · v0.5.2 · Azure 同传术语补召回

- Azure 句中草稿与定稿把同版原译文交给现有独立术语引擎。术语任务绑定该版译文，避免线程先读到空译文或读到别的版本。字幕交付继续走 SDK。
- 提示词按 Azure 多句回合逐句找词。同次交付包含译文时，完整的短定稿可进入现有质量校验，普通应答和未收口短片仍走原门槛。现有术语来源、节流和队列容量沿用。
- 固定真实 Azure 回包的 24 处原文术语命中由 20 增至 22。真人中英录音前后复测分别交付 9 段和 5 段，双窗终译一致。全量 2336 通过。详见 `../_artifacts/evidence/caption-display-20261229/Azure术语专项.md`。

## 2026-12-30 · v0.5.2 · 字幕与术语显示稳定性

- 术语事件按场次和行号核对，撤回后同步移除主页与悬浮字幕上的术语。主页和悬浮入口切换到术语模式时统一清理旧字幕。
- 伴随术语窗复用行控件并缓存相同宽度的测量结果。进入回看时取消旧动画目标，替换术语或清屏时立即隐藏旧标签。术语名和释义按纯文本显示。
- Windows 原生 Qt 复测 610 段字幕，覆盖重复回包、撤回、字号、回看与模式切换。200 行术语的槽位重排耗时 P95 从 9.99 ms 降到 0.95 ms。全量 2332 通过，快速界面回归 37 通过、2 跳过。
- Gemini 建连超时，千问建连失败，两路本次云测均无识别交付。详细证据见 `../_artifacts/evidence/caption-display-20261229/验收.md`。

## 2026-12-29 · v0.5.1 · 清理两条过时的落句预期失败

- 两条用例来自同一份阿里云中文回包，要求仅凭相似文字丢弃已改写的前四句。该要求与 11 月 8 日确立的音频证据要求冲突，可能漏掉真实改口。已归档原任务卡，保留阿里云协议和内容保全测试。
- 用同一份文本分别回放 Gemini 和千问 3.1 的同回合改口。四个原行号保持不变，第二句得到修正，两句新增内容共 45 字，只交付一次。新用例在 `tests/test_delivery_timing.py`，两项均按普通测试执行。
- 本次只改测试和文档。旧的累积识别路径在缺乏证据时仍可能重发前文。本轮使用离线回包，未请求云服务。

## 2026-12-29 · v0.5.1 · 取句时序、停止尾句与每周数量

- Gemini 和千问在首次取句前收到改口时，队列内的修订沿用原交付号，界面尚无可修订的父行。引擎首次取出时交付最新正文。取出到登记之间收到的同段回调按顺序处理，父行还要核对回合号。
- Gemini 可能把临时切开的尾段并回上一行。正式稿确实覆盖同回合未消费区间、原行修订成功后才撤销对应预览和预译。音频线程为下一回合分配新段号。缺少覆盖证据时保留剩余正文。
- 星期匹配曾占用“每周五天”的“五”。按周计量的数词交回数量校验，原有错数、漏数检查继续生效。
- 固定回归见 `tests/test_delivery_timing.py` 和 `tests/test_weekly_counts.py`。55 项通过。验收按同一批回包、同一版本的界面与记录核对。服务超时、空响应、辨音和遣词差异单列。新增问题先用原始输入定位丢失、重复或错误拒收发生在哪一层。

## 2026-12-15 · v0.5.0：新增专业术语模式，Gemini Transcribe 同传直通与 DeepSeek 顺句口译升级

- **专业术语模式（第三种模式）**：主面板在「语音识别 / 同声传译」之外新增「专业术语」，不翻译整句，只逐条输出听到的专业术语和专有名词「原文 → 译名」，并可在字幕原文里行内高亮。语言选择与识别模式一致只选一个语种，输出方向沿用已记住的中英方向，整句翻译下拉自动禁用。
- **独立「术语引擎」**：主面板新增术语引擎下拉，可选 DeepSeek（独立密钥）、LLM（跟随当前翻译配置）或自定义 OpenAI 兼容接口，切换不影响识别与翻译引擎；DeepSeek 使用独立端点和密钥，4 路并行抽取，不再等待主译文。
- **术语抽取与显示**：L1 本地词表（UTF-8 CSV / JSON）即时命中，L2 AI 在说话过程中按稳定前缀提前抽取（默认每句最多 8 条，可在设置中调到 1–12）；提示词面向全行业、只收专业术语与专有名词，带质量门禁、防劈词与尾缓冲、最长非重叠缓存、长词吞并短残片和 `rev` 乱序保护；右侧伴随术语框 45 秒内同词跨行不重复刷屏；新增独立术语悬浮窗与「专业术语」设置页，悬浮窗右上角「专业术语」胶囊直达设置页；抽取摘要写 `logs/app.log`，明细写 `logs/terms-audit-*.jsonl`（不含密钥），鉴权失败熔断本场、瞬时错误分级退避。
- **Gemini Transcribe Live 1 接入**：新增 Gemini 实时识别引擎（9 语种，VERBATIM / SMART 两种模式，自动多语种，支持自定义端点 / 代理），与 DeepSeek 等翻译器组成直通同传链路：连续音频直连、1 个识别回合对应 1 块字幕，配合旁路本地 VAD 发送 `audioStreamEnd`、软切回合、锚点重对齐与服务端自动 VAD 配置降级，解决连续演讲长时间不出 final、超过 600 字后停译死锁和整段粘连；同传中仍启用 DeepSeek 顺句解释器，定稿只译新增尾巴，不再整句重翻改写。
- **DeepSeek 顺句口译**：首读译文锁定、只追加续译；识别服务修正阿拉伯数字时原位同步更新原文和译文；按语速与停顿在稳定意群提前试译；英文长句按半句续译并允许短尾修订；修复中译英跨段断词、顺句原文错位与双窗共享阅读分组问题，稳定悬浮窗阅读位置与换线超时。
- **界面与升级**：术语悬浮窗标题与设置合并为右上灰色胶囊，与字幕条右上按钮一致；升级只替换程序文件，原有 `config.json` 与账号原样保留（新增配置项自动补默认值）。
- 验证：全量单测 `pytest tests -q` 1522 passed / 2 xfailed（101.47s）；界面快速回归 39 项通过 38 / 跳过 1；安装包由 `release_github.py --build` 脱敏构建并校验后发布。

## 2026-12-15 · 术语悬浮窗标题与设置合并为右上灰色胶囊，对齐字幕条右上按钮

- 现象：右侧伴随术语悬浮窗的「专业术语」标题在左、设置齿轮是独立小按钮，和左侧字幕条右上角按钮不同；标题用高亮色/加粗，位置也与字幕条右上那一排不统一。
- 改法：`ui/term_overlay.py` 将标题改成 `QPushButton`（图标 `app-settings` + 文案「专业术语」，沿用 `btn_settings` 属性别名以便兼容），点击直接打开专业术语设置；采用与左侧字幕条 `QPushButton#ovBtn` 完全一致的外观与位置：`color:#eaf1ff; background:rgba(255,255,255,0.14); border-radius:11px; padding:4px 10px; font-size:12px;`，hover `rgba(255,255,255,0.30)`；右缘距窗 `12px`、顶距 `8px`、高 `24px`，标题栏高度 `38px` 同步给内容区；复制提示「专业术语 · 已复制」临时变长时仍贴右且 1.2s 后恢复。
- 验证：`tests/test_term_overlay.py` 更新头部回归（按钮类型、图标、几何位置、灰色胶囊样式、点击打开设置、复制提示对齐/恢复）；术语界面相关 34 passed；全量 `pytest tests -q` = 1522 passed, 2 xfailed（99.12s）；界面快速回归 39 项：通过 38、失败 0、跳过 1。未改真实 `config.json`，未打包发布。

## 2026-12-15 · 恢复 Gemini+DeepSeek 顺句驱动（定稿不再重翻改写）+ 术语召回优化

- 现象：① Gemini 连续直通链路中，定稿到达后 DeepSeek 会把整句重新翻译并覆盖已读译文（尤其定稿只比最后草稿多/改尾巴几个字时）；② 术语提示词收紧后模型频繁返回空数组，真正想看的专业术语、专有名词漏识别。
- 根因：① 直通路径 `start()` 的 DeepSeek 顺句解释器条件里被加了 `and not direct_turn`，导致已读译文锁定、只译新增尾巴的顺句驱动全部失效，退回 `_direct_drafts` 整句重译；仅 `_direct_norm` 字符串完全相等才 0ms 晋升。② `_SYSTEM_PROMPT` 的「精准优先、宁准勿滥」+大段严禁清单让模型过度保守；另 `_validate_term_item` 对同语言方向的 `dst == src` 也一律判 `same_as_src`（例如英译英术语被误杀）。
- 改法：
  - `engine.py`：`start()` 改用 `_wants_spoken_interpreter()` / `_open_spoken_interpreter()`；Gemini 直通 + DeepSeek（`incremental` 且勾选顺句口译）**同样启用顺句解释器**。草稿/定稿恢复经 `mt/interpreting.py` 的已读前缀锁定与增量续译：定稿仅翻译 `ip.delta` 新增尾巴并按序追加，同文/仅标点差异 0ms 晋升、不调模型；直通连续路径补 `pause_until`（VAD soft_break 时）以保留 Offer 的停顿加速档位。`capabilities.py` 更新注释，明确直通 UI 不分块 ≠ 关闭顺句口译。
  - `term_watch.py`：提示词改回「识别要全、译名要准」召回优先；按用户要求进一步放宽为**全行业适用**（明确不限于医学，覆盖金融/经济、科技/AI、工程/制造、能源/材料、法律、教育、文化/体育、商业/公共事务，补 量化宽松/久期/可转债、向量数据库/光刻机/联邦学习、不可抗力/竞业限制/公差/注塑成型、世界人工智能大会/巴黎协定/欧冠联赛/芯片法案 等示例及「行业不设限」原则，并增加金融+法律跨行业中英示例）；保留日常口语/泛词约束。`_validate_term_item` 同语言方向允许术语保留原词（跨语言仍拒 `dst==src`），`error` 不再误杀 `error rate`。
  - 测试：`tests/test_gemini_direct_pipeline.py` 新增 `_wants_spoken_interpreter` 判定与「草稿→定稿只译新增尾巴并追加」回归；`tests/test_term_watch.py` 更新提示词断言（含跨行业示例齐备），新增同语言保留与 `error rate` 正向用例。
- 验证：全量 `pytest tests -q` = **1522 passed, 2 xfailed**（96.67s）；`regress_all.py --quick`（临时 `ECHOBRIDGE_HOME`）= **39 项：通过 38，失败 0，跳过 1**。真实 DeepSeek 术语提示词小样本探针：医学演讲召回 电线漏电/冒火花/电流/住院死亡率/心肌梗死 及 鲁迅/安贞医院/北京紧急救援体系构建/心肌梗死注册研究/The Beatles；金融句召回 Federal Reserve/quantitative easing/10-year Treasury/duration/antitrust bill/non-compete clauses；科技句召回 光刻机/极紫外光刻/联邦学习/向量数据库/CUDA/内核；法律+制造句召回 不可抗力条款/竞业限制条款/注塑成型/公差/热处理/金相分析；体育+政策句召回 欧冠联赛/预期进球/高位逼抢/巴黎协定/NDC/芯片法案/晶圆厂。未跑真实 Gemini 5 分钟在线回放，未改真实 `config.json`，未打包发布。

## 2026-12-15 · 术语输出报错与前缀重复修复：精准提示词 + 质量门禁 + 长词吞并 + 右侧去重 + 审计分级退避

- 现象：中译英口译右侧术语框出现错误/错译词条（`心肌 → 心肌`、`梗死`、`心肌梗`、`门槛`、`生活方式`、`抢救`、`发作`、`心脏的肌肉`），且 `心肌` 与 `心肌梗死`、`猝死` 与 `心脏猝死` 同句/跨句重复刷屏；术语旁路失败时无审计日志可回溯。
- 根因：中文草稿直调 `stable_prefix()` 固定 `t[:-2]` 把复合术语劈成半截；草稿未确认就写 `_session_cache` 且缓存命中无最长非重叠过滤，短词毒化整场并在后续句与长词同时命中；行内只按完全相等 key 去重，长词无法吞并短词；`rev=0` 草稿可覆盖已定稿行；提示词「尽量找全」+ 机械摘抄主译文动词变形；无 dst 校验/异常 JSON 抢救不设门槛；右侧 `compact_stream` 无跨行同词冷却；瞬时失败 3 次直接 30s 停摆，鉴权错反复盲试且无落盘日志。
- 改法：
  - `src/echobridge/term_watch.py`：`_partial_text()` 中文优先退到句内标点、否则保留末尾 4 字安全尾缓冲（ICU 词边界对齐）、拉丁保留末尾 2 词；新增 `_near_open_tail()` 草稿尾边缘暂缓（CJK <3 字 / 拉丁 <2 词）；新增 `_find_surface_spans()` / `_dedupe_subsumed()` 区间占用长词吞并短词，统一整行全量快照 `merge=False` 发射（含 `evicted`）；草稿不写 `_session_cache`，定稿快照去重后才写且不写被吞并短词，吞并后修订 `row_seen`；`_cache_hits_locked()` 改最长非重叠匹配；新增 `_validate_term_item()` 质量/安全门禁（空 dst 不回退、同词拒收、zh/en 语种一致性、长度/换行/JSON/报错词、泛词与残词黑名单、3 字句尾截断拦截）；`_parse_json_terms()` 仅认 `"terms"` 结构并过滤 error/code/status 对象；重写 `_SYSTEM_PROMPT`（宁准勿滥、禁用日常词/动词、标准词典译法示例、session_known 复合词放行、中译英示例）；`terms-audit-*.jsonl` 记录 session/call_ok/call_err/emit（脱敏不含密钥）并摘要写 `logs/app.log`；失败分级：401/403/404 熔断本场，瞬时错误 2/4/6 次 → 3/10/25s，4 worker 并发失败 wave 合并计数；草稿节流 0.75→0.85s。
  - `config.py`：`TermsConfig.panel_dedup_window_s: int = 45` 及清洗范围 0–600。
  - `ui/term_overlay.py`：修复 `last_rev>0` 时丢弃迟到 `rev=0`；`compact_stream` 下按 `panel_dedup_window_s` 做跨行同词去重、更长复合词抑制近邻短残片，并移除紧邻前一行 `<5s` 的孤立残词行；同句自身更新不受限。
  - `ui/overlay.py`、`ui/panel.py`：补齐 `last_rev>0` 丢弃迟到 `rev=0` 保护。
  - `engine.py`：`TermWatcher` 传入 `audit_dir=LOG_DIR` 开启术语审计。
- 测试：`tests/test_term_watch.py`、`tests/test_term_overlay.py`、`tests/test_overlay_terms.py`、`tests/test_config_terms.py` 新增/更新防劈词、尾暂缓、长词吞并（含独立反例）、缓存防投毒与最长非重叠、质量门禁/异常 JSON、`rev=0` 乱序、`compact_stream` 冷却/残词清理、审计与分级退避/并发合并/鉴权熔断共 11 项；全量 `PYTHONPATH=src .venv/Scripts/python.exe -m pytest tests -q`：**1521 passed, 2 xfailed**（96.68s）；界面快速回归 `tools/regress_all.py --quick`（临时 `ECHOBRIDGE_HOME`）：**39 项：通过 38，失败 0，跳过 1**。未做真实 5 分钟在线回放（避免占用模型额度/干扰正在运行的场次），未改真实 `config.json`，未打包或发布。

## 2026-12-15 · Gemini 直通同传分段修复：软切回合 + 旁路 Hybrid VAD + 解除 600 字停译死锁

- 现象：Gemini 直通（`mode=interp` + `gemini_transcribe` + 有效翻译器）落地后首字和草稿提速，但连续访谈/演讲 68 秒内服务端 0 次 `final`，原文单行涨破 600 字符；超过 `PROVISIONAL_MAX_CHARS=600` 后草稿截回同一前缀命中「内容没变」早退，29 秒零译文更新；563 字 12 句问答跨两个说话人粘成同一块。
- 根因：上游 `continuous_audio=True` 绕过本地 VAD、未发 `audioStreamEnd`，`setup` 未收紧服务端自动 VAD；中游引擎只等服务端 `final` 换段；草稿 600 字截断造成永久停译；下游 UI 硬锁 1 回合 = 1 块，大段只能缩字/裁切。
- 改法：
  - `asr/gemini_transcribe.py` 新增动态语种判定、中英句界候选（复用 `subtitle.ABBREV` + `open_tail`，跳过缩写/小数/假句号，中文超长无句号退到安全逗号且不劈悬空连词）、骨架锚点无回退重对齐、双包骨架稳定确认与 20 字符尾缓冲；VERBATIM 在 `interim` 上把已稳定的 1–2 句软切成回合（`_turns`），`_current_text()` 候切点成型即锁定展示长度（0 次视觉回缩，草稿与软切段同文 → 0ms 晋升）；服务端 final 到达按锚点剥离已软切前缀（兼容只回尾巴的 final），突发多句 final 按 1–2 句拆段（SMART 同样生效）；`_stall_reconnect`/`result()`/`take_final()` 统一只取未消费尾巴并清软切状态；`setup` 加入 `realtimeInputConfig.automaticActivityDetection`（HIGH / 500ms），服务端以 `INVALID_ARGUMENT`（含 error.status 识别）/1007/1008 拒绝时自动置 `_vad_config_disabled` 并以默认 setup 重连。
  - `engine.py` `_process_continuous()` 增加旁路只读 `self._vad.process()`（不拦截上行）：`has_open_interim()` 为真且距上次 ≥1.5s 时，本地判停或段龄 ≥6s 遇句末短气口则调用 `notify_speech_end()` 发官方 `audioStreamEnd`，不本地强切；`_maybe_provisional()` 直通草稿上限提到 1200 字（与 `max_tokens=1200` 对齐），超上限仍同文时催 `notify_speech_end()` 防假死。
  - 测试：更新受行为变化影响的旧断言；新增软切边界/缩写护栏/中文逗号兜底/锚点重对齐/563 字 12 句样本拆 6 段零回缩零重漏、SMART 多句拆分、VAD 配置降级重连、假死重连不重放、旁路 VAD 防误触与冷却、引擎 0ms 晋升与 1200 上限共 11 项。
- 验证：全量 `pytest tests -q` 1510 passed, 2 xfailed（93.09s）。在线探针：`gemini-transcribe-live-1` 带 `realtimeInputConfig` 握手返回 `setupComplete`（支持，无需降级）；40s 英文演讲原速回放（`eng 礼来制药.mp4` 5–45s，`--no-mt --lang=en`）产 8 个独立段（6.57s/10.69s/16.21s/21.51s/25.87s/35.15s/35.45s/42.08s），drain_ok=True。未打包或发布，真实 `config.json` 未改动。

## 2026-12-15 · 术语悬浮窗精简标题与按钮，设置按钮直达专业术语页

- 伴随术语悬浮窗标题由「专业术语 · 行位同步」改为「专业术语」，去掉「钉」「清」两个按钮，右上角只保留设置按钮；`clear()` 仍供程序内部清空会话使用。
- 设置按钮点击后直接定位到设置窗口的「专业术语」页；悬浮字幕条右键「术语设置…」同样直达该页，主界面/字幕条普通「设置」按钮仍落默认页。`SettingsDialog` 新增可选 `initial_page` 参数，`Application.open_settings(page)` 统一承接。
- 验证：`test_term_overlay.py` 新增标题/按钮/设置信号回归，`test_terms_mode.py` 新增 `initial_page="terms"` 定位测试；全量 `pytest tests -q` 1518 passed, 2 xfailed（107.98s）；界面快速回归 39 项：通过 37、失败 1（既有 `t_ui_overlay` 依赖 `overlay_width>800`，本机 635）、跳过 1。未打包或发布。

## 2026-12-15 · 术语识别提速、提示词扩充召回并移除右侧术语框「· 术语」标记

- 现象：专业术语出现明显慢于「识别模型 + 翻译」模式，常常上一句已经过去很久才显示；英文医学视频里 chest pain、shortness of breath、blood flow、cholesterol deposits 等大量术语漏检；右侧伴随术语框每条末尾带「· 术语 / · 专名 / · 术语表」标记，影响阅读。
- 根因：术语只在整句 final 后才提交给 DeepSeek，句中说出的时间全部浪费；每次 `_call_ai` 新建 `httpx.Client`，重复 TCP+TLS 握手约多耗 0.4–1.5 秒；旧提示词强调「宁缺毋滥」「最多 4 个最重要」，把常见词组成的固定专业短语也过滤掉，缩略词脱离语境直译（CAD→计算机辅助设计）；模型返回单复数不一致时 `_contains` 整条丢弃；`max_tokens=400` 词条多时 JSON 截断导致整句解析为空。
- 改法：
  - 引擎 `_emit` 把 `partial` 事件接入 `TermWatcher.submit_partial`：L1 术语表/会话缓存同步出词，L2 按稳定前缀节流提前抽取（每行 0.75s 且新增 3 个英文词/4 个汉字，句末标点可提前触发），不再等整句定稿；草稿任务按行覆盖、队列满时给同句定稿让路、旧草稿在途结果不因新草稿入队而作废；定稿到达后由定稿任务接管并按 `rev` 合并，迟到的草稿结果丢弃。
  - 复用 `httpx.Client`（按 base_url/密钥/超时缓存 keep-alive 连接，停机关闭），`max_tokens` 随每句上限放大到 600–1600，新增截断 JSON 词条抢救与英文单复数/词形回退校验（按原文实际写法上屏）。
  - 重写 DeepSeek 术语提示词：完整性优先、明确常见词固定专业短语仍属术语、缩略词结合语境消歧、长短语优先、原样对齐；每句术语默认上限 4→8（设置范围 1–12），旧配置通过 `terms.ai_prompt_version` 一次性迁移，之后手动设回任意值不再覆盖。
  - 右侧伴随术语框 `TermRowWidget` 与主面板术语流 `TermStreamItem` 去掉 `· 术语 / · 专名 / · 术语表` 后缀，只保留「原文 → 译名」。
- 验证：术语/配置/界面相关测试 52 passed；全量 `pytest tests -q` 1516 passed, 2 xfailed（91.17s）。真实 DeepSeek key 探针：keep-alive 后单次 0.55–1.1s（原新建连接 1.0–2.5s）；医学例句检出 chest pain/shortness of breath/heart attack、blood flow、cholesterol deposits、CAD→冠心病 等，20 条医学评测句亦覆盖 primary endpoint、placebo、renal function、dual antiplatelet therapy 等术语；原速模拟 partial 时第 1 句术语在定稿前 1.60s/2.23s 已出。临时配置界面快速回归 39 项：通过 37、失败 1（既有 `t_ui_overlay` 依赖 `overlay_width>800`，本机 635）、跳过 1。真实 `config.json` 未改动（下次保存时自动写入新默认 8 条与版本标记）。未打包或发布。

## 2026-12-15 · 专业术语模式改为单选语言，主界面新增独立术语引擎

- 专业术语模式的主界面语言选择改为与识别模式一致：只显示一个语言下拉，隐藏方向箭头和目标语言；术语输出方向仍沿用已记住的合法方向（默认中英互补）。悬浮字幕条的语向按钮在术语模式下也只切换识别语言。专业术语模式仍然使用原 ASR 识别引擎，且不创建整句翻译层；整句翻译下拉禁用。
- 主界面「翻译引擎」下方新增「术语引擎」下拉，可选 DeepSeek（独立密钥）、LLM（跟随翻译配置）和自定义 OpenAI 兼容接口，与识别引擎/翻译引擎相互独立。切换只改 `terms.ai_provider` 并热更新术语抽取器，不重建 ASR 或翻译引擎。
- 验证：术语/界面相关测试 24 passed；全量 `pytest tests -q` 1505 passed, 2 xfailed（87.89s）。临时配置界面快速回归 39 项：通过 38、失败 0、跳过 1；本机配置当前是 `mode=terms`、`ui.overlay_width=635`，旧回归脚本会把这些值带入用例（术语模式不渲染整句字幕、635→800 字号本应变大），因此回归在临时复制配置归一化为 `mode=interp`、`overlay_width=1536` 后执行，真实 `config.json` 未改动。

## 2026-12-15 · 修复启动时术语悬浮窗误显示

- 现象：重启后只打开主界面，伴生术语悬浮窗也会单独冒出来（主字幕条并未显示）。
- 根因：`TermOverlay.apply_settings()` 在 `panel_visibility == "always"` 时直接 `show()`，没有检查主字幕条是否可见；应用启动构造 `TermOverlay` 时就调用了它。
- 改法：`apply_settings()` 不再自行显示/隐藏，显隐统一交给 `sync_visibility()` / `_show_if_allowed()`（要求主字幕条可见）；`_toggle_pin()` 切换常驻时也改走 `sync_visibility()`。新增回归测试 `test_pinned_terms_panel_waits_for_visible_subtitle_overlay`。
- 验证：术语相关测试 25 passed；全量 `pytest tests -q` 1503 passed, 2 xfailed（85.27s）；离线启动脚本确认主界面显示时 `term_overlay=False`、切到字幕条时 `True`、切回主界面时 `False`。

## 2026-12-15 · 术语 AI 独立密钥与并行抽取

- 现象：专业术语的 L2 AI 抽取在口译模式下先等待主译文（最多 2.2 秒）再请求，且 DeepSeek 复用翻译链路的 `deepseek.api_key`，单 worker 串行处理多句术语，导致术语出现偏慢。
- 改法：`terms.ai_api_key` 改为术语 AI 的独立密钥来源（可用 `TERMS_AI_API_KEY` 环境变量，不再回退 `deepseek.api_key`）；DeepSeek 默认独立端点 `https://api.deepseek.com/v1`、默认模型 `deepseek-flash` 并关闭 thinking。L2 改为 4 个并行 worker，与主翻译同时发起，不再等待主译文，只快照已到达译文；通过 `run` / 活跃状态 / `latest_rev` 丢弃过期结果，失败计数与退避加锁，`stop()` 在有界时间内 join 所有 worker。设置页把 AI 服务商分为独立 DeepSeek 密钥、跟随当前 LLM 翻译和自定义 OpenAI 兼容接口，并显示独立地址/密钥/模型配置。
- 验证：术语相关 `test_term_watch.py test_config_terms.py test_terms_mode.py` 24 passed；全量 `pytest tests -q` 1502 passed, 2 xfailed（87.22s）；真实 DeepSeek key 的 `probe_ai` 返回 3 条术语、耗时 2.66s。临时配置界面快速回归 39 项：通过 37、失败 1、跳过 1；失败项为既有 `t_ui_overlay` 假设配置宽度大于 800（本机 `config.json` 的 `ui.overlay_width=635`，缩到 800 字号应变大），与本次改动无关。
- 本机 `config.json` 已配置独立术语 AI 密钥并保持 `mode=interp`、`mt.provider=deepseek`；密钥未写入仓库。未打包或发布。

## 2026-12-15 · 专业术语模式落地（v2.0）

- 按 `term_feature_tech_spec.md` v2.0 实现第三种模式「专业术语」（主模式 `asr / interp / terms`）：该模式不送整句翻译，只输出术语条目。新增 `TermsConfig`（词表、AI 生成、匹配与配色、专业术语悬浮窗、样式/轮转等，含凭证清空保护与脱敏），新增 `terms` 事件，原文优先、AI 兜底，结果按 `run/rev` 回传。
- 识别后的术语匹配走 `term_watch.py`：L1 同步词表匹配、最长优先与别名边界，L2 独立后台线程与有界队列（8），3 次连续失败退避 30 秒，销毁/换引擎/改词表时重置会话缓存与过期待办；`probe_ai` 单独探测 AI 连通性。主面板与悬浮条新增专业术语模式、原文高亮与术语块（三行原文/词条/释义，字号缩放），高亮在克隆行/裁剪行时保留 span；新增独立 `TermOverlay` 术语悬浮窗（行位对齐、紧凑排布、停靠与回看、自动隐藏、rev 过期保留）。
- 配置与界面：专业术语设置页（词表路径、AI 生成与探测、匹配/配色/悬浮窗/样式）、预览页、常规译文加粗开关、模式图标 `mode-terms.svg`；`AppConfig` 的凭证护栏与 redacted 纳入 `terms.ai_api_key`，词表路径按 terms → deepseek → mt 回退，三态模式的合法性校验与默认值。应用层接线、设置热更新与运行中重启 watcher。
- 验收：新增 `tests/test_config_terms.py`、`tests/test_term_watch.py`、`tests/test_highlight_label.py`、`tests/test_overlay_terms.py`、`tests/test_term_overlay.py` 并扩展 `tests/test_terms_mode.py`，术语相关 35 passed。全量 `pytest tests -q`：1499 passed, 2 xfailed（89.55s）。临时配置界面快速回归 `tools/regress_all.py --quick`：39 项，通过 38、失败 0、跳过 1（云端链路按 --quick 跳过），全部通过。未打包或发布。

## 2026-12-14 · DeepSeek 双向顺句试译与原速在线复测

- 口译模式在队列空闲时依据两次识别的共同前缀、语速和已有 VAD 短停顿，给 DeepSeek 提供可选意群、已译原文与译文及短后文。校验选择和最新原文后再追加。保护中英术语、否定、时间、英文短关系从句等，不按停顿强制断句。修复局部中文回改丢后文、未上屏的任务撤回后无法重试。
- 基线 181b4b9 对照最终 G 组，Gemini 自动多语种逐字模式接 DeepSeek Flash。test video 五段各组共 288 秒。首条原文至悬浮首译中位 2.41 → 1.53 秒，至短语 2.41 → 1.96 秒，更新间隔 P95 为 4.13 → 3.79 秒。中译英短语中位反而从 2.24 升至 3.13 秒，最长空档 8.90 秒。请求 141 → 158，双窗同块前缀改写均为零。31 项人工抽查两版各保留 27 项。迟到的时态更正、同音误识和插话衔接仍有风险。制药末行两版均暂定。英文医学旧版首次网络错误，使用旧版复跑结果。
- 临时配置全量 1430 passed、2 xfailed，界面快速回归 38 通过、1 跳过。原配置哈希未变。原始回包、逐块绘制与报告在 `../_artifacts/evidence/interpreter-dec14/双向在线实测.md`。未打包或发布。

## 2026-12-14 · Gemini 与 DeepSeek 中译英接续断词，减少原文和续译卡顿

- 12 月 13 日 20:22 场次出现“一件｜事情”，还有约 12.46 秒没有新文字。当前使用出厂模型 gemini-transcribe-live-1 和 VERBATIM，保留自动多语种。近期 DeepSeek 顺句调整影响跟读原文的呈现。真实回包另有“嫉｜妒”跨定稿断词，原始文本偏移用于已读文字时也会把词切错。
- 未收口的 Gemini 中文定稿先显示，允许相邻中文在 1.2 秒内接续。有明确结束后再开口信号时，额外留最多 0.6 秒接收首字。保留云端定稿原文，只消除临时回放。按首读原文长度配对中英文块，两窗按系统分词与附近标点折行。新汉字不再多等一包，继续保护未完整术语和数字。悬浮窗已有更新排队时缩短长滚动剩余时间。仅在服务端明确结束且没有待定文字时，把换线确认等待上限改为 650 毫秒，超时仍回原连接。
- 结辩前 65 秒在线对照，Windows ICU 标出的块间断词从 7 处到 0 处。悬浮窗 250 毫秒内画出临时原文末三字从 10/121 到 113/121，属于界面跟随指标。财经 65 秒两窗均有 4 行终译，另以原始回包复核句尾撤销标点后“打开了”留在同一块。
- 结辩 556 秒完整在线回放，60 条原始定稿接成 48 行，定稿按序拼接无遗漏。两窗各 122 块原文和终译都有对应绘制记录。发现分句末词改写后后文卡住，随后加了限定位置的对齐逻辑。用该段相同 34 条 Gemini 消息和在线 DeepSeek 复测，悬浮窗原文最大变化间隔从 11.60 降至 1.15 秒，译文从 11.82 降至 3.61 秒。首读误词仍可能保留，未再联网重跑全片。
- 约 389 秒与 511 秒分别有 20.98、12.50 秒没有原始识别回包，原声可闻发言。两轮同模型补送试验均未稳定解决，已移除实验逻辑。未引入第二个模型，未改用户配置。全量 1400 passed、2 xfailed，快速回归 38 通过、1 跳过。证据在上级 _artifacts/evidence/gemini-zh-dec13/断词与卡顿复核.md。未打包。

## 2026-12-13 · DeepSeek 顺句口译允许原位校正数字

- 用户将数字列为首读锁定的例外。原先首读错误会一直留在两窗，即使识别服务已经修正。现按数值位置、前后词和单位核对，识别事件直接更新两窗的原文和译文，不等翻译网络请求。翻译线程再同步续译上下文、流式片段和分块偏移。保留其余文字，不加勘误标签。首次翻译出现单个可核实的数值差异时也会尝试在发布前校对。
- 使用 test video 中英财经原声，Gemini 三次将 3300 修订为 4300，主窗在识别修订后 9.3 至 14.4 毫秒、悬浮窗在 9.9 至 15.1 毫秒画出新数值。3800 和两处 500 均不变。这个时间只计本机收到修订事件后的绘制。并发 P 轮出现 6 次 DeepSeek ReadTimeout，千问第 1 行缺译；改为逐场原速复测，R 轮 3 场 153 秒共 14 行，0 错误，0 行缺译，两窗均完整。另用现有识别片段受控在线核对百分比、重复值、位数变化及千分位小数。按照用户要求未运行离线测试。
- 无新证据时不猜数值，Gemini 首次 38 到定稿仍为 38，千问识别为 3800。数字校正限可定位的阿拉伯数字，异量级换算、纯文字数词和歧义匹配仍有限制。证据在上级 _artifacts/evidence/deepseek-numbers-dec13/数字在线验收.md。未改个人配置，未打包。

## 2026-12-13 · 同传译文只追加，会议术语参与首次识别与出译

- 译员确认首读后不接受尾部修订或另加更正。前一版 2 秒、8 字符的机制及本轮试过的短数字替换已撤掉。仅去掉标签的中间版本仍会重复旧句、插入等号，现已取消对已读句的翻译请求。跟读原文和模型上下文保留首次出译用词，识别修订只用于定位新内容。引擎保留原始识别事件，主面板和悬浮窗共同拒收改写前缀的译文。
- 中译英以稳定话题、数量限定、重复主语等边界触发。前文有回改时寻找不重复的尾部锚点。Gemini 重放前一行末尾的情况只在首个草稿去掉重叠。明确否定陈述在译文出现否定表达前不发布，疑似漏译时重试一次。此检查不能证明分句含义完全正确。
- 会议术语热词选项默认关闭。用户勾选后，Gemini Transcribe 或 Azure Speech 在本次连接使用与方向和领域匹配的原词和别名。识别配置用副本，不写回长期热词。术语表为空时仍可正常顺句翻译。草稿延后未完整术语，匹配中英间空格，强制词漏译重试一次。英文金融中单个强制术语反复等到下一句，最长更新间隔曾达 9.87 秒。现在单独命中唯一强制词条时直接使用表中译法，同段复测最长 3.95 秒。
- 初次分离读屏原文后，千问财经有 3 行末次译文被悬浮窗按原文差异拦截。现由顺句版本号及已读前缀校验保护，保留其他模式的原文匹配。开发中另有 DeepSeek ReadTimeout，不能保证固定延迟。英文金融中 Gemini 在整段定稿时才把情态改为过去时；按首读规则保留的译文仍会有语义偏差。中文财经 MAI 有 3800 识别成 38 的现象，千问本轮识别为 3800。
- 末版 8 场 369 秒，177 次在线翻译，另有 5 次整段强制词直出。41 行全部有终译，两窗均无译文回改、编辑标签或缺行。Gemini 医学 7 项指定表述均出现，Azure Speech 两轮各 6 项，第一轮只识别到 chest，第二轮未完整识别 shortness of breath。此处为抽样用词检查，不代表全片准确率。
- 在线证据在项目上级 _artifacts/evidence/deepseek-zh-live-dec13/中英术语在线验收.md。按用户要求使用 test video 原速在线验证。补充了测试代码，未执行离线测试。未修改日常配置，未打包。

## 2026-12-13 · DeepSeek 英译中按半句续译，允许短时修订尾部

- 用户的《eng 金融》使用 Gemini Transcribe 自动识别、VERBATIM 和 DeepSeek。原来的顺句记录遇到已译前缀回改就等整行定稿，一行数百词时会长时间无新译文。原速播放前 53 秒复现，31.86 秒后到停播排空才再次绘制，间隔 24.57 秒。
- 英文连续发言在稳定从句或半句边界先送译，默认草稿节流从 450 ms 缩到 300 ms。保留百分比与谓语、术语、否定和未完限定语。发生回改时分开核对原文差异和新增内容。末尾最近一次短草稿在 2 秒内可发起一次修订，最多改动已显示的 8 个字符，不能越过上一显示块。长行散布的修改只发局部对照，过长勘误改为核对提示。
- 《eng 金融》全长 110.68 秒，沿用自动识别、逐字和无附加术语表的日常设置，使用 919 × 676 的 Windows Qt 悬浮窗在屏幕外原速在线复测。悬浮窗有 70 次新增或修订文字，播放起 2.33 秒、首次原文后 1.12 秒首译，更新间隔中位数 1.49 秒，P95 为 3.35 秒，最长 3.98 秒。送译至首批译文中位数 467 ms。另用实际回改记录在线核对，前 409 个字符保持原样。结果受识别切分、网络与说话节奏影响，不能据此保证固定延迟。按用户要求，仅做在线验收，新增离线用例未跑。
- 本地逐次出译记录在项目上级 _artifacts/evidence/deepseek-finance-dec13/金融长句在线验收.md。未改用户配置。

## 2026-12-13 · DeepSeek 在线复测，补齐识别回改打断的半句及悬浮窗迟到译文

- 按原速将 test video 的中文辩论、中文财经、医学英语和英文财经音频送入 Gemini、千问、MAI 和 Google，再经 DeepSeek 在 Windows Qt 主窗及悬浮窗绘制。只用临时会议词表。测试代码、分轮请求、绘制记录及逐行原译文在项目上级 _artifacts/evidence/deepseek-interpreter-dec12/在线端到端验收.md。
- 识别把前一处“但是”改成“可是”时，后一处原文已发给模型，却只显示了首词，原先对账会跳过整个否定句。现在只在原位置核对通过后续完被打断的意群，保留预览打开的显示块。复用真实识别事件控制回改时序，在线验证否定句补全，再用原速音频复测。悬浮窗曾被新行原文提前挤走，现在优先保留最新的可读译文，有界等待上一行收尾。空间不足时可能暂时收起还没有译文的新原文。
- 数值、否定、条件、并列和中英混写切点增加保护，交叠的 Gemini 草稿等待确认。修正英文简称、普通名词短语复数及跨行断词处理。共享术语匹配器对中西混合词按实际词端判断边界，避免漏掉后接数字的中文词端。已确认句号提前显示，局部更正略去未改变的长前缀。
- 最后四场 167 秒，70 次翻译请求。24 行识别定稿，0 行缺最新译文，17 行在定稿前开始显示译文。主窗和悬浮窗按块核对完整行数分别为 24、24，非追加绘制 0 次。送译至首批译文中位数 433 ms，P95 为 849 ms。首次识别文字至悬浮首译中位数 2118 ms，P95 为 5031 ms。中文财经仍有识别回改引发的追加更正，跨行问号和口语衔接仍有不足。短片结果不能外推到长会话。按用户要求以在线测试验收，本次增补的离线用例未运行。

## 2026-12-13 · DeepSeek 顺句口译与两窗追加显示

- 同传接入 DeepSeek 时默认开启，可在 DeepSeek 设置中关闭。保留原有 ASR 装行和原文处理。每场新建已译记录，单一翻译消费者按行核对已覆盖原文。草稿、流式预览和定稿共用记录，完整覆盖时只确认。确认旧内容识别有误时追加更正。两个窗口根据同一组已译边界显示，不再将整段译文按比例重新分布。
- 新增会议 CSV / JSON 术语表入口。首译就按实际命中注入，强制词未确认前不释放该次预览。定稿仍缺词时只对该意群重试一次，仍未命中则在末尾标注指定译法。只将已采用的表内译法记为本场优先用语。
- 真实 DeepSeek 分段记录在工作区上级的 _artifacts/evidence/deepseek-interpreter-dec12/在线分段记录.md。以 test video 的中文财经、辩论、英语医学和财经识别记录原速回放。8 次片段回放共 20 次请求，含修改前结果。两窗控件文字未观察到回退。请求到首个新增译文事件中位 741 ms，11/20 在 800 ms 内。此项未包含语音识别、等待意群和真实屏幕刷新耗时。
- 首次观察到数量限定语被单独送译、临时句号截断英文。加入数值后缀等待与暂存句点后，同段复测已消除独立限定语请求和断句。最后医学英语样本弱化并列对象，进一步收紧前置条件与选择结构的切点。长时间会话、识别大幅回改、未登记专名及多义词仍需关注。

## 2026-12-12 · Gemini 自动多语种逐字模式复核、终译保留中文块

- 21:20:44 中文辩论场次第 9 段距建段 17.07 秒才首次出原文，终译耗时约 738 毫秒。旧日志缺少传输和模型回包证据。保持 VERBATIM 与自动多语言原速复测两次，均未复现此空窗。第二轮 DeepSeek 终译 12/12。复用现有审计队列，记录模式、累计发送毫秒、回包进度、服务端语音活动和交接结果，不在新增事件中写入正文和音频。
- Gemini 中译英的整行终译按现有原文块分配，不能为了英文句数合并中文。逐字和 SMART 共用。极短译文只展示一次，词间比例切分仍有语义错位风险。只在连续三版都保留原生句界并有中文接续依据时补前句，换线前检查迟缓信号是否已过期。保留自动多语种与现有用户配置。
- 双窗离线回放 97 对完整原文和译文，终译触发中文块变化 0 次。全量 1308 passed / 2 xfailed，临时配置界面快速回归 38 通过、0 失败、1 跳过。现场漏句根因仍待新日志验证。证据在项目上级 _artifacts/evidence/gemini-verbatim-212044/逐字模式复核.md。

## 2026-12-12 · Gemini 中文长会话恢复与 SMART 新话轮保护

- SMART 累计串被服务端大幅缩短后，原先的历史去重可能误删完整新发言。现在用两版变化中的草稿核对新话轮。SMART 和 VERBATIM 的中文定稿如果漏掉了完整前句，只有连续三版草稿一致、后文有唯一接续点且与历史无明显重复时才补回。保留后文的原生定稿及标点。补入部分仍可能有口吃或错字。
- 中文会话按已发音频的音量变化、持续时间和识别进度判断停滞。反复迟缓或持续无进展才预备独立连接，在低音量间隙通知原会话收尾，等待确认期间保序缓存。未获确认或仍有未定稿内容时继续使用原连接。未按固定播放时长换线，未改其他引擎或用户配置。
- 原速辩论 SMART 382 秒、金融访谈 VERBATIM 220 秒，分别 31/31 和 15/15 个定稿段收到 DeepSeek 终译。辩论录音第 150–388 秒原文事件间隔第 95 百分位从两次基线的 2.34/2.49 秒降至本轮 0.96 秒，但仍有一次 10.86 秒没有原始文字回包。金融访谈两次恢复窗口共 180 包与原文件逐字节一致。没有回包时仍可能漏译，无法仅凭成功发送确认服务端消费。长测期间继续细化匹配与换线保护，最终代码离线重放 162 次定稿，恢复 3 处整段和 3 处前句。5 份真实音视频验证信号检测，全量 1304 passed / 2 xfailed。证据在项目上级 _artifacts/evidence/gemini-repair-1212/修复验证.md。

## 2026-12-12 · Gemini 中译英终译不再另挂长英文块，清理中文词内空格

- SMART 和 VERBATIM 都可能出现中文分块数、自然句数和英文句数不同的情况。原先只要有一块缺译，两个窗口就会额外追加整段英文。主面板和悬浮条现在共用终译排版逻辑。Gemini 中译英优先保留已完整匹配的句块，句数不同则按原文位置和英文停顿分配终译，必要时在词间换块或合并相邻原文。未改动模型话轮、标点、翻译请求或用户设置。依靠长度和标点估计的位置仍可能有语义偏差。
- Gemini 中文源语言的草稿与定稿仅清理汉字之间的空白，保留中英混排、数字及标点后的空格。
- 双窗口离线回放两场医学演讲中有完整译文的 11 段，原先另挂英文的 5 段均已分块，最长一段 906 个英文字符分为 9 块。另有 1 段缺少译文正文，未回放。
- 用真实中文辩论音频前 60 秒分别在线测试 SMART 和 VERBATIM 搭配 DeepSeek。原始草稿中 181 条有汉字间空格，处理后为 0。两次共 12 段定稿均收到终译，双窗口事件回放无独立英文块。模型将“嫉妒”拆为相邻两段的现象仍存在。全量测试 1278 passed / 2 xfailed，界面快速回归 38 通过、0 失败、1 跳过。

## 2026-12-12 · Gemini 续接和 SMART 漏句修复，Azure MAI 保留英文句点

- Gemini SMART 原来要求累计定稿严格保留旧文前缀。模型纠错或压缩历史后，新增话轮可能丢失，续接时还可能重复交付整段。现在用旧文尾部或模型给出的句末定位新增原文，保留新句引号、金额和标点。回退不降低已交付进度，纯纠错不另起一行，不把草稿拼入定稿。大幅改写又缺少可靠边界时仍可能漏句。
- Gemini 只在有新定稿时消耗待回填段号。续接重放和空包保留新话轮草稿。发送期间收到强制续接预警时，先完成本批发送或按序放回未发音频和结束标记，再换连接。过期连接的关闭帧和消息不再干扰新连接。
- Azure MAI 中文短残片复用字幕句末判定，带英文句点的完整短句原样交付，保留缩写和小数判断。未改动原生话轮、静音阈值或翻译调度。
- 验证通过 108 项专项测试和 v0.3.9 历史改写原用例。全量单测 1266 passed / 2 xfailed，离线界面快速回归 38 通过、0 失败、1 跳过。额外离线模拟中，100 次双线程续接（含 50 次发送失败）音频逐字节一致，VERBATIM 和 SMART 各 1000 轮（各含 10 次重放）定稿与预期逐字一致。本轮未做云端长会话实测。

## 2026-12-11 · v0.4.0：Gemini 换用 Transcribe Live 1 并支持会话续接，Azure MAI 中文回到服务端原生话轮

- **Gemini 识别引擎换用新模型**：`gemini-3.5-transcribe-live` → `gemini-transcribe-live-1`（Google 12-11 发布的实时流式转写模型，支持 88 种语言与 1000 条自定义词表）。旧配置里的模型名（含 `models/` 前缀写法）自动迁移，不用手改。
- **Gemini 长会话不再硬轮换**：改用官方会话续接（`sessionResumption`）——单连接约 10 分钟的上限到了，用服务端句柄续接、上下文不断；收到 `goAway` 预警提前续接，句柄失效自动回退新会话。发送失败的音频重新排队，建连/续接期间的待发缓冲由 3 秒放宽到 10 秒，不再丢字。
- **Gemini 去掉针对旧模型的本地补丁**：本地 VAD 覆写、SMART 模式反吞段捞回、拉丁标点粘连修复、650/900 字软硬上限全部移除，改用模型默认的端点检测与断句。
- **Azure MAI 中文不再本地切段**：删除上游「阅读优先」动态分组与软切，改为遵循服务端原生话轮——只对 ≤10 字且末尾无句末标点的短残片暂挂 1.2 秒再合并，其余原样交付，连续话轮不会改写已上屏的行。
- **费用提示**：Gemini 典型用量估算由 0.54 美元/小时更新为 0.38 美元/小时。
- 验证：全量单测 1237 passed / 2 xfailed；界面快速回归 39 项 38 通过 / 0 失败 / 1 跳过。Azure MAI 新路径当天有 5 场真机实测；Gemini 换代已人工验证基本转写与翻译正常，长会话续接（句柄续接 / `goAway` 提前续接）仅单测覆盖、未单独实测。

## 2026-12-10 · 中英双向同传整改：英译中不再卡「…」，中译英低音量不再憋行

- **英译中（Azure MAI / 千问 3.1 / Gemini / Google）**：悬浮字幕条的长段终译不再被合句/拆句误判而永久卡在「…」，主面板不再出现拉链错位和残字；识别器改字时译文不再整行闪白回退。Gemini 智能整理（SMART）模式被服务端吞掉的整段尾句会自动捞回，Google 英文不再跨段硬劈短语，千问英文不再憋满 30 秒才出一行。实测 8 路（财经 90 秒 × 4 家 + 医学 60 秒 × 4 家）零漏译、零回退、双窗口零差异。
- **中译英（千问 3.1 / Google Chirp 3 / Gemini / Azure MAI）**：系统音量偏低（-18 ~ -26 dB）时不再丢标点、憋十几秒才吐字，现在每 1.2–3.8 秒逐句出字。行长更均匀（172 秒辩论素材由 8 行变 31 行），行首字到译文的中位延迟由 1140 ms 降到 393 ms，译文不再闪退成 1–2 个词。
- **设置页**：切换 Google 模型时若当前区域不兼容，会自动切到可用区域并提示；各模型/区域的可用性与首句耗时说明按实测更新，默认模型改为 Chir 3（us 区域）。Gemini 智能整理模式补充「多说话人快切时可能精简过渡句」的提示。
- **字幕条**：幕帘过渡放慢到 720 ms，草稿译文与终译同色，翻页时不再因颜色跳变分神。
- **诊断**：中英双向的句块同传会写逐版本对账日志（`mai-mt` / `gemini-mt` / `google-mt` / `qwen-mt`），排查漏译或错位时可直接对照原文版本与译文。
- 全量测试 1238 项通过、2 项预期失败；界面快速回归 39 项中通过 38 项、0 失败、跳过在线端到端 1 项。

## 2026-12-10 · 推荐清单英译中（en→zh）全链路整改（阶段 1 T1+T2 / 阶段 2 T3+T4+T6 / T5 Qwen 英文软切）

- 背景与目标：针对 `en-fin-110s.wav` 90 秒 5 路回归暴露出的英译中共性痛点（Azure MAI / Qwen 3.1 悬浮条长段终译被拒永久卡 `…` 与主面板拉链错位/残字 `"行。"`、Gemini / Google 定稿改写整行闪白回退 `…`、Gemini `SMART` 服务端吞段 145 字符、Google `chirp_3` 英文跨段硬劈短语、Qwen 3.1 英文 30 秒憋行），新增严格隔离的 `uses_caption_en_audit(cfg)` 门控（零影响中译英 5 项既有门控与非目标路径），分阶段落地 T1–T6。
- 阶段 1（T1 + T2 · 调度与双窗口层）：
  - [`capabilities.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/capabilities.py)：扩展 `uses_live_caption_units(cfg)` 覆盖 `azure_mai_sdk` 与 `qwen_cloud_asr` 的 `en -> 非en`（搭配 `deepseek`/`tencent_mt`）；新增独立门控 `uses_caption_en_audit(cfg)` 限定推荐清单 4 家英译中句块同传。
  - [`engine.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/engine.py)：统一 `_uses_caption_backfill()`；为 `uses_caption_en_audit` 开启 2 路并发句块通道 + `(row, index)` 防同块并发锁、同块英文增量防闪改节流（新增 ≥15 字符或新句末标点且 ≥0.8s）、定稿收敛残余句块（保留 `caption_previous` 跨行双句配对）、主队列 `_resolve_en_caption_final()`（全块命中缓存 0ms 晋升、多块缺 ≤2 块时仅补齐缺失块并按块 `caption_committed=True` 落定）；同步预留 `chirp_3` 单块流式首字预览与 Qwen 英文 `held_qwen` 契约。
  - [`ui/caption.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/ui/caption.py) / [`ui/overlay.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/ui/overlay.py) / [`ui/panel.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/ui/panel.py)：解除悬浮条终译因英中合/拆句被误杀的拦截；扩展 `exact_caption_targets()` 句数校验至 `uses_caption_en_audit`，全块 committed 时保留逐块精准译文并关闭无原文兜底大块，未全块 committed 时双窗口 1 对 1 收敛；接入 `DraftHandoff` 改写/定稿暂留旧译（修订窗 2200ms / 定稿窗 2600ms + 暂留期屏蔽 `< 75%` 短流式预览破锁）、终译留读、缩块槽位交接与超长终译缩字。
- 阶段 2（T3 + T4 + T6 · Google 与 Gemini 专项）：
  - [`asr/google_grpc.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/asr/google_grpc.py)：拆分 `_is_zh_chirp3()` / `_is_en_chirp3()` / `_is_continuous_chirp3()`，为英文 `chirp_3` 接入 `_SpeechConditioner` 慢释放 AGC 与单流连续回合制（严格不进入中文标点规范与中文悬空词表）；新增 `_split_en_sentences()`、`_should_commit_en_final()`（2 句或单句 ≥110 字符强句末收口，静音 1.4s / 活跃 8.0s 兜底且优先切闭合句不劈尾半句）与 `_split_en_burst()`（≥3 句按 2 句拆组并 350ms 节流递进）。
  - [`asr/gemini_transcribe.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/asr/gemini_transcribe.py) / [`ui/settings.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/ui/settings.py)：新增 `_fix_latin_punct_spacing()` 修复 `VERBATIM` 拉丁标点粘连（如 `bearish?are` / `amazing.We`，排除 URL/小数/缩写）；新增 `SMART` 模式 `_recover_smart_swallowed_tail()` 反吞段守卫（记录话轮 `_turn_peak_interim` 与 `_awaiting_peaks`，共享锚块对齐捞回服务端静默丢弃的整段尾句并设 `_smart_recovered_tail` 防重锚点）；设置页补充 `SMART` 精简过渡句提示。
  - [`ui/google_options.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/ui/google_options.py) / [`config.example.json`](file:///f:/Agentwork/itour%20rea/echobridge/config.example.json)：`config.example.json` Google 默认切回 `chirp_3@us`，`("long", "global")` 补充英文精度提示。
- 阶段 3（T5 · Qwen 3.1 英文安全软切）：
  - [`asr/qwen_cloud_asr.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/asr/qwen_cloud_asr.py)：新增与 `_zh_soft_cut` 物理隔离的 `_en_soft_cut`（`_find_en_cut_candidate()` 按英文完整 2 句 + 20 字符尾缓冲安全软切，避开 `ABBREV`/未闭合引号/悬空尾词，`_realign_en_consumed()` 小写骨架锚点重对齐，复用无回退显示锁 `is_turn_held()` + `min_pos`）。
- 验证：
  - 新增 [`tests/test_en_caption_audit.py`](file:///f:/Agentwork/itour%20rea/echobridge/tests/test_en_caption_audit.py)、[`tests/test_google_en_continuous.py`](file:///f:/Agentwork/itour%20rea/echobridge/tests/test_google_en_continuous.py)、[`tests/test_qwen_en_soft_cut.py`](file:///f:/Agentwork/itour%20rea/echobridge/tests/test_qwen_en_soft_cut.py) 及 Gemini T4 专项测试；全量 `pytest tests -q` **1234 passed, 2 xfailed**，`tools/regress_all.py --quick` **38 通过 / 0 失败 / 1 跳过**。
  - 真实在线端到端双窗口验收（`en-fin-110s.wav` 前 90s × 4 家 + 跨素材 `en-med-120s.wav` 前 60s × 4 家，合计 8 路，证据位于 `_artifacts/evidence/en-zh-reg-dec10/`）：
    - **8/8 路全部达成**：`errors=0`、`drain_ok=True`、主面板与悬浮条 `missing_dst=0` / `still_draft=0` / `orphan_dst=0`、双窗口内容差异 `0`、`ph_regress=0`（零回退 `…`）、`backsteps=0`。
    - **`en-fin-110s` 前 90s 核心提升**：
      - **Gemini 3.5 (`SMART`)**：总词数 `250 → 285`、18 项语义锚点 `14/18 → 17/18`（完整捞回被吞的 3 句 145 字符）、`ph_regress 4 → 0`、`premature_evict 1 → 0`、首译 P50 `2598 → 1354ms`、闪改 `19.5 → 12.0 次/行`。
      - **Azure MAI (`eastus2`)**：悬浮条缺译/草稿 `2/3 → 0/0`、主面板 `0 拉链错位`、首译 P50 `2300 → 1257ms`、终译 P50/Max `1031/3012 → 733/1134ms`、`premature_evict 1 → 0`。
      - **Qwen 3.1 (`beijing`)**：`4 行 → 14 行`（P50=25 词均匀软切）、悬浮条缺译/草稿 `3/8 → 0/0`、主面板 `0 断字错位`、首译 P50 `1213 → 851ms`、终译 P50 `733 → 583ms`、闪改 `14.0 → 2.64 次/行`、`ph_regress 1 → 0`。
      - **Google (`chirp_3@us`)**：`6 行 → 11 行`（0 跨段硬劈短语）、`ph_regress 2 → 0`、闪改 `2.5 → 0.91 次/行`、最大间隔 `6.38 → 5.54s`（无气口连讲英文下 5s 级间隔属服务端固有帧周期）。
    - **`en-med-120s` 前 60s 跨素材抽检（4 家）**：4/4 路全部 `premature_evict=0`、`ph_regress=0`、`missing_dst=0`、`still_draft=0`、`real_parity_diffs=0`（MAI 闪改 4.0 次/行、Qwen 3.14 次/行、Google `chirp_3` 1.0 次/行）。
    - **Gemini 暂停/长段定稿防巨块坍缩补强**：放宽 `_resolve_en_caption_final()` 至 16 块（缺失 ≥3 块时 3 路并发补译并逐块 `caption_committed=True`），`overlay.py` / `panel.py` 严禁将 ≥3 块或 >260 字符长段坍缩合并成单块 `[src] -> [dst]`，`gemini_transcribe.py` 规整 `SMART` 段落换行、增加 650 字句末优先软上限与反吞段实词重叠防误触守卫；`v4_gemini_en_zh` 90s 实测 `seg=4` 由 1 个 805 字符巨块恢复为 7 个 1–2 句独立小块（总 15/15 块双窗口 100% 一致，0 缺译/0 回退 `…`），全量单测 `1236 passed, 2 xfailed`。
    - **Google 英文分句专项修复（`long@global` + `chirp_3@us`）**：`google_grpc.py` 将英文 `long` 切入单流连续模式 + 英文 2 句安全软切（30 字符尾缓冲 + 双包标点骨架稳定确认 + `is_turn_held()` 无回退显示锁 + 最近邻骨架重对齐，同步修复 `qwen_cloud_asr.py` 重复短语锚点匹配），彻底消除 24–27 秒憋行与强关流劈词；修复英文 `_split_en_sentences` / `_split_en_burst` 对口语合法句尾 `that.`/`on.`/`by.` 误判及超长双句拆分、拦截 `Are we just?` / `happening in.` / `arteries. decreasing` 等假句界并新增 `_join_en_final()` 跨片漏句号补全；90s 实测 `long@global` 由 3 行（405–509 字）优化为 **14 行（P50=20 词、0 劈词、首/终译 P50=512ms、闪改 14.3→4.86 次/行）**，`chirp_3@us` 优化为 **15 行（P50=20 词、最大 183 字、首译 P50=430ms、闪改 1.0 次/行）**，双路双窗口 12/12 块全终稿 0 差异，全量单测 `1238 passed, 2 xfailed`。

## 2026-12-10 · 千问 3.1（`qwen_cloud_asr`）中译英三层移植与二轮体感优化（电平调理、无回退均匀软切、双槽提速与防闪改）

- 改前与实测审校（172s 辩论基线 + `20:02:12` 实测日志 `qwen-mt-20261210-200212` + 5 路服务端参数探针 + 46s 低音量对照探针）：
  - **服务端 30 秒硬切与低电平丢标点**：连续快语速无 800 ms 停顿时，服务端憋满 30.0 s 才发 `sentence_end=True`（172s 仅出 8 行，4 行 142–162 字；`max_sentence_silence=400` / `semantic_punctuation_enabled=True` / `multi_threshold_mode_enabled=True` 均仍憋 30.0 s）；更关键的是 Windows WASAPI 环回常见 `-18~-24 dB` 低音量会让千问 3.1 丢失内部标点并合并出 104 字无标点长串（46s 对照探针：`-24 dB` 仅 14 个标点且把「取景」错听成「取己」，经 `_SpeechConditioner` 慢释放 AGC 调理后恢复 25 个标点与完整词准，与 `0 dB` 一致）。
  - **译文慢、行长不均与回退闪现四重根因**：(1) 改前未走句块独立通道，144 次整行草稿（10,040 字）将终译主队列堵到 P95 `2281.5 ms`；(2) 一轮软切等待 18 字尾缓冲期间把后句提前暴露在旧行末尾，切出时旧行回缩并让后句在新行以 `…` 重生（11 次原文回退）；(3) 单线程句块通道被旧行 1.5–2.0 s 在途请求阻塞、每增 3–4 字频繁重造句、`，→。` 标点微调未命中缓存导致同文重译 2–3 次，且主队列抖动时有效前缀草稿被 `caption_drop_stale` 误弃；(4) `DraftHandoff` 暂留旧译期间被新版流式预览刚吐出的前 1–2 个词（如 `'He'`/`'Turn'`）过早解除，造成完整译文闪退变短。
- 改动与严格隔离约束（零影响英译中、粤语、纯识别、本地 `llamacpp` 及 MAI/Gemini/Google/火山）：
  - 识别层（[`asr/qwen_cloud_asr.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/asr/qwen_cloud_asr.py)）：仅在 `zh -> 非zh` 同传启用 `_SpeechConditioner` 慢释放 AGC 电平调理（仅作用于上行音频副本，不碰本地 VAD）、三级均匀安全软切（强句末 ≥16 字尾缓冲 8/6 字、安全逗号 26–42 字避悬空连词/引语词、极端无标点 ≥52 字 ICU 词界兜底）、尾部骨架锚点重对齐（`_realign_consumed`）及**无回退显示锁（`is_turn_held()` + `min_pos` 单调守卫）**，候选切点处锁定当前行显示并禁止倒切已上屏字数。
  - 调度与对账层（[`capabilities.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/capabilities.py) / [`subtitle.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/subtitle.py) / [`engine.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/engine.py)）：新增严格隔离的 `uses_qwen_zh_audit()` 接入 `uses_live_caption_units()`、`uses_caption_zh_audit()`、中文逗号/无标点 ICU 单调切块与 `qwen-mt-*.jsonl` 逐版本对账；为千问 3.1 中译英开启 **2 路并发句块通道**（按 `(row, index)` 防同块并发、消除旧行阻塞新行首译）、首译 0 ms 免等快车道（6 字防抖，候选锁定态 `is_turn_held()` 不剥尾 2 字）、同块增量防闪改节流（+10 字或分句标点 +6 字且 ≥0.85s）、`same_phrase` 忽略标点微调缓存复用、**主队列终译 0 ms 缓存晋升**（无术语表且 1–2 块已完整译出时零调用直接晋升，不重造句不闪改）以及主队列在途期间的迟到有效前缀草稿抢救；无草稿真定稿（≤2 块）开启 `translate_stream()` 流式首字预览。
  - 显示层（[`ui/overlay.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/ui/overlay.py) / [`ui/panel.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/ui/panel.py)）：复用 `uses_caption_zh_audit()` 全部绘制能力与多句终译 1 对 1 收敛；千问 3.1 中译英 `partial` 改字 `DraftHandoff` 保护窗设 `3000 ms`，并在暂留旧译期间屏蔽长度 `< 75%` 的短流式预览过早破锁，消除整句译文闪退成 1–2 词的现象。
- 验证：
  - 172s 中文辩论 `zh-jiebian test.wav`（`qwen_cloud_asr + deepseek`）：入行从 8 行（35–162 字）→ 19 行（22–95 字）优化为 **31 行（15–47 字，P25=19 / P50=29 / P75=32）**；软切原文回退从 11 次降至 **0 次**；行首字到首译体感延迟 P50 从 1140.8 ms 降至 **393.0 ms**（句块排队 P50 **0.1 ms** / P95 **31.2 ms**，过期丢弃 **0**，**15/31 行终译 0 ms 缓存晋升**）；终译主队列等待 P50/P95 从 977.4 / 2281.5 ms 降至 **6.8 / 10.1 ms**；悬浮条每行非前缀闪改从 4.47 次降至 **2.13 次**；实时阶段主面板 **31/31**、悬浮条 **31/31**、回退 `…` **0 次**、回跳 **0 次**；Windows / 离屏双平台终版重放均 **31/31**、悬浮条首译 P50 均 **1 ms**（Windows P95 **167 ms**）。
  - 60s `-24 dB` 低音量快语速环回段（`zh-jiebian` 94–154s）：从 104 字无标点一整坨恢复为 **12 行（16–41 字，P50=28）**、标点词准完整、首字到首译 P50 **329.4 ms**、**7/12 行 0 ms 缓存晋升**、双窗口 **12/12**、回退 `…` **0 次**。
  - 60s 中文财经 `zh-fin-120s.wav`：**11 行（18–46 字，P50=32）**、原文回退 **0 次**、首字到首译 P50 **479.0 ms**、**5/11 行 0 ms 缓存晋升**、双窗口 **11/11**、回退 `…` **0 次**。
  - 9 条非目标路径隔离快照逐字节一致；[`tests/test_qwen_zh_audit.py`](file:///f:/Agentwork/itour%20rea/echobridge/tests/test_qwen_zh_audit.py) 10 项专项单测全通过，全量 `pytest tests -q` **1216 passed, 2 xfailed**，`tools/regress_all.py --quick` **38 通过 / 0 失败 / 1 跳过**。证据与三阶段对比详见工作区 `_artifacts/evidence/qwen31-zh-dec10/逐行绘制验收.md`。

## 2026-12-10 · Google `chirp_3@us` 中译英二次审校与连续流回合制重构（去空白卡顿、去重复送译与消除 `…`/孤立块）

- 复盘与根因审校（对照实测日志 `google-mt-20261210-181636`、`latency_20261210.csv` 与原包 gRPC 抓包）：
  - **强套 `independent_segments=True` 是最大根因**：`chirp_3` 是服务端断句（`SUPERSHORT` 连续流下每 1.2–2.8s 稳定出完整 `is_final`，尾延仅 0.8–1.1s），却沿用了给 `long` 写的 6–12s 本地切段重开 RPC 逻辑；实测导致环回连续讲话 10–14s 无 partial/草稿、每段切流冷启与关流等待多出 1.5–2.3s、词中/复合词被硬劈（`"好,我们先来。/要全场"`、`"市场/评论的朋友"`）及跨缝丢句（`"可是"`、`"会不会有仇恨？"`）。
  - **翻译调度两处重译与误杀**：`confirmed_chirp3` 已将完整句送 `caption_mt(committed=False)`，随后新句到来又以相同原文重发 `committed=True`，同一句调两次 DeepSeek 且阻塞下一块 500–1000ms；同时 `placeholder=True` 抬升 `line.rev=1` 触发 `line.rev > job.rev` 误杀在途 `rev=0` 草稿（`caption_drop_stale`）；单句直出真定稿走 `allow_stream=False` 损失首字流式预览。
  - **双窗口多句终译对齐崩溃**：单行塞入 3–4 句中文经 DeepSeek 自然合句/拆句后句数不等（如 4 句→3 句、3 句→4 句），`exact_caption_targets()` 返回空表导致未提交块全部落成 `…` 并在尾部追加空原文重复整行块；此外 `chirp_3` 中文输出混杂半角 `,`/`?`。
- 改动与隔离约束：
  - [`google_grpc.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/asr/google_grpc.py)：
    - 仅对 `chirp_3` 中文（`cmn-Hans-CN` / `yue-Hant-HK`）切换单流连续回合制（`uses_server_turns=True`、`keep_server_turn_open=True`、`independent_segments=False`），`long` / `short` / 英文 `chirp_3` 与其余引擎保持原样。
    - 新增 `_SpeechConditioner`（慢释放语音 AGC + 停顿期软向下扩展，目标 `-13 dBFS`、最大增益 `20×`，仅作用于送往 `chirp_3` 的音频副本不碰本地 VAD）：实测 Windows WASAPI 环回在常见 `-18 dB` / `-26 dB` 低系统音量及带底噪工况下，`chirp_3` 原先会因气口对比度不足憋满 12–17 秒才一次吐出 3–4 句；经电平调理后全工况恢复每 1.2–3.8 秒稳定逐句输出（注：实测 Google 内置 `DenoiserConfig` 会在掌声处产生幻觉并降低准确率，不启用）。
    - 新增 `_split_zh_burst()` + `350 ms` 突发平滑节流：若极端无气口连说时单包仍包含 ≥2 句且 ≥26 字，按强句界拆分为单句回合（合并极短碎片），首句 0 ms 立即出、后续句间隔 350 ms 平滑递进并避开多余 `partial` 重译，消除同帧连砸 3–4 句。
    - 新增 `_normalize_zh_punct()` 规范中文半角 `, ? ! ; :`（保留 `1,200`、`8.6%` 与纯英文）；新增 `_should_commit_zh_final()` 聚合无标点/悬空连词/极短碎片（如 `"整个"`、`"没有谎言。"`、`"所以呢，我刚才我们也讲，就说"`），活跃讲话期放宽聚合上限至 `5.8s`（大于 `chirp_3` 5s interim 周期），静音 `1.6s` 或 `notify_speech_end()` 立即收口；闲置 `4.0s` 自动收流、零静音不建流、260s 句界无缝轮换；修复 `long`/`short` 关流前 `pending_draft` 重复发 `source_final`。
  - [`engine.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/engine.py)：
    - `chirp_3` 连续流整句已就绪时跳过同帧瞬态 `partial`，避免 `_live_caption_loop` 与主队列并发重译；为单句无草稿的 `chirp_3` 中译英真定稿开启 `translate_stream()` 流式首字预览。
    - 缓存 `audited_zh` 已投递句块译文，同文晋升 `committed=True` 零调用即时晋升；`line.placeholder=True` 期间不再因 `line.rev > job.rev` 误杀在途 `rev=0` 句块草稿；`long` 空文本慢出字在 `420ms` 清晰气口允许切段（非空悬空连词仍保 `720ms`）。
  - [`panel.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/ui/panel.py) / [`overlay.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/ui/overlay.py)：Google 中译英整行终译出现句数不等时直接 1 对 1 整行收敛，消除残留 `…` 块与空原文重复兜底块；已有终译时 `stream_end` 不再多余挂起 `DraftHandoff`。
- 验证：
  - 单元测试 `pytest tests -q`：**1206 passed, 2 xfailed**（含新增连续流生命周期、语音 AGC/扩展与多句突发拆分、中文标点规范化、碎片聚合、缓存零调用晋升、placeholder 防误杀与双窗口 1 对 1 收敛专项测试）；界面快速回归 `tools/regress_all.py --quick`：**全部通过**。
  - 低音量/带底噪环回 40s 专项端到端 + Qt 双窗口核验（`zh-jiebian test.wav`，全量 `errors=[]`、`drain_ok=True`、`panel_bad=0`、`ov_bad=0`）：
    - `-18 dB` 环回：**15/15 行**，辩手每句间隔 `1.24–3.77 s`（改前 `12.86 s` 憋出 4 句），首字译文 `293–659 ms`；
    - `-26 dB` 极低音量环回：**14/14 行**，每句间隔 `1.40–3.82 s`（改前 `17.19 s` 仅出 2 包）；
    - `-18 dB + 底噪` 环回：**16/16 行**，每句间隔 `1.20–3.68 s`（改前 `13.05 s` 与 `11.73 s` 两次长卡顿）。
  - 4 路真实在线端到端 + Qt 双窗口核验（全量 `errors=[]`、`drain_ok=True`、`panel_bad=0`、`ov_bad=0`）：
    - `chirp_3@us` 中文辩论 60s（`zh-jiebian test.wav`）：`21/21` 行、`placeholders=0`、`caption_mt=6`（0 重复、`caption_drop_stale=0`）、主队列等待 P50 `5.4 ms` / 调用 P50 `624.2 ms`、流式首字 `323–605 ms`（长/聚合句提前 `0.4–5.0 s` 出草稿）、`drain_ms=855.4 ms`、零漏句零词中切断。
    - `chirp_3@us` 中文财经 60s（`ch-金融.mp4` 60–120s）：`9/9` 行、`placeholders=0`、主队列等待 P50 `4.7 ms` / 调用 P50 `686.1 ms`、长独白提前 `9.1–11.1 s` 出实时草稿、复合词「市场评论的朋友」完整保留、`drain_ms=773.7 ms`。
    - `long@global` 中文辩论 35s（`5/5` 行双窗口 `bad=0`）与 `chirp_3@us` 英译中 30s（`eng 金融.mp4`，`3/3` 行双句块 `bad=0`）隔离回归正常。

## 2026-12-10 · Google Cloud Speech `chirp_3@us` 流式同传调优（预热去阻塞、`SUPERSHORT` 断句、跨片叠字消重与翻译衔接）

- 现象与根因拆解（`test video/stage5_tts/_zh/00.wav`、多样本对照）：
  - **冷启动多出 ~1.1s**：`GoogleGrpcAsr.warmup()` 原为空实现，OAuth2 Token 刷新（`2197.9 ms`）与代理 gRPC 通道建连（`388.8 ms`）延后至首段音频推流才触发，导致配置发出至首包音频入网阻塞 `833.2 ms`（Engine 冷启 `[partial]=3.721 s` vs 预热后 `2.601 s`）。此外预建流空喂 4s 静音会使 `SHORT` 首次出字退化至 `6.019 s`（保持 `independent_segments=True` 不空喂静音为 `2.323 s`），证实不能长期空流保活。
  - **断句节奏与边界叠字**：`ENDPOINTING_SENSITIVITY_SHORT` 下 `chirp_3@us` 首次出字 `2.52–2.60 s`（中文财经 35s 首字达 `6.04 s`），且出现跨 `is_final` 片段音学边界叠字（`"北极星资本完成"` + `"成了 B 轮融资..."` → `"完成成了"`）；而 `SUPERSHORT` 首次出字 `2.31–2.42 s`（财经 35s `3.24 s`）、每 `1.5–2 s` 分段吐字。
  - **翻译与字幕衔接摩擦**：`chirp_3` 以整段 `is_final=True` 为主、`is_final=False` 仅在连续无停顿 5s 节点偶发，原先一刀切套用 `stable_prefix()`/`open_tail` 会截断已确认尾词，且 `take_final()` 见 `partial==""` 过早领走半句或 `placeholder` 重复送译，触发同段多次整句重译。
- 改动与隔离约束：
  - [`google_grpc.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/asr/google_grpc.py)：
    - 保留 `self._creds` 并实装并行非阻塞 `warmup()`（`_refresh_creds()` 与 `_ready_channel()` 后台线程并发预热，`join(timeout=3.5)`）。
    - 仅在 `model == "chirp_3"` 时切换 `ENDPOINTING_SENSITIVITY_SUPERSHORT`（`long` / `short` 与 `short_mandarin` 策略保持原样）；将并发工作槽位放宽至 `range(4)`，关流宽限延至 `5.0 s`。
    - 新增 ICU 词边界感知的 `_join_final()`（仅 `chirp_3` 启用），保守消去 1–2 字跨 `is_final` 边界音学叠字（如 `"完成"+"成了"`）与英文多词重叠，保留合法双字词边界（`"今天天气"`、`"中国国家"`）与句末标点后的说话人自然重说（`"500点左右。 500点左右。"`）。
    - 新增 `fed_samples`、`is_turn_confirmed()` 与 `take_final()` 尾音保护（`chirp_3` 流未结束且无句末标点或 `tail_pending_s > 0.85 s` 时先返 `None` 等候后续定稿/关流）。
  - [`engine.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/engine.py)：
    - 新增 `_is_chirp3()` / `_is_chirp3_confirmed()`，在 `_maybe_provisional()` 与 `_offer_live_caption()` 对已 `is_final` 确认或带句末标点的文本跳过 `stable_prefix()` / `open_tail` 截尾（未确认且无标点仍保留原防抖）。
    - `_offer_live_caption()` 跳过 `chirp_3` 占位 `final(placeholder=True)`；在 `audited_zh`（中译英）单句真 `final` 清空同行草稿交主翻译队列，同时保留 `en->zh` 跨行双句配对（`PairedCaptions`）与多句 backlog 补译。
  - [`google_options.py`](file:///f:/Agentwork/itour%20rea/echobridge/src/echobridge/ui/google_options.py)：更新 `chirp_3` 及 `("chirp_3", "us")` 文案说明。
  - [`test_partial_display.py`](file:///f:/Agentwork/itour%20rea/echobridge/tests/test_partial_display.py) / [`test_interim.py`](file:///f:/Agentwork/itour%20rea/echobridge/tests/test_interim.py)：新增 7 项 `chirp_3` 单元测试覆盖 `_join_final`、`_streaming_config(SUPERSHORT)`、`warmup`、`is_turn_confirmed`、`take_final` 尾音保护及引擎去截断/字幕衔接策略。
- 验证：
  - 音质与延迟对比（`SUPERSHORT` 20ms vs `SHORT` 20ms）：`ZH TTS 00-03` CER **1.90%** vs 5.71%；`EN TTS 00-03` WER **0.00%** vs 6.15%；`verify_phase3.py` 6 组实时链路（`ZH 00.wav` / `ZH TTS 00-03` / `EN TTS 00-03` / `ZH Debate 35s` / `ZH Fin 35s` / `EN Fin 35s`）全量 `errs=[]`、`drain_ok=True`、`multi_real_finals=0`（`ZH 00.wav` 首字 `2.14 s`、首条草稿 MT `2.67 s`、CER `0.00%`）。
  - 60s 连续音频 `tools/bench_e2e.py`（DeepSeek MT）：`zh_fin_60s.wav`（zh→en）`rows=8/8`、`mt_submit=mt_publish=8`、0 失败、`R1_prefix_stable=1.0`、`L1_first_char_ms p50=3660.2`、`L3_minus_engine_ms p50=0.0`、`drain_ms=162.3`；`en_fin_60s.wav`（en→zh）`4/4` partial 行 `R1_prefix_stable p50=1.0`、`L3_minus_engine_ms p50=0.3`（注：非 ZH audit 路径停机哨兵仍带既有 `row=0 empty_text` 对账告警，本次未越界修改通用停机逻辑）。
  - 回归：`pytest tests -q` **1200 passed, 2 xfailed**（基线 `1193 passed, 2 xfailed`）；`tools/regress_all.py --quick` 合计 39 项：**通过 38，失败 0，跳过 1**（云端联网项 `--quick` 跳过）。

## 2026-12-10 · Google Cloud Speech 中译英三层移植（切段防悬空、版本对账与双窗口绘制）

- 识别与切段层（`asr/google_grpc.py` / `engine.py`）：修正 Google 中文停顿判据中 `raw_text[-1:] in "。！？!?，；;,"` 恒真导致尾词保护失效的问题（Google `long` 会在每个 interim 末尾附带临时句号），改为剥离标点后检查悬空连词与引语词（`可是/但是/因为/所以/我问/对方说…`），仅在真正长停顿（≥720 ms）或 12 s 上限时切段；`google_grpc.py` 补充 `DeadlineExceeded` 瞬断重试。
- 调度与对账层（`capabilities.py` / `metrics.py` / `engine.py`）：新增严格隔离的 `uses_google_zh_audit()`（限定 `google + deepseek/tencent_mt` 中译英，不触碰本地 `llamacpp`、英译中及其余引擎）与 `uses_caption_zh_audit()`，开启 `google-mt-*.jsonl` 逐版本与句块绘制对账；跳过 Google 占位 `final(placeholder=True)` 的瞬态句块入队，真定稿到达后清理当前及更早行残余句块任务交由主队列整行一次完成；主队列终译等待 P95 从 **14.2 ms 降至 10.0 ms**（最大从 **155.9 ms 降至 10.1 ms**），句块投递从 **175 次（committed 36）降至 140 次（committed 11）**，拦截 21 条过期草稿，`mt_fail` 从 1 归零。
- 显示层（`ui/overlay.py` / `ui/panel.py` / `ui/caption.py`）：将 MAI/Gemini 的先测高再留读、720 ms 幕帘首译快路径、超长终译缩字与 `DraftHandoff`（含 Google 占位改写及 `stream_end` 暂留保护，且不阻断已有整行终译的语义反改）统一接入 `uses_caption_zh_audit()`；`exact_caption_targets()` 禁止把英文句末标点硬贴到中文逗号切块上（修复 Row 2/5/8/13/20 前块中段译文错位跳入下一块的问题），在并非全块均已提交终译时按自然句界回落 1 对 1 完整落位并交接缩块可见槽位；新增 `_fit_held_pair()` 在终译留读期间按剩余高度预算微缩旧行字号，使已入场新行保持同屏可见，消除缩块引发的自动跟随回跳。
- 验证：同一段 172 秒 `zh-jiebian test.wav` 实时与双平台终版重放，Windows 字体主面板 **22/22**、悬浮条从 **21/22 升至 22/22**（离屏从 **16/22 升至 22/22**），悬浮条首译 P50 从 **70 ms 降至 3 ms**（离屏 **68 ms → 5 ms**），双平台已出译文回退 `…` 均归 **0**，自动跟随回跳均为 **0**；7 条非目标路径（MAI 中/英、Gemini 中/英、火山 中/英、Google 英译中）隔离快照逐字节一致；新增 `tests/test_google_zh_audit.py` 7 项专项回归测试，全量 pytest **1176 passed, 2 xfailed**。证据与逐行记录位于工作区 `_artifacts/evidence/google-zh-dec10/逐行绘制验收.md`。

## 2026-12-10 · Gemini 中译英三层移植（SMART 防丢段、版本对账与双窗口绘制）

- 识别层（`asr/gemini_transcribe.py`）：`SMART` 模式 `_smart_delta()` 新增尾部锚点与最后共享块边界匹配，修复累计全文回改早期单字或凝练旧段落导致 `len(full) < len(prev)` 时静默吞段的问题（172 秒中文辩论找回全部 3 个被吞整段、合计 200+ 字）；改用有界 FIFO `_awaiting` 队列取代 0.35 秒清除单槽位，防止「新话轮草稿先到、上一话轮定稿后到」错行归属或抹掉当前草稿；`_strip_prev_tail()` 剥离新话轮 `interim` 开头偶发回带的上一话轮句尾。
- 调度与对账层（`capabilities.py` / `metrics.py` / `engine.py` / `ui/mt_paint_audit.py`）：新增 `uses_gemini_zh_audit()` 严格隔离 Gemini 中译英路径，开启 `gemini-mt-*.jsonl` 逐版本与句块绘制对账；主队列终译排队 P95 为 12.7–13.3 ms 无须拆队，定稿到达后清理当前及更早行句块通道残余任务（防止多块旧行串行补译饿死下一行首译），句块流式请求数从 139 降至 95（committed 从 57 降至 31），丢弃 15 条过期草稿，`mt_fail` 归零。
- 显示层（`ui/overlay.py` / `ui/panel.py` / `ui/caption.py`）：复刻 MAI 的先测高再留读、720 ms 幕帘首译快路径、超长终译缩字与 `DraftHandoff` 改写暂留旧译；定稿整行终译按自然句界与中文逗号流式拆块 1 对 1 对齐（16/16 严格匹配），缩块合并时把可见槽位交接给合并后的新尾块。
- 验证：同一段 172 秒 `zh-jiebian test.wav` 实时与离线双平台验证，Windows 字体组主面板 **16/16**、悬浮条 **16/16**，悬浮条首译 P50 从 **65 ms 降至 2 ms**，已出译文回退 `…` 从 **9 次降至 0 次**，自动跟随回跳 0 次；7 条非目标路径（含 MAI 中英、Google、火山与 Gemini 英译中）隔离快照完全一致；新增 6 项 Gemini 中译英专项回归测试，全量 pytest **1168 passed, 2 xfailed**。证据与逐行记录位于工作区 `_artifacts/evidence/gemini-zh-dec10/逐行绘制验收.md`。

## 2026-12-10 · MAI 中文悬浮字幕终译绘制

- 留读按窗口实际可容纳的行判断。旧行在限定时间内等待终译绘制；下一行已有译文时可开始幕帘。幕帘中的首译先占用本行已有的译文位置，离场副本保持原样。单条双语终稿超过高度预算时，按实际折行选择能容纳全文的最大字号，下一行及拉高窗口会重新按设定字号排版。
- 同一段 27 行存档的 8 个普通遗漏行与第 8 行超长终译都恢复了跟随绘制。第 24 行首版在跟随中完整绘制，历史中错误归属的第二版可在回看中完整绘制。用原存档句子按 SDK 修正后的 24、25 行归属构造离线用例，逐行核对双窗口。证据位于工作区 `_artifacts/evidence/mai-overlay-dec09/逐行绘制验收.md`。

## 2026-12-09 · MAI 中文终译调度、逐版本对账与软切

- MAI 中文同传只保留当前显示行最新的待译草稿。单消费者先执行终译的实测中，累计 47.67 秒终译等待有 38.27 秒与在途草稿调用重叠。因此只有这一路使用 DeepSeek 时单独执行草稿。定稿保留原有版本替换、容量及排空机制，已经提交终稿的行拒绝迟到草稿。
- 每场 MAI 中文在日志目录生成独立的 `mai-mt-*.jsonl`，记录后端、原文版本、任务等待和调用耗时、发布、失败及排空。GUI 记录两个窗口译文的首次绘制及完整终稿绘制。原有延迟 CSV 继续表示结算时的快照。诊断日志只记录时间、标识、数量及错误类型。
- 中文软切识别「是因为」及重复并列结构，弱切点避开悬空虚词，Windows 系统 ICU 提供中文词界。已软切的文本在后继草稿先到时按 SDK 结果 ID 保留。对已知 SDK 真句尾早于本地软切标记的区间校正后继话轮归属。新增回归覆盖英文夹中文、连续两话轮交错及慢草稿期间终译并行完成。
- MAI + DeepSeek 实时回放同一段中文辩论前 172 秒，幕帘 soft / 720ms。无错误的改前与独立草稿版分别为 25、27 行。终译等待 P95 从 3678ms 到 13ms。后端调用 P95 同时从 2615ms 到 1124ms。27 行最新终译均到达两个窗口的字幕数据；主面板绘制了 27 行完整终稿，悬浮窗绘制了 17 行完整终稿。24 行的迟到识别归属修正在此轮之后用离线 SDK 事件验证。
- 仅补充 DeepSeek 预热及 MAI 重建音频区间诊断。七条非目标路径的离线输入、双窗口快照和队列顺序前后一致。回放、受控队列对照与逐行记录在工作区 `_artifacts/evidence/mai-zh-dec09-priority/`。

## 2026-12-08 · 翻译模型标注与语音小时单价

- 主窗口和设置页的翻译选项显示官方名称、分组标记和行尾费用图标。预置本地档显示量化规格，自定义档保留原名。选项仍按原有标识保存。百度按鉴权方式和翻译模式显示每月免费量或一次性测试量，腾讯自定义端点提示以服务方报价为准。[DeepSeek 定价](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/) · [腾讯云 TokenHub 定价](https://cloud.tencent.com/document/product/1823/130055) · [百度通用翻译定价](https://fanyi-api.baidu.com/product/112) · [百度大模型翻译定价](https://api.fanyi.baidu.com/product/132)
- 语音按时长计费的项目显示每小时单价。Azure S0 采用美国东部标准价，Google V2 注明首档及声道，Gemini 按典型 Token 用量换算为每小时估价。国内语音服务注明后付费或阶梯首档。[Azure](https://azure.microsoft.com/en-us/pricing/details/speech/) · [Google Cloud](https://cloud.google.com/speech-to-text/pricing) · [Gemini](https://ai.google.dev/gemini-api/docs/pricing/) · [豆包语音](https://docs.volcengine.com/docs/doubao-voice/billing-instructions?lang=zh) · [阿里云](https://help.aliyun.com/zh/isi/getting-started/billing-10) · [百度智能云](https://cloud.baidu.com/product-price/speech.html)
- 全量测试 1144 项通过、2 项预期失败。快速回归通过 38 项、跳过在线端到端测试 1 项。Windows Qt 验证了设置页和主面板的费用图标、悬停事件及自定义模型标识保存。

## 2026-12-08 · 识别引擎排序与费用提示

- 首页过去先列本地模型，云端选项按注册顺序排列。主面板和设置目录现共用引擎名称、顺序、分组标记和费用说明。每个识别选项右侧的圆圈感叹号可悬停查看费用，原有配置仍按引擎 ID 恢复选中项。
- 两个 Azure 免费选项注明 F0 每月额度，千问试用注明北京地域、额度和期限，本地模型注明无识别 API 调用费。[Azure Speech 定价](https://azure.microsoft.com/en-us/pricing/details/speech/) · [阿里云百炼定价](https://help.aliyun.com/zh/model-studio/model-pricing)
- Gemini 使用官方的音频输入和文本输出合计估价，Google Cloud 使用 Speech-to-Text V2 标准实时价，MAI 注明限时推广价。[Gemini API 定价](https://ai.google.dev/gemini-api/docs/pricing/) · [Google Cloud Speech-to-Text 定价](https://cloud.google.com/speech-to-text/pricing) · [Microsoft AI 模型公告](https://microsoft.ai/news-categories/models/)
- Windows Qt 验证了主面板和设置目录各 12 个识别选项的行尾图标与悬停提示。快速回归 38 项通过，1 项按快速模式跳过。

## 2026-12-08 · Gemini 重复收口与 DeepSeek 握手超时

- 11:27–11:28 的延迟日志有英文原文，同期应用日志连续记录 DeepSeek 草稿和整行翻译的 TLS 握手超时。在同一官方端点上重试默认握手仍可连续失败。使用同一代理和信任库、分别指定 X25519 或 P-256 时，两种握手都成功收到了 HTTP 响应。
- Windows OpenSSL 3.5 及以上的 DeepSeek 客户端优先使用 X25519，建连失败后用 P-256 再试一次，并复用成功的连接池。预热、流式草稿和整句终译共用此策略。证书错误、HTTP 错误、读响应超时和已开始的输出均不重发。
- 英文回放中，服务端已经定稿，本地换行又发送 `audioStreamEnd`，导致下一句的 “In this” 单独落句。去掉了换行引起的重复结束信号，保留本地停顿与停机收尾。握手期间的停顿标记现在随缓存音频按顺序补发。
- 在线回放使用当前配置的 Gemini + DeepSeek。英文医学音频前 18 秒收到 1/1 行终译，前 60 秒收到 4/4 行终译，中文辩论 15–29 秒收到 4/4 行终译。三轮回放均无错误事件，主面板和悬浮字幕条的可见字幕块均有译文。全量测试 1142 通过、2 项预期失败，离屏快速回归 38 通过、1 跳过。

## 2026-12-08 · Gemini 3.5 Transcribe Live 字幕错位与悬浮条漏译修复

**现象**：使用 `gemini_transcribe + deepseek`（`en -> zh`）实时同传时出现两个问题：
1. 主面板实时字幕原文与译文逐块错位（前一块的译文跑到后一块原文下）。
2. 主面板有译文时，悬浮字幕条长期卡在早期译文或最新可见块显示 `…`（无译文）。

**根因（仅在 `gemini_transcribe` 路径）**：
1. `setup_frame()` 未启用 `realtimeInputConfig.automaticActivityDetection`，Gemini 服务端默认长回合在连续演讲时 20–30 秒才落句（实测单行累计达 532 字 / 8 句）。
2. `gemini_transcribe` 搭配 DeepSeek/腾讯混元未接入 `uses_live_caption_units` 逐块独立送译通道，退回整行草稿流式翻译：一旦前部两句被 DeepSeek 合译成 1 句，主面板 `align_blocks()` 按句数顺延造成拉链错齿，悬浮条 `overlay.py` 因 `align_sentences(..., strict=True)` 返回空表丢弃后续全部流式草稿，且超过 360 字后整行草稿截断停发。
3. 多块场景下整行终译若发生合句/分句，`align_sentences()` 对英文 2 句一块走比例硬切会用错位切片覆盖精确的句块终译；此外中文中间结果偶尔在汉字间输出 ASCII 空格。

**隔离改法（零影响其他识别/翻译引擎）**：
1. `asr/gemini_transcribe.py`：在 `setup_frame()` 启用 `automaticActivityDetection`（`END_SENSITIVITY_HIGH`、`silenceDurationMs=500`），并新增 `_clean_cjk_spaces()` 清理 CJK 字符及中文标点间多余空格（保留英文与中英边界空格）。
2. `capabilities.py` / `subtitle.py` / `engine.py`：在 `uses_live_caption_units()` 为 `gemini_transcribe + deepseek/tencent_mt` 开启逐块送译通道，中文启用单调逗号切分（`monotonic_zh`），并在 `_offer_live_caption()` / `_live_caption_loop()` / `_read_live_caption()` / `_read_mt_stream()` 同步启用多块句块补译队列（`backfill`）。
3. `ui/caption.py` / `ui/panel.py` / `ui/overlay.py`：新增 `exact_caption_targets()`，Gemini 多块整行终译句数不匹配时不做比例硬切以保留逐块精准终译；主面板全部句块已有可读译文时与悬浮条同口径不再追加重复无原文兜底块。

**验证**：新增 `tests/test_gemini_transcribe.py` 4 项单元与离屏主面板/悬浮条对比回归测试；定向单测 `167 passed`；全量 pytest **`1130 passed, 2 xfailed`**；`tools/regress_all.py --quick` **39 项：通过 38，失败 0，跳过 1**；真实 `gemini_transcribe + deepseek` 离屏回放 `test video/eng 医学.mp4`（前 26s，`en -> zh`）与 `test video/zh-jiebian test.wav`（15–37s，`zh -> en`），主面板与悬浮条均自然分段且逐块原文/译文一致对齐，零错位与 `…` 卡死。

## 2026-12-08 · 接入 Gemini 3.5 Transcribe Live（Gemini Live API）

**需求与方案**：通过 Gemini Live API（`aistudio.google.com/docs/live-api/live-transcribe`）新增实时语音转写引擎 `gemini_transcribe`（模型 `gemini-3.5-transcribe-live`），复用现有 `websocket-client` 依赖不引入额外 SDK，按独立 `SubtitlePolicy`（`GEMINI_TRANSCRIBE_SENTENCE`）与 `uses_server_turns=True` 回合制接入管线，避免影响其它云端/本地引擎。

**改动**：
1. `netprobe.py`：新增 `ws_proxy_options(url)` 适配 Windows 系统代理（补足 `websocket-client` 不读系统代理的问题）。
2. `config.py` / `config.example.json`：新增 `GeminiTranscribeConfig`（字段含 `api_key`/`model`/`mode`/`auto_language`/`phrases`/`url`，支持 `GEMINI_API_KEY` / `GOOGLE_API_KEY` 环境变量回退）与 `AppConfig.gemini_transcribe` 独立分节（避开已退役的 `gemini` MT 键名）；纳入 `CREDENTIAL_FIELDS` 与 `redacted()` 脱敏链路。
3. `capabilities.py` / `providers.py`：注册 `gemini_transcribe` 能力（支持 9 种语言、独立策略 `GEMINI_TRANSCRIBE_SENTENCE`：`punct_end=False`、`min_silence_ms_cjk=650`、`max_segment_s=20.0`、`tail_grace_ms=1200`、`mt_accept_prefix=True`）及工厂入口。
4. `asr/gemini_transcribe.py`：实现 `GeminiTranscribeAsr`（`x-goog-api-key` 请求头鉴权、100ms/3200B PCM16 攒包、Hybrid VAD `audioStreamEnd`、二进制 UTF-8 JSON 与 Close 错误码解析、VERBATIM 与 SMART 模式增量提取、9 分钟/`goAway` 主动会话轮换与 3s `PendingAudio` 顺序补发）。
5. `engine.py`：在 `uses_server_turns` 的 `res.ended` 与 `_flush_on_stop()` 增加可选 `notify_speech_end()` 钩子，仅在适配器声明该方法时触发。
6. `ui/engines.py` / `ui/settings.py` / `cli.py` / `tools/regress_all.py`：补全设置页表单（含异步「测试连接」）、凭证包映射、`doctor` / `probe-engine` 与回归清单。
7. `tests/test_gemini_transcribe.py`：覆盖注册、配置与凭证包往返、代理解析、协议帧、VERBATIM/SMART 状态机、`goAway` 轮换、Mock WebSocket E2E、Engine 钩子与离屏 SettingsDialog 测试。

## 2026-12-08 · v0.3.7

EchoBridge：实时语音识别 + 同声传译，桌面悬浮字幕条。开会、看视频、听讲座，
边听边出原文和译文。

**这一版更新**

- 悬浮字幕条可以往回翻了：鼠标滚轮一句一句回看错过的内容，右侧新增滚动位置条，
  右下角显示「回看 第几条/共几条」，点一下就回到最新一句。
- Google 实时识别中译英修好：原文不再憋成一大段才切，译文不再整段变成 `…`，
  字幕条和主面板看到的译文一致。
- Azure MAI 长时间连续讲话不再中途卡住：停流会自动重连恢复，偏移错乱不再丢句。
- Azure MAI 中文自动补句号，短句碎片会并回上一句，字幕不再一直不封口。
- 升级照旧只替换程序文件：**你的配置、账号和凭证原样保留**。

**能做什么**

- 同声传译：中英互译为主，支持多种语言；原文边说边出，译文跟着走。
- 引擎自由组合：云端（Azure、火山、阿里、百度、Google、Qwen、腾讯混元、DeepSeek）
  与本地离线（Rumble / Qwen3-ASR + Hy-MT3）随时切换；不填任何账号也能纯离线用。
- 桌面字幕条：原文译文双行对照，字号、宽度、高度、不透明度都能调，可回看历史。
- 会议记录：按场留存、回放、导出。
- 自动更新：装过一次，之后新版本在顶栏点一下就升级。

**怎么开始**

1. 打开「设置」，填入要用的云服务账号，或导入凭证包；也可以直接用本地离线模型。
2. 主面板选好识别引擎、翻译引擎和语言方向，点开始。
3. 字幕条浮在桌面上，随时拖动、调整。

## 2026-12-08 · 悬浮字幕右侧滚动位置条与回看位置计数

**改法**（`ui/overlay.py`）：
1. 新增轻量级右侧垂直滚动指示条 `_OverlayScrollBar`（默认 4px 细胶囊、悬停/拖动展开到 6px），仅在内存历史超出当前屏可显示行数时出现；跟随最新时为半透明白色贴底，回看时切换为与回看徽标一致的琥珀色并按当前可见区间在总历史中的比例精准定位。
2. 支持直接点击轨道或拖动滑块跳转历史位置（`scroll_to_ratio()`），拖到底部自动恢复跟随最新；右侧留出 6px 边距，不遮挡右边缘窗口缩放，也支持在指示条上直接滚轮翻页。
3. 回看提示条升级为 `回看 <当前>/<总条数> · 点此回最新`，并自动避让右侧滚动条。

**验证**：新增 `tests/test_overlay_scroll.py` 2 项（显隐/滑块位置/徽标计数与避让、点击与拖动跳转/回底恢复跟随），离屏截图核验实时态与回看态排版；全量 **1105 passed / 2 xfailed**；界面回归 **39 项 38 通过 / 1 跳过**。

## 2026-12-08 · Google 中译英隔离修复：原文长段积压不分段 + 句块译文丢失

**现象**：Google 实时识别（`long` 中文 + DeepSeek 中译英）在连续讲话时出现两个问题：
1. 原文持续积压 5–8 句（实测单段长达 24 秒、134–198 字）才切段，满屏逗号不分段。
2. 过程里前序句块译文频繁丢失变 `…`（主面板为空），落句后又因句数对不上追加一整段无原文的大块译文。

**根因（全部位于 Google 专属路径）**：
1. `GOOGLE_CHUNK` 共用英文的 `pause_window_s=14.0`（硬兜底 `6+14+4=24s`），且连续讲话气口门槛要求 `420ms`（实测快语速中文辩论 20 秒内自然气口仅 `180–350ms`），同时对中文套用了 `open_tail()` 把句末「的」判成未完句，拖满 24 秒才强切。
2. `subtitle.live_caption_units()` 超过 48 字才回退到前一个逗号切分，导致前一块字数突然回缩（如 `45→38` 字），已上屏的句块译文 `translation_fits` 不再是前缀，当场清成 `…`。
3. `engine._offer_live_caption()` 只译最后一块 `units[-1]`，前序句块一旦切分回缩、跳块或被识别器改字，以及新段开口后才到的上一行多块真定稿，均不再补译；落句整行译文因英文句数与中文逗号块数不一致，`align_sentences(..., strict=True)` 返回空表，造成前序块永久 `…` 并追加无原文大块。

**隔离改法（严格限定在 Google，零影响 MAI / 火山 / 阿里 / 百度 / Azure / Qwen / 本机模型）**：
1. `capabilities.py`：`SubtitlePolicy` 新增可选字段 `pause_window_s_cjk`（默认 `0.0`），仅在 `GOOGLE_CHUNK` 设为 `4.0`（英文仍保持 `pause_window_s=14.0`）。
2. `engine.py`：仅在 Google 独有的 `if self._pol.pause_window_s:` 分支下为 `self._rows.cjk` 收紧气口阈值（`260/180/140ms`）、硬切上限 `12.0s`，且不被中文句末「的/们」或已有标点拦住；英文分支逐字不变。
3. `subtitle.py`：`live_caption_units()` 仅对 `google` 非 `short` 中文改为单调切分（`>=24` 字的逗号后出现新字即切出前一块），前一块只增不减、已翻前缀永不失效。
4. `engine.py`：`_offer_live_caption()` / `_live_caption_loop()` 仅对 `provider == "google"` 维护 `_live_caption_backlog` 与按 `(row, index)` 记账的 `_live_caption_sent`，补齐已封口、被改写及跨段迟到的多块真定稿句块，单块与非 Google 路径完全不变。
5. `ui/panel.py`：`_caption_blocks()` 仅对 Google 与 `overlay.py` 保持同口径——全部句块已有可读译文时不再追加重复的无原文整行兜底块。

**验证**：同一段 35 秒 `zh-jiebian test.wav` 真 Google `long` + DeepSeek 中译英实时回放，从改前「1 段 24.9s / 134 字、2 块永久 `…` + 461 字无原文块」变为「5 段 6–9s / 9 块（9–33 字）、悬浮条与主面板 9/9 块全部对齐有译文、零 `…`、零无原文重复块」；新增 5 项 Google 专项与隔离测试；全量 **1103 passed / 2 xfailed**；界面回归 **39 项 38 通过 / 1 跳过**。

## 2026-12-08 · Azure MAI 连续识别停滞自愈 + 偏移归零/交接点修复

**现象**：MAI 中译英连续播放辩论音频（`zh-jiebian test.wav`）约 1 分 20 秒后出现原文停滞
约 24 秒不输出，直到暂停播放触发 3 秒静音超时才以中间结果占位落句（`latency_20261207.csv`
第 12 段 `finalize_ms=3031.1ms`、`exact_ms` 为空）。

**根因**（`asr/azure_speech.py`）：
1. `AzureMaiSdkAsr` 绕过了父类的 `_abs_offset()`，直接裸算 `result.offset / 10000.0`。
   一旦 Azure Speech SDK 底层发生重连导致偏移归零，1 分 20 秒后的新定稿全部小于当前
   `_seg_marks`，被 `_late_owner_locked()` 判给早已关闭并移出 `_awaiting` 的旧段静默丢弃。
2. `_on_recognizing()` 对无时间戳草稿按首次 `_draft_start_ms` 归属且同时要求 `not result.duration`。
   当下一句草稿先于上一段 `take_final()` 到达且交接点 `_handoff_ms > _draft_start_ms`（或
   某帧 `offset=0, duration>0`）时，整句后续草稿被 `_late_owner_locked()` 永久反锁。
3. 未监听 `session_stopped`，瞬态 `canceled` 只报错不重连，且持续有声但服务端静默停流时
   没有看门狗触发重建，只能干等到用户暂停。

**改法**（`asr/azure_speech.py`）：
1. 新增 `_abs_mai_offset_locked()`：偏移倒退超 5 秒判定为底层重连归零，按
   `sent_ms - raw - dur` 并夹住当前段起点推进 `_offset_base`；无偏移草稿只判 `offset <= 0`。
2. `set_segment()` 在交接新段时将未退休合成草稿的 `_draft_start_ms` 前移对齐到新段起点；
   `_on_recognizing()` 对当前活跃段的未退休合成草稿也不允许跌回段起点之前。
3. 监听 `session_stopped` 与非 401/模型名硬错的 `canceled`，并增加有效语音停流看门狗
   （RMS ≥ 0.005 累计 10 秒无新文本/定稿，8 秒冷却、连续静音 2.5 秒清零）；触发后在后台
   线程重建 `PushAudioInputStream + SpeechRecognizer`，代次守卫隔离旧回调，重建期间用
   `PendingAudio` 缓存最近 3 秒音频并按 FIFO 补发给新流、对齐 `_offset_base`。

**验证**：新增 `test_azure_mai_streaming.py` 4 项（偏移归零、交接点防反锁、有声停流看门狗/
静音不误触发、后台重建音频补发与 401 不重连）；8 秒真 Azure Speech SDK 1.53.0 烟雾测试通过；
全量 **1098 passed / 2 xfailed**；界面回归 **39 项 38 通过 / 1 跳过**。

## 2026-12-07 · Google 识别时悬浮条漏译文（主面板有、字幕条 `…`）

**现象**：Google 做识别模型时，有时悬浮字幕条整行只剩 `…`，主面板同一行的实时翻译
却已经出来了。

**根因**：字幕条在**事件入口**多拦了两道主面板没有的闸（`ui/overlay.py::apply_event`）。
1. 送译正文（`cover_text`）已经不是当前正文前缀 → 整条丢掉。Google 的中间结果会
   改写正文（人名 "Kapetsky"→"Kepetsky"、数字补齐），译文晚到一步就必然对不上。
   主面板非句块链路（百度等）没有这道闸，`align_blocks` 会按当前正文把译文摊开。
2. 整行译文按句数拆不动（模型合句 / 译文句数和原文对不上）→ 整条丢掉。主面板
   `_caption_blocks` 这时把整行译文**单独挂一块**，字幕条原来一行都不显示。
   Google + DeepSeek/腾讯 走按句块送译，这一刀砍掉的正是"这一行唯一的那条译文"。

**改法**（`ui/overlay.py`）
1. 第 1 道闸按主面板口径收窄：本地 MT / Azure / 按句块送译（腾讯、DeepSeek）照旧
   拒收（主面板这三条同样不认，`covered_units` 直接置空）；其余云端 MT 只在**屏上
   已有可读译文**时让路（保留仍有效的旧译），屏上空着必须收下。
2. 第 2 道闸只在"收下会把屏上**上一版整行译文**拆出来的块抹掉"时才拦
   （`caption_target` 只保得住句块译文 `_dst_parts` 和流式预览）；屏上只有句块译文
   或空着时一律收下。
3. `_reflow` 新增**整行兜底块**：`align_sentences` 给空表、且有块缺译文时，追加一条
   「只有译文」的块（与主面板 `_caption_blocks` 的兜底同口径）；逐块都已有可读译文
   时不重复挂，免得白占一格。
4. 顺带修掉一处竞态：`_apply_stream_preview` 用 `_visible_ids` 判「这一行在不在屏上」，
   而 `_visible_ids` 只在 `_flush_layout`（16ms 定时器）里更新——刚建出来的行还没登记，
   这时到达的**上一行流式预览被整条丢掉**（Google 一句一行，上一行的预览经常在新行
   开口后几十毫秒才到）。改成 `_block_may_show()`：布局/重排还在排队就按「可能上屏」
   放行，排完由 `_reflow` 决定显示与否。

**验证**：新增 `tests/test_overlay_translation_parity.py` 5 项（句数对不上、中译英拆不动、
改写后译文才到、句块译文不被抹掉、预览撞布局窗口）；离屏对比探针 6 个场景两个视图
逐块一致；全量 **1086 passed / 2 xfailed**；界面回归 **39 项 38 通过 / 1 跳过**。

## 2026-12-07 · 悬浮字幕滚轮回看（翻回之前那一句）

**现象**：字幕条只显示最近 1–6 段，直播时错过一句就只能回主界面字幕流里翻，
投屏/全屏看片时主界面还是藏着的，等于没处找。

**改法**（`ui/overlay.py`）：
1. 滚轮一格（`WHEEL_STEP=120`，触控板小增量累加到一格）翻一句。翻回去之后
   **不再跟随**：新字幕照常进内存但不上屏，屏幕钉在锚点那一句。滚到最底或点
   右下角「回看中 · 点此回最新」恢复跟随；右键菜单另有「回看上一句 / 回到最新一句」。
2. 窗口以「锚点行」结尾；锚点被裁掉或撤回时按 `_review_hint` 夹住，不会跳回直播尾部。
   翻到最顶时把锚点夹在 `history-1`——否则钉在第 0 行时窗口只剩一句。
3. 内存留存 6 段 → `SCROLLBACK_SEGMENTS=200`（只影响隐藏行，不影响屏上段数）；
   隐藏行改成**延迟渲染**：`SubtitleRow.stale` 标记 + `_sync_metrics()` 只重排可见行，
   滚回到它时 `_ensure_rendered()` 补排。不这样做，留 200 段后拖边框会明显卡顿。
4. 回看分支不走「等迟译」保持窗口与幕帘（那两条只服务"跟着最新"），并给底部留出
   提示条高度，内容不被压住。
5. **滚轮落在内容区/按钮上不会冒泡到字幕条**（事件目标是 `frame`/`QPushButton`，
   默认实现 ignore 后不向父控件传播）——给 `frame` 及其全部子控件装事件过滤器。
   `view` 带 `WA_TransparentForMouseEvents`，它下面的行不会被命中，无需安装。

**验证**：新增 `tests/test_overlay_scroll.py` 10 项（含按真实命中投滚轮）；
全量 **1081 passed / 2 xfailed**；界面回归 **39 项 38 通过 / 1 跳过**。

## 2026-12-07 · MAI 中文定稿补标点 + 短碎片合并

**现象**：MAI 中译英时中文原文一行 141 字没有句号，字幕永不封口；短句被切成
「所以我刚才我们也讲就是说」这种半句，各自独立成行、各自送译。

**根因**：MAI 中文 `recognized` **服务端不给标点**（英文给）。`recognizing` 偶尔带
标点，定稿反而全丢。实测服务端开关逐个试过，全部无效：`OutputFormat.Detailed`、
`RequestPunctuationBoundary`、`RequestSentenceBoundary`、`SegmentationStrategy`、
`enable_dictation()`、`PostProcessingOption`、词级时间戳；`2.5` 模型名服务端不认；
换 region 是 401（凭证只对 eastus2 有效）。

**改法**（`asr/azure_speech.py`）：适配层本地补两件事。
1. `mai_finish()`：只给中文定稿补 `。`；已有句末标点、停在逗号/顿号上、英文一律不动。
   定稿出口与迟到 sink 改写都过这一道。
2. 短碎片合并：≤20 字且末尾无句末标点的中文句段先挂起，等下一条并成一条再交，
   最多等 1.2 秒；挂起期间照常上屏。落句/停机强制放行，不会卡住。

**验证**：75 秒中文样本落句 11 条，无句末标点从 10 条降到 0；12 字碎片并入上一句。
全量 1071 项通过、2 项预期失败；界面回归 39 项 38 通过 / 1 跳过。

## 2026-12-07 · v0.3.6

EchoBridge：实时语音识别 + 同声传译，桌面悬浮字幕条。开会、看视频、听讲座，
边听边出原文和译文。

**这一版更新**

- 新增「设置 → 凭证包」：一整套云服务账号可以一键导入、导出，不用再逐项填写。
- 千问 3.1 流式识别重写：长句不丢句、原文不跳字，译文不再"缩回去再长出来"。
- 导入后自动生效：引擎即时重启，不用退出程序。

**能做什么**

- 同声传译：中英互译为主，支持多种语言；原文边说边出，译文跟着走。
- 引擎自由组合：云端（Azure、火山、阿里、百度、Google、Qwen、腾讯混元、DeepSeek）
  与本地离线（Rumble / Qwen3-ASR + Hy-MT3）随时切换；不填任何账号也能纯离线用。
- 桌面字幕条：原文译文双行对照，字号、宽度、高度、不透明度都能调。
- 会议记录：按场留存、回放、导出。
- 自动更新：装过一次，之后新版本在顶栏点一下就升级。

**怎么开始**

1. 打开「设置」，填入要用的云服务账号，或导入凭证包；也可以直接用本地离线模型。
2. 主面板选好识别引擎、翻译引擎和语言方向，点开始。
3. 字幕条浮在桌面上，随时拖动、调整。

## 2026-12-07 · 千问 3.1 流式识别：丢句、跳动、译文回缩

素材 `test video/eng 医学.mp4`（英文 304s）与 `ch-金融.mp4`（中文 576s），各切 75 秒
原速回放，翻译用 DeepSeek。

**现象**：75 秒英文只落 2 句，36 秒之后一个字都没有；原文中间结果出现
`Kapetskyhe cardiology` 这类拼接污染；译文每隔一秒「缩回去再长出来」。

**根因（三条，互相独立）**

1. **丢句**——适配器按 `owner_of(begin_time) == _cur_seg` 过滤中间结果。服务端按自己的
   `max_sentence_silence`（默认 800ms）断句，本地 VAD 要 1050ms（英）/ 650ms（中）才收口，
   **服务端总是先断**，下一句的 `begin_time` 必然落在「服务端已收口、本地还没开新段」的
   静音里，比本地段标记早 480–1610ms（实测段标记 14820 / 句起点 13210、36000 / 35520、
   66000 / 65390）。于是第 2 段起每一句的 partial 都被整条丢掉，定稿也被判给上一段当迟到
   改写。`begin_time` 本身也不稳定，同一句里会变（27930 → 28090 → 28130）。
2. **拼接污染**——`_current_text()` 走基类 `merge_overlap`，纯字符串相加，英文接缝没有
   空格（`…treatment.Whether you're…`），界面认不出句末，一行一路长到底。
3. **译文回缩**——每条翻译请求都从整段原文的第一个字重新流一遍，新一轮的头几个切片必然
   比屏上那版短。上一轮已流到「胆固醇沉积或斑块几乎总是罪魁祸首」，新一轮头两片只有
   「胆固醇」「胆固醇沉积」，直接发出去屏幕就缩回去。

**改法**

- 适配器改成**回合制**：`uses_server_turns = True`，一句服务端句 = 一个回合 = 一段一行，
  `take_sentence_flag()` 报「有定稿待取」，`take_final()` 一次交一个回合。没有待取回合时
  把当前这一截交出去并记下已交付到哪，服务端随后补全时剩下的作为下一个回合交出去。
  归属不再看 `begin_time`，也**不碰 `RowAssembler` 的拼行与前缀剥离**。
- 字幕策略单独一份 `QWEN_CLOUD_SENTENCE`（原来借用 `ALIYUN_SENTENCE`）：
  `punct_end=False`、`min_silence_ms_cjk=900`、`max_segment_s=20`、`mt_accept_prefix=True`。
- 引擎新增 `_preview_regressed()`：流式预览切片若比屏上那版短且是它的前缀就压住不发，
  等流过再换。只压预览，完整响应照常发布，不会吞掉任何一条译文。

**试过并回退的三条**

- *让没定稿的句子跟着当前本地段走*（交给引擎按前缀剥离）：服务端一句跨 20 秒、本地切
  三四段，句子被搬到新段后 `take_final` 把整句再交一遍；服务端一改写句中措辞就剥不动，
  中文 75 秒里同一批内容出了两轮行。
- *一句只归第一次出现的段、增长走迟到改写*：中文按标点切行的 `_publish_final_phrases`
  被连续喂增量文本，产出 `在我们炒一股的时候今年夏天有一部非常牛逼的电影…` 这种串行。
- *在适配器里按真句末再切细*：量化后发现切出去的那片字有 **15.9%** 会在服务端随后的
  定稿里被改写（`the cardiologist`→`a cardiologist`、`CADAD.`→`CAD.`、
  `develop.`→`develop,`），切了就是永久错字。**所以断句只认 `sentence_end`。**

**服务端参数：试过，不采纳**。`vad_model=near_meeting_16k` 英文改写跳变 30→24，
中文反而 22→25 且句数 6→8；`max_sentence_silence=500` 句数 7→8、平均句长 10.87→9.31s；
`multi_threshold_mode_enabled` 无变化；送包粒度 20ms→100ms 改写污染 834→726 字。
差异都在噪声内且中英方向相反，所以两个旋钮默认不传，做成 `dashscope.asr_vad_model` /
`dashscope.asr_sentence_silence_ms` 留空即走服务端默认。

**遗留**：服务端中间结果的「粘连」（`Kapetskycardiologist` → 1 秒后整句重解码纠正）
是模型行为，适配器只如实交出纠正后的版本。实测一句 8–27 秒，行偏长；行内靠草稿译文
边说边译。要更细的行只能等服务端给出句级 `sentence_end`。


## 2026-12-07 · 修复 MAI 从第二段开始等到句末才出字幕

用 `test video/eng 医学.mp4` 的音轨原速送入 MAI Speech SDK，翻译使用 DeepSeek。改动前，第二段和第三段都有 SDK 中间结果，但主面板和悬浮窗直到定稿才显示。实测 MAI 的中间结果偏移和时长都为零，旧逻辑把它们归到了已经结束的第一段。

MAI 现在按 SDK 结果 ID 关联同一段的草稿和定稿，缺少时间戳时记录该 ID 首次出现时已送入的音频位置。迟到的旧草稿会被丢弃，上一段定稿到达时会保留已收到的下一段草稿。同步修正 SDK 取消事件的读取方式，以便在服务报错时显示错误码。

32 秒样片中，两处字幕视图在视频第 4.88 秒显示第二段英文，第 5.57 秒显示中文，第 13.07 秒收到该段定稿。排查中试过调低 SDK 稳定阈值和切换翻译草稿路径，两项均已撤回。

首轮整片回放只收到 28 段识别定稿，最后一段对应音频约 3 分 07 秒，中断原因未确认。第二轮原速播放至 5 分 04 秒，48 条 SDK 定稿与引擎逐条一致，本地丢帧为零。两处视图均在定稿前显示了 48 段英文、44 段中文。最终交付 47 段中文，第 7 段 DeepSeek 读取超时，最后一段中英文均已上屏。全量测试 1027 项通过，2 项为预期失败。

## 2026-12-05 · 移除 Azure MAI Foundry 预览入口

当前配置没有 Foundry 端点和部署名，应用启动检查无法建立预览会话。移除该识别引擎、独立设置字段及命令行探针。保留已实测的 Azure MAI Speech SDK。读入旧配置时，有完整 SDK 配置的用户切到 SDK，其他用户使用默认识别引擎。

## 2026-12-05 · Azure MAI Speech SDK 字幕重复和丢尾

**现象**：中文 12.17 秒样本的一条 SDK 定稿上屏前生成了 13 条本地定稿，开头重复且尾句缺失。英文 10.85 秒样本把临时结果 `Goodbye.` 保留成独立字幕，末尾的 `next month` 未取代早期识别结果。

**根因**：MAI 沿用 Azure Speech 的本地短停顿和强制切段策略。同一个 MAI 话段的累积中间结果被陆续送出为定稿，迟到的 SDK 全文无法修复已经切开的字幕行。

**改法**：MAI SDK 使用自己的字幕策略，保留当前话段的可改写草稿，以 SDK `recognized` 确认句段。按 SDK 音频偏移交接下一段，停止时排空已确认句段，迟到定稿按原段补写。

**验证**：在 Azure MAI 上按实时速率投喂项目中英文样本，并以本地 HY-MT3 做双向同传。两个视图逐块核对一致，样本播完立刻停机仍保留完整尾句。主面板与悬浮字幕截图由该轮实际事件离屏回放生成。

## 2026-12-05 · 事故：公开安装包里带着云服务凭证

**现象**：v0.3.5 首次发布（仓库同一时间转公开）后确认：安装包内嵌了整份 `config.json` 与
`secrets/ecobridge-*.json`，包含 9 家云服务的 17 项凭证。

**处置**：删除该 Release 资产（匿名下载已 404），本地同版安装包一并删除；含凭证的功能代码未受影响。

**根因**：`tools/build_internal.py` 的 `prepare()` 把开发机 `config.json` 原样写进 payload，
并且在 `google.service_account_file` 存在时连同服务账号 JSON 一起复制。打包脚本既没有脱敏步骤，
也没有出包前的检查——安装包曾经只在自己机器上用，转公开分发后这条路径就成了泄密通道。

**改法**：
- `config.clear_credentials()` 按 `CREDENTIAL_FIELDS` 单一清单清空凭证（本次 17 项），返回字段名、不带值；
- `prepare()` 不再复制 `secrets/`；新增 `secret_leftovers()` 兜底扫描（名字含 key/secret/token/password
  且值不短），发现残留直接拒绝出包；
- 出包时写 `*.exe.json` 标记（`sanitized: true` + 已清字段）；`release_github.py --skip-build`
  看不到标记就拒发，避免复用手工遗留的旧包；
- 补 `tests/test_build_sanitize.py`。

**验证**：重建后审计 payload 2409 个文件，凭证值命中 **0** 处，`secrets/` 目录不存在。

**教训**：安装包的 payload 属于"公开产物"，任何从开发机直接复制的配置文件都要先脱敏，
并把检查放在构建链里，而不是写在文档里靠人记得。

## 2026-12-05 · v0.3.5：客户端自更新

**现象**：每发一版都要把安装包发给用户、让用户卸载重装；配置和凭证虽然能保留，但流程本身要人盯着。

**改法**：安装版启动 3 秒后在旁路线程查公开仓库的 `releases/latest`，只认正式版。
发现新版本时顶栏出现「新版本 vX.Y.Z」，点开确认后自动下载 → 校验 sha256 → `/SILENT` 覆盖安装 → 安装脚本拉起新版本。
设置页新增「更新」栏目：开关自动检查、手动检查、立即更新。`update.check_on_start` 与 `update.feed_url` 进 `config.json`。

**判据与边界**：
- 版本比较只取数字段（`v0.3.5`、`0.3.5-beta` 都算 `0.3.5`），同版本/旧版本一律不提示——否则每次开机都催升级。
- 下载先写 `.part`，sha256 对不上就删掉并报错，**绝不执行校验失败的包**；取消也不留半截文件。
- 会中不弹更新框（同传正说着话，模态框等于打断记录），只亮顶栏入口。
- 安装器用固定 `AppId` 原地升级，`config.json` / `secrets\` 由 `internal.iss` 守护。
- `[Run]` 新增 `Check: WizardSilent and IsUpgrade` 一行：`/SILENT` 会跳过带 `skipifsilent` 的 postinstall 行，没这一行装完程序不会自己回来。
- 更新源必须是**公开**仓库：私有仓库的 `releases/latest` 需要令牌，客户端不能内置可写令牌。v0.3.5 起仓库转公开。

**结论**：`pytest` 1012 passed / 2 xfailed；快速回归 38 项通过（跳过 1 项云端联网）。
**0.3.0 及更早的安装版没有更新器**，需要手动装一次 0.3.5；之后每次发版都走顶栏一键更新。
发版步骤见 `docs/发布与自动更新.md`，一键脚本 `tools/release_github.py`。

## 2026-12-05 · 模型参数使用加减按钮

本地识别和翻译的数值参数在输入框右侧显示独立的「−」「+」按钮。按钮沿用原有步长和取值范围，按住可以连续调整，输入框也可以直接编辑。已在日夜主题下逐个检查按钮的显示和点击行为。

## 2026-12-05 · 会议记录显示系统本地时间

会议列表、详情及新记录中的字幕使用本地日期和时间，精确到秒。字幕另存录音偏移供点击定位，暂停后继续的时间戳包含实际暂停间隔。旧记录的字幕继续显示录音偏移。

## 2026-12-04 · Logo 随日夜模式切换

白天显示原版彩色 Logo，夜晚显示已有的单色版本。侧栏和窗口图标共用当前模式的图像，跟随系统或定时切换时同步更新。

## 2026-12-04 · 会议管理紧接引擎

将「会议管理」移到左栏「引擎」正下方。「会议记录」右侧的保存开关改名为「启用」，历史窗口的空状态提示同步更新。

## 2026-12-04 · 侧栏会议管理与按钮对齐

移除品牌下方重复的「同传面板」，将「会议记录」和保存开关并排移到侧栏最下方的「会议管理」。顶部两个操作统一为 122 × 38，使用相同的 13 px 常规字体。运行日志和设置按钮按汉字可见字形与图标居中。已在日夜主题、默认和最小窗口下核对图文对齐，并检查了历史窗口和保存开关的点击行为。

## 2026-12-04 · 主面板操作位置与语言选择

将开始及暂停按钮放在右上角最右侧，左邻的「悬浮字幕」与它等高。把「阅读设置」移到右下角延迟指标行末。左栏以「语言」统一标注语向，选中的语言在框内居中，同传模式下仍可互换语向。已在默认和最小窗口尺寸下检查按钮对齐、阅读弹层与语言切换。

## 2026-12-04 · 柔化字幕工作区与导航交互

面板原先用悬停描边和侧栏竖线区分控件。改用固定宽度边框、轻微的渐变光晕和带圆角的字幕区。阅读设置去掉箭头，滑块放在有边框的四行弹层内，段距显示像素值。

识别与翻译菜单用显示器和云朵标记分组，按日夜主题调整图标对比度。设置树的分组文字支持单击展开或收起。用 Qt 鼠标事件检查了分组文字、原生小箭头、两种主题的弹层和滑块。

## 2026-12-04 · 紧凑同传面板、外观和会议记录

模式、输入、语向及引擎集中在左栏，开始或暂停与悬浮字幕并排。字幕流去掉重复标题，默认原文 14 px、译文 17 px，字号与段距可调。设置支持白天、夜晚、跟随 Windows 和自选强调色。主窗口采用原标志的单色版本。

实时字幕只保留有限的屏幕历史。新增默认关闭的会议留存，采集回调将原声交给后台写盘，暂停后继续沿用同一份记录，等停止排空后再发布 WAV 与带时间戳的双语正文。中途关闭会放弃当场留存，已完成的会议可在独立窗口回看。

全量测试 1001 项通过、2 项预期失败。快速回归 38 项通过，跳过云端联网项。使用合成音频验证了开关、暂停续录、末句译文、历史定位和设置持久化。测试会话没有音频输出设备，未验收扬声器出声。

## 2026-11-30 · v0.3.0 内部安装包改为原地覆盖升级

**版本**　`__version__` 0.2.0 → 0.3.0，重新出包；内容与 0.2.0 之后的全部改动一致。

**安装包三处改动**（`tools/internal.iss`）

1. **原地覆盖**　`AppId` 保持 `EchoBridge.Internal`，补 `UsePreviousAppDir=yes`、`DirExistsWarning=no`、`CloseApplications=yes`：升级沿用上一版目录，不再让用户挑路径（选了新路径就成了两份安装、凭证分家）；覆盖前由 Restart Manager 关掉正在运行的 `pythonw.exe`，否则被占用的 Qt DLL 与 `*.pyd` 删不掉。新增 `[InstallDelete]` 先清 `{app}\src`——旧模块（如已下线的 `sherpa_online.py`）和运行时生成的 `__pycache__` 不会随新版本消失，留着会让 Python 读到旧字节码。
2. **凭证保留**　`config.json` 与 `secrets\*` 仍是 `onlyifdoesntexist`（缺失才写、不覆盖用户自己换的服务账号），新增 `uninsneveruninstall`，卸载也留着。另在 `PrepareToInstall` 里加了一条迁移：上一版装在别的目录时，先把 `config.json` 和 `secrets\` 搬进新目录再装。
3. **升级不再弹配置窗**　`[Run]` 按 `IsUpgrade` 分流：升级与静默安装只跑 `model_setup --apply`（`runhidden`，状态栏提示），首次安装才打开配置窗口。升级后直接勾选启动即可。

**验证**（真机，`F:\_ebtest` 基线→覆盖）

- v0.2.0 静默装到 `F:\_ebtest\EchoBridge`，向 `config.json` 写入 `deepseek.api_key=sk-SENTINEL-030`、`volc.access_token=TOKEN-SENTINEL-030`、`ui.overlay_font_px=33`，并埋入 `src/echobridge/asr/sherpa_online.py` 与 `__pycache__/stale.cpython-311.pyc`。
- 再装 v0.3.0（不带 `/DIR`）→ 目录仍是原目录（`InstallLocation` 复用），`__init__.py` 变 0.3.0，两个陈旧文件均被清掉，三处哨兵值原样保留，`secrets/google-service-account.json` 在，`--apply` 把 `llama_bin` 重指向新目录、识别/翻译模型路径全部解析到 `F:\ollama model`。
- 全新安装（`F:\_ebfresh`）：16 个凭证字段、服务账号、模型路径齐全；卸载后 `config.json` 与 `secrets\` 都保留。
- 已装程序冒烟：`runtime\python.exe -c "import echobridge"` 版本 0.3.0，`AppConfig.load()` 正常，UI 模块可导入。

| 发布文件 | 大小（字节） | SHA-256 |
|---|---:|---|
| `EchoBridge-v0.3.0-Windows-x64-Internal-Setup.exe` | 93,695,550 | `BEC686B1C9A9E79DC8F0FE300EF4DF632FFA9A73D5B64770B43B0BDB1746137E` |

> 构建机原先没装 Inno Setup，本次在 `F:\Agentwork\tools\InnoSetup6` 装了 6.7.4（用户级），`build_internal.py` 的调用方式不变。
> 遗留：从 0.2.0 升上来的那份 `secrets\` 是 0.2.0 的安装日志登记的，卸载时仍会被删（0.3.0 自己装的文件不会）；重装会自动补回。

## 2026-11-30 · 英文跨识别段两句一块

- 英文句块改用无去重拼接。原文复说或第二句复用第一句开头时，显示与送译均保留完整文本。
- 相邻独立行可以共用一个显示块。前一句须已确认并收口，下一句可仍在增长；前一句的确认迟于下一句的预览时也可以配对。识别、导出、整行翻译保留各自的行号与版本。修订或撤回其中一行时，两个窗口重新核对对应原文。
- Google / 火山英译中走实时句块送译时，可将配对的两句一起送译。跨行合译在完整响应抵达后更新，两个原文都须匹配。用于记录单行延迟的绘制探针跳过跨行合块，以免把合译归入首行的版本。
- 英文两句同块、终译合成一句时，悬浮条可整块接收译文。Azure 等待译文时按英文两句分块，收到译文后按双语证据对齐。
- 离屏回归覆盖复说、跨段独立定稿、第一句迟到确认、两句先后修正、迟到合译、撤行和 Azure 待译状态。本机回放英文测试音频 100.6 秒，Rumble2 Flash 产出 12 条原生定稿，停机排空。取前 24 秒接本地 HY-MT3，3 条独立定稿和 3 条终译在两窗均排为 2 块，原译文分别一致。本轮未测线上供应商的实际译文回退率。

## 2026-11-30 · 「悬浮条某段译空了、主页有译文」：两个视图的译文闸门对齐

**用户反馈**：英医学素材实跑时，个别块悬浮字幕条是 `…`，主面板同一个块有译文。

**复现**（`test video/eng 医学.mp4` → 304 秒，`rumble2_flash` + `deepseek` 英→中，
事件流 1068 条，两个视图实时回放、每 70ms 采样）：共 9 次分歧，最长 1.41 秒。
面板那边的文字一看就是**上一句的译文**（例如 "The symptoms, diagnosis, and treatment"
下面是"谁会得？"、"If a close relative would" 下面是"最后，"）。

**三条根因，都在这两条链路的"闸门"不一致**：

1. **主面板借译**（`align_blocks` 的比例分配）。译文比原文短时按长度比例切，
   把上一句的译文切半段挂到还没翻到的块上。改为按 `cover_text` 限界：
   超出它覆盖范围的块留空；草稿（还在流）比原文短时按块内句数往前发，
   **只有终稿**（模型合句）才按比例摊开。
2. **悬浮条整行消失**（`is_prefix_version` 卡住整条译文）。识别器把 "Kapetsky"
   改成 "Kepetsky" 这种改字，送译时的原文不再是当前正文的前缀，
   `_reflow` 整个分支被跳过 → 每一块都 `…`。改为：不是前缀也照常按当前正文
   分块摊开，只是不再逐块核"块内文字逐字对得上"。
3. **逐块前缀核对误杀**（`_translation_fits`）。改字时这条核对必然失败。
   现在只在 `cover_ok`（原文没被改字）时才做——火山"2 词以内的短译文不许挂到
   更长的原文上"这条保护照旧生效（`test_volc_ambiguous_short_translation_...`）。

**没动的**：行级"版本变旧且不是续写就清译文"（`RowOrderGuard.note_source`）保持原样——
那是"不要用旧译文配新正文"的最后一道闸门，清掉之后下一条草稿 0.3–0.5 秒就回来。

**验证**：同一事件流实时回放，分歧 **9 → 5 → 0**；末态 41 段逐块比对
（原文/译文句数、块文本）全一致；单测 989 passed / 2 xfailed；
离屏全功能回归 39 项 38 通过 / 1 跳过。回归里两条"每块一句"的旧断言改成
按 `caption_unit_sentences` 推导（中文本 1 句、英文本 2 句）。

---

## 2026-11-29 · 悬浮字幕优先保留设定字号

旧版在原文、迟到译文或历史段落放不下时，会一起缩小原译文字号。现按窗格尺寸和用户设置的比例排字，从最新段向前逐段量高，空间不足时先移出较早段落。单段过长时显示末尾几行，保留完整文本供拉高窗格时重新排版。回归用例覆盖了译文在同一段内变长、两种字号保持稳定、拉高后恢复历史和长句离场动画。

## 2026-11-29 深夜 · 英文本两句一块（断句频率减半）

**需求**：英文讲者语速快、停顿不规律，一句一断时上一句刚上屏就被下一句顶走，
上下接不上；识别器再一改写句界，这一块的译文就得整块重发（"译文一直回退"）。
原来「一句就断」是有意的（块边界落在句号上，两个视图才对得齐），
现在放宽到**两句就断**。

**唯一事实源** `subtitle.caption_unit_sentences(cfg)`：`mt.source_lang == "en"` → 2，
其余（中文/粤语/日韩）→ 1。`textflow.BLOCK_SENTENCES`（仍是 1）退化成乘数，
面板 `_block_sentences()` 直接派生。中文不给 2 句：句子短、句界本来就可靠，
两句一块白吃一行高度，`align_blocks` 的句数对齐也更难凑。

**三个入口都走同一个分组**（`subtitle.group_pairs`：原文与译文同步并组）：

| 入口 | 影响 |
|---|---|
| `live_caption_units` | 云端送译链路（tencent_mt / deepseek）：送译单元 = 显示块 = `caption_index` |
| `textflow.display_units` | 不走 live_caption 的链路（本地 MT、仅识别、其它云翻译）的块边界 |
| `caption.local_caption_groups` | 本地 MT：**只并显示，不动送译**（Hy-MT 翻的仍是整行） |

**并组规则 = `_split_sentence_blocks` 的语义**：攒够 n 句完整句才封组，
**正在说的那句并进当前组**。这样它收口时组不变（块数不会 2→1 跳一下），
下一句才另起一块。`group_pairs` 里 `ends_with_sentence()` 判"这句真的收口了"，
被 `append_clause` 在 170 字符处切开的半句不计入。

**对齐**：`align_sentences` 先按块内句数分配（`counts = 每块句数`，
`sum(counts) == 译文句数` 时走 `_align_sentence_text`），
所以 2 句块 ↔ 2 句译文能落到同一块；凑不齐才退回老行为
（`strict` 时按标点锚点，最后按比例切），不会因为多一句把整块空掉。

**实跑核对**（离屏）：3 句英文 → 2 块（2 + 1），译文「阀门保持开启。关上东门。」/
「谁都不许离开房间。」各落各块；中文 3 句仍是 3 块。
同一批数据在云端送译链路（`caption_index` 0/1）与本地 MT 链路结果一致。

**改到的用例**：`test_overlay_motion` 里两条以"一句一块"为前提的用例改成两句一块
（`test_volc_english_tail_joins_current_caption_until_two_sentences`、
`test_volc_tencent_late_translation_stays_with_its_caption` 改成 4 句 2 块）；
新增 `tests/test_caption_two_sentences.py` 9 条。

**验证**：单测 985 passed / 2 xfailed；离屏全功能回归 39 项 38 通过 / 1 跳过（云端）/ 0 失败。

---

## 2026-11-29 · 悬浮字幕条：模式 / 语向 / 设置三个按钮，段数随高度

**需求**（投屏时主界面是藏起来的，四件事都得在字幕条上做完）：
① 语音方向切换按钮，按钮左右两边要显示「什么语言 → 什么语言」；
② 同传 / 识别模式就地互换；③ 设置按钮；④ 上下拉动改「能看到几段」，
最矮至少一段，并另给「段距」设置。

**按钮**　右上角从右往左：主界面 / 开始 / 设置 / 语向 / 模式。
语向按钮文案就是 `中 → 英`（`LANG_SHORT` 一个汉字一个语言，塞得进窄条），
点一下走 `ControlPanel.swap_languages()`。11 月 29 日复核时发现，反向不可用会误选其他目标语言。
现按识别与翻译引擎的能力同时判断，反向不可用时保留当前方向，工具栏和右键菜单同步置灰。
识别模式没有目标语言，按钮只写「英文」，点击在引擎听得懂的语种间轮换。
模式按钮走 `ControlPanel.toggle_mode()`，没有翻译引擎时**拒绝切换**并在面板说明，
不许出现「按钮显示同传、实际只识别」。
修正了窄窗隐藏语向的问题。窗口收窄时先收起「主界面/设置」的文字，最窄 320px 时仍显示语向。
按钮位置仍由 `_place_btns()` 自己算（不走布局管理器），`_top_floor()` 改成取整排按钮的下沿，
所以加三个按钮不会把第一行字压到按钮底下。

**段数随高度**（`overlay.auto_rows`）：`unit = 2.0 × 译文字号`，
`count = clamp(1, 6, (可用高度 + 段距) // (unit + 段距))`。系数 2.0 是按实际版式标的：
1200×180（出厂参考尺寸）28px 字正好两段，和改版前「上一句 + 当前句」的观感一致。
实测同一批两句文本：1536×267 → 2 段、400 → 3、600 → 5、900 → 6（封顶）、320×80 → 1 段。
**段数只看窗口几何，不看文本长短**：句子变长走原来的「先缩字、再只留最新一段」，
两条规则混在一起会让长句进出时字幕条一直在增减段数。
历史窗口从「当前两段 + 1」放宽到至少 6 段（`ROWS_KEEP`），
否则"先拉高再看"时旧句子已经被丢掉，拉高什么也变不出来。
`ui.overlay_rows`（0 = 随高度）可以写死段数，老用例和探针直接写 `overlay.rows`
（`history` 属性 setter 会把它标成 pinned，之后不再随高度重算）。

**段距**（`ui.overlay_row_gap`）：0 = 跟随字号（`sentence_gap`，老观感），
正数 = 固定像素。只作用在「一段」与「下一段」之间，段内原文/译文的间距不动。
设置页多了「显示段数 / 段间距」两个滑块（预览里段数=1 就只画最新一段），
右键菜单给了快捷项（随高度 / 1–4 段、随字号 / 紧凑 / 标准 / 宽松）。

**面板联动**　`toggle_mode()` / `swap_languages()` 复用 `_fill_langs()`，
下拉、模式段按钮、开始按钮文案一起更新；新增 `ui.last_target_lang`：
识别模式会把 `target` 掰成和 `source` 一样，切回同传时按它恢复上次方向
（中→英 切到识别再切回来还是 中→英），不再退回列表第一个。
`app._on_mode()` 里补 `overlay.sync_controls()`，两边改都同步。

**配置护栏（新增不变量）**　`AppConfig.save()` 两件事：覆盖前留一份
`config.json.bak`；旧档有凭证、新档一个都不剩时**拒绝写入**并抛错。
来历是一次真事故：临时脚本拿 `AppConfig()`（出厂默认）调了一次 `save()`，
把整份带密钥的 config.json 覆盖成空账号，全程没有任何报错，只能事后重建。
判据只拦「全部一起没了」——换账号、清掉某一项都是正常操作。
`Overlay` 里的保存改走 `_save_cfg()`，护栏/磁盘只读不会把界面打崩。

**顺手修掉的测试依赖**　`test_engine_policies` 原来用 `AppConfig.load()` 构造
Qwen / Azure 适配器，`regress_all` 的「换引擎重建」「7 个引擎报错清楚」也读本机账号：
机器上没填密钥就红一片（本次清空账号后暴露）。改为假凭证 + 报错关键词补「缺」，
这几条从此与"这台机器有没有账号"无关。

**验证**　全量单测 976 passed / 2 xfailed；`regress_all.py --quick` 38 通过、1 跳过（外网）。
新增 `tests/test_overlay_controls.py` 12 条（按钮文案与点按、宽窄退化、端到端换向、
模式拒绝、段数随高度、段数写死、历史保留、段距生效），`test_core.py` 补 2 条配置护栏。

> 遗留：段数上限 6、系数 2.0 都是按 1200×180 参考档标的，真机换分辨率后可能要再调；
> `rows = 1` 时不再保留上一句的译文，这与"上一句晚到译文多留一会儿"的旧逻辑
> （`_defer_unread_translation`）在 `len(before) == 2` 前提下才生效——即 1 段模式没有留读。

## 2026-11-29 · v0.2.0 工程修改汇总（Windows x64 内部版）

- **本地识别与翻译**　默认配置从只出原文改为 Rumble-2-Flash 识别搭配 HY-MT3 1.8B Q4 翻译。本地 Rumble、Qwen3-ASR 和 HY-MT3 通过 llama.cpp 加载 GGUF。Rumble 在说话期间给出原文预览，HY-MT3 可据此前缀开始翻译，段末再用完整音频校准原文。
- **字幕显示**　主面板和悬浮条按行跟踪流式译文。Google 改写临时标点时，字幕在当前块内更新。改词触发重译时，上一版双语字幕最多保留 2 秒。主面板贴底跟随与字幕高度同步，减少换行时的上下跳动。两个窗口都可分别调整原文和译文字号，主面板范围为 11–40 px，悬浮条为 50%–200%。
- **云服务与旧配置**　Google 识别与设置页测速共用代理选择。腾讯混元翻译默认升级到 `hy-mt3-pro`，旧默认值自动迁移，自定义模型名保留。桌面界面移除通用「大模型翻译」选项。旧 Sherpa 识别配置迁移到 Rumble，旧 Gemini 文字翻译配置迁移到「不翻译」。
- **桌面设置**　首页支持分别选择云端或本地识别与翻译，可交叉搭配。设置页按模型管理参数，主面板和悬浮条更新图标。

**内部安装包**　使用项目虚拟环境执行 `tools/build_internal.py <ISCC.exe> <输出目录>`。安装包携带 CPU 版 llama.cpp、发布机的云端配置和服务账号，仅供内部交付。GGUF 权重单独准备，识别模型还需配套的 mmproj 文件。安装结束后，配置工具检测已有模型、写入路径，并按本机逻辑处理器数限制翻译线程数。可从开始菜单的「本地模型配置」打开下载链接、选择目录并重新检测。

| 发布文件 | 大小（字节） | SHA-256 |
|---|---:|---|
| `EchoBridge-v0.2.0-Windows-x64-Internal-Setup.exe` | 93,681,512 | `C58E824A537109CAB39F63127FA6B0BAD16C9F007A77BE280790BA31015FF292` |

**已记录的验证**　Rumble 搭配本地 HY-MT3 的英文 30 秒、中文 75 秒回放中，分别有 4/5 段和 9/10 段在段末前显示译文，全部 15 段完成终译。11 月 29 日另用 Google 中英文识别事件各回放前 23 秒，实际调用本地 HY-MT3，两轮离屏采样均未观察到末块回退、整窗译文消失或持续可见译文首行反向移动。该次字幕修复记录的全套单测为 960 项通过、2 项预期失败，快速回归为 38 项通过、1 项跳过。

## 2026-11-29 · 悬浮字幕条分别调节原文和译文字号

设置页「字幕条」提供独立的原文和译文缩放滑块；悬浮条右键菜单也可分别放大、缩小和恢复各自的默认字号。两个比例均为 50%–200%。旧配置中的单一缩放比例用于初始化两项，新配置分别保存。设置预览和实际悬浮窗共用字号换算。纯识别模式沿用原字号基准，随原文设置调整；窗口过小时仍按可用空间缩放排版。

## 2026-11-29 · 主面板字幕流分别调整原文和译文字号

字幕流底部增加「原文字号」和「译文字号」两个滑块，各可选择 11–40 px。调整会同步刷新已有字幕的字体、折行和高度，此后新增的字幕使用相同设置。两个字号分别保存。旧配置继续使用原来的译文字号，并用原先的 88% 比例还原原文字号作为初值。在 740 px 和 1060 px 窗宽下核对了阅读工具栏的控件位置。

## 2026-11-29 · Google + 本地 HY-MT3 字幕上下回退

用 Google 英文识别事件回放，观察到同一片语的句号改成逗号又改回句号。主面板可见末块回退 3 次，悬浮窗 2 次。中文样本的可见末块没有退回，但悬浮窗内持续显示的译文首行改变移动方向 2 次。另在已有 25 条历史字幕的主面板复现了换行时的位移：新标签先按旧滚动位置绘制，滚动条稍后才追上。

Google 的中间结果继续流式显示，临时标点在现有块内更新，段内按已确认的句界分块。悬浮窗使用仍可见的译文首行坐标安排位置，上下两块同时显示时按可用高度为原文折行预留空间。Google 搭配本地翻译时，主面板贴底跟随与标签高度同步。较短定稿释放的空间暂留在尾部，新增文字会消耗这段留白，最多保留视口高度的三分之一。手动上翻继续按原有历史锚点阅读。

按时间戳回放前 23 秒的 Google 英、中文识别记录，实际调用本机 HY-MT3 1.8B Q4，约每 20 毫秒采样离屏 Qt 控件。在预填 25 条历史的复测中，两个方向均未采到末块回退、整窗译文消失或持续可见译文首行反向移动（相邻采样位移至少 2 像素）。Google 未重新联网识别。 相同条件重复回放一次，三项计数仍为零。全套单测 960 项通过、2 项预期失败，快速回归 38 项通过、1 项按快速模式跳过。

## 2026-11-28 · Google 搭配本地 HY-MT3 的字幕衔接

Google 会在连续识别包之间调整断句。英文回放中，Series 后的逗号改成句号时，原来的译文仍覆盖这段话，悬浮窗却把它拆成两个待译块。此前多句流式预览和双语字幕短暂停留只针对 Rumble，两行同时出译文时也会争用同一个预览位置。

主面板与悬浮窗现在按实际使用的本地翻译器启用同一套规则。每行单独保存流式译文，普通流结束时保留已显示文字。词序仍匹配但句界改变时，暂时合并已翻译范围。原词被纠正时，已有草稿或同段定稿可成对停留最多 2 秒，等匹配的新译文到达后更新。撤行同时清理该行的预览。

取已有 Google 英文、中文识别记录开头 23 秒，按原时序回放识别事件，实际调用本机 HY-MT3 1.8B Q4。约每 20 毫秒采样两个离屏 Qt 窗口。英文复测得到 57 个流式译文事件，中文 112 个。两个方向的主面板和悬浮窗均采到 0 次从有可读译文退为整窗无可读译文。此次没有重新连接 Google。新增回归覆盖改断句、改词、迟到旧包和多行交错。单测 957 项通过、2 项预期失败，快速回归 38 项通过、1 项按模式跳过。

## 2026-11-28 · 移除云端「大模型翻译」选项

主面板和设置页共用引擎选项表。通用 OpenAI 兼容翻译不再作为界面选项，旧配置选中它时，打开主面板会改用项目默认翻译引擎。

## 2026-11-28 · 腾讯云混元翻译升级 HY-MT3 Pro

腾讯翻译默认请求 `hy-mt3-pro`。读入旧配置时将 `tencent.model` 中的 `hy-mt2-pro` 迁移到新模型，保留自定义模型名。设置页和适配器共用配置默认值。

## 2026-11-28 · Rumble 段内出原文，HY-MT3 提前开译

本机 Rumble GGUF 通过 llama-server 的转写接口接收 WAV。对 3 秒英文音频提交 `stream=true`，服务端返回 HTTP 200、`text/event-stream` 和真实的 `transcript.text.delta`，从发请求到第一片约 323 ms。原适配器只在段末上传，HY 虽已有流式输出，段内没有原文可译。

Rumble 现在约在累计 1.6 秒音频时启动首次预览，随后每新增约 1.8 秒尝试刷新。每次把当段已收到的音频送给模型，生成的文字随采音帧上屏。每次最多运行一个预览任务，定稿排队时跳过新预览；段末取消旧预览并用完整音频校准。短音频上的句号不参与切段。HY 读取有足够内容的原文前缀，忙碌时让路，空闲后可重试同一前缀。英文首稿采用四个完整词的门槛。用户可以通过 `interim.enabled` 控制段内译文。

原文回改期间，两个窗口可以短暂保留之前同一版本的双语字幕，新译文抵达后一起更新；等候上限 2 秒，超时显示最新原文。悬浮窗口出现连续待译句时给上一条已有译文保留一格。识别模型和翻译模型均沿用本地权重。

本机实时喂入音频，每 20 ms 检查离屏 Qt 窗口中的字幕标签，以段开口为起点。英文医学 30 秒（5 段）原文首字中位 2.00 秒，译文首字中位 2.70 秒，4 段在音频段末之前出译文。中文金融 75 秒（10 段）复测原文 2.26 秒、译文 4.94 秒，9 段在段末之前出译文。全部 15 段均完成终译、停止后排空。英文未采到悬浮窗口从有译文退为全空，中文仍采到 1 次只有待译占位；重译速度及窗口能容纳的行数仍影响连续性。全套单测 946 项通过、2 项预期失败，最后一次悬浮窗口调整后专项回归 62 项通过（含新增用例），快速回归 38 项通过、1 项按模式跳过。

## 2026-11-28 · Rumble + 本地 HY 流式初稿衔接

Rumble 一段音频可能识别出多句原文。HY 已经开始返回译文时，主面板和悬浮字幕条原先都会跳过多句预览，直到整段翻译结束。主面板还可能用新请求刚生成的几个字覆盖上一轮草稿。

两个视图现在按译文中已出现的句界逐句显示，原文块仍按原来的规则排版。同一行已有可读草稿时，短片段或另起措辞的预览等待完整结果替换。正常流结束与撤销失败预览有各自的处理。撤行、原文改写和迟到事件继续受版本检查约束。

用本机 Q4 回放英文医学片段（30 秒，5 段），把同一份带时间戳的事件送入修改前后的两个离屏 Qt 窗口。3 个多句段从原文定稿到首次显示译文的事件时间分别从 1175、1094、1280 ms 提前到 319、166、204 ms。另用中文金融片段（75 秒，10 段）复核，两个视图均在 146–357 ms 的事件上出现英文。各次事件重排后检查可见标签，两份样本都没有整行译文从有字退回空白。以上是展示事件口径，未计入显示器刷新。

同一英文片段另试 5 秒软切目标。识别落句平均由 820 ms 降至 754 ms，但第二段把 cholesterol 识别成 Clustrol，arteries 被截为 art，译文出现“艺术表现力”。保留 6 秒策略和现有推理参数。单测 943 passed、2 xfailed；快速回归 38 项通过，按 quick 模式跳过云端联网项。

## 2026-11-28 · 出厂默认改成「Rumble + Hy-MT3」，按最速重标一遍

**为什么改默认**：新装用户第一屏是"只有原文、没有译文"——`mt.provider` 出厂值是
`passthrough`，要先进设置页挑一家翻译，否则「开始同传」只出原文。现在默认就是
本机这套：`asr.provider=rumble2_flash` + `mt.provider=llamacpp` + `hy-mt3:1.8b-q4`，
不填账号、不联网也能出双语字幕。

改到的默认值：`MtConfig.provider` → `llamacpp`、`LocalMtConfig.model` →
`hy-mt3:1.8b-q4`（新增档位）、`LocalInferenceConfig.parallel` → `True`（识别与翻译
本来就是两个进程，关掉只会让它们在 Python 侧互相排队）。界面「本地模型 → 翻译」
下拉改成按 `LOCAL_MT_MODELS` + 显式标签映射生成——旧代码用 `LOCAL_MT_MODELS[0]/[1]`
当下标，加一个量化档就把 7B 的名字贴到别的档位上。

**五个提速项**（同机同素材，只改一处；i3-12100 / 4 核 8 线程）：

| 改动 | 依据 | 收益 |
|---|---|---|
| Hy-MT3 Q8_0 → Q4_K_M | CPU 上 llama.cpp 是访存瓶颈，权重 1820→1076 MiB | 首字 321→186 ms，整句 1155→**699** ms |
| `llama-server --parallel 1` | 默认开 4 个槽，请求按 LRU/LCP 轮转，固定前缀缓存时有时无 | 同一句 1190→**699** ms，抖动消失 |
| 本地翻译不带上文（`local_mt.context_turns=0`） | 预填充 7–14 ms/token，两轮上文就是 60–100 token；上文块还放在提示词最前，把固定指令的前缀缓存冲掉 | 落句→终译 1341→**952** ms |
| Rumble 段上限 7.5→**6.0**（中英同档） | 整段解码，段长直接等于出字延迟 | 落句：英文 948→**787** ms（硬切）/ 847 ms（等停顿），中文 1650→**1043** ms |
| 中文断句基准 1050→**650** | `vad.min_silence_ms` 被写成英文那档的 1050，中文跟着慢 | 中文停顿判定回到 650 ms |

**6 秒这一刀会把词劈开，所以中英都要"等软停顿"**。中文早就这么做（`cut_at_pause`），
这次给英文补了 `SubtitlePolicy.cut_at_pause_latin`（默认关，只给 Rumble 开）：
医学素材的下一段从 `onary artery disease` 起头，模型接成 `Cardio-artery disease` /
`Cardiary artery disease`——术语全错。打开后英文落句 787→**847 ms**（全长 304 秒口径），
"Coronary artery disease" 两次出现都是完整的。**11-27「中文不许收」那条结论因此作废**：
当时还没有 `cut_at_pause`，硬切点就是普通时间点；现在断点落在"就是说。"、"不是。"
这种短语边界上。

> 想要最快的那一档：`RUMBLE_SENTENCE.cut_at_pause_latin = False`（英文回到纯 6 秒硬切），
> 全长「可见」1483 ms，代价是段首半个词被接成新词。默认不开——术语错的字幕比慢 0.3 秒难用。

线程配比（英文 30 秒素材扫出来的）：识别 **4** / 翻译 **8** 最好。识别掉到 3 就 +140 ms、
掉到 2 就 +460 ms（预填充是算力瓶颈，别让给翻译）；翻译从 4 加到 8 省约 90 ms。

全长复测（`test video/eng 医学.mp4` 304 s / `ch-金融.mp4` 576 s，按实时速度灌入）：

| 素材 | 段数 | 落句 mean/p90 | 译文 mean/p90 | 可见 mean/p90 |
|---|---|---|---|---|
| 英文 304 s | 41 | 847 / 960 ms | 959 / 1290 ms | 1806 / 2253 ms |
| 中文 576 s | 72 | 918 / 1015 ms | 1375 / 1769 ms | 2286 / 2785 ms |

两条都没有一条 `error`，停机各 2.2 秒排空（`drain_ok`）。「可见」= 句尾音频 → 整句
译文出现在屏幕上；「落句」≈ 0.85 s 已接近 Rumble 在这台机器上的地板（7 秒段 =
100 个音频 token，预填充就 0.7 s）。

新工具：`tools/bench_pair.py`（完整引擎，出落句/译文/可见三段时延，可 `--show` 看断句）、
`tools/bench_mt_matrix.py`（量化档 × 线程 × 提示词形状）。踩到的三个坑：
① 基准脚本灌音频必须**睡到目标时刻**，只 `sleep(5ms)` 等于 4 倍速灌入，量出来全是积压；
② `final.meta.finalize_ms` 对本地识别**恒为 0**（迟到定稿没有 `end_t`），ASR 延迟只能取
`metric` 事件的「落句_ms」；③ 旧配置的 `local_mt.files` 只存了当时那几行，新增档位会报
"没有对应的 GGUF 文件"并把整条翻译降级——`from_dict` 改成只补缺、不覆盖。

## 2026-11-28 · 更换主标志

应用窗口和主面板标题采用蓝青渐变回声桥标志。Windows 启动器使用同源多尺寸 ICO，覆盖 16 至 256 像素。

## 2026-11-28 · 主面板与悬浮字幕条接入 SVG 图标

主面板的模式、音源、引擎卡片与会话按钮使用独立 SVG。悬浮条根据已有文案显示开始或暂停，启动、停止和排空期间使用处理图标。两处均保留文字。Qt 按浅色面板、深色悬浮条和控件状态选择图标颜色，便携版构建清单加入 QtSvg。已检查最小面板宽度、悬浮按钮位置和会话状态切换。

## 2026-11-27 · 本地模型全切 llama.cpp（Qwen3-ASR + Hy-MT3）

Rumble 之后，本地只剩两条非 llama 链路：Qwen3-ASR（自带 venv + transformers fp32）和翻译（Ollama）。
现在都收了：`asr/local.py` 只有一个 `LlamaServerAsr`，两个识别模型只是 GGUF 文件名不同；
新增 `mt/llama.py`（provider `llamacpp`，`/v1/chat/completions` SSE），`mt/ollama.py` 删除。

进程管理抽到 `llama_runtime.py`：按 spec（bin/model/mmproj/ctx/threads/port）复用同一个 `llama-server`，
引用归零后识别留 45 秒、翻译留 15 分钟（对齐原来的 `keep_alive="10m"`）。
好处是界面预热和引擎拿到的是**同一个进程**（实测同端口、二次 warmup 14 ms，冷启 1.54 s），
不会"预热完就 close、开跑再冷启一次"。本机回环请求一律绕开系统代理（`ProxyHandler({})` / `trust_env=False`）。

实测（i3-12100，4 线程，应用内链路不是 bench）：

| 场景 | 结果 |
|---|---|
| Qwen3-ASR 中文 60 s / 6 段 | 出字 5.28–7.44 s（均值 6.60），CER **0.87%**（唯一错：销号→消耗） |
| Qwen3-ASR 英文 60 s / 8×7.5 s | 出字 4.29–5.57 s（均值 4.95），文本无缺句 |
| Rumble 中文对照 | 出字 2.31 s、CER 3.15%（中文更准但慢 2 倍） |
| Hy-MT3 1.8B 翻译 zh→en | 冷启 1.54 s，首字 0.19–0.62 s，整句 1.25–1.72 s |
| Rumble + Hy-MT3 全本机 | 6 行全部拿到译文，`drain_ok`，停机 4.7 s（等最后一句译完） |

结论：**Rumble 仍适合实时字幕，Qwen3-ASR 适合要准度的离线/回看**——1.7B 在这台 CPU 上 RTF≈0.65，
7.5 秒段就要 5 秒解码，再压段长会开始断词。中文两家的错字是同一个同音词（销号→消耗），不是接线问题。

配置迁移：`ollama` 分节 → `local_mt`，`mt.provider="ollama"` → `"llamacpp"`，旧 `hy-mt2:*` 标签升到 `hy-mt3:*`。
旧档里的 `-1`（模型默认）和 `top_k/ctx = 0`（也是模型默认）在加载时丢掉，改用模型卡推荐值
（温度 0.7 / top_p 0.6 / top_k 20 / 重复惩罚 1.05 / ctx 8192 / 输出 4096），
否则 `-1` 会被当真温度发给 llama.cpp。Rumble 第一版部署的 `AD-Q5_K_M.gguf` / `mmproj-Q8_0.gguf`
仍能被识别（新文件名找不到时回退旧名）。

Qwen3-ASR 权重：`ggml-org/Qwen3-ASR-1.7B-GGUF` 的 Q8_0（2.02 GB）+ mmproj Q8_0（339 MB），
放在 `llamacpp-ab/`，与 Rumble 同架构、同一个 `llama-server` 二进制（b12811）。

## 2026-11-27 · Rumble 接 llama-server（已落地）

`asr/local.py` 抽出 `_SegmentAsr` 骨架，新增 `LlamaServerAsr`：起 `llama-server`（GGUF Q5_K_M + mmproj Q8_0）当子进程，每段 POST `/v1/audio/transcriptions`。Rumble 只保留 llama.cpp 一条路（fp32 分支与三个转写格式开关一并删掉），三件套缺一个就启动失败，不静默降级。应用内实测：中文 6 段出字 4.07→**2.31 s**、英文 8 段 2.71→**0.97 s**，CER 仍 3.15%；启动 9.6→**~1 s**、停机 1.2→0.24 s。`language` 必须传 ISO 码（`zh`/`en`），传 `Chinese` 会把 `language Chinese<asr_text>` 留在正文里。

## 2026-11-27 · Rumble 换 llama.cpp 的 A/B

llama.cpp 自 b8769 起支持 Qwen3-ASR，第三方 GGUF（AtomicChat）带 mmproj，厂商 README 的"没有 GGUF"已过时。用 b12811 + AD-Q5_K_M(283MB) + mmproj-Q8_0(214MB) 在**同一批 VAD 分段**上与 Transformers fp32 对照：中文 2.56→0.99 s（6 段）、英文 2.08→0.95 s（40 段），2.2–2.6×；CER 3.15→3.60%、WER 4.84→4.98%，基本持平。折成出字延迟：英文 ~1.0 s（原 2.4 s）、中文 ~1.8 s（原 4.0 s）。

坑：`language` 只认 ISO 码（`zh`/`en`，传 `Chinese` 会留下 `language Chinese<asr_text>` 前缀）；<1.5 s 碎片两引擎都出残字（`D。`/`地。`）；纯静音不幻觉；常驻内存仍 1.31 GB（4 slots/4096 ctx）；CTC 副头没有 llama.cpp 运行时。落地只需把 `local_worker.py` 的解码换成 HTTP 调 `llama-server`，引擎与字幕链路不动。

## 2026-11-27 · 本地 Rumble 段上限按语种分开

Rumble-2-Flash 是整段解码，段长直接等于出字延迟。英文医学素材的句间停顿压在 VAD 门限上，25/26 段都靠 12 秒硬切，出字 4.10 秒（p90 6.21）。新增 `SubtitlePolicy.max_segment_s_cjk`：英文收到 7.5 秒（41 段、2.37 秒 / p90 2.84、WER 2.84%→3.13%），中文仍按自然停顿（6 段、6.9–10.4 秒、CER 3.15%）——7.5 秒切中文会把"全覆盖"劈成"全。/ 覆盖的"，模型还给半句补了句号。

试过但否决：int8 动态量化 1.65×（输出退化：责任制→责任、全覆盖→全复盖）；线程 2/3/6 都慢于 4；`transcribe_array` 与落盘路径差 25 ms（噪声）；抬 `floor_db` 到 −48 仍有 35/43 段顶上限。

## 2026-11-27 · 悬浮字幕字号

字幕条右键菜单可放大、缩小或恢复默认字号。设置页支持 50% 到 200% 缩放并实时预览，默认 100%。长字幕继续按可用高度缩字。

## 2026-11-27 · 主页面同步显示实时译文

Google + DeepSeek 的同一条句块事件在悬浮条已有英文时，主页面的译文标签仍为空。主页面跳过了句块译文，流式预览也只接收 Ollama。两个视图现在共用句块与原文的匹配和译文选择逻辑，主页面按自己的宽度折行。离屏回归覆盖了预览、句块定稿、整行终译、原文改写及撤行后的迟到译文。使用合成普通话实跑 Google Long/us + DeepSeek，两个窗口的标签都出现了流式英文，主页面最后保留两句完整译文。

## 2026-11-27 · Google 识别连接与模型清理

Google Long 美国端点直连握手 8 秒超时，Windows 系统代理握手成功。之前 gRPC 未采用系统代理，日志出现 503、缓冲满和丢帧。识别与设置测速现共用代理选择。用当前 Long/us 配置回放合成普通话，2.27 秒收到首条草稿，两句均收到定稿。合成英语也收到两条定稿。

移除 Sherpa 离线识别和 Gemini 文字翻译。原 Sherpa 配置迁移至本地 Rumble，原 Gemini 翻译配置迁移至不翻译。

## 2026-11-26 · 设置按模型分页

设置窗口改用左侧模型目录，右侧一次显示一个模型的参数。部署目录、服务地址和并发集中在「本地运行设置」。浏览模型保留编辑草稿，首页继续控制识别和翻译的搭配。

## 2026-11-26 · 本地模型独立参数

设置页按 Ollama 完整标签保留草稿并保存。翻译及预热读取对应档案，旧共享值用作初始值。Qwen 与 Rumble 可分别设置识别线程；识别与翻译并发仍由全局控制。

## 2026-11-25 · 首页模型选择与工作模式提示

云端与本地四个模型下拉框在空选时显示灰字浅灰底，选中后恢复深色。工作模式仅在配置异常时显示错误，正常状态收起提示行。已检查切换前后的实际控件渲染颜色。

## 2026-11-25 · 首页本地识别与翻译

首页「云端 API」和「本地模型」分别提供识别与翻译选择，能够跨卡片组合。Qwen3-ASR 和 Rumble-2-Flash 复用各自部署的 Python 环境，按 VAD 音频段异步交付定稿。两者都已通过 4.2 秒中文录音回放。
本地 Ollama 预设更新为 HY-MT3 1.8B 和 7B，默认关闭思考。「设置 → 本地模型」管理并发、识别线程、Rumble 转写选项和 Ollama 运行参数。两种翻译标签的流式请求与响应均已用模拟服务验证。实机回放已将 Rumble 的定稿送入 Ollama 适配器；当前测试环境连接默认端口 11434 超时，尚未验收真实译文。


> **怎么用这份文件**
> - 排查一个"以前修过、现在又出现"的问题 → 看下面的「按症状索引」。
> - 想知道某个阈值/字段为什么是这个值 → 看「阈值来历」。
> - 想重试一个"看起来更好的方案" → **先看「失败与回退总表」**，大概率已经试过了。
> - 日常改码只需要 `AGENTS.md`，这份文件按需查。
>
> 原始记录在 `docs/changes/改动记录_*.md`（20 份），本文件是归纳版；需要当天完整上下文再回原文。

---

## 2026-11-24 · Google + Ollama 本地混元延迟

《eng 医学》现场日志中，Google 首字为 561–782 ms，已记录的首个译文信号为开口后 8.91 和 13.06 秒。1.8B 那轮冷加载约 13.6 秒，模型热起来后 5 次请求为 1.47–4.17 秒。主窗口此前只收完整响应，单句的流式译文只供悬浮条预览。

已在桌面程序启动时后台预加载当前 Ollama 模型，预加载和翻译请求都设置为保留 10 分钟。翻译忙时不积攒草稿，定稿到来时撤下等待中的草稿。主窗口接收可核对的单句流式译文，完整译文到达后用于正式字幕。Ollama 日志确认新版后台加载 1.8B 的请求耗时 2.55 秒。命令行用同一视频回放时 Google 域名解析失败，无法取得改后端到端数据。

## 2026-11-24 · Windows 便携版回归复核

单进程全量测试曾在 Qt 处理悬浮字幕事件时触发访问冲突，字幕用例单独运行通过。线程检查发现，四个采集边界与旧识别回调用例启动了闲置的翻译线程，结束时仍留在进程中。这四个用例现在只启动实际需要的线程，原有检查继续通过，且没有遗留翻译线程。

Windows 原生 Qt 与离屏 Qt 分别完成单进程全量复测，两轮均为 919 项通过、2 项预期失败。

便携 ZIP 为 65,306,675 字节。全新解压到带中文和空格的路径后，本机这轮从启动到主窗口可见约 2.3 秒，正常退出后配置与日志出现在解压目录。用包内运行时加载外部模型，测试录音产生 1 条最终字幕。快速回归 38 项通过，真实云端识别与翻译 1 项跳过。

## 2026-11-23 · 桌面界面与便携启动

主窗口默认采用 1060 × 690 的布局。开始和设置移至顶部，音频来源、语种和引擎集中在左栏，实时字幕及阅读设置集中在右侧。窄窗下左栏可独立滚动。识别和翻译的连接测试在后台执行，启动时主窗口先显示，随后枚举设备。引擎首次点击开始时加载。

Google 服务账号 JSON 和本地识别模型可直接浏览选择。设置先校验并保存候选配置，成功后才应用到主界面。启动失败会在主界面提示原因，用户可以进入设置或重试。

`tools/build_portable.py` 用当前 Windows x64 Python 环境生成便携 ZIP，解压后双击 `EchoBridge.exe`。发布包只从源码与运行依赖取文件，配置、凭证、日志、测试素材和离线模型在包外。

## 2026-11-23 · Google Long 与 DeepSeek 首译 6.28 秒排查

旧英译中记录中，Google 首次返回非空原文为 1.879 秒，原文首显为 1.991 秒。首个草稿直到 4.042 秒才入队并发起，DeepSeek 在 4.684 秒返回首字。界面在约 2.14 至 6.21 秒之间停止及时处理字幕事件，积压的首条译文在 6.227 秒才进入界面处理。6.275 秒采到的画面对应第二个请求。旧记录没有界面线程调用栈，无法将整段 4.078 秒的间隔归因于某个操作。

用原始识别事件对照，Google 英文草稿去掉未完成的介词后，已经稳定的两个词会被最少三词的条件拦住。现在至少两个词且末尾能收住即可先送草稿，单词仍等待后文。同一份旧回包中，首次可送的 `let's talk` 从 4.042 秒那条较长草稿提前到 2.130 秒。此差值是对旧回包的排程对照。实跑还测到旧录屏抓帧占用界面线程 459 毫秒，无录屏时也有一次按钮绘制占用 206 毫秒。字幕条改为在控件创建完毕时置顶按钮，字幕重排仅调整位置。诊断录屏的缩放、像素转换移至写入线程。

最终版每个语向用同一段 18 秒音频原速运行三遍。礼来用 0–18 秒，辩论用 303–321 秒。两轮不录屏，中间一轮开启后台录屏。以下时间从开始送音计，排队是首次入队到调用翻译的耗时。上屏取 Qt 离屏窗口的可见译文标签完成绘制的时刻，排除了录屏主动抓帧引发的绘制。

| 方向及轮次 | Google 首回包（秒） | 首次入队（秒） | 排队（毫秒） | 模型首字（秒） | 译文绘制（秒） |
|---|---:|---:|---:|---:|---:|
| 英译中 1 | 1.064 | 1.224 | 0.1 | 1.714 | 1.775 |
| 英译中 2 | 1.151 | 1.282 | 0.1 | 2.025 | 2.088 |
| 英译中 3 | 1.092 | 1.241 | 0.1 | 1.632 | 1.704 |
| 中译英 1 | 0.667 | 1.461 | 0.5 | 1.798 | 1.853 |
| 中译英 2 | 0.679 | 1.376 | 7.3 | 1.965 | 2.033 |
| 中译英 3 | 0.739 | 1.441 | 0.4 | 2.060 | 2.123 |

六轮共 136 次翻译请求成功。12 条最终版本全部匹配，33 次换句均完成，未记录倒滚或有行无字的空白帧。逐个核对每轮采样中不重复的可见原译组合，共 347 个，均可追溯至对应行及匹配原文的译文事件。六轮最长界面采样间隔为 76.7 毫秒。原始诊断文件和录屏位于工作区 `_artifacts/evidence/deepseek-flash`，最终轮次文件以 `trace4-plain`、`trace5-worker` 和 `trace6-plain` 开头。

## 2026-11-23 · Google Long 识别搭配 DeepSeek Flash 文字翻译

- **连续讲话的送译间隔**。DeepSeek 的字幕草稿和整句终译各有一个工作线程。草稿下限原为 1.65 秒，整句下限为 3 秒。现在这两条线程均采用当前同传间隔（本机 0.45 秒），并在后台通过模型列表请求预建连接。最终复测的两段 18 秒录音中，英译中、 中译英连续草稿发起间隔的中位数分别由 1.65、1.68 秒降至 0.80、0.73 秒，总调用数由 27 增到 45。
- **最终版首显**。以送音为零点，英译中的原文、首次送译、首字回调、译文首显分别为 1.231、1.266、1.698、1.791 秒，中译英分别为 1.059、1.443、1.824、1.902 秒。两段实测各有最多两个重叠请求。此前仅调整限频的一轮中，界面采样出现约 4 秒的间隔，英译中、中译英的译文首显分别为 6.275、3.646 秒。首次上屏受识别回包、网络和界面调度共同影响。原始数据保存在同工作区的 `_artifacts/evidence/deepseek-flash` 下。
- 设置页新增独立翻译选项与密钥。普通和流式请求均使用 `deepseek-flash`，显式发送 `thinking.type=disabled`。字幕只提取正文，流式草稿与终译沿用现有句子归属。配置依据为 [DeepSeek 思考模式](https://api-docs.deepseek.com/zh-cn/guides/thinking_mode/)。
- 两段各 18 秒的音频经 Google Long 原速识别，以各段开始送音为零点。礼来英译中的原文首显、首次送译、译文首字返回、译文首显依次为 1.855、1.901、2.472、2.562 秒。辩论 5:03 起的中译英对应为 0.891、1.321、2.004、2.094 秒。两段分别完成 13 次、14 次翻译请求，各有两条字幕收到与最终版本对应的终译。两次均无识别降级。

## 2026-11-23 · Gemini Flash 仅用于文字翻译

- 按本地实际配置核对了密钥与 curl 中的值。移除 Gemini Live 识别入口，保留独立的 Gemini Flash 文字翻译。
- 用同一句英文测试 Google 原生接口、程序的普通翻译和流式翻译。三次均返回 HTTP 402，Google 原始错误为 `RESOURCE_EXHAUSTED`，说明项目预付额度已用完。此次没有产生云端译文或首字时间。

## 2026-11-23 · Gemini 文字翻译和 Live Translate 接入（早期实现）

- 识别后的文字可选择「Google Gemini 文字翻译」，默认模型为 `gemini-flash-latest`。适配器使用 Google 原生 `generateContent` 和 `streamGenerateContent`，复用字幕的上下文、术语和草稿归属。SSE 回包只提取译文，忽略模型思考部分。
- 直接语音同传可选择「Gemini Live 语音识别与翻译」。使用 `gemini-3.5-live-translate-preview`，以 16 kHz PCM 送音并使用返回的原文和译文转写做双语字幕。话段的连接和回包单独归属，迟到终稿回原段。达到等待上限时收尾。协议依据见 [Live Translate](https://aistudio.google.com/docs/live-api/live-translate) 和 [Gemini 文本接口](https://aistudio.google.com/api-reference/generate-content)。
- 两个入口共用本地保存的 Google AI Studio API Key，诊断输出完整遮蔽。设置页两项均已真实发起测试。文字接口返回 HTTP 402，Live 握手返回同一预充值额度用完的原因。成功的云端双语输出待项目额度恢复后验证。模拟回归覆盖文字流、Live 握手及不同话段的迟到回包。

---

## 2026-11-23 · Google Short 快讲漏词，从实际送音到字幕条逐层核对

两段素材仍为《中文辩论》5:03–5:43、《eng 礼来制药》0–40 秒。Google 使用 global 区域的 Short，译文使用腾讯混元 `hy-mt2-pro`。对照了送入 SDK 的 PCM 字节位置、每条原始候选及音频偏移、引擎定稿与实际绘出的原译文。中文 5:14–5:20 的 96,000 个采样、英文 18.5–21 秒的 40,000 个采样均在送出的音频中逐字节匹配。

| 方向 | 旧版原文／译文首显 | 修复后原文／译文首显 | 目标词句 |
|---|---:|---:|---|
| 中文辩论 → 英文 | 1.099／3.910 秒 | 1.094／3.482 秒 | 「任何一个世界都可以有人骗你」在原片 5:26.414 补回上一句，5:27.774 英译也在该句可见 |
| 礼来访谈 → 中文 | 1.219／2.012 秒 | 1.114／4.867 秒 | 字幕在 21.79 秒显示 `Active ingredients called so.`，Short 仍漏掉 `tirzepatide` |

- **中文的两个缺口**。旧版 2–4 秒的请求截断上下文，目标话段的原始首选只剩「我认为」「不可以」「但是」「你不应该」等草稿。整话段送识别后，服务曾给出「我认为任何一个世界都」，随后在音频偏移从 7.03 秒跳到 8.17 秒时改为「但！」，稍后返回空定稿。旧处理还会丢掉这类被新草稿冲走的前缀。现在按原话段连续发送，跨音频缺口保住临时前缀，同一流的有效完整定稿可直接替换。
- **同模型复核**。普通话 Short 只有在空定稿或草稿跨缺口重启，且原话段识别文字稀少时，才将该段保留音高降至 0.64 倍速，交回 Short 复核。复核需补出显著的新文字并与现有正文有足够的顺序匹配。超过 25 秒不缓存，长段最多分两片，两片都成功才采用。等待、超时或缺少本机 FFmpeg 时保留实时原文。本次中文最终轮两段触发复核，额外提交 52.3 秒识别音频，已纳入本地 Google 用量统计。
- **字幕条核验**。第一次整段复核已补出正文，但下一句的两条极短草稿抢占两格，观众仍会错过上一句。现将普通话 Short 同话段的短草稿合并，保持原文与送译分组一致。最终轮补正时上一句与下一句始终各占原位，收到的英文包含 “people can deceive you”，回到上格。两次连续云端复验分别在片内 23.484／24.765 秒和 23.414／24.774 秒看到了这处补词及对应英译。仍有个别错字，例如「骗的」被识别为「骗了」。
- **英文边界**。该段原始首选和实际字幕都是 `Active ingredients called so.`。五个流式候选给出 so、Sol、sew、Sow 等，全部缺少成分名。在同一音频中放大弱音、放慢、保留上一位说话人的品牌名做对照，Short 仍只给出 “Teresa tide” 或 “to zapaton” 等近音。英文路径保留原始识别结果。最终轮首个送译请求在 1.241 秒入队、1.242 秒发出、4.777 秒收到混元首字、4.867 秒上屏。
- **回归与证据**。909 项通过，2 项预期失败。快速回归 37 项通过，1 项联网检查跳过。与前一节相同的采样口径下，最终两段均排空，20 次上移均完成。每次转录与候选的原始记录及字幕画面在 [中文云端与绘制记录](../../_artifacts/evidence/google-20261122/release-short-paint-zh.json)、[中文请求与回包](../../_artifacts/evidence/google-20261122/release-short-paint-zh-wire.jsonl)、[英文云端与绘制记录](../../_artifacts/evidence/google-20261122/release-short-checked-en.json)、[英文五候选诊断](../../_artifacts/evidence/google-20261122/release-short-probe-en-wire.jsonl)。

---

## 2026-11-23 · Google 五个识别模型与混元的双语字幕实测

使用《eng 礼来制药》0–40 秒和《中文辩论》5:03–5:43，按原速分别做英译中、中译英。字幕条使用 1204×415 的实际 Qt 控件，按 40 ms 间隔抓图，以开始输入所选音频为零点。首显要求控件在可见区域，原文或译文已经有可读文字。以下九组成功结果来自同一版本、逐组串行的云端测试，翻译均为腾讯混元 `hy-mt2-pro`。Telephony 普通话一格来自此前同素材、同项目的真实服务拒绝。

| 模型与区域 | 英文原文首显（秒） | 中文译文首显（秒） | 中文原文首显（秒） | 英文译文首显（秒） |
|---|---:|---:|---:|---:|
| Long · global | 1.142 | 2.597 | 0.756 | 2.772 |
| Short · global | 1.219 | 2.012 | 1.099 | 3.910 |
| Chirp 2 · us-central1 | 6.750 | 8.534 | 10.651 | 12.155 |
| Chirp 3 · us | 6.672 | 7.843 | 10.593 | 11.624 |
| Telephony · global | 1.221 | 2.249 | 不支持普通话 | 无译文 |

- **首译耗时**。Long 英译中在 1.142 秒排队，1.143 秒开始请求，2.545 秒收到混元首字，2.597 秒在字幕条可见。中译英依次为 1.401、1.401、2.687、2.772 秒。两种 Chirp 在中文辩论里的首个非空 Google 回包分别在 10.503 和 10.486 秒。修复前 Long 两个方向的原文／译文首显分别为 0.918／3.080 秒、0.882／3.645 秒。每组仅是该次测量，云端时延有波动。
- **快讲分组和迟到回包**。修复前 Long 在英文 `which is / the anti-obesity drug` 和中文「越／来越大」处切段，英文末尾还在新行重复旧段。现在音频、识别草稿和定稿都归到各自话段，多条连续识别结果按原顺序合并。持续快讲时先找音量回落，已可翻译的子句先送混元。上一句仍可见时，迟到译文按原句及对应原文更新。Long 录屏中可见完整的 `only work in English`、「你不应该骗的就是你自己」和「越来越大」。中文快讲中最长的一条识别定稿为 20.70 秒，期间字幕已分组更新。
- **译文核对**。九组共 38 条识别定稿，每条都收到对应版本的译文，且每条至少有一组双语文字出现在字幕条。按画面、原文及译文事件核对，18 次在下一句出现后补到前一句，未发现串到新句。101 次上移动画均完成，未记录回跳。以上覆盖的是这两段素材的可见状态。
- **识别内容的限制**。Short 普通话将较短音频请求依次拼回原话段，并保留已返回的草稿，快辩仍出现「我认为。但是！你不应该。」后面缺词。英文 Short 也漏了成分名和一小段答话。Long 保住了主要短语，仍把「小骗」听成「小片」。两种 Chirp 在这段辩论中保留了「对方刚才提的，他骗的只是小骗而已」，但开头等得较久。Telephony 在当前项目的 global 区域对普通话返回 400，设置页已显示这个限制。素材没有人工逐字稿，此处只记录能逐项核对的现象。
- **验证**。分批回归共 904 项通过、2 项预期失败（含修正测试导入后单独重跑的项）。快速回归 37 项通过，跳过 1 项联网检查。完整的原始回包、送译时刻、字幕绘制记录及无声画面位于同工作区的 [_artifacts/evidence/google-20261122](../../_artifacts/evidence/google-20261122/)，文件以 `release-模型-方向` 开头。

---

## 2026-11-22 · Azure 中文长句的停顿与双语分组

- **定位与改法**。上轮全段在 326.68 秒结束于「对方刚才」。用同一录音和当时的草稿时序逐帧核对，较早的自然停顿内有音量波动，严格停顿计数被反复清零。中译英话段超过 16 秒时，可用停顿前的音量作为参照，识别至少约 750 ms 的持续回落。草稿尾点必须与停顿相符，继续检查未完整的句尾、译文缺失、草稿过旧和数字静音。24 秒兜底上限照常使用。
- **局部云端对照**。用 302.65–347 秒原音频、两轮同样临时延长云端静音收段时间。旧判定第一段长 22.76 秒。新判定在约 1.06 秒的回落中请求收段，Azure 确认在原音频 321.08 秒的「就是你自己」结束，第一段长 17.88 秒。「对方刚才提的，他骗的只是小骗而已」留在后一组并配有英文。原全段的本地时序对照仅用于复算判据，旧判定在 326.68 秒前没有触发，新判定在 321.18 秒提出收段。
- **后半段原速实跑**。旧版和修复版分别实跑 278.198–556.397 秒。两轮均发布 22 条一致的 Azure 原译文配对，最长均为 21.73 秒，没有短于 1.5 秒且不超过 7 个汉字的定稿。两轮均完整保住「对方刚才提的」。修复版 22 条定稿均在定稿前已有双语草稿，29 次向上换句均完成。
- **译文改写时保留切点**。两轮都发现约 465.30 秒处，已核实的两组因下一句新增衔接词而合并。原文下一句仍匹配、译文词序锚点唯一且贴近句界时，将收到的衔接词放回下一组。用修复实跑的 440–467 秒回包按原速重放，定稿的两组均完整显示，合起来与 Azure 同次结果一致。
- **回归**。全量测试分批 896 项通过、2 项预期失败。快速回归 37 项通过、1 项联网用例跳过。

---

## 2026-11-22 · Azure 中文辩论全段复验与英文改写后的句界修复

- **全段实跑**。使用现有 East Asia 资源，按中译英原速输入《zh-jiebian test.wav》全部 556.397 秒。以开始送音频为零点，中文原文与英文译文分别在 1.785 秒上屏，同一采样帧。完整对账 56 条双语定稿，全部配对上屏，55 条此前已有双语草稿。63 次向上换句完成，无中断、回跳、叠字或空屏。
- **后半段**。21 条 Azure 定稿，最长 23.56 秒。按短于 1.5 秒且不超过 7 个汉字计，278.20 秒后的定稿无短碎段。「靠骗自己的方式」完整显示。约 326.68 秒仍有一次 Azure 原回包在「对方刚才」后收口。该段附近较晚的短停顿缺少完整双语草稿支持，保留云端收段策略。
- **显示修复**。开场和约 34 秒处，字幕条已经核实并分开的两组原译文曾因英文改写而重新合并。保留仍匹配原文的切点，译文以唯一匹配的已确认前句或下一句定位。实跑回包按原速重放和前 43 秒另一次 Azure 实跑均验证两处定稿保留两组。云端复验原文 1.693 秒、英文 1.694 秒首显，8 条双语定稿完整上屏。测试分批 894 项通过、2 项预期失败，界面快速回归 37 项通过、1 项联网用例跳过。

---

## 2026-11-22 · 移除同传设置后的 Azure 英译中实跑

- **实跑**。直接读取现用 Azure 一体式英译中配置（East Asia），原速送入《eng 礼来制药》完整 150.442 秒音轨。以开始输入音频为零点，Azure 首个双语草稿在 1.582 秒返回。1204×415 字幕条的英文和中文在约 1.74 秒同帧上屏。本轮正常排空，未发生引擎降级。
- **双语与换句**。13 条 Azure 双语定稿全部配对上屏，每条在定稿前已显示双语草稿。四次药名问答在定稿前 14.14–15.07 秒分组，定稿前后组数一致。最长 Azure 话段为 18.80 秒。末段 `only work in English` 完整落在同一组。
- **画面**。16 次向上换句都完成，每次约 304–314 ms。采样中无动画中断、回跳、叠字或滚动时的字幕清空。应用发布的定稿与 Azure 原译文逐条核对一致。

---

## 2026-11-22 · 设置页合并百度识别凭证

- **定位与改法**。原设置页单列了百度智能云语音账号，而且保存百度翻译时会误校验语音账号。现在设置页在「语音识别」选中「百度实时」后显示 AppID、API Key、Secret Key 和「测试账号」。百度翻译使用自身的账号，Azure 一体式也可直接保存。
- **同传设置**。旧卡片控制独立翻译的草稿请求节奏。Azure 一体式直接返回草稿和定稿。设置页已移除该卡片，后台继续读取原有草稿参数，主面板工作模式仍负责识别和同传的选择。
- **验证**。用模拟接口走通账号测试按钮，切换模型后经「保存并应用」写入临时配置，并重读确认百度凭证、翻译账号和后台草稿参数。全量测试分批 892 项通过、2 项预期失败。界面快速回归 37 项通过，1 项联网用例跳过。

---

## 2026-11-22 · 悬浮字幕条加宽到 95%

- **定位与改法**。目标是悬浮字幕条。撤回先前误改的主窗口字幕流排版。悬浮条内容比例默认从 0.70 调到 0.95，读取旧配置时升级原 0.70 默认值。右上角按钮通过纵向避让保住正文宽度。悬浮条优先排满当前文字行。
- **实测**。以中英两组字幕验证 1204×415、1536×267、800×200 和 320×80。用户当前 1204 px 的悬浮条，内容列从 843 px 增到 1144 px，有效折行宽度为 1138 px（94.5%）。最窄的 320 px 窗格也有 290 px 折行宽度（90.6%）。四档字幕均在窗格内且与按钮无重叠。全量测试分批 892 项通过、2 项预期失败，快速回归 37 项通过、1 项联网用例跳过。

---

## 2026-11-22 · 礼来制药末段的自然停顿

- **根因**。上轮末段在「医生会开错处方」后有约 480 ms 的实际停顿。按原音频及已录回包时序复算，停顿期间 Azure 草稿落后约 1.8 秒，超过原先 1.35 秒的收段门槛。下一条草稿回到时说话已重新开始，云端随后碰到话段时限，形成 `only / In English`。
- **改法与压力对照**。英译中停顿达到约 320 ms 时，草稿滞后上限放到 2.0 秒，短停顿仍用 1.35 秒，SDK 仍以 24 秒兜底。用同一 120.00–150.44 秒音频对照，两轮都在本地屏蔽同一个短窗里的草稿来模拟迟到，音频和定稿流照常传递。旧门槛再次在 `only / In English` 切开，最长 23.76 秒。新门槛在 320 ms 停顿、草稿落后 1.82 秒时请求收段，Azure 确认前组为 18.88 秒，后组完整包含 `only work in English`。两轮定稿均逐项核对画面。
- **正常原速实跑**。按同一 Azure Speech East Asia 英译中将该录音 150.44 秒完整实跑，这次回包正常到达，四次主要问答均在定稿前分组。末段在 143.51 秒于「医生会开错处方」处收口，实测全程最长 18.80 秒。13 条双语定稿均完整配对上屏，每条在定稿前已有中文草稿。英文首显 1.727 秒，中文 1.729 秒。曾跨句的短语在 149.97 秒完整双语上屏，定稿仍在同一组。全段定稿前后未采样到重新切分、串行或中断动画。全量测试分批共 890 项通过、2 项预期失败。

---

## 2026-11-21 至 2026-11-22 · 礼来制药 Azure 英译中全段实跑

- **原版**。用完整 150.442 秒音轨和现用 East Asia 一体式英译中配置按原速实跑。9 条 SDK 定稿全部按原文发布，均有提前上屏的中文草稿。最长话段 27.44 秒，约 203 词/分钟。原版曾把 `which is ...` 切成独立块，排查试验还发现「药名是什么」的词尾会被移到下一块。部分定稿在真正发布前被当作草稿发送，引发重复排版。
- **修正**。已实测支持的 East Asia 英译中会话在足够清晰的停顿处请求 Azure 成对收段，保留 24 秒兜底。英文遇到未完成的句尾不主动收段。双语排版允许按已核实的停顿映射中文轻微措辞变化。英文疑问句只在原文或下一答句能支持切点时分组，句内关系从句继续留在原组。SDK 定稿只走一次定稿发布。定稿保留已确认的切点，未定的句界不会因补标点再切一次。需要撤下旧字幕块时，在同一次排版补上替补块。
- **全段对账**。复跑收到 13 条 SDK 双语定稿，13 条完整配对并实际显示，均在定稿之前已显示中文草稿。英文首显 2.936 秒，中文 2.937 秒。四次药名问答均在定稿前拆成完整的原译文对应块。第一次约 16.10 秒上屏，领先约 14.70 秒。最长话段 23.76 秒。靠清楚停顿收口的三次主要问答长 18.80–18.88 秒。末段 Azure 仍有一次在 `only / In English` 附近收段。
- **绘制复验**。第三次问答的译文改写后，悬浮条原先会在约 106.29 秒出现一帧只剩一组。用该次 Azure 回包按原速重放 78.60–120.00 秒，撤下旧块的同一帧已补齐替补块。定稿前后均有两组配对字幕可见，无中断或回扫。全量测试合跑一次遇到 Windows 访问冲突，分两批完成后共 890 项通过、2 项预期失败。快速回归 37 项通过、1 项联网用例跳过。

---

## 2026-11-21 · 快语速下的 Azure 双语草稿分组

- **定位**。旧中译英草稿会根据英文译文的句号给中文补句号。真实回包重放中出现了「他骗的只是小。／骗而已」和「操作难度太高了我。」。英译中的原译文对齐有时要等定稿补齐两边标点，容易到收口时突然分组。
- **改法**。Azure 中英互译的草稿保留 SDK 原文和译文。把草稿对应的音频尾点与真实停顿起点核对，分组还要求早期双语草稿在后续两边都能找到对应位置。一边已有句界时，接受至少约 140 ms 的停顿。两边都无句界时，要求至少约 260 ms，并检查有无明显未完的句尾和过短残段。字幕条与主面板共用判据，定稿仍匹配的切点优先保留。
- **实跑与对账**。用原辩论片段 334.79–382.00 秒按原速实跑 Azure 中译英。「越来越大／到最后」在 355.60 秒分开显示了两组双语草稿，早于约 359.22 秒的终译发布 3.62 秒，两个 SDK 定稿均完整配对。之后对同一批回包按原速重放，保留有确证的切点，英语首句改写、标点改为逗号以及最终译文替换时，两组都没合回一组。英译中用双视图回归验收无标点草稿按停顿分组、补标点后复用已有字幕块和下一句译文归属。全量单测 885 项通过、2 项预期失败，快速回归 37 项通过、1 项联网用例跳过。

---

## 2026-11-21 · Azure 中译英优先在自然停顿处分组

- **根因与对照**。用中文辩论后半段 278.198–556.397 秒原速实跑。原有 480 ms／20 秒策略从后半段起播时能保住「靠骗自己的方式」，但从 334.79 秒单独起播时，Azure 会提前结束在「靠骗自己」。单调为 400 ms／22 秒又在「典型的／自己的方式」处切开。单独把上限放到 22 秒的短对照也出现「让／自己的世界」，未采用。
- **收段链路**。当前 East Asia 的 Azure 中译英部署实测支持在同一输入流提交已送出的音频，并在双语定稿带回确认令牌。当前段持续至少 12 秒，音频在近期峰值下持续回落至少约 240 ms，而且双语草稿仍贴近这一停顿时，才请求 Azure 在此收段。请求期间继续送音频和发布草稿。已实测支持的路径保留 480 ms 自然断句并以 24 秒兜底，其余 Azure 中译英路径继续以 20 秒兜底。译文仍和同次 Azure 回包的原文配对。
- **实跑对账**。原策略 23 条双语定稿，最长 20.00 秒、中位 9.92 秒。24 秒兜底方案 21 条全部正确发布，对应 22 组字幕完整上屏。每一段在定稿前都看到双语草稿，最长 21.73 秒、中位 13.64 秒，没有至少 28 秒的合包或短于 1.5 秒且不超过 7 个汉字的碎段。新方案在原音频约 356.05 秒草稿已显示「靠骗自己的方式」，约 368.80 秒在「不要做一个虚假美丽的世界」后收段。334.79 秒起播的同片段对照也保住了目标短语，邻近的「漂亮的世界」仍被 Azure 定稿为「漂亮的」。
- **静音收尾**。早期主动收段试验会把刚好落后的草稿当成完整句尾，或在文件末尾补的数字静音上重复收段。加入草稿音频进度核对和数字静音排除。后者用原录音最后约 26 秒单独实跑复验，三条定稿全部配对显示，末尾没有额外短包。

---

## 2026-11-21 · Azure 中文辩论全段复验与长段拆分

- **全段对照**。同一段 556.4 秒音频按原速实跑两遍。保留原断句策略、带音频起点修复的第一轮收到并发布 48 条 SDK 双语定稿，原来漏掉的两段在 375.64 秒、511.47 秒完整出现。后半段仍有 5 个至少 28 秒的长包，最长 29.96 秒。
- **云端分段**。Azure 一体式中译英使用 `Time` 策略，停顿参数 480 ms，最长段配置 20 秒。当前 Azure 翻译端点拒绝 `Semantic`，实测 620 ms 的时间分段在「我们要／是面对自己」处断开，480 ms 样本走到了较完整的停顿处。连续讲话期间仍逐次更新双语草稿。
- **第二轮实跑**。原文首显 1.872 秒、译文首显 1.874 秒。52 条 SDK 原译文定稿全部按原回包发布，正常排空，后半段至少 28 秒的长包降为 0 个，实测最长 20.04 秒。第一处漏段在约 355.1 秒、375.4 秒分两组上屏，前组比原先等整包定稿提前约 20.5 秒。第二处在约 512.2 秒已显示讲到「更美好的世界」的双语草稿，约 514.0 秒完整显示对应定稿。全段 4 个孤立的短片段同时短于 1.5 秒且不超过 7 个汉字，存在达到时限时切在半句话里的情况。
- **界面句界**。实跑记录中有中文「即便我现在数学不好……」按句号数分到了下一句的英文「I think I still have hope in life.」。中译英字幕条和主面板改用同一音频段较早收到的双语草稿来核实切点。核实到的切点允许分组，其余内容以原回包配对显示。回放全段实际 Azure 回包逐项检查字幕内容，52 条定稿对应的 55 组双语标签均完整出现。另以原速复验开头、两处漏段和错配样本，未见字幕条清空或滚动叠字。一次全量测试在创建字幕条时遇到 Windows 访问冲突，独立复跑 881 项通过、2 项预期失败。快速回归 37 项通过、1 项联网用例跳过。

---

## 2026-11-21 · 中文辩论 Azure 实跑与起点回调修复

- **全段实跑**。按当前 Azure Speech East Asia 一体式中→英配置，以原速输入《zh-jiebian test.wav》556.4 秒。以音频开始输入为零点，字幕条原文首显 2.192 秒、英文首显 2.192 秒。原版开场两组字幕完整出现于 6.864 秒。Azure 48 条定稿中有 28 条含多个中文句子，最长一条 29.96 秒。全段只有两条同时满足不足 1.5 秒且不超过 7 个汉字，未见连续成串的碎切。
- **开场积句修复**。Azure 草稿中文常没有标点。英文出现下一句、且能与之前的双语快照核对时，在中文草稿对应处补展示句界。当前句缩写或回改时保留仍吻合的配对。前 85 秒复验原文首显 1.333 秒、英文首显 1.335 秒，开场两组完整出现于 6.065 秒，该轮首个终稿到达于 6.521 秒。首显取实际绘制采样，云端首字时间会随每一轮连接波动。
- **后段漏句修复**。全段回包逐条对账发现应用只发布 46 条双语终稿。音频约 375.8 秒和 511.4 秒的两个 Azure 结果分别覆盖 29.96 秒和 11.4 秒。Azure 将句首音频偏移向前修正后，原逻辑仍按最早一版、偏晚的草稿起点归属，导致将这两段当作旧句。切换时改用上一条定稿的实测音频尾点，并接纳仍归同一活跃段的起点修正。按原时序离线重放原始 SDK 回包，修复后 48 条双语终稿全部发布，对应原文与译文一致。
- **修复后云端复测**。重新输入原音频 307–390 秒和 460–525 秒。两个窗口分别收到 4 条和 6 条 SDK 双语定稿，全部按原文配对上屏，两场均成功排空。全段首轮与两个窗口均未发现错挂到其他原文的译文。

---

## 2026-11-21 · Azure 一体式的句界与双语配对

- **排查**。中→英的本机记录里出现过「可是」下面配另一句较长的英文。本地 300 ms 停顿、4.5 秒切段与 Azure 自己的句界叠加，定稿后还会同步重启会话。无终译时，旧逻辑会从全局拿一条中间译文补上。10-29 的连续三句对照已经验证过，一体式同一会话能继续返回中间译文。
- **节奏**。一体式在同一 Azure 会话里持续接收草稿，用 SDK 定稿收口。移除该路径的本地时长硬切和中文按标点再次切行。连续送入实际停顿让 SDK 判断句尾，超过 2 秒无声仍未收到定稿时先用草稿占位。默认 Azure 句尾停顿中文 620 ms、英文 750 ms。Azure 仅识别继续用原策略。
- **配对**。发送原文和译文的同一快照，定稿按音频偏移归属。Azure 缺终译时，只在偏移和正文都匹配时使用同句草译。迟到的终译也重新核对当前定稿原文。悬浮条与主面板只拆可确认的双语句界。原译文句数不等、无法确认边界时保留整组。对齐后的下一句不会被旧定稿清空。
- **验证范围**。本地用模拟 SDK 回包验证连续讲话、超过旧硬切点仍出双语草稿、旧定稿晚到、重复回包、缺译文及句数不等。主面板和悬浮条验证保留未能拆分的双语组，拒绝原文版本不符的旧译。全量单测 877 项通过、2 项预期失败，快速回归 37 项通过、跳过 1 项外网用例。Azure 线上重新识别的句长和延迟待实测。

---

## 2026-11-20 · 左侧两句字幕与迟译留读

- **排版**。悬浮窗默认停在屏幕左侧，上一句在上，当前句在下。两句的原文及译文都左对齐。1536×267 窗格、40 px 译文字号时，两组之间间隔 22 px，组内间距为 6 px。极矮的窗格优先显示当前句。设置预览同步显示两句。
- **切换**。最旧一句向上滚出，中间保留的一句沿同一条轨道上移，新句自下方进入。两句之间不复制中间那句。若将离场的句子还没有译文，最多等 1.4 秒，再给刚上屏的译文至多 0.9 秒阅读时间。旧句的流式回包只在原句还可见或仍是当前句时接收。回包仍按原文身份校验。
- **复验**。本地按原时序回放《eng 礼来制药》前 65 秒的识别和翻译回包。观察到 9 次晚到中文补进屏幕上方的对应句，24 次向上滚动完整，未见滚动帧叠字。全量单测重跑 875 项通过、2 项预期失败。快速回归 37 项通过，外网用例跳过。

---

## 2026-11-20 · 礼来制药音频，字幕上推与当前句英译中

- **复现**。用火山 `bigmodel` 和混元 `hy-mt2-pro` 实跑 `eng 礼来制药` 音轨前 65 秒。旧版本 24 次切换只移动遮罩，中文译文累计显示约 1.2 秒。火山持续返回累积原文，多句混译也很难可靠定位到字幕条当前的末句。
- **排版**。1536×267 的窗格在整个切换过程中固定。旧句向上移动，同时从下沿逐步裁出，新句从下方上移。沿用当前配置的 300 ms。该窗口下英中标签相距 6 px，间距随字号缩放。连续原文按句末标点换页，过长句优先选从句标点，在词间换页。缩写、小数和常见残句保留原语义边界。
- **送译**。火山英语配混元中文时，悬浮条独立发送当前句，候发只保留最新一条。混元流式正文按行号、句内位置和源文字版本上屏，完整回包替换同一句草稿。主面板走完整原文终译。实验中的逐句补译会堵住直播回包并拖延停机，已改为独立处理。当前句和历史终译分别按 1.65 秒和 3 秒的最短发送间隔共享同一账号额度。当前句流式请求最多等待 3.5 秒的读取间隔，超时后继续处理最新一句。
- **复验**。前 65 秒内排除动画帧后，中文可见时长约 1.17 → 14.35 秒，首原文到首译文 8.37 → 7.46 秒。两轮云端响应独立到达。成功请求的排队中位数 1.08 → 0.40 秒，发送到首段正文 1.15 → 1.34 秒。新版本有 10 笔请求可直接对应字幕条画面，首段正文到绘制中位 83 ms。
- **画面与稳定性**。25 次切换完整，旧句上移实测 26 px。录像在首次字幕出现后共 1573 帧，均保留可见文字。全场每 60 秒最多发 43 次，无 429。两次读取超时和一次连接超时之后，后续译文继续上屏，约 8.1 秒排空。个别火山回包带着拼写偏差或句尾残片，仍会影响译文准确度。全量单测 873 项通过、2 项预期失败，快速回归 37 项通过、跳过 1 项外网用例。

---

## 2026-11-20 · 腾讯混元流式预览与双语实跑

- **链路**。腾讯混元读取 SSE 的译文正文。悬浮条先显示能与当前原文配对的单句预览，完整响应按原请求的草稿或终译身份交付。半包多句译文暂缓显示，以免把第一句译文贴到末句。新请求的短预览也不会把屏上的长译文缩回去。中断或迟到的预览按请求、原文快照和行号管理。
- **回归修复**。初次流式实跑明显变慢，中→英有 3 次连接或读取超时。收到 `[DONE]` 后读完 HTTP 响应尾部，便于同一连接继续用于下一笔请求。用原两段复测时，两场都正常排空，未发生请求错误。回改 `50`→`500` 后到达的旧译也在覆盖现有字幕前拦下。撤回下一句预览时，仍符合原文的旧译保留在对应句内。
- **样本**。火山 `bigmodel` + 腾讯混元 `hy-mt2-pro`，`en-fin-110s.wav` 第 8–68 秒、`zh-fin-120s.wav` 第 11–71 秒。各方向比对整包和修复连接复用后的流式模式。保持 1536×267 的窗格和 300 ms 幕帘。

| 方向 | 入队到出队 P50 | 请求到首段正文 P50 | 原文首显到译文首显 |
|---|---:|---:|---:|
| 英→中 | 0.64 → 0.88 秒 | 1.57 → 0.91 秒 | 4.79 → 3.32 秒 |
| 中→英 | 0.50 → 0.54 秒 | 1.52 → 0.99 秒 | 4.52 → 1.71 秒 |

整包的「首段正文」在完整响应到达时读取。界面首显取每场字幕条首次显示实际译文且未被幕帘遮挡的采样。两方向流式各有 33 / 35 笔成功请求，整包各有 38 笔。请求结束 P50 仍分别增加约 0.22 / 0.29 秒。真实录屏里有可逐条配对的流式预览在对应响应结束前上屏。另用相同识别文本做了六组交替请求，五组双方成功，其中四组流式先返回正文，配对中位提前 1.12 秒。

- **画面复验**。中→英整包和流式的真实回包分别按原间隔重放。原来 2 次和 1 次的「原文未变、译文退回待译提示」均未复现。两方向流式实跑共 22 次幕帘，未采样到中断、倒扫或整条空白。
- **多句配对**。录屏中有一处两句原文返回三句译文，旧比例规则把前一句的「情绪低迷，对吧」接到了下一句的回调数字上。腾讯混元悬浮条改用可确认的句界。句数不同时只用顺序唯一匹配的问号或感叹号作分界。找不到分界时保留已有效的译文，主面板仍保留完整响应供回看。
- **配置**。已对当前混元配置启用 `tencent.streaming`。「设置 → 翻译 → 逐步显示腾讯译文（流式）」可切换。旧配置缺少该字段时使用整包，单独的模型评测仍可直接调用整包接口。
- **最终复验**。两段流式回包按原到达间隔重放。已定位的串句与译文闪回均未重现，13 次英→中、9 次中→英幕帘完整。全量测试 869 项通过、2 项预期失败。

---

## 2026-11-20 · 火山与腾讯混元真机回包复测

- **实跑**。用当前的火山 `bigmodel` 和腾讯混元 `hy-mt2-pro`，按实际采样速度送入两段真实财经发言。英→中为 `en-fin-110s.wav` 的第 8–68 秒，中→英为 `zh-fin-120s.wav` 的第 11–71 秒。字幕条使用当前配置的 1536×267 和 300 ms 幕帘。两场均顺利排空，未触发识别降级。英→中收到 22 条终译，中→英收到 8 条。
- **发现**。标点回改、合并句块时，先拆当前块再等 16 ms 的重排，英→中采样到 3 次空白，中→英采样到 5 次。`The.`、`But.` 和 `那` 等短残片也会触发翻页。另有两例半句译文误挂到已经增长的长句，例如 `It's still.` 单独翻成「还静止着」，随后显示在 `It's still a good opportunity` 下。
- **修复**。同一轮提交对句块执行撤换和重排。火山的短尾先等正文或对应译文，稳定满 1 秒也可切换，明显未完成的短尾等待 1.5 秒。火山在新识别行延续同一句时原位更新。英文两词以内的覆盖文本在原文实质增长后，屏蔽这版容易产生歧义的旧译。
- **同回包复验**。事件来序和间隔取自两场云端实跑，使用微软雅黑 UI 重绘。8 次空白降为 0。上述短残片误切和两例误挂均未复现。英→中 13 次、中→英 9 次实际换句，幕帘无中断或回退。Windows 动画专项 16 项通过。一次全量测试进程在 Qt 处理中异常退出，独立重跑 859 项通过、2 项预期失败。
- **译文等待**。英→中译文事件相对对应定稿晚到中位 2.84 秒、最慢 4.60 秒。中→英中位 4.91 秒、最慢 8.60 秒。这段时间字幕条会显示当前原文和待译提示。修复针对画面切换和译文归属，以上时间包含实际管线等待。

---

## 2026-11-20 · 幕帘播完再换句，字幕随窗格缩放

- **现象**。11-14 的补拍修复挡住了自动重排，动画中的草稿、定稿和译文回包仍会主动结束幕帘。累计原文新增下一句时，上一句的译文还可能被按新句数重新分配。
- **换句**。保留自下而上的裁剪边界，动画时窗格和文字位置固定。管线继续接收原文和译文，画面合并更新，在幕帘结束后绘制最新状态。连续收到多句时优先跟上最新一句。默认时长 450 ms，已保存的时长继续生效。
- **缩放**。悬浮条固定展示一句。移除主界面、设置页和右键菜单中的悬浮条字号控制。宽高共同决定字号，拖动时即时折行和缩放。手动高度保持固定。高度设为「随宽度」时按比例缩放，换句时窗格尺寸稳定。超长句先缩字，极小窗格放不下全文时显示省略号，原文和译文仍可在主面板回看。
- **译文**。译文事件携带实际送译的原文，用覆盖内容匹配同一句，保留同句续写时已有的译文。原文句界变化或续出下一句时，上一句的译文不会分给后面的句子。回放旧事件时沿用覆盖版本。整段合译的语义对齐仍受回包提供的信息限制。
- **对照依据**。讯飞同传将回包和播放分开，尾部修订和展示调度各自处理。iTour 的 654/655 分开更新中间译文和终译。AutoCaption v1.2.0 只翻定稿，减少抖动的代价是少了说话中的译文。LiveCaptions Translator 将字幕同步、翻译队列和窗格分开，OBS LocalVocal 也将原文和译文送到独立的展示缓冲。沿用 EchoBridge 的模型配置接口和按版本交付，由窗格独立控制绘制节奏。[LiveCaptions Translator 源码](https://github.com/SakiRinn/LiveCaptions-Translator/blob/master/src/Translator.cs) · [OBS LocalVocal 源码](https://github.com/royshil/obs-localvocal/blob/master/src/transcription-filter.cpp)
- **验证**。854 项通过，2 项预期失败。快速回归 37 项通过，云端项跳过。对火山中英、Azure 一体中英及 Qwen 一体英文的 1,225 条历史事件，在两种尺寸下回放，观察到 214 次换句。窗格尺寸固定，画面没有回跳到旧识别行。另在 Windows 125% 显示缩放下验证了中间帧的文字裁剪和拖动时的双语字号变化。云端实时识别和翻译的延迟与准确性尚未复测。

---

## 按症状索引

| 症状 | 哪一天 | 根因关键词 |
|---|---|---|
| 字幕说着说着消失 / 说完才出现 | 10-29、10-31 | `accept()` 只回未定稿；静音期没保活 |
| 同一句出现多行、每行带全文 | 11-01 | `strip_head` 字面匹配失败 |
| 每块少最后一个词 | 11-02 | 硬切没等识别器追上（`cut_grace_ms`） |
| 一句话占满整屏 | 11-02 | 硬切没封行（`cut_is_boundary`） |
| 中文断在词中 | 11-02 | 用了英文 280ms 阈值 |
| 原文一直长、译文不动 | 11-01 | 片段续写没重翻 |
| 译文错一格 / 整排错位 | 11-02 | 句数不等还走句对齐 |
| 定稿后变回灰字 | 10-31 | 迟到草稿覆盖终态 |
| 开头丢 1–2 秒 | 11-02 | `PendingAudio` 太小 |
| 停止后最后一句不落 | 10-31 | `stop()` 没排空队列 |
| 落句慢、延迟数字为空 | 10-29 | 把云端 `SegmentationSilenceTimeout` 设成 1250ms |
| 切引擎后一个字不出 | 10-29 | 复用了已 close 的识别器 / 首句在 `accept()` 里建连 |
| 阿里英文用错项目 | 10-29 | 英文 AppKey 未填时静默退回中文 key |
| 字幕块末行被裁 | 10-29、11-01 | `sizeHint()` 低估高度 |
| 滚动条不再跟随 | 10-29 | `setValue(maximum())` 贴底 |
| 拉高字幕条还是只显示两句 | 11-29 | `auto_rows` 被 `overlay_rows` 写死 / `ROWS_KEEP` 把旧段丢了 |
| 英文一句一块，字幕上下翻飞、译文老回退 | 11-29 | `caption_unit_sentences`（英文本 2 句一块） |
| 字幕条按钮不见了或挤成一团 | 11-29 | `_btn_level` 退化档位与 `_place_btns()` 量宽 |
| 配置被空账号覆盖 | 11-29 | `AppConfig.save()` 的凭证护栏（自动留 `config.json.bak`） |

---

## 2026-11-14 中午 · 幕帘 450ms；长句改为缩字，不再把译文顶掉

- 幕帘 `motion_ms` 300 → **450**，`InOutCubic`。
- 字号基准 `REF_WIDTH` 1080 → **1200**（1536 宽：44px → 40px）。
- 长句三层原因一起修：①基准偏大；②`align_blocks` 按 `stream_block_lines=2`
  拆块，`history_lines=1` 只显示最后一块 → 字幕条改用 `OVERLAY_BLOCK_LINES=40`
  （一句一块，主界面字幕流不变）；③装不下时以前撑高条子（470px，底部被裁），
  现在**先缩字**（`_fit_font_to_height`，按句单向缩到 16px 下限，换句重置）。
- 连带 bug：换句重置缩字 → 重折行 → `_content_gen` +1 → 16ms 补拍把刚起来的
  幕帘当"新内容"收掉（看着像硬切）。`_flush_layout` 在 `_fit_height` 之后刷新
  水位。有用例且已验证去掉修复就红。
- **验证**：850 passed / 2 xfailed；离屏回归 37 通过 / 1 跳过。

---

## 2026-11-14 上午 · 字幕条版式（居中/70%/字号随窗口）+ 幕帘改成遮罩边界

**"译文堆在左上角"**：内容区是 QVBoxLayout 排的、宽度吃满、文字左对齐、短内容贴顶。
改成 `_place_rows()` 直接算几何：内容列 = 条宽 × `ui.content_ratio`（默认 70%）居中，
行内文字居中，内容块纵向居中；自动高度时 窗口高 = 内容高 / 0.7。
字号改成**随条宽等比缩放**（`overlay_font_px` = 基准宽时的字号，当时取 1080，
当天中午改成 1200），只跟宽度走（跟高度会自激）。窄条上内容列给右上角按钮让路。

**幕帘**：截屏版是一块黑帘；整块平移版没有"逐步"。中间试 `setMask()`——
Qt 的遮罩不裁子控件，文字在 QLabel 里，`mask()` 全对但屏幕没有裁剪。
最终用**两个固定窗格**：`view_old` 露边界以上（旧内容副本，不动），
`view` 露边界以下（本屏内容，行整体下移同样距离保持画面位置）；边界自下而上扫，
300ms InOutCubic。每帧都有一行字被切成一半，旧句从下部消失、新句从下部出现。

**验证**：846 passed / 2 xfailed；离屏回归 37 通过 / 1 跳过。新增
`tests/test_overlay_layout.py`（居中 / 70% / 纵向居中 / 字号随宽度 / 滑块改基准 /
长句不越界 / 按钮让路）。

---

## 2026-11-13 深夜 · 译文逐句落位；幕帘改成文字本身

**英译中译文堆在最后一块**：`align_blocks` 句数不等时把整段译文塞进一个
空原文块。改为按原文块长度比例切分、切点吸标点，不再新增空块。
面板实测 4 句英文 → 4 块，每块下面对应一句中文。

**幕帘被做成黑帘子**：上一版截 frame 画面滑出，半透明底一起被带走。
改为**动文字控件本身**：退场块脱离布局留在屏上，从原位滑到 `y-delta`；
其余块从 `终点+delta` 一起上移；240ms OutCubic，滑完删除退场块。
`_fit_size` 防自己 resize 误杀，`_content_gen` 防 16ms 补拍误杀。
实测 y 41→14→−13→−24→−35，约 240ms 消失。

**验证**：837 passed / 2 xfailed；离屏回归 37 通过 / 1 跳过。

---

## 2026-11-13 晚 · 按讯飞报告修订：译文覆盖契约 / 等待窗口 / 幕帘

**P0 引擎受理、界面拒收**：前缀译文事件只带 `src_rev`（旧），界面拿它比
当前正文版本 → 整条译文被丢。新增 `attach_rev`（受理时正文版本）与
`cover_rev`（实际覆盖版本）；界面按 attach 判迟到，并用每行最近 12 版正文
按同一前缀判据复验（送达前原文又升版也不误杀）。

**P1 等待窗口**：`_sweep_awaiting` 1.5s 摘条目让 8s 兜底失效、迟到定稿全丢。
改为 1.5s 只封口+记指标（`_settled_awaiting`），8s 才摘。`_mt_busy` 覆盖到
发布结案，三个提前 `continue` 分支补复位。ASR 自带译文草稿改按行号发布
（Azure 英文 32s：草稿 0 → 51）。

**前缀判据**：只认严格前缀；数字（2→2,000、1→1.5）、撇号（well→we'll）
判不同句；中文不做 ASCII 词边界判断（否则所有中文前缀被判死）。

**幕帘**：悬浮条"最旧块被挤出"时旧画面向上滑 240ms（快照滑出，不搬控件），
主面板贴底改 240ms 平滑滚动；`ui.motion=off` 可一键回退硬切换。

**第二轮独立复审**：7 项修复全部闭合；另修 5 个 P2（`_finalize_async` 的 settled
标记、时间/连字符前缀、ASR 草稿死兜底、清屏台账重置），P1 `extends` 抹撇号改为
界面侧统一用 `is_prefix_version`。`align_blocks` 的"独立译文块"属 STAGE5 既定设计，
登记不改。

**验证**：841 passed / 2 xfailed；离屏回归 38 项（37 通过 / 1 跳过）。
详见 `docs/reviews/复盘_字幕与译文流回退_20261112.md` §13–17。

---

## 2026-11-13 · 译文改成"边说边出"（iTour 654/655）+ 翻译源换腾讯混元

**现象（用户）**：译文总等一句话说完才出，没有同传感；百度翻译额度用完。

**iTour 对照**：654 = 临时译文写进同一个结果对象并输出（边说边更新），
655 = 句末终译。我们的 `draft_translation` 就是 654，但被三道闸门挡死。

**三道闸门**：

1. `_mt_loop` 里"同一行有定稿在排队就跳过草稿"——说话时定稿几乎总在队列，
   火山英文 32s 只剩 1 条草稿；
2. `Line` 里"落过一次终译后草稿一律不许回来"——行还在长也不再出草稿；
3. 界面 `sealed` 永久封行，第一次静默 1.5s 之后草稿永远被拦。

**改法**：草稿只为"已封口"让路（不再为排队中的定稿让路）；原文又长了
（`rev > mt_rev`）允许草稿覆盖终译；界面收到新原文就解封；草稿截断点从
"最近 120 字"改成"360 字以内、句末截断"（只翻尾巴会让按句对齐失败）；
草稿只是续写上一版终译时保留终译样式，避免每秒黑→灰闪。

**实测（腾讯 hy-mt2-pro）**：阿里中文首条草稿 3.55s（终译 7.3s 才到），
25 草稿 + 13 终译；百度英文 21 草稿 + 6 终译；火山英文 22 终译（约 1.1s/条）。
混元延迟 91/275/551/919 字 → 1.39/1.20/1.49/2.30s。

**配置**：用户 `config.json` 已是 `tencent_mt`；`config.example.json` 同步改默认。

**结论**：单测 816 passed / 2 xfailed；离屏回归 38 项（37 通过 / 1 跳过）。
详见 `docs/reviews/复盘_字幕与译文流回退_20261112.md` §7–12。

---

## 2026-11-12 · 回到 A 介入前比对：译文流断流 / 清屏 / 中文重复

**现象（用户）**：A 介入后问题更多，要求回看 11-04 及更早的设定，逐引擎修。

**方法**：`01aecc6` 检出独立工作树，同一音频、同一引擎、同一 config 跑
`tools/run_provider.py` 对照。详见 `docs/reviews/复盘_字幕与译文流回退_20261112.md`。

**三处回退**：

1. **译文流被严格版本核对饿死**：火山英文 32.5s，基线 31 条译文，回退后 1 条。
   根因 `try_accept_translation` 要求"译文对应的原文 == 当前正文"，而累积型
   引擎的正文每秒都在长。改为只否**被改写**的旧译（`is_prefix_version`），
   逐引擎开关 `SubtitlePolicy.mt_accept_prefix`（默认关，只开火山/阿里/Qwen）。
2. **原文升版即擦译文**：`RowOrderGuard.note_source` 凡 rev 变大就清，
   说话期间每秒清一次。改为续写（`extends`）保留、改写才清，两个界面同判据。
3. **中文同句重复 3–4 遍**：逐段水位 `prefix + inc` 在前缀没剥掉时把上一段
   全文又粘一遍。改为 `cumulative_text`：剥掉才前接，否则以本包全文为新水位；
   全局链 `_delivered` 仍用 `chain_text`，历史语义不变。阿里中文从 18 行/488 字
   回到基线的 13 行/201 字。

**结论**：单测 813 passed / 2 xfailed；离屏回归 38 项（37 通过 / 1 跳过）。
逐引擎复验：火山 38/30/2 行、阿里英文 36/30/1 行、阿里中文 13/13/13、
百度 6/6/6、谷歌 7/7/6、Azure 8/8/8。
**未做**：一句一行（试过，真机只切 3 行且会重抄，撤回并登记）、Qwen 译文错一位、
封口后草稿永久被拦。百度翻译 22:06 起余额不足（54004），非代码问题。

---

## 2026-11-09 · P4-06 收口（八）：确认状态按音频段、迟到占位在拼行之前拦

**现象（A 的第十轮复核）**：① 两段拼在同一行时，第一段的确认状态让**第二段**的正常
占位被拒，新原文继续配着旧终译；② 旧占位被拒前 `_rows.commit()` 已经改了拼行状态，
下一段续写时已确认的「仅当警报解除」会丢。

**根因**：确认状态挂在**行**上（一行可由多个音频段拼成）；拦截点在 `apply_source`
（commit 之后）。

**改法**：
- 确认状态按**音频段**记录：界面用 `meta.seg` 当键（`RowOrderGuard.order_key`），
  引擎按 `seg.id`/`seg_id` 记 `_seg_confirmed`；`Line.apply_source` 的行级"已确认拒占位"
  规则删除（误伤下一段）。
- 同段迟到占位的判定提到 `_rows.commit()` **之前**：不进拼行、不发事件、不动行状态。

**结论**：测试 765 passed / 2 xfailed；界面回归 38 项（37 通过 / 1 跳过）。
新增两条走**正常拼行路径**的回归：下一段占位可显示；旧占位被拒后续写仍保留已确认条件。
真实模型盲评与同轨迹复跑仍**未测**。

---

## 2026-11-09 · P4-06 收口（七）：真定稿优先，迟到占位不得覆盖已确认正文

**现象（A 的第九轮复核，离屏复验）**：暂停占位提交、先送达带「仅当警报解除」的真定稿，
放行后旧占位拿到更高的 `rev`，覆盖带条件正文，真定稿的译文被判过期，封口后两个界面
都没有译文；即使占位与真定稿同文，仅让占位事件晚送达，也会把两个界面切回占位状态。

**根因**：`apply_source` 对占位/定稿一视同仁（文本不同就 bump 版本、覆盖状态）；
界面只比 rev，同文占位晚送达时版本号一样，拦不住。

**改法**：
- `Line.apply_source`：行一旦**确认**（收过非占位原文），迟到占位一律拒绝受理——
  不改原文、不让译文过期。
- `RowOrderGuard.src_confirmed`：收到真定稿（非占位且带 `rev`）即确认；已确认的行
  再收到占位事件一律拦（`stale_source`）。**partial 不算确认**，否则正常的占位也被拦。

**结论**：测试 763 passed / 2 xfailed；界面回归 38 项（37 通过 / 1 跳过）。
新增「提交前挂起」「送达前挂起」两条并发回归，均断言封口后确认原文与终译在两个界面
上保留。真实模型盲评与同轨迹复跑仍**未测**。

---

## 2026-11-09 · P4-06 收口（六）：占位转正触发终译、清理判据按界面实际持有

**现象（A 的第八轮复核，离屏复验）**：① 占位事件先清掉草稿，随后同文真定稿被原文去重
挡住：没有 `mt_submit`，封口后两个界面都没有译文。② ASR 自带草稿事件**同时缺 `rev`
和 `seq`**，带条件的首条定稿到达后两个界面仍保留无条件旧草稿。

**根因**：`apply_source` 见同文一律拒绝（连"占位 → 真定稿"的状态确认也挡掉，占位本身
不入队翻译）；清理判据用 `dst_seq` 推断"有没有译文"，缺 `seq` 的草稿被漏掉。

**改法**：
- `Line.apply_source`：同文只在「占位 → 真定稿」时受理——不改文本、不 bump 版本号，
  但返回 `rev` 让调用方触发一次终译；其余同文仍拒绝。
- `RowOrderGuard` 新增 `dst_present`（界面**实际持有**译文的行）：`note_translation`
  无条件登记，`note_source` 只要手里有译文且版本更旧（或没记版本）就清。

**结论**：测试 761 passed / 2 xfailed；界面回归 38 项（37 通过 / 1 跳过）。
新增两条引擎→双界面回归（草稿→占位→同文真定稿→封口；ASR 草稿缺 rev/seq 时首条定稿
立刻清屏）。真实模型盲评与同轨迹复跑仍**未测**。

---

## 2026-11-09 · P4-06 收口（五）：同文去重限同版本、首条定稿清 rev0 草稿

**现象（A 的第七轮复核，离屏复验）**：① 原文只改标点、两版译文同文：`rev2` 到达时两个
界面清掉旧译，随后 `rev2` 的译文被记 `mt_dup`，排空后两个界面都没有译文，`mt_rev`
停在 `rev1`。② 首条 partial 没有 `rev`（草稿属 `rev0`），带「仅当警报解除」的首条 `rev1`
定稿到达时，两个界面都保留无条件旧草稿，直到终译到达。

**根因**：`same_text` 去重不分版本（新版同文也被挡，界面拿不回译文）；`note_source`
只在"已记过原文版本"时才比译文版本，首条 final 时台账是空的。

**改法**：
- `Line.try_accept_translation`：同文去重只在 `rev <= mt_rev` 时成立；新版返回同文 →
  更新 `mt_rev`、发事件通知两个界面、按新版结案（`mt_publish`）。
- `RowOrderGuard.note_source`：首条 final 也比 `dst_src_rev`；译文没记版本（来自不带
  rev 的 partial）时，任何 `rev ≥ 1` 的定稿都算升版，清掉旧草稿。

**结论**：测试 759 passed / 2 xfailed；界面回归 38 项（37 通过 / 1 跳过）。
新增引擎→双界面回归两条（新版同文恢复译文、首条定稿清草稿），账本口径用例两条
（同版本同文 = `mt_dup`；新版同文 = `published`）。真实模型盲评与同轨迹复跑仍**未测**。

---

## 2026-11-09 · P4-06 收口（四）：术语 A/B 能过验收、超时档位进条件、两个界面同判据

**现象（A 的第六轮复核）**：① 120 条固定集、两轮只翻 `--glossary`，116 条输入变化，
`--expect terms` 返回 1（开关名不一致）；省略 `--expect` 后配对通过，命令仍返回 1
（固定集没有语境探针）。② 两轮实际读取超时 1s / 12s，日志都记 12s，A/B 通过；
注入的 `ReadTimeout` 被归为普通 error。③ 主面板挡住迟到旧译，悬浮字幕条仍把它配给
带条件的新原文；反过来旧原文最后抵达，原文被回退、新版译文配给旧原文。

**根因**：`--expect terms` 与产物开关键 `glossary` 不同名；题面检查把"没得查"当不合格；
只记 harness 超时上限、只看最外层异常；版本判据只写在主面板，且原文分支不看版本就覆盖。

**改法**：
- `EXPECT_TO_SWITCH`（terms/glossary → glossary），比较字段时再映射回 `terms_sent`；
  无语境探针 → `contrast_report` 记 `applicable=False`，退出码不再被拖累。
- `prepare_request` 回传 `http_timeout_ms`（与 harness 上限 `timeout_ms` 分开记），
  进 `RUN_KEYS`；`is_timeout()` 沿 `__cause__`/`__context__` 走异常链认超时。
- 抽出 `ui/event_order.RowOrderGuard`，主面板与悬浮字幕条共用：原文分支先 `stale_source`
  再写；译文按受理时的 `src_rev`/`seq` 拦；原文升版时清掉旧版译文（否则另一种到达顺序
  下"旧译挂新原文"照样错配）。

**结论**：测试 756 passed / 2 xfailed；界面回归 38 项（37 通过 / 1 跳过）。
工具层：`--a g_on --b g_off --expect terms` → 120 条 / 116 条变化 / 核验 True /
题面不适用 / 退出码 0。真实模型盲评与同轨迹复跑仍**未测**。

---

## 2026-11-09 · P4-06 收口（三）：语向按实际请求核、开关必须翻转、迟到旧译被面板拦下

**现象（A 的第五轮复核）**：① 拦下 14 条探针请求：两轮各有 9 条标 `zh>en`，实际却要求
输出中文；A/B 只比样本标签，照样通过。② 两轮都 `context=on`、只把上文轮数 1→2，
`--expect context` 仍判通过。③ 暂停"已受理未发出"的 `rev1` 译文，先送达带条件的 `rev2`
原文再放行旧译，离屏面板一度把「新原文 + 旧译文」放在同一行。

**根因**：一个翻译器的目标语是配置里定死的，混方向集共用它；`pair_by_id` 只核 `dir`
标签、只核"请求内容变没变"；事件里的版本/序号是受理之后现读的，面板又不看译文对应的
原文版本。

**改法**：
- `RunConfig.translator_for` 按**样本语向**选翻译器（`eval_mt.py --provider llm|tencent_mt`
  为两个方向各建一个）；`prepare_request` 回传 `target_lang`，行里记 `target_lang`/`dir_ok`；
  配对按**实际请求语向**逐条核。
- `pair_by_id`：目标开关必须真的翻转（True↔False），其余开关不许动；`context_turns`
  进 `RUN_KEYS`；没点名目标开关时最多只许翻一个。
- `Line.try_accept_translation` 在行锁内返回 `(ok, reason, rev, seq)`，事件带**受理那一刻**
  的 `rev`/`src_rev`/`seq`；面板无条件跟踪原文版本，`src_rev` 早于当前原文版本、或 `seq`
  不大于已受理序号的译文一律丢弃。
- `eval_mt.py` 默认 `run_id` 加唯一后缀：同一秒连跑两轮会撞号，有效对照会被判成自比。

**结论**：测试 751 passed / 2 xfailed；界面回归 38 项（37 通过 / 1 跳过）。
工具层：`--a p_on --b p_off --expect context` 核验 True（退出 0）；自比 / 单翻译器混向集
均核验 False（退出 1）。真实模型盲评与同轨迹复跑仍**未测**。

---

## 2026-11-09 · P4-06 收口（二）：A/B 核验收紧、请求指纹对齐、低版本不许替换高版本

**现象（A 的第四轮复核）**：① `--expect context` 下，不同模型的 ON/OFF 两轮、同一 OFF 轮
与自身比较都返回成功；缺样本时 `verified` 仍为真。② 混元只发一轮上文，日志记两轮；
只改评分别名 `accept`（请求体不变），工具仍判"术语输入变了"。③ 长 `rev1` 纠正为短
`rev2` 后放行旧回调，前缀规则让 `rev1` 替换排队中的 `rev2`；`rev1` 随后被发布核对拦下，
排空后该行没有译文。

**根因**：配对只看逐条指纹（不看运行条件、不看样本完整性、不看是否自比）；
`context_sent`/指纹按"数据集给了什么"算，不是"请求里有什么"（`accept` 也混在里面）；
`_is_obsolete` 的 `extends()` 在低版本上同样成立（短稿是长稿的前缀）。

**改法**：
- `pair_by_id`：运行条件（`eval_version`/`harness_version`/`provider`/`model`/`layout`）
  同轮内与两轮间必须一致，语向逐条核；样本齐全且唯一（`unpaired`/重复都判不通过）；
  `run_id` 相同判 `self_compare`；给了 `expect` 时翻转字段只能是它、且至少翻了一条。
- `LlmTranslator.prepare_request`：先按 `context_turns` 截断，`context_sent` 记真正用到的；
  `terms_sent` 只记进 prompt 的 `wire_dict`，`accept` 独立存 `terms_ref`；指纹按**请求体**
  算（`_payload_sha1`）。`translate` 与它同一条组装路径，评测器记的就是发出去的。
- `_is_obsolete`：**低版本绝不替换高版本**；同行已有更新版本在排队时，迟到旧任务直接记
  `mt_drop_stale` 终态（不入队、不占容量）。

**结论**：测试 743 passed / 2 xfailed；定向（队列/评测/注入/腾讯）167 passed。
工具层复验：`--a p_on --b p_off --expect context` 核验 True（退出码 0）；
`--a p_off --b p_off` 核验 False（退出码 1）。真实模型盲评与同轨迹复跑仍**未测**。

---

## 2026-11-09 · P4-06 收口：术语评测真发出、布局开关到位、并发定稿锁住 rev

**现象（A 的第三轮复核）**：① `FIN-E-001` 开术语即 `TranslationError`，实际 0 条请求，
日志却记了 2 项 `terms_sent`；按 `input_sha1` 配对时，5 条输入确实变化的探针全被漏掉；
三组语境题开关两侧参考译文相同，直译即可命中。② 真实工厂建出的 `tencent_mt` 收到
`separate` 仍发旧格式；同时默认 `legacy` 在零术语时也被改了 system 提示词。
③ 暂停 `rev1` 定稿回调、等 `rev2` 入队后放行，旧正文被标成 `rev2` 并覆盖新译文；
另一路是原文在旧译文通过版本检查之后更新，旧译文仍被发布。

**根因**：术语标注 dict 直接进请求层（`_as_hint` 只认 `TermHint`/二元组）；配对条件
写成"输入相同"；`build()` 自拼 `MtConfig` 漏搬新字段；`【数据边界】`写成无条件；
定稿入队用 `apply_source` 之后现读的 `line.rev`；核对与受理分两步、不在同一临界区。

**改法**：
- `TermHint.coerce` 统一三种来源（含 `accept`/`mandatory`）；harness 在发请求前归一，
  归一失败记 `request_sent=false`、`terms_sent=[]`；新增 `source_sha1` / `pair_id` /
  `probe` / `review_focus` / `references` / `requires_context` 落盘。
- 配对改为 `pair_by_id`（冻结样本 ID），`pair_ab` 用指纹只做核验：正文同句 + 输入变化
  必须与实际发出的 context/terms 一致。新增 `tools/eval_ab_pair.py`（失败返回 1）。
- 语境探针全部重写为"不给上文就还原不出来"，OFF 侧参考译文写直译的歧义版本；补代号
  消歧一组，探针 12 → 14 条。
- `tencent.build()` 传 `prompt_layout`；`【数据边界】`只随 `separate` 启用，legacy 与旧版
  逐字节一致（含零术语路径）。
- `Line.apply_source` 返回本次分配的 `rev`，定稿事件与入队都用它；新增
  `Line.try_accept_translation(..., source_text=)`，**核对与写入同一把行锁**，
  `_publish_translation_ex` 返回理由码，账本按理由记 `mt_drop_stale`/`mt_dup`。

**顺手修**：`tests/test_overlay_two_blocks.py` 两处固定 `qWait(35/100)` 改为有界轮询
（`_wait`）——全量跑时定时器在负载下没跑完，同一组用例会随机失败、失败位置漂移；
断言未改，只把"等"改成等到条件成立。

**结论**：`p4-eval-v1.2` / `p4-harness-v1.2`，120 条主集未改。测试 737 passed / 2 xfailed（连跑两遍均通过）；
界面回归 38 项（37 通过 / 1 跳过）；探针 ON/OFF：14 条配对、6 条输入变化、0 条未配上、
核验 True、4 组题面通过。真实模型盲评与同到达轨迹的首译/终译/丢失/改写**未测**，
见 `docs/quality/STAGE4_P4-06_CLOSURE.md`。

---

## 2026-11-09 · 字幕展示顺序、适高与合句译文

- 两个视图按首条原文事件确定 UI 行顺序，新增块插回该行。淘汰的旧行不能重新占据当前字幕。主面板回看时用未改写的可见块保住视口位置，用户主动滚动时优先响应滚动。
- 历史块淘汰和字幕条适高共用高度预算。双块按设定高度判断，单块保留原有的适高余量。横向拖动保留之前设定的高度，拖拽期间由鼠标控制窗口尺寸。
- 多个原文块无法逐句对应译文时，把整条译文放到该 UI 行末尾的独立块。视觉换行也不能充当翻译句界。单块字幕条优先显示完整译文，等译文时仍显示当前原文和占位。此项只改展示层。
- 旧版八个定向反例均复现。修复后定向测试 122 项通过，全量 712 项通过、2 项预期失败。快速回归 37 项通过、云端用例跳过。Windows 原生窗口同流回放中，迟到更新后保留行 11，双块超出手动高度时只留当前块，1536 拖到 720 后仍显示完整的合句译文。同一回看行的位移从 114 px 降到 0。录屏用于定向观察，长时可见延迟待测。
- 冻结的 62.60 秒裁切样例在 1536 宽仍是 312 / 312 px，末行完整。单个超长块在 720 宽超出可用窗口的 W-01 仍可复现。

## 2026-11-08 · P2-01-S3 按阿里回包证据剥离

- 旧版用跨段文本水位匹配相似前缀。离线注入两个时间区间独立的阿里回包时，第二段的「九百万元」和对应翻译作业都被删掉。降级到本机识别后也能触发旧剥离。
- 新版以实际阿里实例、连接和段归属隔离水位。只有回包的句号编号、音频偏移及字符边界能确认相同文字已经完整交付时才移除前缀。后续完整句独立成行，按原段的静默期限封口，停止时随定稿一起结案。缺时间戳、连接变更或文字回修时保留正文。降级时清空旧水位，旧连接尾包仍按原段交付。
- 文本锚点留作只读诊断。先排除无效前缀，再用有预算的模糊对齐。超预算放弃本次判定。6 条历史纯文本记录重算仍是 803→689 字，这是锚点诊断值。新版云端去重收益和原素材 35.5 秒处的表现待实测。[阿里 WebSocket 协议](https://help.aliyun.com/zh/isi/user-guide/websocket)
- 离线开关对照逐字保留新段金额与迟到复说，验证降级隔离和关闭时的原文、译文、封口顺序。同一条 740 字尾句在当前排空链路上，旧发布逻辑开启剥离约 10 秒并触发等待超时，新逻辑两档均约 0.22 秒且完整排空。默认关闭，去掉 `--strip-dedupe` 后重启可恢复旧水位。
- 定向用例 48 项通过。全量单测 702 项通过，2 项预期失败。快速回归 37 项通过，云端端到端用例跳过。

## 2026-11-08 · 阶段 1 v1.7 多块绘制与复测分组

- 多块字幕共用的行版本曾被未改动块的一次重绘提前确认。探针现在以每块实际绘制过的文字和样式为证据，待新版所需块绘制到齐后才记录行级 L6 和改写。离屏复验覆盖改动块隐藏及随后绘制的两个阶段。
- 同名引擎切换模型、区域或硬切上限时，旧分组键会合并不同条件。基准现在冻结 `prepare()` 后的条件快照，离线汇总复核指纹并按条件分组。旧摘要保留逐轮明细，缺少条件快照的轮次不参与新版 P95。
- 验证记录为 687 项单测通过、2 项预期失败。离屏快速回归 37 项通过，云端用例跳过。三轮本地回放确认 JSONL 与摘要的条件指纹一致，首轮和后续轮次分池。真实云端延迟与 iTour 对照仍未测。

## 2026-11-09 · P4-06：评测真发上下文、会话边界、满队替换（评测与队列）

**现象（A 的复核）**：固定集 6 条带上文，评测器只发当前句（`context_sent` 恒为空），
人工裁定 0 条；评分规则允许"事实完全相同、仅更通顺"从 4 升 5；停止后换供应商，
legacy 上下文把上一场原文/译文带进首个请求；合成历史的伪分段标记进入同一条消息，
零术语命中时没有防指令声明；28 条积压时带「仅当警报解除」的 rev2 被拒，排空后
只发布 rev1。

**改法**：
- 评测 harness：按开关**实际发送** context/terms，并只记录实际发出的；
  新增 `input_sha1`（source + 发送的上下文 + 术语），供同模型同输入 A/B 配对。
  探针集扩到 12 条：3 组"必须依赖上文"的开/关对照 + 历史指令 + 复述 + 伪标记。
  `eval_mt.py` 新增 `--context on|off`、`--glossary on|off`、`--probes`。
- 评分规范：5 分必须有**实质性**改进（补漏、消歧、术语、结构），仅流畅度不得 4→5；
  流畅度单列；盲评拆成数值归属/否定范围/条件/指代 + 术语命中 + 流畅度。
- 请求组装：`_new_session` 清空 legacy deque（会话/语向/供应商切换都走这里）；
  防指令声明无条件加；新增 `mt.prompt_layout=separate`，正文与历史分别进 JSON 字段，
  旧布局保持原格式。上下文兼容评测集的"只有原文"字符串条目。
- 队列：`_enqueue_mt` 在容量判断**之前**按"版本号更新（或同版本续写）"把同行的
  inbox/held/`_mtq` 旧版原地替换；发布前核对当前原文版本，旧版译文记
  `mt_drop_stale` 不上屏。

**结论**：`p4-eval-v1.1` / `p4-harness-v1.1`；120 条主集未改，探针 3→12。
条件句反例在单测级通过（28 条积压下 rev2 替换并上屏）。真实 provider 的首译/终译/
改写回归**未跑**，见 `STAGE4_P4-04V2_SAME_LOAD.md` §4。

---

## 2026-11-08 · 阶段 1 尺子 v1.6：原文 vid、执行条件补全、失败分列（只改测量）

**现象（A 两轮审校 + 合成反例）**：
① 开口同时有「`final.meta` 反推」与「帧时钟」两种口径；② 绘制只按"行+时间"找下一次
`Paint`，会配到下一版文字；③ `L4−L3` 混用开口与句尾；④ `R2` 把占位 final 算成改写；
⑤ 1–4 行也报 P95；⑥ 真 final 后紧跟下一段占位时，`L3` 拿真 final 的时间减占位的句尾；
⑦ 两条 partial 只覆盖 100ms 也被判 `window`；⑧ 同 rev 的草稿绘制被配给终译；
⑨ 未被绘制的中间版让 1→3 改写被算成追加；⑩ 只有第 2 轮有效、时钟无效仍报
`p95_usable=true`；⑪ 定稿"一条失踪 + 一条拒收"总数互补，账看着平；⑫ 两版终译同文、只有旧 rev 画出来时
`L6` 借到旧绘制（−900ms）；⑬ 短句中途改写、真 final 恢复旧前缀仍判稳定；
⑭ 前两轮有效时，第 3 轮时钟无效也能报 `p95_usable=true`；⑮ 拒收发生在 `mt_submit`
之前，账本报 `unknown=1`；⑯ 同一 rev 内 A→B→A 的第三次配到第一次绘制（−1900ms）；
⑰ v1.2/v1.3 各 10 行被混成一个可用池、未关账轮也凑数；⑱ 翻译抛异常后
`failed=0, missing=1`；⑲ 终译事件 JSONL 缺 `seq`，离线仍借旧绘制（−900ms）；
⑳ 真实服务档与替身档被合成一个可用池；㉑ 草稿失败记成定稿拒收 + 未知结案，
同文第二版定稿算失踪；㉒ 原文 A→B→A 首条 partial 配到第三次绘制（450ms）；
㉓ 预填 0/12 条被合成可用池；㉔ 调用失败被报成容量拒收。

**根因**：探针不携带版本身份；指标公式跨基准相减；覆盖时长没算；P95 门槛用轮次序号；
对账只比总数。

**改法（全在测量侧，引擎只加 4 处对账打点）**：
- 探针字段：`rev` / 显示版本 `v` / 指纹 `h` / 译文类型 `tkind=draft|final` / 行级共享水位；
  改写关系改到**绘制时**、对着**上一次真正画出来的版本**算；草稿转定稿同文本也各记一条。
- `bench.stable_point`：`window` 必须真覆盖满 300ms（行结束也算），提前结束只能走
  `final_prefix` 且真 final 必须以它为前缀。
- `bench_e2e`：`L3/L3p` 各自绑定自己那条 final 的 `clocks` 下标；`_paint_for` 先按 `tkind`
  过滤，再按 `rev + 指纹` 认同一次输出；有效轮次只算 `clock_ok && drain_ok`。
- `bench.reconcile_mt` 按 `(run,row,rev)` 逐条核：`missing/duplicate/unknown/resubmitted`
  任一非空即阻断，拒收计入失败；满队轮账不平时 `evidence_complete=false`。
- v1.3：有 `rev` 的绘制**只**按 rev 配，不再回退指纹（否则同文的两版会借旧绘制）；
  `final_prefix` 兜底要求期间所有后续 partial 都以它为前缀（中途改写即不算稳定）；
  单轮摘要一律 `p95_usable=false`，跨轮由 `bench.pool_p95` 判（n≥20 且贡献轮次≥2，
  分组 = provider×翻译×语向×素材）；`mt_submit` 提到容量判断**之前**，拒收按同键记终态。
- v1.4：`translation.meta.seq` 贯通到面板探针，事件与绘制共享"同一次输出"标识
  （`rev + seq + 指纹`，缺 seq 记缺测）；跨轮汇总按 口径版本 × 条件 × 素材指纹分组，
  只收摘要里**显式**记录并确认关账的轮次；翻译异常/空输出记 `mt_fail`，与拒收一起
  计入 `failed`，`missing` 只留真正失踪。
- v1.5：`seq` 写进事件 JSONL，事件与绘制**两端都有**才配对（缺一端记缺测）；
  跨轮分组加入 `mt_stub/stub_fast_ms/stub_block/no_draft/pacing`，摘要无条件记录；
  账本拆成"发布 / 取代 / 容量拒收 / 调用失败 / 同文去重 / 版本过期"，草稿失败单列。
- v1.6：引擎按行发原文 `vid`，事件与绘制共享；跨轮分组补 `prefill_finals` /
  `vad_silence_ms` / `cold_start`；`reconcile_mt` 把容量拒收与调用失败分列统计。
- iTour 对照仍按 v2 方案（波形标句 + 录屏音轨互相关 + 实际帧时间戳），本轮全部「未测」。

**结论**：`metric_version=stage1-v1.6`，v1.0–v1.6 同名字段不可直接比较；本轮**未跑真实
provider**，速度/准确率仍为「未测」。测试 684 passed / 2 xfailed；界面回归 37 通过 / 1 跳过；
面板探针 offscreen 实测：草稿/定稿同文本各记一条（`tkind` 正确）。

---

## 2026-11-05 · 阶段 5：引擎方案与默认体验收敛（只出数据，不改默认）

**做了什么**：同音频（中文真实会议 120s / 英文固定 TTS 100.6s）跑 6 家 ASR × 2 方向，
另做 120 句 MT 固定集（百度/腾讯）、ASR-only CER/WER、成本与行节奏汇总。
产物：`docs/quality/STAGE5_SCORECARD.md`、`STAGE5_DECISION_TABLE.md`、
`STAGE5_REVIEW_A.md`；原始摘要 `docs/quality/results_stage5/`。

**结论（限定，A 2026-11-05 裁定修订）**：火山 + 百度只是**优先复测候选**，不是默认：
中文主矩阵 L4 P95 **13.28s（n=11）**、英文复测 **4.97s（n=18）** 都不到 20 条有效样本，
成本上沿 **10.12 元/小时** 超 ¥10；pilot 的 5.12s 不能替代主矩阵。
腾讯 MT en→zh 术语 85.1%、数值 98.0%、P95 1.1s，但 RPM 60 与 0.45s 草稿冲突
（zh→en 5/60 429），`interval_s=1.0` 不能保证合规，只登记、不启用。
Google 首字 90ms 最快，但故障轮 MT 一抖 L4 P95 到 34s；Azure 一体译文最快最稳，
中文 120s 切成 59 行、18 元/小时。**D5-01 复测后不批准；D5-07 仅登记。**

**复测（22:46–22:53）**：`volc+baidu` 每方向 2 轮，逐行 n=20/39；L4 P95 **4.25/5.14s 过**，
但 L1 **980.1/880.6ms**、实发字符成本 **11.04/12.02 元/h** 不过；D5-01 复测后不批准。

**R2 修订（23:00–23:35，A 判 CHANGES_REQUIRED）**：① `tools/stage5_pool.py` 改用
`echobridge.bench.pct`（线性插值），L1 **980.1/880.6ms**、L4 P95 **4246.3/5138.6ms**；
旧最近秩值 959.8/4114.1/5193.1 作废。② 报告分「配置值 / 生效值 / 首行观测」：
配置 650/1050ms、12s，生效中文 **900ms**、英文 **1050ms**、硬切 **30s**（火山
`preferred_min_silence_ms=900` 取 max、`preferred_max_segment_s=30` 覆盖）；
日志的 `VAD 650ms` 打在 `prepare()` 之前。③ en-r1 20 行里 1 行 `born_by=final`，
L4 分母 **19/19/0**；删无证据的 ReadTimeout/SSL 细分，只留
`百度翻译错误 30000: text translate mt error`。④「冷/热」改称
「每轮首个成功 L4 行 / 后续成功行」，本轮**没有单独测冷启动**。

**P4-07-A（23:40–00:20）**：按 A 的裁定闭合三处——
① 满队且无草稿可挤时，被挤掉/未入队的定稿发 `error(scope=mt, reason=queue_full_*, row, rev)`；
字符计量从入队移到真正 `translate()` 前，被拒定稿不计 provider 调用。
② 停机分「认领收尾 `_stop_finalized` / 完成收尾 `_stop_complete`」：`asr.close()` 阻塞或
排空未完成时 `draining=True`，`start()` 拒绝重开；`invalidate()` 排空中只记 pending，不提前摘旧实例。
③ 新增 `_prod_done` + `_mt_exit_ok` 门控 MT 退出：先等音频/ASR 生产者（3s），超时只发
`draining(producer_alive=1)`，关 ASR、通知 MT、排空后才 `stopped`；迟到的最后一条定稿先翻译再 stopped。
④ `_prune_obsolete_mt` 记 `_mt_superseded`（row/rev/by_rev）；探针账本失败优先于“更高 rev 发布”，
取代只认实际移除记录。新增 `fail_then_publish` / `supersede_then_empty` 两个交错场景。
**A 第二轮复审又补三处**：⑤ `_loop` 在停机宽限期内不再因 `_stop` 直接退出，
最后一帧照常处理，到 `_drain_deadline` 才 `_flush_on_stop`；⑥ 入队闸门
`_accept_finals` + `_mt_gate_lock`：close 期间接纳尾包，close 后关闸，MT 退出前在闸门锁内
**复查队列**，闸后旧回调计 `_mt_stale_dropped`；⑦ `_finish_stop` 在摘要/`stopped` 发完后
才置 `_stop_complete`，事件带 `run` 场次号，界面忽略旧场通知。
**A 第三轮复审的三个阻断（12:40–13:10）**：⑧ `stop()` 的 `running=False` 与
`_stop_complete=False` 之间能被 `start()` 插入，旧收尾会关掉新场 ASR 并发 `stopped(run=2)`——
改为 start/stop 共用 `_state_lock` 认领，停止把本场 `run/asr/mt/cap/线程` 固定进 `_StopCtx`，
收尾只用快照、锁外才 join/close/emit；⑨ ASR 回调入口先判 `run`+`_accept_finals` 再碰书稿，
已接纳回调计 `_asr_inflight`，MT 退出要求队列空且在途归零，`_cb_state.accepted` 放行
已接纳回调的入队；⑩ 采集帧/设备错误按场绑定（`_on_block_for`/`_on_error_for`），
`_signal_mt_stop` 关 `_accept_frames` 并清残留帧，宽限期内尾帧照收。
新增 4 条单测（认领窗口、sink 拒收、已接纳回调、采集隔离）；第三轮 4 条在 `HEAD` 版引擎上
**4 failed**、本版全绿。

**A 第四轮复审的三处阻断（13:15–14:05）**：⑪ `_stop.set()` 早于 `_drain_deadline` 赋值，
音频线程在中间遇空队列直接 break，尾句不落稿也不 flush 却报 `stopped`——改成**先设截止时间再置 `_stop`**，
覆盖 `cap.join` 的 3s 上限；`started` 重复两遍收为每场一条。⑫ 宽限期内已入队的帧在 flush 时还躺在
队列里被当残留清掉、旧回调验完场次后暂停能把帧/设备错误带进第 2 场——新增 `_frame_lock`，
**验场+入队+关闸同一把锁**；到点先关闸，`_consume_received()` 排完已收帧再 `_flush_on_stop()`；
设备错误带 `run`，界面按场过滤。⑬ ASR 降级预热在锁外阻塞、停止已认领时旧实例被关两次、
候选一次没关——预热锁外，**安装用 `_state_lock` 复核 `run`/`running`**，停止已认领就关候选；
`_close_asr_instance` 按实例记账，每个实例只关一次。
新增 4 条单测（截止时间顺序、flush 前排帧、降级两序）；逐项撤回修复后分别红在
`flush=0 → ['stopped']`、`('frame',7)` 不在顺序里、候选 `closed=0`。
`tests/test_p4_07_final_queue.py` 共 17 条；探针 6 组 silent=0；全量 **591 passed / 2 xfailed**；
GUI **36 项 35/0/1**。A 2026-11-06 13:58 **PASS_WITH_NOTES**（无阻断），C 启动。

**P4-07-C（14:10–15:05）**：宿主停机统一入口 `echobridge/drain.py:stop_and_wait`
——**`stop()` 放后台线程**（`asr.close()` 可能阻塞，同步调用会把总预算变成等 close），
主线程按**发起停止时算好的绝对 deadline** 等 `Engine.wait_drained(deadline, run)`；
返回 `drain_ok/drain_ms/budget_ms/queued/queued_finals/inflight`，超时用 `timeout_note` 结案。
`Engine.wait_drained` 判据是「`not running` 且 `_stop_complete`」——运行中 `_stop_complete`
本来就是 True，只看它会误读成“已排空”；两字段在 `_state_lock` 里一起读；`run_no` 变了说明
本场已结束，直接 True。`Engine.pending` 暴露待译账。
接入：GUI `closeEvent` 钩子（运行/排空中 `ignore()` + 后台排空，完成发 `quitReady`，
超时弹确认，`aboutToQuit` 再用总预算兜底）；`run_provider` 打印 `drain_timeout` 并 **exit 3**；
`bench_e2e` 每轮 `stop_and_wait`，摘要写 `drain_ok/drain_timeout_ms/queued_finals/evidence_complete`，
`should_abort_rounds` 超时即中止后续轮次；其余 4 个 tools 的 `eng.stop()` 统一换 `stop_and_wait`。
顺手按 A 的可延期建议，把设备错误的日志/通知移出 `_frame_lock`（锁内只判场次）。
新增 `tests/test_p4_07c_drain_wait.py` 5 条；全量 **596 passed / 2 xfailed**；
GUI **37 项 36/0/1**；`config.json` 未写。

**C 第二轮修复（20:10–21:05，A 判 CHANGES_REQUIRED）**：⑭ `wait_drained` 原来“现在看到完成”
就返回 True——close 在 deadline 之后才结束时，轮询被拖过去也会报成功。改为 `_finish_stop` 记
本场 `_stop_completed_at`，用 **`completed_at <= deadline`** 判；`stop()` 增加 `run` 参数并在
`_state_lock` 内校验，迟到的后台 stop 不会停掉第 2 场（`stop_and_wait` 把 run 一起传下去）。
⑮ GUI 关窗改三态 `idle/draining/authorized`：排空中重复点关闭继续 `ignore()`（原来 `_closing`
分支直接 accept，一点就关）；超时选「仍要退出」先置 authorized 再 `panel.close()`，不会又触发
一轮排空；`aboutToQuit` 复用 `_quit_result`。
⑯ 补上 `bench_e2e` 的 `stop_and_wait` 导入（此前实际轮次 NameError）；收工即 `col.frozen=True`
（`__call__`/`_route` 都判），先封存证据再写 `drain_ok=false`，避免迟到 MT 记录让
`col.jobs.values()` 抛 dictionary changed size；`cli.cmd_transcribe` 接入 `stop_and_wait`，
超时打印并返回 3。
验证：`bench_e2e --rounds 2 --drain-timeout 0.001` 实跑只出第 1 轮，摘要
`drain_ok=false / drain_timeout_ms=20.6 / evidence_complete=false`；`transcribe` 替身返回 3；
新增 3 条单测（迟到完成、旧场迟到 stop、CLI 超时），共 **8 条**；全量 **599 passed / 2 xfailed**；
GUI **37 项 36/0/1**。

**C 第三轮修复（23:05–23:55，A 判 CHANGES_REQUIRED）**：⑰ 完成记录改 `_stop_done: {run: at}`，
按场保留、`stop()` 不清上一场——同一场同一个过期 deadline，第 2 场开始停止前后都必须
返回 False（此前会被清成 True）。⑱ `start()` 与 `_on_stopped` 在 `_close_state != "idle"`
时不开新场并清空待重开请求：关窗期间旧场 `stopped` 只恢复界面，退出时不会留一个在跑的第 2 场。
⑲ 基准超时走独立分支 `_drain_failure_summary`，**不读 Collector**，直接写
`rows=0 / metrics={} / drain_ok=false / evidence_complete=false` 并中止；迟到记录越过
`frozen` 检查也不会再把失败摘要弄丢。实跑 `--rounds 2 --drain-timeout 0.001`：只落 1 份摘要、
无第 2 轮。新增 2 条单测（过期结论不翻转、失败摘要不依赖账本），C 共 **10 条**；
全量 **601 passed / 2 xfailed**；GUI **37 项 36/0/1**。

**C 第四轮修复（11-07 10:20–10:55，A 判 CHANGES_REQUIRED）**：⑳ `aboutToQuit` 原来只要
`_quit_result` 非空就复用。第 1 场关窗超时后选「继续等待」、重开第 2 场，再退出时会把
第 1 场的结果当第 2 场的结案——第 2 场带着 1 条在译 + 1 条定稿排队退出，ASR 未关。
改法：`stop_and_wait` 结果带 `run`；「继续等待」时清空 `_quit_result`；`_on_quit` 只在
`_close_state == "authorized"` 且 `result["run"] == 当前 run` 时复用，否则为当前场重新结案。
新增界面用例 `t_ui_quit_same_run`（跨场重新结案 + 同场只等一次）；撤回复用条件后该用例
报 `期望 [2]，实际 []`。全量 **601 passed / 2 xfailed**；GUI **38 项 37/0/1**。

**C 验收与真机预算校准（11-07 10:15–10:45）**：A 判 **PASS**（跨场退出第 2 场单独结案、
1 条在译 + 1 条排队均发布、ASR 已关；同场强退只等一次）。随后用 `volc + baidu` 真机跑
19 次停机（中→英 8、英→中 9）加基准 2 轮，记录 `stop_and_wait` 的 `drain_ms`：
中→英 中位 632.1 / P95 6043.3 / 最大 7430.4ms；英→中 中位 609.4 / P95 5331.6 / 最大
8220.7ms；基准 692.2 / 653.6ms。**没有一次超时，超时积压 0**；15/12/20 秒维持不变，
CLI 12s 最紧（余 3.8s），若日志出现 `drain_timeout` 先把 CLI 提到 15s。
结论与复现见 `docs/quality/STAGE4_P4-07C_BUDGET.md`。下一步开 B（满队定稿终态账本 + L1 对照）。

**没做**：不改 `config.py` 默认值、不改用户 `config.json`、不改界面下拉；
`config.example.json` 的 `aliyun+280ms` → `volc+650ms` 只写在决策表 D5-01；A 复测后不批准。
iTour 本机有 exe，但未做同源录屏，**不写对方数字**。

**顺带发现**：`UsageTracker.load()` 不读 `chars`，跨进程会覆盖翻译字符账（E-04）；
`tools/bench_e2e.py` 打印 n=0 指标时 `None` 格式化崩溃（已修，只影响控制台）。

---

## 2026-11-03 · 阶段 2 第 1 轮：落句重复（只复现、不改行为）

**结论**：阿里在中文连续讲话下会把**已交付的整段前缀重发一遍**——23 行里 6 行重复（26%），
两次回放都出现（4/20、6/23）。火山、百度同素材没有。根因单点，但要动公共文本判据，
按阶段 2 约定**只出任务卡，不改代码**：`docs/quality/STAGE2_ISSUE_01_落句重复.md`。

**根因**：`_diff_text` 的水位是「整段文本的精确前缀」，`_shared_prefix()` 遇一字之差返回 0
（`subtitle.py:192`），于是整段 157 字被当新内容（应剥 112 字）。云端把
「监察机会」改成「建仓的机会」就够触发。

**顺带发现**：`_strip_from`/`_strip_repeat` 这套「按段剥前缀」在 11-02 重构后已无调用点
（`_strip_repeat` 是死代码，却还有两条测试在测它）。现在真正生效的只有 `_delivered` 一条。

**顺手量的事**：阿里/Qwen 的 `PendingAudio` 仍是 1s（火山 3s）。新增
用一个**临时探针（未入库，属候选 5 的排查工具）**实测建连窗口：阿里 664–856ms、Qwen 340–558ms，**未溢出**，
所以「1 秒导致开头丢字」本机不成立 → 标待复核，不动。余量最紧时只剩 144ms，留着探针。

**代码改动**：只有 `tests/test_engine_dedupe.py` 两条 `xfail(strict=True)` 红测试 + 探针脚本。
生产代码零改动，全量 332 passed（21 passed / 2 xfailed）。

### Shadow 只读轮（21:49，仅阿里）

新增 `src/echobridge/dedupe.py`（锚点判定，纯函数）+ `tools/dedupe_shadow.py`（离线重放）。
`Engine._diff_text` 拆成「入口 + `_diff_text_now`」，入口只在 `dedupe.SHADOW` 时喂一次旁路，
**返回值逐字不变**；探针整体 try/except，出错自弃。

一次采集（120s 阿里中文）里 `_diff_text` 被调用 6 次：**1 次是真正会重复的事件**
（35.54s，云端重发已交付 111 字并改 1 字 → 现水位剥 0、锚点剥 95，保留尾文正是新内容）。
另 1 次（120.32s）是"两遍重复 + 逐句改写"，两种判据都切不干净（现 130 / 锚点 137），
内容都没丢；其余 3 次是纯新内容、1 次是首次交付。**精确锚点解 1 条，模糊额外补 1 条。**

**踩坑（重要）**：`bench.note(kind=...)` 与探针字段 `kind` 重名 → `TypeError` 打死管线线程，
那一轮 120 秒一条 final 都没有。只读探针照样能把管线搞死，所以必须异常隔离 + 自弃，
并加了一条测试盯它（`test_broken_shadow_never_breaks_the_engine`）。

**仍未开**：实际剥离要等负责人批准（任务卡 §9 已把拟剥离区间、候选、尾文都留档）。

### Shadow 修口径 + 连续重放（21:58→22:10）

**两个错都出在我自己身上**：

1. **剥/留算反**：`would_strip` 记的是 `len(text)-cut`，那其实是 keep。所以 #6 被写成
   "现 130 / 锚点 137，差 7 字"——改正后两者切点**完全相同**（剥 130、留 137）。
   现在 strip/keep 两列都落盘，`strip + keep == len(text)` 有测试钉着。
2. **证据版本混用**：采集时 #6 是旧判据的 `unsafe_prefix`，重放时变成 `精确唯一`。
   每条记录现在带 `version`（`2026-11-03c`），工具会提示版本不一致并说明是重算结果。

**两个判据漏洞**（都新增了红→绿测试）：

- **短新前文误删**：锚点前的长度落在 ±20% 容差内时，2–3 个新字会被当残留删掉。
  加**开头守卫**：前缀头 10 个字必须能在已交付文本里找到（`GUARD_SHINGLE`），
  另给"只重复尾巴"形状加最短 8 字（`TAIL_MIN_CHARS`）。
- **截断搜索误判唯一**：精确命中原来只在 `1.5×已交付` 窗口里数，窗外第二处看不见。
  改成**全文统计**，`Plan.unique` 单独给出（"有一处能当边界"与"全文只出现一次"分开）。

**连续状态重放**（同一串 6 条文本，两套判据各自维护水位）：
第二步现判据下发 209 字（含 114 字重复），锚点下发 95 字（纯新内容）；总下发 803 → 689。
29 句原始短语两边都缺 0 句，重复段完整保留，#6 切点与现状一致。
**结论：内容保全通过**，可以申请开启默认关闭的阿里受控剥离。

> 检查器本身也修过一次：拿"已下发文本"比会把云端改写误判成丢句（shingle 全变），
> 改成**逐句匹配块合计 ≥80%**，且只要求"锚点不比现状多丢"。

### 受控剥离接通 + 两个漏洞（22:12→22:22）

**两个漏洞都是判据自己的**：

- **单短语误删**：`usable()` 在 `head` 为空时是"放行"，于是"新句子 + 上一句"
  会让锚点落在中间、把新句子整句删掉。改成**锚点必须就在开头**。
- **预算截断误判唯一**：模糊扫描原来只扫到 `已交付长度×1.5`，还带一个 24 条的提前退出。
  第二处近似锚点落在预算外就看不见 → 报"唯一"。改成**全段扫、不设预算**。
  位置本来也不多（一句话长度），这点开销远小于"误判唯一→多删一段"。

**受控剥离接通**：`dedupe.STRIP`（默认 False）+ `Engine.__init__` 里再判一次
`provider == aliyun`；`_diff_text` 开关打开时用 `plan().cut` 顶替旧水位，
判据抛异常退回旧逻辑。`run_provider.py --strip-dedupe` 是对外入口。

**确定性验证**（`tests/test_dedupe_publish.py`，走真实落句/装行/发事件链路）：
开关关 → 8 条 final（与今天一致）；开 → 5 条（只少重复）。数字/否定/短句四种尾巴逐字保留；
单短语不再吃新句子；`STRIP=True` 时火山仍为 False。

**六步删除区间**（离线）：只有 #2 `0–114`、#6 `0–130` 两处，区间内每一句都能在前序输入找到。

**受控实跑**（阿里 120s，`--strip-dedupe`）：22 条 / 20 行；两次关着跑都出现的
35.5s 重发这次**没有出现**；120s 那处"云端发两遍并改写"仍在 → 登记为**延期项 D-01**，
本阶段不处理（要动 `take_final` 交付粒度，属方案 B）。

**收尾（22:24）· 精确搜索截断**：`plan()` 的精确扫描原来收满 `MAX_CANDIDATES + 1` 条就 `break`，
`hits`/`kept`/`unique` 全建立在一个被砍断的列表上。现在全文扫到底，`MAX_CANDIDATES`
只限报告列表，实际条数记进 `Plan.hits`。反例：锚点出现 9 次 → 旧实现 `hits=7`、现为 9
（`test_exact_scan_is_not_truncated_by_report_cap`，旧实现下红色）。全量 357 passed。

**表述收口**：撤掉"判据层面无解"与"不丢字"这类绝对化说法——120s 残留重复登记为
**D-01 延期项**（审校件 §8），"不丢字"改为"本批 6 条输入未见删新句，未证明普遍成立"。

### 静态 review 三项（23:18→00:05）

**R1 · 模糊对齐的结束位置歧义**：`_align` 原来"同分时多吞一个字"，
"删掉旧末字"与"用末字换新输入第一个字"编辑距离相同，后者会吞掉新内容开头。
现在返回**全部同分结束位置**，多于一个就判 `fuzzy_end_ambiguous`、不切。
反例：`甲乙丙丁戊己庚` + `不保证收益。`（旧实现吃掉"不"）、`…庚8` + `9000万。`（吃掉"9"）。
真实六条重放结果未变（`#2` 仍 `fuzzy_ok`，同分结束位置唯一）。

**R2 · 旁路日志并发与故障隔离**：`bench.Session` 原来无锁，`flush` 先写后清，
另一线程会把未清空的同一批再写一遍。改成会话级锁 + 订阅者锁外回调 + 失败即停用；
新增 `bench.status()`，基准摘要写 `evidence_ok` 并在控制台告警。
确定性反例：旧实现在同一交错下 **192 条 / 128 唯一 / 重复 64**。

**R3 · 合成钟零点**：`rescore` 用 `frame_clock − audio_end` 恢复零点，而 `push()`
对末尾不足一块仍推进整块 → 12ms/15ms 的尾块混进零点，被 ClockMap 斜率放大后
20ms 容差正好盖住。现在 `feed_done` 直接记 `frame_zero` 与块数；`rescore` 按
`frame_zero → blocks×block_ms → audio_end(approx)` 三级恢复，旧产物只标 `approx` 不猜。
产物版本 `v3`；旧冻结件复算数字未变（3779.4 / 4895.0）。

全量 **375 passed / 2 xfailed**；审校包 `docs/quality/STAGE2_REVIEW_02_R1R2R3.md`。

**复核补充（A 提的三个收尾缺口）**：
① R1 簇内 `min()` 只留一个起点不够——新增 `_cluster_cuts`，把簇内**全部最小距离起点**
的全部结束位置换成原文绝对切点去重，唯一才接受；
② R2 `status()` 原来读在 summary 写入与 close 之前，若这两步才失败会误报"有效"——
抽出 `finish_round()`，关闭之后才取最终状态，JSONL 里那条 summary 标 `summary_scope=pre_close`；
③ R3 现场 `analyze()` 仍以 `ClockMap(0)` 为原点，与离线的 `frame_zero` 不同源——
`analyze` 新增 `frame_zero` 参数，对照测试改为真正调用 `analyze()` 与 `rescore()`。
全量 **382 passed / 2 xfailed**。

全量 **356 passed, 2 xfailed**；界面回归 34 pass / 1 skip。审校材料：
`docs/quality/STAGE2_REVIEW_01_受控剥离.md`。

---

## 2026-11-03 · 阶段 1：端到端质量基准（只加尺子，不改行为）

**做了什么**：新增 `bench.py`（旁路 JSONL + 音频位置↔单调时间映射）、
`tools/bench_e2e.py`（实时回放全链路）、`tools/rescore.py`（离线重算）、
`tools/probe_paint.py`（绘制探针）、37 条边界测试；
报告在 `docs/quality/BASELINE.md`，口径在 `STAGE1_TASKCARD.md`。

**为什么先修尺子**：`latency_*.csv` 里出现 `落句_ms = -783.8`。根因是
`Engine.push()` 的合成钟（`engine.py:_push_t`）与落句时的 `perf_counter` 直接相减。
处理办法是**不动引擎时钟**：合成钟继续负责 VAD 时序，延迟测量另用 `ClockMap`
把「音频位置」映射到「单调时间」。交叉校验：中文 4 行 `L3 − finalize_ms ≤ 0.2ms`。

**实测（aliyun + baidu MT，单轮）**：中文 12s TTS 首字 350ms / 落句 261ms / 译文可见 911ms；
英文 32s 会议片段首字 641ms / 落句 1904ms / 译文可见 2419ms。
**草稿译文 23 条作业、0 条上屏**（`draft_translation` 事件为 0）。
`R1` 非前缀改写只报计数：中文 3/18、英文 7/62——**不换算成"改写率"**当结论。

**口径修订（同日二轮）**：`L4` 改为"草稿与定稿一起排序、取最早可读（≥4 字）"并记
`L4_kind`；**分母与成功观测拆开**——`eligible` 只看"有没有自己的开口"，
`no_translation` / `no_readable` 属于"适用但截止未观察到"，**留在分母里**，
报表同时给 `n` / `eligible` / `failed`；`L5` 改为**精确 `rev` 相等**配对，
配不上记空；每个指标都报 `n / eligible`，比率只报分子分母。
表格用 `tools/rescore.py` 从已有 JSONL 重算，未重跑引擎。

**离线重算的时钟差异**：帧时钟→音频位置是线性的，但"音频位置→单调时间"原本由
`ClockMap` 插值。新产物默认一块一点（20ms）存进 `clock_map`，重算线性插值——
**是 sampled，不是 exact**；插值误差本轮**没有测量**，不声明上界。
旧产物只能 `a0+音频位置` 近似（identity）；按"重算 − 在线"算，本批观察差异为
L4 +12.0 / +15.0ms，L5 中文 0.0~+1.0ms、英文 −19.9ms。
这些差**在本批更像来自换算，但尚未完全闭合**：按两种规则算出的配对索引一致只是旁证，
不能排除在线当时用了别的规则；要闭合得同一份音频同时记录两种配对，本轮没做。
`L3` 不在重算范围内（沿用旧表，与 `finalize_ms` 交叉校验 ≤0.2ms）。
L4 因此从 3767.4/4880.0 变成 3779.4/4895.0——本批口径下差的是换算。

**发现**：partial 从 `apply_event` 到 `QEvent.Paint` 事件约 **75ms**，final / 译文只有 1–2ms。
只记录数值，**成因未拆解**（定时器/布局/绘制各占多少没有验证）。

**没做**：全矩阵（缺术语/口音/慢速样本与逐字稿）、CER/WER、iTour 对照。

**v1.0 冻结（20:22）**：报告与产物在 `docs/quality/`，`MANIFEST.md` 列清单、
`MANIFEST.sha256` 可逐文件校验。已入库（`85b43e4`），标签 `stage1-baseline-v1.0`。

**范围变更（负责人 20:55）**：`S5`（口音/噪声）、`S6`（数字/否定）、**人工逐字稿全部不再要求**，
现有四条素材（`zh-fin` / `en-med` / `en-pharma` / `en-fin`）即全部测试样本。
后果写进 `docs/quality/SAMPLES.md` §7：**CER/WER、术语命中率、翻译质量比率本阶段一律不报**，
只保留延迟与稳定性；四条素材的口音/噪声/数字属性未标注，不作结论。
`tools/score_text.py` 因此不再是前置任务（没有参考文本 = 没有分母）。

**核对哈希时发现两件事（都是真问题，已记进 SAMPLES.md §8/§9）**：

1. **`config.json` 在冻结后被外部改过**（mtime `20:30:35`）：`asr.provider` `aliyun → volc`、
   `vad.min_silence_ms` `280 → 900`。所以 `sha256sum -c` 现在 **18/19**，
   `config.json` 一行 FAILED——这不是产物损坏，正是清单该起的作用。其余 18 项全 OK。
   要紧的是：云引擎的 `SubtitlePolicy` 里 `min_silence_ms` / `min_silence_ms_cjk` 都是 0，
   `_resolve_silence()` 不覆盖，**中文阈值直接取 `vad.min_silence_ms`**。
   280→900 会让句长、段数、`L3` 全变，与 v1.0 不可比。跑矩阵前必须固定并写进报告。
2. **v1.0 §2 的 VAD 行写错了**：报告写"中文 500 ms"，但原始 JSONL 的 session 记录是
   `"vad_silence_ms": 280`。错因是按 `LOCAL_SENTENCE.min_silence_ms_cjk=500`（百度专用）推断，
   而阿里/火山的 policy 该字段为 0。**数值是实测、没问题；错的是测试条件描述**，会让人复现不出来。
   另有一层：280ms 是英文节奏，中文落句可能切在词中，所以 `L3 260.6ms` 不能当"句界正常"的证据。
   修正只能升 **v1.1**（改 §2 一行 + §10 补一句），不原地改冻结版。

---

## 2026-10-28 · 基线与选型

**做了什么**：定三条线程（capture / engine / mt）、八类事件、能量自适应 VAD、稳定前缀翻译。

**关键判断**：延迟由 chunk 大小 + 断句阈值决定，不是算力（RTF 0.051–0.062，余量 16 倍）。
这条判断决定了后面所有优化都不碰模型，只碰断句。

**选型判据**：能不能同传只看一件事——**有没有 partial**。
据此把三条非流式路（`baidu_short`、`azure_fast`、`mai_batch`）判死，10-30 正式删除。

**当时的实测**：中文首字 255ms、英文 574–716ms、落句 660ms；同传模式把译文首现从 11.9s 压到 1.7s。

**遗留**：本机 zipformer(int8) 中文叠字是模型本身问题（已排除重采样/解码/上下文比对）。

---

## 2026-10-29 · 字幕闪断 + 落句重构

### 六个独立问题（`改动记录_界面与字幕_20261029.md`，17 节）

| # | 现象 | 根因 |
|---|---|---|
| 1 | 火山字幕缩回/消失 | `accept()` 只返回未定稿分句；服务端把半句标 `definite` 后整块消失；`result()` 有 `_fixed` 时丢掉 `_partial`（partial 115 字 → final 58 字） |
| 2 | 悬浮窗译文显示不全 | `heightForWidth` 读 QFont，字号却写在 QSS：456 字符算成 165px（实际需 320px+） |
| 3 | 方向被悄悄改回 | 设置页「语言」与主面板「工作模式」写同一个 `azure.language`，后保存者覆盖 |
| 4 | 阿里英文识别空白 | 中/英是两个项目两个 AppKey，英文未填时退回中文 key，静默用错 |
| 5 | 切引擎后不出字 | `stop()` 已 close 识别器但 `prepared` 仍 True，复用已关闭实例 |
| 6 | 最后一句重复一遍 | 百度水位按**字符下标**记：FIN 比 MID 多 7 个标点，`_all[49:]` 把标点当新内容 |

**改法**：火山/阿里改「定稿+未定稿」后缀重叠合并；字号落到 `setFont` + 自算 `heightForWidth` + 16ms 合并 relayout；
`settings._collect()` 不再写 `azure.language`；阿里拆两行 key、缺失即启动失败；`stop()` 后 `_asr=None`。

**教训**：回归脚本会把 `config.json` 写成测试末态（`mode=asr`、`ko→ko`）——只替换 `cfg.save` 不够，
必须跑在临时配置文件上。

### 落句重构（`改动记录_落句重构_20261029.md`）

三条**被实测推翻**的旧结论：

1. 「翻译版 SDK 首个 final 后不再吐中间结果」是**错的**——`TranslationRecognizer` 22.9s 内给 35 条 recognizing；
   只有 `SpeechRecognizer` 是 0 条。原来的 `_rearm` 对前者纯属白等 252ms。
2. 「云端 final 来得慢」是我们自己把 `Speech_SegmentationSilenceTimeoutMs` 设成 1250ms 造成的。
   扫阈值：400ms → 首个 final 2.22s；**1050ms → 11.81s，首个 final 等于最后一个 final**。
3. 落句不必同步等：云端 `offset`（100ns 单位）精确对应音频位置（0.11 / 12.50 / 24.83s）。

**改法**：删 `_rearm` 与 1.6s 轮询；拆 `_finalize_async` / `_finalize_sync`；按 `result.offset` 归句；
新增 `vad.cloud_silence_ms=400`（固定，与语种无关）；`_apply_lang_vad` → `_resolve_silence()` 读真实源语言
（原来读 `mt.source_lang`，会单向棘轮）。

**结果**：落句 11.31 → 11.02s；延迟指标从"一条都没有"变成首字 1440 / 落句 1060 / 定稿 1061ms。

**有意不做**：消除占位改写的 ~170ms 半句闪现——需本地晚于云端落句，代价 +200~400ms。

---

## 2026-10-30 · Azure 选路 + 删播报

**Azure 三条路的区别**（`Azure-语音-接入.md` / `Azure-MAI-接入.md`）：

- 原版用的是 `TranslationRecognizer`（识别+翻译在服务端一次完成），不是 Fast Transcription。
- SDK 要 **region**（`eastasia`），MAI 要 **endpoint**，填错就 401。
- MAI 非流式（REST、免部署、$0.10/h、支持热词）与 Streaming（WebSocket、需部署、$0.54/h、不支持热词）是两种东西。
- `azure_translate` 声明 `provides_translation=True` 后，引擎不再往翻译队列塞任务。

**删掉的**：`azure_fast`、`mai_batch`、`baidu_short`（非流式 = 讲完再出，同传用不上）；
**整条 TTS 链路**（`tts/` 218 行、`TtsConfig`、`edge-tts` 依赖、`list_outputs` 系列）。

**为什么删 TTS**：产品决定「不播报」。连带结论：无播报 → 无回声源 → AEC 是无对象优化（见 10-31）。

**启动黑框**：`python.exe` 是控制台程序。`cli._ensure_streams()` 把 `None` 的 stdout 重定向到 `logs/app.log`
（pythonw 下这两个是 `None`，不兜底任何 `print` 都会 `AttributeError` 直接崩）。

---

## 2026-10-31 · 连接治理 / 重复闪烁 / Qwen / 总复盘

### 连接治理（`改动记录_落句与连接_20261031.md`）

四个问题：`stop()` 不排空队列；识别器在 `accept()` 里同步建连；落句同步等定稿；
`azure_speech.result()` 结尾返回**未定义的 `out`**，每次落句 `NameError`（Azure 从来没成功交过句）。

**改法**：`stop()` 改四步排空；新增 `asr/link.py`（`warmup()` 后台建连、1s 有界缓存、`owner_of()` 按音频偏移归属）；
三家适配器实现 `take_final()` + `bind_final_sink()`；新增 `audio/frame.py` 的 `Frame(seq, t, pcm)`，
段内时间改用**采集时刻**；四处重复的 `_merge` 合并到 `base.merge_overlap()`（3 万组随机串对比，0 条不一致）。

**结果**：最后一句 final 0→1；队列积压 960ms→20ms；Azure 1607ms+`NameError`→0.0ms；采集滞后 981ms→0ms。

**刻意不做**：双路混音（原版"按最短字节配对"无时间戳，照抄会把错位写进产品）。

### 重复与翻译延迟（`改动记录_字幕重复与翻译延迟_20261031.md`）

| 现象 | 根因 |
|---|---|
| 阿里/Azure 重复出同一段 | `max_segment_s` 到点只切**本地段**，云端 utterance 没切，之后返回整段全文 → 新段从同一句开头重来 |
| Google 字一直闪 | `is_final=False` 是「当前 utterance 的完整假设」且会**改写变短**，原实现照单全收 |
| 百度翻译"慢" | `_mtq`(12) 草稿与定稿混排，3–4 秒就满，**满了之后定稿被静默丢弃**——"慢"有一半是"根本没出" |

**改法**：`_roll()` 记 `tail` → `_strip_from`，落句前 `_strip_head()`（全前缀切 / 最长重叠切 / 无关原样）；
Google 只接受不缩回版本；定稿必进队（先挤草稿再丢最旧）+ 草稿改覆盖式。

**明确不做**：缩短 `_roll` 间隔——根因是云端句比本地段长，切更碎只会加重重叠。

### Qwen 接入（`改动记录_Qwen实时翻译_20261031.md`）

四个文档没写的坑：

1. 默认 voice `Chelsie` 该模型不支持，**文本模式也校验** → 整条链不吐 delta。
2. `speaker_detection` 只在换人时切，12s 独白只建 1 个 utterance（13.3s 才 `speech_stopped`）。
3. 服务端句起点按 `prefix_padding_ms(300)` 前移，本地要 `min_speech_ms(180)` 才确认，
   **每个服务端句都落到上一段**（差 550ms）。归属补偿写死 550ms。
4. 该引擎**源语言由服务端自动检测**，左栏选择只影响本地 VAD 节奏——`auto_source=True` 要在界面说清楚。

**同日**：接腾讯 `hy-mt2-pro`（继承 `mt/llm.py`，726–896ms；`hy-mt2`/`1.8b` 报 400004、`plus` 429，
端点只有 `tokenhub.tencentmaas.com/v1`）。

### 总复盘（`复盘_字幕为何不实时_20261031.md`）

用户三次反馈同一类问题，拆出四个独立成因：

1. VAD 未判"正在说话"就 `return`，**一帧音频都不送** → Google 30s 端流 409、百度 -3101。
2. 草稿间隔设成 0.2s，而百度翻译要 0.5–2.3s → 队列永远满。
3. 慢接口的草稿迟到后**把已定稿译文改回灰字**。
4. 识别语种与 `mt.source_lang` 不一致（面板选中文→英文，config 里是 en/en）。

**关键结论（第七条补记）**：靠静音和靠时长都治不了快语速（句间只停 100–300ms），
**正解是让模型自己的标点定句界**。这一条直接催生了 11-01 的整个字幕重构。

**明确否决**：「关键词出现就定稿」——判断不了说完没有（说到 however 时恰恰没完）。

---

## 2026-11-01 · 字幕重构 / 句界对齐 / 分引擎策略

### 为什么重构（`字幕链路按iTour重走_20261101.md`）

iTour 的单位是「一条结果 = 一句」，靠豆包服务端断句；我方 ASR 给的是**整场累积全文**，必须自己切段。
「段」与「句」从此分裂，六个补丁全从这条裂缝长出来：
`_roll` → `_strip_from` → `_cut_at_sentence` → `_punct_end` 是一条链。

**原计划的解法**：让适配器按句交付（`take_sentences()` / `current_partial()`，8 个适配器各约 30 行、
engine 重写约 200 行）——**至今未开始**，实际走的是「引擎层加 `RowAssembler`」这条更小的路。

### 新建 `subtitle.py`（`改动记录_字幕重构_20261101.md`）

四条规则：句末只认白名单、每行单调 `rev`、译文带 `src_rev`、行只封口一次（`sealed`）。
新增 `Line` / `LineBook` / `RowAssembler`；`_publish_translation` 收敛为单入口；partial 攒批 50ms。

**部分回退**：落句时 `cut_at_sentence` 会把没说完的半句切掉 → 字幕「缩回去再长出来」→ 已去掉，改为交付全文。

**不采纳 iTour 的三条**：标点推终态（我们靠 VAD + 1.5s 静默更可靠）、译文寄生在原文行、500ms×n 重连退避。

**效果**：`tools/repro_rows.py` 7 段→7 行 变成 **7 段→1 行**；231 passed。

### 句界对齐（`改动记录_句界对齐_20261101.md`）

| # | 根因 |
|---|---|
| 1 | 火山 `result_type=single` 段尾**一律**带标点，云端在停顿处补的句号是假的，`ends_with_sentence()` 全判真 |
| 2 | `max_chars=120` 优先于标点硬收口 |
| 3 | 封口后的续写没边界 |
| 4 | 界面 `_sentences()` 用 `\.(?=\s|$)`，也认假句号 |
| 5 | `commit()` 撞上"同 seg_id 分支"用本段 123 字**覆盖**累积的 250 字，前三段文字蒸发 |

**改法**：`sentence_state()` 三态（STRONG / SOFT / NONE）+ 尾词黑名单 + `starts_new_sentence()` 小写兜底 +
`trim_fake_end()`；`max_chars` 120→800、`max_s` 18→120；`Row.tail_from` 游标；`BLOCK_SENTENCES=1`。

**结果**：主面板 4 段 4 块 → 5 句 5 块；真机 3 行/10 块 → 2 行/8 块；247 passed。

**方法教训**：只测 `commit` 测不出覆盖 bug，必须按真实节奏 `preview` 完再 `commit`。

### 分引擎策略（`改动记录_引擎字幕策略_20261101.md`）

**问题**：三个引擎的能力差异被塞进一个开关，靠文本判据硬猜。

**改法**：新增 `capabilities.SubtitlePolicy`，一引擎一套对象；`LOCAL_SENTENCE` 给百度；
`prepare()` 用 `min` **收紧**引擎自述的 20s；新增 `asr/punct_rule.RulePunctuatedAsr`
（段首大写、段末补句号，**partial 绝不补**——半句补了界面当场切两块）。

**为什么"不补 partial"**：`_SOFT_END` 中文收全角 `，、；：`，段尾停在这些符号上不补句号，
否则就是「各位同事，。」，界面在那里真切一刀。

**结果**：百度 2 条/1 行 → 6 条/5 行；火山/阿里一个字段未动，用三份快照测试锁死。

---

## 2026-11-02 · 四个引擎逐个修 + 中英分句 + 按标点切行

这一天是密度最高的一天，八件事。

### 1. Qwen 出两个字后没字幕

本地 VAD 切 3 段，服务端全程只建 1 个 item 全归 seg1；`_display(cur_seg=3)` 返回空 → 不发 partial；
`_emit_late` 判 `it.seg=1 in {3}` 永假 → 迟到改写全丢。

**改法**：`_effective_seg()` 退到最近有内容的段 + `SERVER_SENTENCE`（1200ms / 30s，断句权交服务端）。
中间结果 1→26 条、落句 1→11 条。

### 2. 译文对齐两种方案试过并放弃

- **字符占比 + 吸附句末**：中英长度比逐句 0.24–0.33 波动，第 8 块开始漂、出现空块。
- **按块硬分句数**：少一句就整体错一格。

**最终**：`use_sentences` 从 `>=0.6` 收紧为 `==`，不等时按顺序分配。
**仍错位**：Qwen 服务端会拆句（1 句英文 → 2 句中文），拆一句/合一句后总数抵消，本地无信号可查。
正解是「只让它识别、翻译走本地层」，**待定**。

### 3. Azure 两个模型

`TranslationRecognizer` 中间结果全小写无标点，云端 20.11s 才吐首条 final。

**试过无效**：`SpeechServiceResponse_RequestPunctuationBoundary="true"`（属性名存在、不报错、结果依旧无标点）；
`cased=True` 靠大小写判行（final 也很少大写）。

**改法**：`AZURE_SENTENCE`（`cloud_punct=False`、300ms、4.5s、400 字）+ 自动包 `RulePunctuatedAsr`；
修 `take_partial_translation()` **取走就清空**（草稿 53 条、定稿译文 0 条 → 改只读不清）；
`translations` 键可能回 `zh-CN`；中间译文跨段累积需 `_mt_delivered` 剥前缀。

### 4. Google chirp_3

`is_final` 是**音频片段级**（每片补句号），32s 切 63 段；一个 response 里两条 result
（累积全文 `stab≈0.9` + 本帧增量 `stab≈0.01`），逐条覆盖只剩 `" straight."`。

**试过不行**：`endpointing_sensitivity` 改 `STANDARD` → 32s 音频 **34.67s 才回第一条**。

**改法**：保留 `SHORT` + `punct_end=False`（不按它的句号落句）+ `_consume` 取同一 response 最长那条。
落句 63→4 条、11 行→1 行。

### 5. 分块与尾词（`改动记录_字幕分块与尾词_20261102.md`）

| 现象 | 根因 | 改法 |
|---|---|---|
| 百度每块少最后一个词 | 水位按**有效字符数**记，FIN 是同一句的带标点版本，水位落在词中间；中间结果比音频晚 150–400ms | 改按文本 `strip_head` 剥 + `cut_grace_ms=400` |
| Qwen 整句蹦出 | 服务端整句下发（1.99s 只给 "Well"、2.05s 整句到齐） | `reveal_cps=40` 缓释、60ms 刷新 |
| Azure 多句合成一块 | `recognized` 不给标点，空格拼接后 `sentence_state` 判 SOFT 不收口 | 每片补句末标点 + `max_segment_s=4.5` + `cut_is_boundary` |
| Google 漏最后一句 | final 不带前导空格，`record.It` 粘住；`result()` 交完即清空且没清 `_shown` | `append_piece` + 补 `take_final`/`bind_final_sink` + 6s + 尾补 1.2s |
| 火山定稿全被去重挡掉 | v3 只给 `end_time`，`start_time` 是 None → `_utt_key()` 全 0 | key 改用 `end_time` |

**火山另一条**：句界**优先认 `definite`**、`end_window_size` 1200→800（必须小于本地 900）。
但 `definite` 太稀，**彻底不信标点会更糟**（实测 32s 只剩 2 块）。

### 6. 中英分句（`改动记录_中英分句_20261102.md`）

**现象**：中→英方向每段断在词中间（"讨论三"/"事第一是"、"落实"/"况"）。

**根因**：`LOCAL_SENTENCE` 的 280ms 是给英文调的（中文词内无可检测停顿）；VAD 判句尾时百度 MID 还差最后 1–2 字。

**改法**：`min_silence_ms_cjk=500`，`_resolve_silence()` 按语种分流，**粤语从拉丁组拿回中文组**；
`_SOFT_END` 收全角标点；`RowAssembler(cjk=True)` 中文只认 `。！？…`。

**一节被回退**：「落句前补 0.3–0.7s 静音」——标点回来了，但**每段开头 2–3 字被吞**
（喂静音让百度提前判 FIN，之后 0.6s 音频被当上一句尾巴丢掉）。英文更惨，块退化成 `"S an invitation…"`。
**不要往识别流里补静音，改阈值。**

**阈值实测**：280 断词 / 400 仍断 / **500 四段四句一字不丢** / 650 一句半一块。294 passed。

### 7. 火山中文真实素材（`改动记录_火山中文_20261102.md`）

用 556s 黄执中结辩实测：开头丢字（"我们将要进行的是最后的结辩环节"→"是最后的结辫环节"）；
一行 60 字、9 个问号。

**根因**：`PendingAudio(32000)` 只存 1 秒，火山建连要 1–2 秒，超出的丢最旧。
**改法**：`PendingAudio(32000 * 3)`（96KB）。英中也受益：结尾从 `…including the.` 变成 `…into the Oval Office.`。

**「按句落行」已回退**：火山 `accept` 返回跨句累积全文，直接拆句会重发已交付句子，
实测同一句重复三次。正解是先 `strip_head` 剥前缀再拆——下一版做。

### 8. 按标点切行（`改动记录_按标点切行_20261102.md`）

**现象**：中文行太长（60+ 字），翻译只能整段翻。

**根因**：严格按句号切 = 辩论长句一个问号接一个问号；而火山/阿里给的是累积全文。

**改法**：`PHRASE_BREAK = "。！？!?…、；：;:"`，**逗号不切**；`phrase_mode` 只对 `cjk=True` 生效
（英文标点会被云端改写，跟着切是满屏碎块）；`_diff_text()` **硬剥**前缀
（用 `startswith` 而非 `strip_head`——后者会把前导标点当噪音剥掉，丢掉「，后半句」的逗号）。

**结果**：40s 切片从"一行 60 字"变成 11 段一句一行，每段一个段号一条译文。295 passed。

**遗留**：迟到标点会闪一次（"人会不会愤怒"→0.9s 后"人会不会愤怒？"）；尾块可能是 `"这。"`。

---

## 失败与回退总表

**重试之前先看这张表。**

| 方案 | 失败原因 | 日期 |
|---|---|---|
| 火山"按句落行"直接拆累积文本 | 已交付句子被重发，同句重复 3 次。必须先 `strip_head` | 11-02 |
| 中文落句前补 0.3–0.7s 静音 | 百度提前判 FIN，FIN 后 0.6s 音频（段首 2–3 字）丢失；英文塞入假静音 | 11-02 |
| Azure `RequestPunctuationBoundary="true"` | 属性存在、不报错、结果依旧无标点 | 11-02 |
| Azure `cased=True` 靠大小写判行 | final 也很少大写 | 11-02 |
| Google `endpointing=STANDARD` | 32s 音频首条结果 34.67s，直播不可接受 | 11-02 |
| 译文对齐"字符占比+吸附句末" | 中英长度比 0.24–0.33 逐句漂移，第 8 块开始漂 | 11-02 |
| 译文对齐"按块硬分句数" | 少一句即整体错一格 | 11-02 |
| 火山完全不信标点、只认 `definite` | 32s 只剩 2 块，更糟 | 11-02 |
| 关键词出现即定稿 | 判断不了"说完没有"（说到 however 时恰恰没完） | 10-31 |
| 缩短 `_roll` 间隔 | 云端句比本地段长，切更碎只加重重叠 | 10-31 |
| `azure_fast` / `mai_batch` / `baidu_short` | 非流式=讲完再出，同传用不上，**已删除代码** | 10-30 |
| 双路混音 | 原版"按最短字节配对"无时间戳，照抄会把错位写进产品 | 10-31 |
| TTS / AEC | 无播报即无回声源；AEC 是一整条 DSP 链，不是模型 | 10-30 / 10-31 |
| 事件加 `revision` 字段 | 现有 `seg_id` 幂等够用 | 10-31 |
| iTour 三条规则（标点推终态 / 译文寄生 / 500ms×n 退避） | 各有本地更优替代 | 11-01 |
| 适配器 `take_sentences()` 重构 | **至今未开始**，实际走引擎层 `RowAssembler` | 11-01 → |
| 回归用"备份文件后还原" | 跑的过程中已写脏；改跑临时 config | 10-31 |

---

## 阈值来历

改任何一个之前，先确认它治的是节奏还是根因。

| 参数 | 值 | 为什么是这个值 |
|---|---|---|
| `vad.min_silence_ms` | 英文 1050 / 中文 650 | 650 是 10-31 从 1050 降下来的（更跟手）；1050 曾把云端 final 拖到 11.81s |
| `vad.cloud_silence_ms` | 400（固定） | 与语种无关；1050/1250 会让云端句迟迟不定 |
| `LOCAL_SENTENCE.min_silence_ms` | 280（英文） | 快语速英文句间只停 100–300ms |
| `LOCAL_SENTENCE.min_silence_ms_cjk` | 500 | 280 切在词中；400 仍差一个字；650 掉到 6s 硬切 |
| `SERVER_SENTENCE.min_silence_ms` | 1200 | Qwen 由服务端断句，本地再切就是灾难 |
| `AZURE_SENTENCE.min_silence_ms` | 300 | 服务端 32s 只给 3 条 final，本地只能自己断 |
| `max_segment_s` | 火山/阿里自由、百度 6、Azure 4.5、Google 6 | 云端不给标点的引擎，这一刀就是句界 |
| `max_chars` / `max_s` | 800 / 120（百度 400/30，Azure 400/30） | 原 120 字 / 18 秒等于每 7 秒劈一句 |
| `cut_grace_ms` | 百度 400 / Azure 300 / Google 250 | 中间结果比音频晚 150–400ms |
| `tail_grace_ms` | 火山/阿里 900、Google 1200 | 停止时各家都要收到尾部静音才判句末 |
| `reveal_cps` | 40（仅 Qwen） | 服务端整句下发，40 字/秒才像在说话 |
| 封口静默 | 1.5s | `_sweep_awaiting` 发一次 `sealed` |
| 保活 | 15s × 0.5s | 3% 额外音频，防 Google 30s / 百度 -3101 断流 |
| `PendingAudio` | 3s（火山）/ 1s（阿里、Qwen 待调） | 建连需 1–2s，1s 会丢开头 |
| `_mtq` | 12 格 | 草稿 0.45s 一版、翻译 0.5–2.3s，再小就满 |
| 草稿节奏 | 0.6 / 0.8 / 6 | 原 0.2/0.2/3 比译速快，队列永远满 |

---

## 数据结构演进

| 时间 | 结构 | 解决什么 |
|---|---|---|
| 10-28 | `Event` 八类 + `SegmentTiming` 七指标 | UI 与引擎解耦；延迟可量化 |
| 10-31 | `Frame(seq, t, pcm)` | 延迟用采集时刻算，不用处理时刻 |
| 10-31 | `asr/link.py`（`warmup` / `PendingAudio` / `owner_of`） | 建连不阻塞、迟到定稿按音频偏移归属 |
| 11-01 | `subtitle.Line` / `LineBook` | 行是一等公民，`rev` 单调、`sealed` 一次性 |
| 11-01 | `Row` / `RowAssembler` | 段 → 句/行，`tail_from` 防覆盖 |
| 11-01 | `capabilities.SubtitlePolicy` | 引擎差异从"文本判据硬猜"变成"声明式字段" |
| 11-02 | `cut_is_boundary` / `cut_grace_ms` / `tail_grace_ms` / `reveal_cps` | 四个只能单引擎用的开关，默认值 = 现状，加字段不改行为 |
| 11-02 | `min_silence_ms_cjk` / `phrase_mode` / `cut_at_pause` | 中文与英文的停顿分布相反，必须分语种 |

### 结项（2026-11-04 08:35）· 基线 `01aecc6`

**本轮到此为止**。`01aecc6` 打标签 `stage2-r1r2r3-closed`，作为 R1/R2/R3 的修复基线；
去重仍默认关闭（`STRIP`/`SHADOW` 均 False）、仅 `run_provider.py --strip-dedupe` 对阿里生效，
GUI 未接线。全量 382 passed / 2 xfailed（引用提交结果，收尾轮未重跑）。

**新登记 E-03（`log_records`，只登记不改）**：`bench.close()` 把 `records` 写进
`session_end` 后就把 `_session = None`，而 `status()` 用 `s.records if s else 0` 取值，
于是 `close()` 之后 `records` 恒为 0；`finish_round()` 按 R2 要求必须在 close 之后读状态，
所以外部摘要的 `log_records` 永远是 0。**只影响这一个展示字段**——`evidence_ok` 取的是
`_last_error`（close 时已抄好），故障判定仍然准，偏差方向固定为"读到 0"，不会把坏日志
误报成好日志。修法（留待 E-03）：`close()` 留存 `_last_records`，`status()` 无会话时回退。

**延期项统一登记**：D-01 / E-01 / E-02 / E-03 四项的「现象 / 影响面 / 为什么不做 /
重新评估条件」已汇总到 `STAGE2_REVIEW_02_R1R2R3.md` 的「结项 → 延期项登记」，
`STAGE2_REVIEW_01` §8 保留 D-01 原始上下文并指向该表，避免两处口径分叉。

**顺带纠正一句自己的推断**：两条 `xfail` 不会因为打开受控剥离而转绿。它们直接设
`_delivered`、不设 `_delivered_phrases`，而剥离分支读的是后者；`plan()` 收到空列表返回
`no_watermark` → 回退旧路径，实测 STRIP 开/关都得 157 字。它们标记的是"旧水位本身遇前缀
改写会整段重发"，而旧路径要留给其它 provider 兜底——只能改旧水位才会绿，本轮不做。

---

## 2026-11-04 · 阶段 3 / P3-A：UI 体验基线（只加尺子，不改界面）

**为什么先做这个**：五条体验目标（前缀稳定、定稿不被顶、悬浮只留 1–2 个语义单元、
按宽度换行、缩放不裁）都是"看着舒不舒服"的描述。不先把它们折成数字，
后面每一轮改动都只能靠肉眼争论。

**做法**：固定录音跑一次引擎，把**带原文的事件流**冻结成 JSONL
（`run_provider.py --events-out=`），之后用 `tools/ui_baseline.py` 把这条流
回放进**真实控件**（`ControlPanel` + `Overlay`），每 40ms 一拍读控件几何。
改前/改后的唯一变量因此就是界面代码。

**基线数字**（中文 122.6s / 英文 113.0s）：

| 指标 | 中文 | 英文 |
|---|---|---|
| 主面板原文改写 | 91 次 / 512 字 | 194 次 / 1000 字（纯追加 0 次） |
| 主面板译文改写 | 128 次 / 6459 字（单次最大 313） | 44 次 / 716 字（单次最大 345） |
| 历史块被顶动 | 795 次（均 38px，最大 221px） | 68 次（均 202px，最大 631px） |
| **定稿后仍在动** | **88 次** | **45 次** |
| 字幕条停留 | 6.9s | 3.6s |
| 上下句交接 | −0.04s，断档 7/7 | −0.04s，断档 1/1 |
| 字幕条裁切 | 0.2% | 1.5% |
| UI 引入上屏延迟 | 原文 20ms / 译文 26ms | 31ms / 29ms |

三条值得记住的结论：

1. **"定稿"只保证了文字不再变，没保证位置不再动**——88 次/45 次被上方的块顶走。
2. **字幕条从来没有"上一句 + 当前句"同屏过**（交接 7/7 断档）：
   `history_lines=1` 一份配置直接决定了"读不完就换"。
3. **英文原文一次纯追加都没有**：超长单行不断累积，块边界反复重划。
   指标测的是"屏幕上那块字变了"，归因要看样本——不能一律算云端的账。

**踩到的两个截图坑**（都写进了报告）：`QWidget.grab()` 在半透明离屏窗上会叠帧；
主面板整窗 `render()` 会把 `QScrollArea` 的子控件重复画一遍。现在字幕条用
空 pixmap `render()`、主面板逐块合成。中途那两张"文字压着"的图是工具假象，
同一时刻控件几何的重叠数是 0。

**范围**：只加测量。`tools/ui_baseline.py`、`tests/test_ui_baseline.py`、
`docs/quality/STAGE3_BASELINE.md`、`docs/quality/ui_baseline/`（素材+截图+结果），
`run_provider.py` 加一个只落盘的 `--events-out=`。渲染路径一行未改，
去重仍默认关闭。

全量 **395 passed / 2 xfailed**（新增 13 条指标算法用例）；界面回归 34 pass / 1 skip。

### 基线 v2：三处测量口径修正（复核意见）

复核指出"部分指标会误判"，成立。三处都是**测量**问题，不是界面行为：

1. **795 次跳动 → 215 次（中文）/ 154 次（英文）**。旧口径记的是**内容坐标**，
   屏外块、自动滚动、主动缩放全混在一起。现在只看屏幕坐标，分五桶：
   `visible`（两次都在视口内、无缩放无滚动）/ `op` / `scroll` / `offscreen` / `content_only`；
   再把 `visible` 里"非当前句"的部分单列 `visible_settled`（中文 129 次）。
2. **"上下句交接 7/7 断档"撤回**。旧算法用"最后采样点 − 首次采样点"，无缝替换必然算成 −40ms。
   改成按可见拍集合分类：**同屏 0 / 无缝替换 7 / 空拍 0 / 旧句重现 0**。
3. **20–31ms 不叫延迟**，改称「采样量化差」（结构回放绕过定时器）。
   另加**实时回放**：真定时器投递 + 绘制事件代理，中文 12s 起 8s 窗口实测
   原文 p50 26.4ms / 译文 22.3ms，同时截 **73 帧**并出拼图。

另外自己又揪出一个更隐蔽的：**快照会读到算了一半的布局**——750 拍里 6 拍在二次激活后
几何变化（最大 70px），足以造几十次幽灵跳动。现在读几何前强制 `layout.activate()`，
屏上跳动 240 → 215。这条比前三条影响小，但性质一样：不修就会把工具误差写成产品结论。

**宽度反馈：验证后决定不改。** `text_width` 在 686↔678 之间翻转（滚动条显隐）——
中文 5 次、英文 1 次，与 `visible` 跳动**零重叠**。所以"滚动条占位"改不到疼处，
按"先验证再改"的顺序**不做**，记录在案。

**新增**：冻结信息（fixture 哈希 / UI 配置 / 字体 / DPI / 操作表）、同毫秒事件保持原序、
三条定向序列（迟到草稿、无标点长句、跨句翻译）及其内容保全校验、
上翻探针（`--scroll-probe`：60s 处上翻，两个素材都停在 0，未被拉回）。

全量 **408 passed / 2 xfailed**；界面回归 34 pass / 1 skip。

### 基线 v3：绘制配对重做 + 布局第一刀的负结果

复核指出 `baseline.json` 里出现 **−36.7ms**，成立。探针有三处错，逐个修：

1. **没分视图**：主面板与字幕条共用一个 `(seg, ch)` 槽，谁先画算谁；
2. **认不出草稿标签**：字幕条把草稿译文标成 `dstDraft`，只认精确 `dst` → overlay 一直 0 样本；
3. **一点多次投递共用槽**：后一次投递沿用了前一次的早期绘制 → 负值。

改法：一次投递一次登记、绘制到了就闭合；按 `(视图,段,通道)` 配对；
投递前用 `_src_raw`/`_dst_raw` 判断"到底改没改字"（partial 走 50ms 批处理，标签那一刻还没变）；
截图/`render()` 期间 `suspend()`。负值单独返回，不截零。

**重做后的真数**：原文 p50 **69.9ms**（p90 95.1）、译文 **8.0ms**；字幕条 69.8 / 7.9；
配对失败 0、负值 0。原文慢在 50ms 脏标记批处理，译文走立即重排——这是结构差异，不是噪声。

**逐帧**：`frames.json` 记每帧实际时刻与滚动位置、每次投递时刻；帧同时存字幕条与
**主面板真实视口**（合成内容后按滚动裁切），9s 共 80 帧。

**布局第一刀（阅读位置锚定）：试过，撤回了。** 一批更新只锚一次、按内容坐标差调滚动条；
`EB_UI_ANCHOR=0/1` A/B：屏上跳动 335→97、历史块 295→57，但**阅读位置漂移 2.8→29.9px、
有漂移的拍 165→885、`scroll` 桶 479→525**——位移转桶 + 反而更抖。已 `git checkout` 还原，
代码里没留下这套逻辑；报告里留了数据与下一步边界。

全量 **415 passed / 2 xfailed**；界面回归 34 pass / 1 skip。

### 基线 v4：配对生命周期 + 视口取图 + 文本锚点映射

上一轮的"一次投递一次登记"仍是假的：`expect()` 直接覆盖同键，连续两次投递只剩一个
待配对项，旧文字一画就把新登记也闭合了。这轮改成**生命周期**：

- 每次投递一个编号，状态只有 `painted` / `superseded` / `open`；
  闭合必须同时满足：画的是**这次改过的那一块**、且文本**等于这次写入的**；
- 另外单独记 `stale`（画了但画的是没变的块 / 旧文字）；
- 账目可对：登记 = 画出 + 被取代 + 未闭合；负值单独列出，不截零。

配对点也从"投递"挪到了**控件被写**（`set_source`/`set_target`）——partial 先进 50ms
批处理，投递那一刻标签还没变，按投递配对必然对不上。同一次刷写写多块时共用一个起点。

**修好的数**：原文 p50 **64ms**（p90 550ms 是块重建导致的归因上限，不是体验数字）；
译文样本太少（4–17）暂不作基线；**开着截图跑 p50 会从 64 涨到 96**，所以延迟单独用
`--no-frames` 跑。账目：114 登记 / 57 画出 / 56 被取代 / 1 未闭合 / 4 陈旧 / 0 负值。

**视口取图**：旧实现按内容高度建图再裁，超过 4000px 截断，空内容得到 **704×1px**。
现在画布=视口大小、按映射位置逐块画相交项，帧为 **704×602**；另记两路绘制耗时。

**文本锚点（新）**：`src/echobridge/ui/anchor.py`，锚点是"该段原文第 N 个字符"，
块拆分/合并都能重新定位，前缀被改写或文字变短就判失效、不补偿。7 条测试覆盖
拆分/合并/别处改写/前缀改写/文字变短/块边界/越界。**只验映射，未接像素与滚动**。

全量 **425 passed / 2 xfailed**（+10）；界面回归 34 pass / 1 skip。

### 基线 v5：配对生命周期 + 锚点按真实分块对齐（复核意见）

复核指出两处阻断，都成立。

**一、−2616.27ms 与"64ms 段级基线"**。产物里字幕条译文的段级延迟是 −2616.27ms，
外层 `negative` 却是空的——负值检查只在逐次那条路径上做了。四处根因：

1. **事件时刻登记在 `apply_event` 之后**。译文走立即重排，钩子在 `apply_event` 里先跑、
   拿不到事件时刻，只能记成"无来源更新"；那条事件时刻还残留下来，被下一次更新拿去当起点。
2. **同一次刷写的多块各记一条**，第一块被第二块标成"被取代"——明明是同时出现的内容。
3. **未变文字也登记**（只改原文时仍会重写一遍旧译文），造出配不上的记录。
4. **行级 = 第一次事件 × 第一次绘制**，中间被取代的那几条一次没上屏，行级被抬到 394/481ms。

改法：给每次投递一个编号，状态只有 `painted / superseded / open`；**按 `_reflow` 打批次号**，
同批合并成一条（`changed_blocks=[0,1]`）；配对点从"投递"挪到"控件被写"；
事件先落账再 `apply_event`；立即重排的事件若一块都没写就显式结案；行级只从**真正画出来**
的那次更新取数；两条路径都查负值。

重测（9s 窗口，`--no-frames`）：中文原文 p50 **57.2ms**、译文 **10.7ms**；英文 65.9 / 5.8。
账目 43 登记（事件来源 41 / 无来源 2）/ 42 画出 / 1 被取代 / 0 未闭合 / 0 陈旧 / 0 负值。
**"64ms 正式基线"与"p90 是归因上限"两条结论撤回**：行级每路 n=1，只能定性。

**二、锚点的字符坐标是错的**。旧实现直接累加块字符串长度，而 `textflow` 会插换行、吞空白：
`abcdef` 显示成 `["ab\ncd","ef"]` 时 `e` 被算成 5（实际 4）；`survived("abc","abX",2)`
也返回真——它没检查锚点那个字本身还在不在。现在按**真实 `align_blocks` 输出**逐字对齐
（`char_map`），对不上就整段判失效；有效性检查加上"锚点字符仍在原位"与 `0 ≤ anchor < len`。
15 条测试全部走真实分块输出。

顺带修掉两个工具 bug：`install_update_hooks` 每次回放都重新 `setattr`（包装越套越多），
以及 `_reflow` 包在了行控件上（它其实在 `ControlPanel` / `Overlay` 上，批次号恒为 0）。

全量 **438 passed / 2 xfailed**；界面回归 34 pass / 1 skip。本轮**未接滚动补偿**。

### 结案局部收尾 + 字位验证 + 补偿撤回（15:00→16:00）

**一、`settle_after` 越权清理（复核阻断项）**。旧实现用"这次有没有新增记录"（全局 `_seq`）
判断要不要清 `pending_event`——行 2 来一条**没有文字变化**的译文事件时，行 1 正在等 50ms
刷新的 partial 会被一并清掉，之后行 1 的原文更新就丢了事件来源，样本被静默吞掉。

改成给每条待处理登记一个**身份**（自增 token）：`note_event` 返回 token，
`settle_after(tokens)` 只清自己建的、且仍归自己管的那几条。三条反例钉住：
其他行不被误清、重复 partial 保留最早起点、一个视图更新另一个没更新时分别结案。

**二、字位（像素）验证**。新增 `tools/anchor_probe.py`：真实控件 + 真实字体，
在三档用户真能拖出来的宽度（1180/1000/900）下把"原文第 N 个字"换成屏幕矩形，
并把框画到渲染图上。中文块数 4→5、英文 4→5→6（块确实被重划），**每个锚点都仍落在同一个字上**；
逐字核对 `全/所/上/很` 与 `l/u/i/c` 六个框全部命中。字符矩形函数放进 `panel.py`
（`_label_char_rect`），工具直接复用产品实现，不另写副本。

**三、上翻补偿：原型实测更差，撤回**。按"锚点有效 + 上翻 → 补偿字符纵坐标"实现，
同一素材同一翻页脚本只切开关：中文最大漂移 **74 → 219px**、平均 2.8 → 101.1px
（变化次数 31 → 8）；英文 117 → 182px。变化次数少了、净位移更大，不达标。
中途踩到的坑：补偿里 `sendPostedEvents` 会把 50ms 定时器放出来、内层再补一次，
长跑滚动条一路爬（平均 261px），加重入保护才降到上表。按约定整体撤回，
`panel.py` 只留三个只读辅助函数（`_line_spot` / `_offset_of_line` / `_label_char_rect`），
布局与滚动行为与改前一致。

**推断（未验证）**：`locate` 只保证"第 N 个字符"，不保证"还是同一个字"；
该段被云端改写时第 N 位已是别的字。再试之前锚点要先带内容校验（`survived`），
并把"文字被改写"单列一类。

全量 **446 passed / 2 xfailed**；界面回归 34 pass / 1 skip。

### P3-A 收尾：投递后的清理也按登记归属（复核阻断项）

`settle_after` 修好了，但投递链末尾还留着无条件 `drop_event()`：
10ms、20ms 各投一次相同 partial，第二次"模型未变"把第一次仍等 50ms 刷新的登记删掉，
主面板延迟样本从 1 条变 0 条；字幕条投递当下"还没显示"也会提前取消来源。

改法：`note_event` 的 token 现在按**视图**存成 `owned` 字典，
`drop_event(..., token)` 只撤"本次新建且仍归自己管"的那条；重复 partial 没有 token → 一条不撤。
**字幕条是否隐藏不在投递当下判断**：等刷新完成后，在 `summarize_dispatch` 里给
`unconsumed_events` 标 `still_visible`，不再悄悄删。
两条经过完整投递链的反例（`tests/test_ui_replay_chain.py`）钉住：
相同 partial 保住最早来源、新行首次刷新后字幕条仍拿到来源。

### P3-B：英文字幕条末行裁切（B 的第一刀）

英文 fixture **t=62.60s** 出现首个 `clip=True`（344 字译文、8 行）。
现场：`overlay_height=267` → `_manual_h=True`，`history_lines=1` → `_shown=1`，
译文标签停在 **152px**（实际要 312px），窗口 267 而内容要 436。

两处根因：① `_trim_rows()` 的 `while _shown > 1 and ...` 短路，
`_content_height()` 没人调（它才是给标签重新钉高度的地方）；
② `_fit_height()` 见 `_manual_h` 直接 return，窗口不肯长高。

改法（`overlay.py`）：`_fit_height` 先算 `need`（顺带刷标签），手动高度当**下限**，
内容变长就跟着长、变短回到用户高度；`FIT_CLIP_FIX`（`EB_UI_FIT_CLIP=0` 关）作回滚开关。
另在 `SubtitleRow.fit_height` 里先松开 `setFixedHeight` 留下的 min/max 高度，
否则 `heightForWidth()` 被旧高度钉住，译文变短后窗口缩不回去。

证据（`docs/quality/STAGE3_REVIEW_B_CLIP.md`）：同一时刻帧图改前半截字 → 改后末行完整；
英文全素材裁切率 **1.5% → 0%**，越界/遮挡 0%，中英块数、停留、改写次数与采样量化差不变；
真定时器逐次更新 p50 中文 62.5ms / 英文 10.0ms，与改前同量级。
残留：窗口缩到 **720px** 时该句需要的高度超过窗口可用高度，仍越界 100%——
登记为 **W-01「窄窗长译文超出可见区域」**（审校件 §7），不预设必须改 `history_lines`，
但要在展示策略默认上线前处理。另：本文中"裁切"一律指**标签内部裁切**，
不等于"全部内容可见"——w720 下标签自身是完整的，整块仍超出窗口。

全量 **454 passed / 2 xfailed**；界面回归 34 pass / 1 skip。

### P3-B-02 · 两展示块单变量对照（`history_lines` 1 vs 2）

按复核要求用现有 `history_lines` 做单变量。**产品行为不变**：代码缺省值 **3**、
仓库当前保存配置 **1**，两者都不改（也不必相等）；不新增开关、
不改事件契约/分块/50ms 批处理。八组 = 2 × {1536,720} × {267 手动, 0 自动}，
另有四组定向序列（迟到草稿 / 无标点 / 跨句翻译）。

**用词先定死**：**展示块** = `SubtitleRow`（`_flat` 的元素，内部可折成多行文字）；
**UI 行** = `seg_id`；**视觉文本行** = 展示块内部被 `\n` 分开的行。
`_flat` 存的是展示块，不是"一行字"；`seg_id` 是 UI 行，也不能据此认定"同一句话"。

**先修了两个测量缺陷**（否则这轮数据是假的）：

1. `_resize_plan()` 会在 12s / 20s 自己把字幕条改到 720 / 1536——那是"缩放不裁切"的用例，
   做宽度单变量时它把 `--overlay-width` 改了回去，**第一次跑出来的八组数字完全一样**。
   现在宽度当自变量时跳过这两步。
2. `trim` 原来拿 `shown < want` 判，只有一块可用的素材 `want=2` 但只有 1 块 → 误报 100% 被裁。
   改成与 `min(want, avail)` 比，新增 `test_single_row_is_not_counted_as_trimmed`。

**结论（按 A 的裁定收口）**：

1. **`history_lines=2` 保留的是两个展示块**。1536/自动/h2 逐拍分类：
   两块同属一个 UI 行 2540 拍（83.4%）、属不同 UI 行 417 拍（13.7%）、只有一块 87 拍（2.9%）。
   原因在 `_apply_visible()`：`_flat[-_shown:]` 里 `_flat` 是展示块列表、`_shown` 是块数，
   一个 UI 行会摊成多个展示块。**只能说"同一 UI 行的两块"，不能推"同一句话折成两行"**。
2. **高度预算会限制两块同屏**：`1 - trim_ratio` 分别为 1536+自动 87.7%(中)/92.4%(英)、
   手动 267 37.1/35.8、720+自动 34.0/45.3、720+267 7.8/24.7。
   但这个名字要小心——**它不是"第二块保留率"**：补集里含"本来只有一块可用"的拍，
   那些拍没有第二块可留却算进了 100%。统一改称**「未发生预算淘汰的拍占比」**，
   真保留率要把分母限定为 `avail >= 2` 的拍。
3. **停留指标是"展示槽位存续区间"**（同一 `(视图,段,块号)` 首末快照之差），
   期间文字可能被改写、槽位可能被复用，**不等于有效阅读时间**。
   中文 6.87→9.63s、英文 3.57→6.96s 只作观测，**不叫阅读收益**。

**最终结论限定为**：高度预算会限制两展示块同屏，`history_lines` 单独一项不足以让它们稳定同屏；
现有证据不支持"阅读体验改善"。**本轮不支持更改默认展示策略。**

**没有靠延迟当前文字或无限长高**：7 条真实控件测试钉住——预算不足时退的是历史块、
当前文字立即出现（不依赖待触发定时器）、窗口高度仍受 `max_h*1.4` 约束、
配成 1 时只有一块、迟到草稿不覆盖已定稿、历史块的迟到 final 只改自己。

**口径提醒**：`max_h = max(240, 屏幕高×0.42)`，离屏环境算出 336；真机 1080p 是 453，
**不要跨环境比绝对像素**。英文 fixture 只有 3 个 UI 行 / 113s，`两块%（不同 UI 行）`恒 0.4%
只说明这个素材里不同 UI 行同屏的机会少——**不能**写成"英文根本没有第二句"（已撤下）。

**措辞订正**：README 的"保留句数…最多留几段"改为"保留块数…最多留几个展示块"
并注明一个 UI 行可能占多个展示块；测试 `test_default_is_still_one_block` 改名
`test_configured_history_one_shows_single_block`，不再把 1 称作"产品默认值"。

**候选方案（本轮都不做）**：A 零代码只修预期（本轮采纳）；B 预算不足时保留**历史尾行预览**
（是尾行预览、不是摘要，可能把否定或条件留在截断之外）；C `history` 从展示块改成 UI 行。
审校件 `docs/quality/STAGE3_REVIEW_B_TWO_BLOCKS.md`。W-01 继续独立，不与本项合并。

全量 **464 passed / 2 xfailed**；界面回归 34 pass / 1 skip。本轮**未改生产代码**。
## 一条方法论

这五天反复验证的同一件事：

> **字幕的形态由「云端给不给标点、给不给增量」决定，不由我们的代码决定。**
> 代码能做的只有两件：① 承认每家不一样，用字段隔离；② 在信息不足时选一个可解释的兜底（本地 VAD），
> 并把这个兜底写进 `SubtitlePolicy`，而不是散在 `if` 里。

每次试图用**一个判据统一所有引擎**（按句切、按字符水位、按大小写判行），都会在某一家身上崩。
每次试图用**调阈值**修根因（云端没标点），都会在另一个场景复发。

判断新方案值不值得做，先问三句：
1. 它是在补信息，还是在猜信息？
2. 它会让另一家变形吗？
3. 它改的是节奏，还是改的是事实？

**C 校准口径订正 + B 任务卡（11-07 10:40–11:05）**：`STAGE4_P4-07C_BUDGET.md` 统一三处口径——
19 次 = 17 次 `run_provider` + 2 轮基准；余量表头改「本入口预算余量」（基准按 20s 算 19308ms）；
本批超时样本 0，正常结案后队列清空，超时积压留空。
新增 `STAGE4_P4-07B_TASKCARD.md`：满队验收（基线 13/2 → 目标 15/0/0，按 `(run,row,rev)` 对账）、
负载边界（`_mtq` 12 + `_mt_inbox` 512，等待只在 `mt-feeder`，采集/识别不阻塞，超界显式失败）、
L1 对照（成对交替、n≥20 才判 P95、P50 差值 ≤ +100ms、丢帧硬红线）。
先跑 5 轮重复基线估波动：轮内 P50 1250.9–2481.0ms、每轮 L1 有效 n=1–2、无丢帧、drain 592.8–936.3ms。

**B 卡第二轮修订（11-07 11:00–11:15，A 判 CHANGES_REQUIRED）**：① 容量从「512 inbox / 524 上限」
改成**瞬时积压**并据排空时间定规模：inbox **16** + `_mtq` 12 = **28 等待 + 1 在译 = 29 接纳上限**。
524 条按 300ms/条要 157.2s，远超任何宿主预算；16 格覆盖验收的 14 条连发，29 条在 300ms 下
8.7s 排完（12/15/20s 都够）。超界按**入口实际占用**拒收（`queue_overflow_final_dropped`），
**接纳=入队同一步**（`_mt_gate_lock` 内判场次+闸门+占用+追加），已接纳定稿不再因容量被挤掉
（删除 C 的 `get_nowait()` 挤最旧定稿路径）。
② 补停机交接：feeder 阻塞前**必须释放 `_mt_gate_lock`**；关闸后已获准回调仍完成入队；
MT 退出条件加 `_feeder_done` + inbox 空 + 无 held，**不依赖哨兵腾位置**（改 0.1s 轮询）；
`pending` 加 `inbox`（含 feeder 手里那条）与 `queued_finals` 两级合并计数，每条只计一次；
新增「满队 + feeder 等待 + 已获准回调」交错验收。
③ L1 改**同负载下 B−C 配对**（原来比的是常态 vs 满队，测到的是负载差）；183ms 是独立样本的
均值差标准误，不能给 P50/P95 定线。+200/+400ms 只作**预先约定的回归上限**，判定改为
轮对差值 d_i 的 95% bootstrap 上界 ≤ +200ms；n≥30 仍是采样下限。
**Gate 0 已用 C 版实测**：从 `zh-jiebian test.wav` 截 120s（60–180s）为
`test video/zh-l1-120s.wav`（不入 git），一轮得 rows 44 / `born_by=final` 6 / L1 有效 **38** /
P50 **400.6ms** / P95 1541.4 / 丢帧 0 / `clock_ok=true` / drain 651.8ms——
单轮即过 n≥30，采样瓶颈变成**轮对数**（每档 6 对，跨线加到 8–10 对）。
满队档 Gate 0 待压力桩（seq≤12 → 4000ms）后用 C 版补；压力档必须**关草稿**
（草稿也走 `translate()`，会吃掉慢槽位），bench 需加 `--mt-stub` / `--no-draft` / `--sample-pending`。
证据 `docs/quality/results_p4_07/gate0_zh120s_asr_only_summary.json`。

**B 卡第三轮修订 + 基准工具 + C 版满队 Gate 0（11-07 11:15–12:30，A 第二次 CHANGES_REQUIRED）**：
- 卡改三处：① 29 条写成**瞬时未结上限**（16 待转交 + 12 待 MT + 1 在译），拆开
  「满载拒收（第 30 条立即显式失败）」与「尾包成功（先腾 1 格再放行回调）」；
  15 条探针改为**先确认第 1 条进入 `translate()`** 再暂停 feeder；8.7s 明确写成
  **替身翻译服务时间**，宿主是否按时结案只看完整 `drain_ms`。
  ② 停机交接写到交接点：feeder 退出要等 `_asr_inflight==0`+inbox 空+无 held；
  容量等待在共享锁外；`held → _mtq → inflight` 的摘除与计入在同一短临界区提交；
  `queued` 含两级、`queued_finals` 是定稿子集；补 B1（空 inbox 仍有尾回调）、
  B2（转交瞬间取 pending）、B3（满队+feeder 等待+已获准回调）三个交错。
  ③ L1 判定改 **`mean(d_i)` + 轮对 bootstrap 单侧 95% 上界 ≤ +200ms**；
  P95 尾部线 +400ms 只在 n≥30 且 6 对都有 P95 时给，同样用 `mean(p_i)` 单侧上界。
- `tools/bench_e2e.py` 新增 `--mt-stub` / `--stub-fast-ms` / `--stub-block` /
  `--prefill-finals` / `--no-draft` / `--sample-pending`，输出 `l1_single_*`、
  `mtq_peak`、`queued_finals_peak`、`saturated_spans`、`l1_saturated_*` 与 `_pending.csv`。
- **Gate 0（C 版、120s 素材、MT 替身、关草稿）**：
  - 常态：单段 L1 **n=6 / P50 1460.7**，`_mtq` 峰值 4，`drain_ms` 1303.9；
  - 满队：预填 12 + 阻塞窗 0–75s → `_mtq` 峰值 **12**、**持续 76.7s**，
    单段 L1 **n=6 / P50 850.5**，窗口内 **n=4 / 1000.2**，C 版满队丢 5 条定稿，
    `drain_ms` 651.4。
  - **自然到达堆不满**：云端分段 15–20s 一条，40s 压力窗峰值只到 6 条，
    均匀到达假设不成立 → 改预填 + 阻塞窗，与语音密度解耦。
  - **量测口径修正**：跨段合并行（`segments>1`）的 `a_on` 取首段、partial 落在后段，
    实测 P50 **10.9s**；同轮单段行只有 0.85–1.46s。L1 只认单段行，合并行与
    `born_by=final` 一并记缺测。
  - 单段只有 **6 条/轮** → 每格 n≥30 需 ≥5 轮；6 个有效轮对 ≈36 条/格。
- 新增 `tests/test_p4_07b_bench_stub.py` 4 条（区间解析、单段筛选、满队时段与窗口内 L1、
  无积压时为空）；全量 **605 passed / 2 xfailed**；GUI **38 项 37/0/1**。

**B 卡第四轮修订 + 离线重算（11-07 12:35–13:20，A 第三次 CHANGES_REQUIRED）**：
- ① feeder 退出条件从 `_stop` 改成 **`_feeder_stop`（`close()` 返回之后才置）** + inbox 空 +
  无 held + `_asr_inflight==0`：停止刚发起、close 还没交尾包时，前三项可能同时成立，
  只看 `_stop` 会提前退出。转交/取件/读 `pending` 三处转移都改为同一短锁成对提交
  （`put_nowait` 与清 held 一起；`_mtq` 摘取与 `_mt_busy` 一起）。
  交错补成 **B1a**（close 未交尾包、暂时无在途回调）与 **B1b**（空 inbox 仍有已获准回调）。
- ② **`segments == 1` 不是“单音频段”**：它只是 `len(clocks)`，同一段发两次定稿就会变 2，
  把一条 500ms 的有效行误判成“合并行”。改为 Collector 存真实 `meta.seg`，
  analyze 用 `seg_ids==1 且首个 partial 与首个 final 同段` 判有效；clocks 原样保留供 L3/L5 配对。
  跨段行不再一律当伪影删掉，仍进 `l1_all_*`。
- ③ 满队主统计窗**冻结 0–75s**；`queued_finals≥8` 与 `_mtq==12` 分开记：
  **76.7s 是前者，后者只有 53.5s（22.0–75.5）**，不能写“全程满 12 格”。
- **离线重算**（`tools/l1_recheck.py`，只读产物）：C-normal 整轮 6 / 单段 6 / 主窗 **4**，
  P50 1460.7；C-full 整轮 7 / 单段 **7** / 主窗 **3**，P50 1200.2（旧口径误排除了那条 900.5）。
  按主窗 3 条/轮，满队档 n≥30 需 **10 对**，常态需 8 对；六对不能算成 36 条。
  P95 尾部线当前素材**不判**（轮内只有 3–4 条），只作描述量。
- 工具补 `--l1-window`、CSV 增 `seg_ids`/`l1_valid_seg`、summary 增 `l1_win_*`/`mtq_full_*`；
  `tests/test_p4_07b_bench_stub.py` 扩到 **7 条**（含“同段两次定稿仍有效”“真正跨段单列”）。
  全量 **608 passed / 2 xfailed**；GUI **38 项 37/0/1**。

**B 卡第五轮修订（11-07 13:30–14:05，A 第四次 CHANGES_REQUIRED）**：
- ① **B3 拆成四步**（不再要求“满格同时尾包也不被拒”，那与 5a 冲突）：29 条占满后先断言
  `queued_finals=28`、`inflight=1`；再验证 feeder 阻塞在 put 时**共享锁仍可获取**；
  让 feeder 完成一次转交腾出 1 格；最后才放行已获准尾包 → 入队、`published`、再 `stopped`。
  收发总口径固定为「**锁外等容量，锁内非阻塞收发并记账**」。
- ② **缺段号不算匹配**：Collector 保留每条事件的段号位置（缺失记 None），`_seg_state` 分
  `single/cross/unknown` 三态；`unknown` 不进主样本。旧产物用同轮同 `(row, rev)` 的定稿 MT
  记录补证（`l1_recheck.py`），补到 `cross=0/unknown=0`（normal 补 6 条、full 补 7 条），
  主窗 n 与 P50 不变（4/1460.7、3/1200.2）。
- ③ **主窗两条前置**：`a_on` 显式判 `None`（0.0s 开口不能被 `a_on or -1` 丢掉）；
  满队轮要求主窗内每条入样行的开口都落在 `queued_finals≥8` 区间，覆盖不足该轮作废、不换窗。
  full `win_outside=0 / coverage_ok=true`；normal 记 N/A。
- 测试改成走 **Collector → analyze**：同段双定稿仍有效、真正跨段单列、首条 final 缺段号记
  unknown，另加 0.0s 入样与覆盖两条；`tests/test_p4_07b_bench_stub.py` **8 条**。
  全量 **609 passed / 2 xfailed**；GUI **38 项 37/0/1**。

**B 卡第五轮文件复核（11-07 15:40–16:10，A「复审结论维持」后，仍只改文件、未动运行时）**：
- ① **B3 计数订正**（§2.3）：第③步 feeder 转交后 inbox 15 + `_mtq` 12 = **27**，
  断言 `queued_finals=27 / inflight=1`（旧卡误写「仍 28」）；④ 尾包入队后**回到 28**，
  再核尾包先 `published` 后 `stopped`。B3 与 5a 的分界维持通过，四步结构不变。
- ② **补证重写**（`tools/l1_recheck.py`）：旧实现会拿草稿记录、且只补首条 final。改为
  **逐条**补齐所有缺段号 final，只收**同轮**（`kind=session.round` 分段）、同
  `(row, rev)`、`draft is False` 的定稿 MT 记录，且该键下段号唯一（多值 = 歧义，不补）；
  译文展示事件 `kind=event,ev=mt` 不进补证表。补齐后已确认跨段记 `cross`，其余仍缺
  段号记 `unknown`。新增 `seg_corroborated_finals` / `seg_unresolved_finals` 两个诊断计数。
- ③ **覆盖判定统一**：新增 `tools/l1_common.py` 作唯一事实源（`spans_of` 原始端点 /
  `in_spans` 显式 `None` / `coverage_verdict` 三态 / `full_round_admitted` 严格 `is True` /
  `round_admissible`），现场 `bench_e2e.py` 与离线 `l1_recheck.py` 共同导入。
  现场原先把 `_saturation_stats` 里**取整到 0.1s** 的展示跨度喂给 `_single_seg_l1`，
  离线用 `a_on or -1` 把 `0.0s` 当缺值——两处都改掉。展示值仍保留 `pending_saturated_spans`，
  判定只用新增的 `*_raw`。四格配对增加 `should_admit_round(summary, full_queue)`，
  满队轮只有 `win_coverage_ok is True` 才纳入，`None`/`False`/真值 1 都不算。
- 回归：`0.0s` 落在覆盖区间内通过；`0.42s` 早于 `0.44s` 积压起点失败（并反证取整端点
  `0.4s` 会误判通过）；草稿/歧义/跨轮不补证、逐条补齐、`cross` 优先于 `unknown`。
  新增 `tests/test_p4_07b_l1_recheck.py`（15 条，含 2 条原产物复算参数化），
  `test_p4_07b_bench_stub.py` 扩到 12 条；两份定向合计 **27 passed**，
  全量 **628 passed / 2 xfailed**。
- **原 Gate 0 产物复算**（未重跑、未调供应商）：`gate0_full4` / `gate0_normal2` 的
  `l1_single_n`(7/6)、`l1_win_n`(3/4)、`l1_win_p50`(1200.2/1460.7)、`cross=0/unknown=0`、
  峰值、`pending_saturated_s`(76.7/0)、`mtq_full_s`(53.5/0)、`win_coverage_ok`(true/N/A)
  与留档**逐项一致**；新增项：补证 final 条数 8/6、未补 0/0、
  `full_round_admitted` true/false、原始端点 spans。留档文件未覆盖。
- 正式四格采样仍按 A 要求等 L1 工具修订通过后再启动；本地实现与并发验收本轮未启动。

**B3 通过 + 两条工具回归（11-07 17:40–18:05，A 放行实现与并发验收）**：
- **单段判定统一**：`seg_state` 收进 `tools/l1_common.py`，现场 `_seg_state` 从「只看首条
  partial / final」改为「看全部条目」。A 的反例 `partial=[7]`、`final=[7, None]`：
  旧现场判 `single`、离线判 `unknown`，现在两边都 `unknown`；已确认跨段（≥2 个段号）
  仍优先记 `cross`。任务卡 §3.1 同步为「所有 partial / final 都有段号且相同才是 single；
  未确认跨段时只要还有任何一条缺段号就 unknown」。
- **配对入口只认关账后证据**：`should_admit_round` 增加硬门槛
  `evidence_complete is True`（关账前快照没有这个字段，超时/日志失败是 False，都拒绝）。
  新增 `load_final_summary`（拒绝带 `summary_scope` 的 JSONL 快照）与
  `admit_round_file(path, full_queue)`（配对统一入口，返回 `(admitted, reason)`）。
  任务卡 §3.5-4 明确「配对只读最终 `*_summary.json`」。
- 测试：新增现场后半截缺段号反例、现场/离线同输入一致性（8 组参数化）、
  `admit_round_file` 两种反例（`evidence_complete=False`、`pre_close` 快照）；
  `tests/test_p4_07b_bench_stub.py` 15 条 + `test_p4_07b_l1_recheck.py` 14 条
  （含 1 条参数化 = 15 例）→ 定向 **30 passed**，全量 **631 passed / 2 xfailed**。
- 封存产物复算不变：常态 6 单段 / 主窗 **4 / 1460.7ms**、满队 7 单段 / 主窗
  **3 / 1200.2ms**，补证 **6 / 8** 条 final，`cross=0 / unknown=0`。未重跑 Gate 0。
- 下一步：按任务卡 §2.1–2.3 做 `engine.py` 的 inbox + feeder 本地实现，再跑
  §1.3 六用例与 B1a/B1b/B2/B3 并发验收；四格采样等这两条回归通过后启动。

**B 本地实现 + 并发验收（11-07 18:00–19:00，A 放行后）**：
- `engine.py` 新增 **`_mt_inbox`（16，含 `_feeder_held`）+ `mt-feeder` 线程**：
  `_enqueue_mt` 只做「判闸门 + 查占用 + 追加」，满 16 直接
  `error(queue_overflow_final_dropped)`，**删掉满队挤定稿路径**；草稿仍直接进 `_mtq`
  （不占 inbox、满则丢）。`_feeder_step()` 把「取件 → `_mtq.put_nowait` → 清 held」
  放在同一短临界区；容量等待在锁外（线程循环 50ms 重试），`pending` 读取也拿同一把锁。
- `pending` / `_mt_pending` 改为两级合计：`queued = inbox(含 held) + _mtq 定稿/草稿`，
  `queued_finals` 只算定稿，新增 `inbox` 字段；`drain.timeout_note` 同步打印 `inbox=`。
- 停机交接：`_signal_mt_stop`（`close()` 之后）关 `_accept_finals` → 置 `_feeder_stop`
  并唤醒 → `_mt_exit_ok`；feeder 退出条件 = `_feeder_stop` + inbox 空 + 无 held +
  `_asr_inflight==0`；MT 退出条件再加 `_feeder_done`、inbox/held 空。`_finish_stop`
  兜底 join feeder。`_prune_obsolete_mt` 改扫 **inbox + held + `_mtq`**（held 被撤回时
  feeder 在下次 put 前核对身份），同 row 取代在三处都能记 `_mt_superseded`。
- 踩到一个死锁：`_prune_obsolete_mt` 在 `with _mtq.mutex` 内又调 `qsize()`（同一把
  非可重入锁）→ 入队直接卡住；改用 `len(self._mtq.queue)`。
- **并发验收 27 条**（`tests/test_p4_07_final_queue.py`）：15 条连发（feeder 暂停）全发布、
  `_mtq` 12 草稿占满仍全接纳、同 row 替换、满队停止后 `stopped` 在最后一条之后、
  5a 第 30 条 `queue_overflow_final_dropped` 且已接纳 29 条全结案、5b 尾包成功、
  B1a（close 未交尾包时 feeder 不退）、B1b（在途回调未归零不退）、
  B2（转交瞬间 pending 只算一次）、B3（28→27→28，锁可获取，尾包 published 先于 stopped）。
- 旧测试适配：`test_engine_dedupe.py` / `test_mt_context.py` 在 helper 里「入队后手动
  `_feeder_step()`」；`test_mt_injection/timing` 直接塞 `_mtq`，MT 退出条件容忍
  `_feeder_t is None` 的测试退化路径；`tools/eval_context_ab.py` 补单步转交与两级 drain。
- `tools/p4_07_probe.py` 改造：`Probe(feeder=…)` 可暂停转交；新增 `overflow` / `tail` /
  `drafts_full` 三组，`states` 增加 `overflow`。九组实测：
  full **15/0/0**、overflow **29 published + 1 overflow**、tail 3/0/0、drafts_full
  **16/0/0**、stop 先 `draining(timeout)` 且 `queued=4 / inbox=0`、全部 `silent=0`。
- 验证：全量 **641 passed / 2 xfailed**；GUI 无头回归 **38 项 37/0/1**。
- 下一步：A 审 B 通过后启动正式四格采样（配对只走 `admit_round_file` 读最终
  `*_summary.json`，满队轮要求 `win_coverage_ok is True`）。

**落句临界区 + 音频段确认（11-09 夜，A 的第九轮反例）**：
- **占位超车**：同段确认检查、`_rows.commit()`、`apply_source`、确认登记原本是四步。
  在"检查通过、尚未拼行"处暂停占位，真定稿可以插进来先受理并排队翻译；放行后占位
  拿到更大的 `rev`，真定稿的终译在 `try_accept_translation` 被判 `stale_source`，
  两个界面封口后都没有译文。四步收进 `Engine._publish_lock` 一个短临界区，
  `_emit` 与 `_enqueue_mt` 仍在锁外。
- **同文定稿不纠正预览**：第二段的 partial 把行预览改成「…仅当警报解除」，真定稿
  恢复为上一段已确认的正文时，`Line.apply_source` 同文返回 `None`——音频段没登记
  确认、纠正事件也没发，界面一直停在错误预览。新增 `Line.apply_source_ex`
  返回原因码；真定稿先按音频段 `_note_confirmed`；`same` 且来自新音频段时
  `RowAssembler.restore` 钉回权威正文、发纠正定稿、复用已有终译（不再入队）。
  `Line.src_seg` / `note_segment` 负责区分"同段重复下发"和"下一段同文"。
  按标点切行的中文路径在 `_diff_text` 剥成空增量时走 `repair=True`，同样纠正。
- 新增 3 条回归：`test_placeholder_paused_after_check_cannot_overtake_final`
  （0.5s 内真定稿线程不得结案）、`test_same_text_final_corrects_bad_preview_and_reuses_translation`、
  `test_same_text_final_in_phrase_mode_repairs_preview`。
- 验证：`pytest tests -q` → **768 passed / 2 xfailed**；离屏 `regress_all.py --quick`
  → **38 项 37 通过 / 0 失败 / 1 跳过**。仍未测：真实模型盲评、同轨迹体验、
  混元 `separate` 遵守率。

**第十轮：纠正取已确认正文、rev/vid 同序、占位不吞定稿（11-09 夜）**：
- **纠正取错正文**：中文空增量分支取的是 `line.source`，而它已被本段占位覆盖
  （「阀门保持开启，仅当警报解除」）。纠正后按占位正文发布并送翻，界面保留错条件。
  新增 `Line.confirmed_source`（只记非占位受理的正文），空增量纠正改用它。
- **rev/vid 反序**：`rev` 在 `_publish_lock` 内分配、`vid` 在锁外算；旧正文被调度
  拖后就能拿到更大的 `vid`（rev1/vid2 对 rev2/vid1），界面按 `vid` 拒新版原文、
  却收下新版译文。`vid` 移进同一临界区，按提交顺序分配。
- **同文占位吞定稿**：同文占位也被 `note_segment` 登记成"已对账"，随后同文真定稿
  被当成同段重复丢掉，界面停在灰字。同文占位改为不发事件、不登记；只有真定稿
  写 `note_segment`，已有终译复用。
- 新增 3 条双界面回归：`test_phrase_repair_uses_confirmed_body_not_placeholder`、
  `test_concurrent_final_rev_and_vid_follow_commit_order`、
  `test_same_text_placeholder_does_not_swallow_final`。
- 验证：全量 **771 passed / 2 xfailed**；离屏回归 **38 项 37/0/1**。
  仍未测：真实模型盲评、同轨迹体验、混元 `separate` 遵守率。

**第十一轮：空增量撤掉错误新行（11-09 夜）**：
- 第一段确认收口后，第二段的错误预览另起一行占位；真定稿只重复上一句时，新行
  没有 `confirmed_source`，旧实现只登记确认、不撤行，封口后两界面仍显示真定稿
  里没有的条件。
- `RowAssembler.retract(seg_id)`：只在**当前活跃行**、且调用方确认没有已确认正文时
  撤行——清 `_seg_row` 里指向它的段号，`_row` 回到 `_prev`（`_start_new` 时记下的
  上一行），下一段累积全文仍并回上一行，不会重抄已显示前缀。
- 新增事件 `retract`：引擎在 `_publish_lock` 外发；主面板与悬浮条删块、清版本/绘制
  台账、`_retired_through` 标退休，迟到事件不再把行画回来。该段仍登记
  `_seg_confirmed`；`_timings` 一并丢掉（没有可见字幕，不算延迟）。
- 新增 2 条双界面回归：`test_empty_increment_retracts_phantom_row_on_both_views`、
  `test_empty_increment_retracts_preview_only_row`（只有 partial 预览、无占位正文）。
- 验证：全量 **773 passed / 2 xfailed**；离屏回归 **38 项 37/0/1**。
  仍未测：真实模型盲评、同轨迹体验、混元 `separate` 遵守率。

**第十二轮：历史撤行、切分前缀回退、基准识别 retract（11-09 夜）**：
- `RowAssembler.retract` 改为按**音频段**找行，三条件同时满足才整行撤：本段真定稿
  无新增正文、该行无 `confirmed_source`、`only_segment`（段映射只有本段）。当前行
  回退 `_row` + `_cut`；历史行只清理链上指向它的回退引用，当前活跃行与 `_cut` 不动。
  段映射清空后，同一确认重复到达不再发 `retract`。
- `Row.prev` / `prev_cut`：`_start_new` 在清 `_cut` **之前**保存上一行和当时的前缀；
  撤当前行时同一次状态更新恢复两者，下一段累积全文只显示增量。
- 基准：`Collector` 收 `retract`（行号/段/时刻/原因）并落 `event(ev="retract")`；
  新增 `bench.l3_eligible`（有过 final 且未撤行），现场 `summarize` 与离线
  `rescore` 共用；撤行单列 `rows_retracted` / `retract{n,events,drawn,by_reason}`；
  `display` 不扣撤行，画过就按绘制证据计入。`rescore` 现在能用 final + `seg_clock`
  离线重算 L3（不需要文本），输出 `summary["L3"]` 覆盖账。
- 新增 7 条回归：`test_retract_historical_phantom_keeps_active_row`、
  `test_retract_keeps_row_with_other_segment_content`、
  `test_retract_restores_cut_prefix_for_next_accumulated_text`、
  `test_retract_excluded_from_l3_and_counted_separately`、
  `test_open_placeholder_stays_in_denominator_as_missing`、
  `test_offline_rescore_matches_live_retract_predicate`。
- 验证：全量 **780 passed / 2 xfailed**；离屏回归 **38 项 37/0/1**。
  仍未测：真实模型盲评、同轨迹体验、混元 `separate` 遵守率。

**第十三轮：迟到短包按段前缀、离线读 paint、撤行显示统计（11-09 夜）**：
- **按段前缀判空增量**：`_seg_prefix[(run, 音频段)]` 在 `_begin`/首次占位时保存
  "该段开口前已交付的全文"，同段每次真定稿推进；`_publish_final_phrases` 用它
  判增量。第三段已定稿后，第二段回一个只有累计前缀的短包仍判空增量 → 撤行，
  不再重开行、不再翻一遍。全局 `_delivered` 只由当前段推进；`_finalize` 的
  `_pending_strip` 只在真交付时推进；撤过的行号记入 `_retired_rows`，同段后来
  真有新尾句时换新号（否则界面按退休丢掉）。
- **离线读同一份证据**：`rescore.collect` 从 JSONL 读 `retract` 与 `paint`；
  绘制按 `(which, v)` 只留最早一次，再走 `bench.displayed_rewrite_counts`；
  已画过的撤行不扣显示统计，`display_missing` 两端同名；`summary["retract"]`
  与现场同形（`n/events/drawn/by_reason`）。L3 仍由 `bench.l3_eligible` 两端共用。
- 新增 3 条回归：`test_late_final_after_next_segment_confirmed_still_retracts`、
  `test_late_final_with_new_tail_is_delivered_once`、
  `test_offline_retract_and_display_match_live_from_same_artifacts`。
- 验证：全量 **783 passed / 2 xfailed**；离屏回归 **38 项 37/0/1**。
  仍未测：真实模型盲评、同轨迹体验、混元 `separate` 遵守率。

**第十四轮：按段号取前缀链、全局前缀按已交付段推进（11-09 夜）**：
- **前一段迟到确认**：段 2 开口时全局水位为空，段 1 之后才确认。上一版在 `_begin`
  拍死前缀，段 2 回累计全文时首句重发。改为动态前缀链：本段交付过用本段累计正文，
  否则取同一连接里段号更小、最近一个已交付段的累计正文；`_delivered_seg` 记录
  全局前缀对应的段号，段 1 的迟到定稿照常推进。
- **空闲旧段尾句**：上一版 `_seg is None or _seg.id == seg.id` 让空闲时的旧段也能
  写全局。改为按 `seg.id >= _delivered_seg` 推进；旧段只更新自己的累计前缀。
  `_delivered`/`_seg_prefix` 存**累计正文**（增量型引擎把新尾句接在前缀后），
  段 4 的累计全文只剥出新尾句。
**第十五轮：无前序取空前缀、前缀按识别连接隔离（11-09 夜）**：
- **首段迟到**：`_seg_prefix_for` 找不到本段或更小段号时退回 `_delivered`，而那是后段
  已交付的正文——段 1 的迟到三句只发出最后一句。无合格前序时改为返回**空前缀**；
  只接受本段或同一连接内更小段号的已交付结果。
- **降级串账**：前缀键是 `(run, seg_id)`，降级同场 `run` 不变，阿里的账被本机首段
  继续使用，合法复说的首句被剥掉。新增 `_link_no`：`start` 与降级安装各 +1；
  键改 `(link, seg_id)`；`_bind_asr_final` 把连接号封进回调，逐层带到发布路径。
  旧连接迟到回调只写旧连接的账，新连接只读自己的账。
- 新增 3 条回归：`test_late_first_final_does_not_borrow_later_prefix`、
  `test_fallback_prefix_is_scoped_to_recognition_link[False/True]`（真实
  `AliyunNlsAsr` + `bind_final_sink` + `_fallback_asr`）。
- `test_p4_07_final_queue.py` 三处替换 `_on_asr_final` 的替身签名补 `**_kw`
  （队列时序断言未改）。
**第十六轮：降级后的拼行边界与译文来源（11-10 凌晨）**：
- **新连接首段同文并回旧行**：前缀已按连接隔离，但 `RowAssembler` 的"内容相同
  就并回"不分连接，新连接首句沿用旧行/旧 rev，只为第二句提交翻译。给 `Row` 加
  `link`，`commit`/`preview` 带连接号进 `_ensure`；`row.link != link` 时另起一行。
  降级安装 `set_link()` 并清 `_cut`（旧已交付全文不能从新音频剥字）。
- **旧一体识别译文被外部 MT 再译**：普通回调绑定时没带原识别器，
  `_publish_final_one` 按当前本机引擎判"无自带译文"→ 先 `by=asr` 再 `by=mt`；
  旧回调还推进了 `_delivered`。`plain_final`/`guarded_final` 绑定
  `source_asr=asr`；发布按**产出定稿的识别器**的能力决定是否入队；
  `_finalize_async/_sync` 传捕获实例。全局前缀仍只由当前连接推进。
- 新增 5 条回归：新连接首段独立成行（连接开/关 × 有无 partial 四组）、
  旧一体识别回调只发 `by=asr`。`slow_commit` 替身补 `**_kw`（断言未改）。
**第十七轮：旧回调不抢活跃行、译文按来源记账（11-10 晚）**：
- **旧回调抢活跃行**：`_ensure` 的连接边界只区分"不同"不区分先后；旧连接迟到定稿
  也走 `_start_new`，把 `_row` 与 `_cut` 改掉，新连接下一次定稿只剩条件从句。
  改为：旧连接（`link_id < row.link`）按音频段更新**自己的历史行**；没有历史行
  才 `_detach` 独立交付，不进回退链；`commit` 只在活跃行上改 `_cut`。
- **自带终译混账**：`by=asr` 也写 `mt_publish`，没有对应 `mt_submit` →
  `submitted=2/published=3/unknown=1`。改为只有 `by=mt` 写 `mt_publish`，
  `by=asr` 单独写 `asr_publish`；`Collector.asr_publishes` 与摘要
  `translation_sources` 分开记，事件/timing/体验采样不变。
- 新增 3 条回归：交错旧定稿（双界面、活跃行与 `_cut` 不变、MT 输入完整句）、
  真实收集器对账 2/2/0/0/0 ok、纯自带译文 `applicable=false/unknown=0`。
**第十八轮：共享历史行按段替换（11-10 深夜）**：
- **早段纠正被追加到行尾**：旧连接段 1 + 段 2 拼成一行，段 1 的迟到定稿
  「The valve remains open」被当续写追加，整行变成两句叠加，外部 MT 也收到重复内容。
- `Row.parts` 记录每段贡献的文本片段；拼行各分支维护（新建/同段/续写/并回）；
  `_update_historical` 只替换本段片段，`_rebuild_parts` 按原顺序拼回并重算
  `tail_from`。行号不变，正文变化时推进一次 `rev`，整行送翻；重复纠正不增提交。
- 新增 1 条回归：共享历史行纠正（双界面、段归属、`rev`、MT 输入、重复纠正）。
**第十九轮：累计承接保留段边界、restore 同步恢复 parts（11-11 上午）**：
- **累计全文覆盖前段边界**：`_cont` 分支把 `parts` 重置成 `[(seg_id, view)]`，
  段 1 的纠正找不到位置又追加到行尾。改为保留已有 `parts`，用
  `strip_head(old_full, view)` 取新增尾部登记给本段；整行重发也不重置边界。
- **restore 只改 body**：空增量纠正后 `parts` 仍留着错误预览，后来按段重组把
  撤回的条件带回界面/MT。`Row` 保存真定稿快照（`confirmed_full/parts/tail_from`），
  `commit(confirmed=True)` 留档，`restore` 一并恢复。
- 新增 2 条回归：累计后段保留段边界、restore 清掉撤回预览。
**第二十轮：同段累计改写句首、restore 后尾句接入（11-11 下午）**：
- **同段累计 final 改写句首**：同段分支只要有 `tail_from` 就只换游标之后那截，
  累计全文（stays→remains）被当尾句，旧句首 + 新整句同时出现。加 `covers_row`
  判据（不比整行短，或与已确认句首共享 ≥6 字前缀）→ 整行归本段、`parts` 与
  正文一致；否则仍按尾句替换。
- **restore 后同段补尾句**：`restore` 沿用快照 `tail_from`（0），当前段补
  「并通知值班员」时整行被覆盖。恢复 `parts` 后按当前段重算：快照里有本段片段
  用它，没有则取行尾，尾句从恢复正文末尾接入。
- 新增 2 条回归：累计 final 改写句首、restore 后补尾句（partial→final 事件顺序）。
- 验证：全量 **801 passed / 2 xfailed**；离屏回归 **38 项 37/0/1**。
  仍未测：真实模型盲评、同轨迹体验、混元 `separate` 遵守率。
