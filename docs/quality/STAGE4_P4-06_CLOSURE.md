# P4-06 收口：术语评测、请求布局、并发定稿（2026-11-09）

> 本轮只修**能复现的运行问题**，不产出质量结论。真实模型盲评、同到达轨迹下的
> 首译 / 终译 / 丢失 / 显示改写，仍未测（见 §4）。

`p4-eval-v1.2` / `p4-harness-v1.2`｜冻结集 120 句未改｜探针 12 → 14 条（4 组语境对照）

## 1. 术语评测在发请求前失败

| 项 | 反例 | 根因 | 改法 |
|---|---|---|---|
| 术语 | `FIN-E-001` 开术语即 `TranslationError`，实际 0 条请求，日志却记 2 项 `terms_sent` | 冻结集标注是 `{source,target,accept,mandatory}`，请求层只认 `TermHint` / 二元组，`_as_hint` 当场抛错；而 `terms_sent` 在调用前就写好了 | 标注在**发请求之前**归一成 `TermHint`（`TermHint.coerce`，保留 `mandatory` 与 `accept` 命中面）；归一失败记 `request_sent=false`、`terms_sent=[]`、`status=error` |
| 配对 | 按 `input_sha1` 配对，**5 条输入确实变化的探针全部漏掉** | 用"输入相同"当配对条件，恰好排除了开关对照要测的那些 | 配对键改为**冻结样本 ID**（`item_id`）；指纹退回核验：`source_sha1` 必须相同，`input_sha1` 变没变必须与实际发出的 context/terms 是否不同一致 |
| 题面 | 三组语境题开关两侧参考译文相同，直译即可命中 | ON/OFF 共用一条参考译文，测不出"是否用了上文" | 三组全部重写为**不给上文就还原不出来**的题面（零主语、`that figure`、`否则不得开启。`）+ 新增代号消歧一组；OFF 侧参考译文写**直译会得到的歧义版本** |

- 新用例：`test_glossary_switch_sends_terms`（`TermHint` + `request_sent`）、
  `test_broken_term_annotation_is_not_logged_as_sent`（0 请求 → `terms_sent=[]`）、
  `tests/test_eval_ab_pair.py`（3 条：按 ID 配对、指纹违例、参考译文相同判不通过）。
- 实跑：`--glossary on --limit 2` → `FIN-E-001/002` 均 `ok`、`terms=2`、`request_sent=true`；
  探针 ON/OFF 两轮 → **14 条配对、6 条输入变化、0 条未配上、核验 True、4 组题面通过**。
- 新增 `tools/eval_ab_pair.py`：读两轮 `run.jsonl`，输出 `ab_pairs.json`，核验失败返回码 1。

## 2. 腾讯混元未收到布局开关；默认档被改

| 项 | 反例 | 根因 | 改法 |
|---|---|---|---|
| 工厂 | 配置 `separate` 后 `tencent_mt` 仍发旧格式 | `build()` 自己拼 `MtConfig`，只搬了 key/端点/语向，新字段没搬 | `prompt_layout` 随主配置传给混元 |
| 默认档 | 零术语时 `legacy` 的 system 提示词也被改了 | `【数据边界】`写成了无条件 | 该声明**只随 `separate` 启用**；`legacy` 恢复旧文案（有术语时仍是旧版那句"只作翻译依据"） |

- 新用例：`test_build_passes_prompt_layout`、`test_build_keeps_legacy_layout_by_default`、
  `test_llm_legacy_layout_is_byte_identical_to_old`、`test_llm_legacy_zero_terms_has_no_new_declaration`。
- `legacy` 的 user 消息仍是"单条 + `【上文】/【术语】/【待译原文】`三段标记"，
  与旧版逐字节一致；`separate` 才是 JSON（`history`/`terms`/`text` 三个字段）。

## 3. 并发定稿把条件从句抹掉

| 反例 | 根因 | 改法 |
|---|---|---|
| 暂停 `rev1` 回调 → 等 `rev2`（带"仅当警报解除"）入队 → 放行 `rev1`；旧正文被标成 `rev2`，随后覆盖新译文 | `apply_source()` 之后再读 `line.rev` 去入队，读到的可能是**别人**刚提交的版本号 | `apply_source` 返回**本次分配到的 rev**（在行锁内），定稿事件与入队都用这个值 |
| 原文在旧译文通过版本检查之后更新，旧译文仍上屏 | 核对（读 `line.rev`）与受理（写译文）是两步，中间原文可再长一版 | 新增 `Line.try_accept_translation(..., source_text=)`：**核对与写入在同一把行锁**；`_publish_translation_ex` 返回理由码（`stale_source`/`same_text`/`older_rev`…），账本按理由记 `mt_drop_stale` / `mt_dup`，不再靠文本相等去猜 |

- 新用例（`tests/test_p4_06_context_queue.py`）：
  - `test_delayed_final_keeps_the_rev_it_was_submitted_with`：入队 rev = `[1, 2]`（旧实现是 `[2, 2]`），
    排空后屏上是 `T:仅当警报解除，阀门保持开启。`；
  - `test_version_check_and_accept_share_one_line_lock`：主线程占住行锁 → 译文线程卡在受理入口
    → 原文续写 → 放行后返回 `stale_source`（核对不在锁内时这里会通过并覆盖）；
  - `test_full_queue_late_old_translation_is_dropped_not_displayed`：满队替换 + 迟到旧译文被拒。
- 旧路径 `apply_translation()` 保留布尔签名（内部转调新接口），行为不变。

## 4. 仍未测（不填数）

| 项 | 状态 |
|---|---|
| 真实模型的开/关盲评（数值归属、否定范围、条件、指代、术语命中、流畅度） | 未测；本轮只保证"题面能区分、配对不漏" |
| 同到达轨迹下的首译 / 终译 / 丢失 / 显示改写 | 未测；复跑项见 `STAGE4_P4-04V2_SAME_LOAD.md` §4 |
| 混元 `separate` 布局的实际遵守率 / 延迟 | 未测；本轮只保证开关传到位、请求形态正确 |
| 并发场景在真实 provider 下的到达顺序 | 未测；本轮为单测级注入（受控挂起与行锁占用） |

## 5. 回退

- 术语：`glossary_enabled=false`（默认）即不传 terms；标注归一失败只影响该条，不中断整轮。
- 布局：`mt.prompt_layout="legacy"`（默认）与旧版逐字节一致。
- 并发：`apply_source` 的返回值变更对旧调用方向后兼容（`None` 仍为假值）；
  `apply_translation` 签名未变。

---

# 第二轮收口（2026-11-09 下午）

A 复核出三条**判据本身**的漏洞；这一轮只收紧判据与记账，不改产品行为。

## 6. A/B 核验放行无效对照

| 反例 | 根因 | 改法 |
|---|---|---|
| 不同模型的 ON/OFF 两轮 `--expect context` 也返回成功 | 核验只看逐条指纹，没看两轮的运行条件 | 运行条件必须一致：`eval_version` / `harness_version` / `provider` / `model` / `layout`，**同一轮内部**与**两轮之间**都要相同；语向按逐条核（同一轮可混方向） |
| 同一 OFF 轮与自身比较也成功 | 没有"对照是否成立"的判据 | `run_id` 相同 → `self_compare`，直接判不通过；给了 `expect` 时还要求**至少一条真的翻了**目标开关 |
| 缺一个样本 `verified` 仍为真 | `unpaired` 只记录、不参与判定 | 样本必须**齐全且唯一**：`unpaired` / 重复 ID 任一非空即不通过 |

工具层复验：`--a p_on --b p_off --expect context` → 14 条配对 / 6 条变化 / 核验 True / 退出码 0；
`--a p_off --b p_off` → 核验 False（「两轮是同一次运行」「没有任何样本翻转目标开关」）/ 退出码 1。

## 7. 输入指纹与实际请求不一致

| 反例 | 根因 | 改法 |
|---|---|---|
| 混元只发一轮上文，日志记两轮 | `context_sent` 记的是数据集给了什么，不是请求里有什么 | `LlmTranslator.prepare_request` 一次算清：先按 `context_turns` 截断，`context_sent` 记**真正用到**的那几条 |
| 只改评分别名 `accept`，请求体不变，工具仍判"术语输入变了" | 指纹按日志字段算，`accept` 混在里面 | 指纹按**请求体**算（`_payload_sha1`）；`terms_sent` 只记进 prompt 的 `wire_dict`（source/target/mandatory/matched），`accept` 独立存 `terms_ref` |
| 评测日志与真实请求可能分叉 | 评测器自己拼一份"发送明细" | `translate` 与 `prepare_request` **同一条组装路径**，评测器记的就是发出去的 |

用例：`test_accept_only_change_is_not_a_term_input_change`（两轮 `input_sha1` 相同、`terms_sent` 相同、`terms_ref` 不同，`expect=terms` 判不通过）、
`test_context_sent_reflects_what_was_actually_requested`（`context_turns=1` + 两轮上文 → `context_sent` 只有一条）。

## 8. 迟到旧稿挤掉新版

| 反例 | 根因 | 改法 |
|---|---|---|
| 长 `rev1` 纠正为短 `rev2` 后，放行旧回调，`rev1` 替换排队中的 `rev2`；随后 `rev1` 被发布核对拦下，排空后**该行没有译文** | `_is_obsolete` 的 `extends()` 前缀判据在**低版本**上也会成立（短稿是长稿的前缀） | **低版本绝不替换高版本**：`old[4] > new_rev` 直接否决；版本号更新、或同版本续写才可替换 |
| 迟到旧任务仍排队、白跑一次调用 | 没有"旧任务单独结案"这条路径 | 同行已有更新版本在排队时，迟到旧任务直接记 `mt_drop_stale` 终态，不入队、不占容量 |

用例：`test_shorter_newer_version_survives_late_longer_old`（`extends(rev2, rev1)` 成立的反例）：
入队只留 rev2、`mt_drop_stale(rev1)`、排空后 `T:阀门保持开启。` 且 `mt_publish(rev2)`。
`test_delayed_final_keeps_the_rev_it_was_submitted_with` 同步更新：迟到旧任务不再进队，改为单独结案。

## 9. 仍未测（不填数）

真实模型盲评、同到达轨迹的首译/终译/丢失/显示改写、混元 `separate` 的实际遵守率——
与 §4 相同，仍未测。

---

# 第三轮收口（2026-11-09 傍晚）

A 复核出的三条都属于"判据只看标签、不看事实"。本轮只把核验推进到**实际请求**与
**实际事件**。

## 10. 双向评测发错语向

| 反例 | 根因 | 改法 |
|---|---|---|
| 14 条探针混两向，两轮各有 9 条标 `zh>en`，请求里却要求输出中文；A/B 只比样本标签，照样通过 | 一个翻译器的目标语是配置里定死的；`pair_by_id` 只核 `dir` 标签 | ① `RunConfig.translator_for` 按**样本语向**选翻译器（`eval_mt.py --provider` 会为两个方向各建一个）；② `prepare_request` 回传 `target_lang`，行里记 `target_lang`/`dir_ok`；③ 配对按**实际请求语向**逐条核（`target_lang` 相等且等于样本目标语） |

用例：`test_per_sample_translator_keeps_request_direction`（拦截：每个语向的翻译器只收到
自己方向的样本，请求 `target_lang` 全部一致）、`test_single_translator_on_mixed_direction_is_flagged`
（A 的反例：单翻译器跑混向集 → 一批 `dir_ok=False`，配对不通过）。

## 11. 目标开关没翻转也能通过

| 反例 | 根因 | 改法 |
|---|---|---|
| 两轮都 `context=on`，只把上文保留轮数 1→2，`--expect context` 仍通过 | 只比"请求内容变没变"，没比"开关翻没翻"；`context_turns` 也不在运行条件里 | ① **目标开关必须真的翻转**（True↔False），其余开关一个都不许动；② `context_turns` 进 `RUN_KEYS`（改它就是改输入）；③ 没点名目标开关时，最多只许翻一个并写明翻的是谁 |

用例：`test_same_switch_state_is_not_a_valid_contrast`（两轮同为 on + 轮数 1→2 →
`switch_problems` 有「目标开关没翻转」+ `run_mismatch` 有 `context_turns`）。

## 12. 迟到旧译抵达面板

| 反例 | 根因 | 改法 |
|---|---|---|
| 暂停"已受理但未发出"的 `rev1` 译文，先送达带条件的 `rev2` 原文，再放行旧译 → 面板同一行出现「新原文 + 旧译文」 | ① 事件里的版本/序号是受理之后现读的（`_emit` 挂起时读到别人的版本）；② 面板受理译文时不看它对应的原文版本 | ① `Line.try_accept_translation` 在行锁内返回 `(ok, reason, rev, seq)`，事件带**受理那一刻**的 `rev`/`src_rev`/`seq`；② 面板无条件跟踪原文版本，`src_rev` 早于当前原文版本、或 `seq` 不大于已受理序号的译文一律丢弃 |

用例：`test_ui_stale_translation.py`（3 条：迟到旧译被拦、同版本乱序被拦、发出前交错
的引擎→面板回归）、`test_event_meta_keeps_acceptance_time_rev_and_seq`（受理与发出之间
插进原文更新，事件仍带受理时的 rev/seq）。

## 13. 仍未测（不填数）

真实模型盲评、同到达轨迹的首译/终译/丢失/显示改写、混元 `separate` 的实际遵守率——
与 §4 相同，仍未测。

---

# 第四轮收口（2026-11-09 夜）

A 拦截真实请求后复核出三条：验收工具自己把合格对照判失败、超时档位没进条件、
第二个界面没跟上版本判据。

## 14. 正常的术语 A/B 过不了验收工具

| 反例 | 根因 | 改法 |
|---|---|---|
| 120 条固定集、两轮只翻 `--glossary`，116 条输入变化，`--expect terms` 却返回 1 | 用户口径叫 `terms`，产物里的开关键叫 `glossary`，不映射就永远"目标开关没翻转" | `EXPECT_TO_SWITCH`：`terms`/`glossary` → `glossary`；比"变没变"时再映射回 `terms_sent` 字段 |
| 省略 `--expect` 后配对通过，命令仍返回 1 | 固定集没有语境探针，`contrast_report` 判 `ok=False` | 无语境探针 → `applicable=False, ok=True`，退出码不再被"没得查"拖累 |

用例：`test_full_set_glossary_ab_passes_with_expect_terms`（完整 120 条跑两轮 +
子进程跑 `eval_ab_pair.py --expect terms`，断言 116 条变化、`verified=True`、退出码 0、
输出含「不适用」）。

## 15. 不同超时档位被当成同条件

| 反例 | 根因 | 改法 |
|---|---|---|
| 两轮实际读取超时 1s / 12s，日志都记 12s，A/B 通过 | 只记了 harness 自己的上限，没记请求的实际 HTTP 超时 | `prepare_request` 回传 `http_timeout_ms`，行里与 `timeout_ms`（harness 上限）分开记；`http_timeout_ms` 进 `RUN_KEYS` |
| 注入的 `ReadTimeout` 被归为普通 error | 只看最外层异常；`httpx.ReadTimeout` 不继承 `TimeoutError`，又被包进 `TranslationError` | `is_timeout()` 沿 `__cause__`/`__context__` 走异常链，八层内任一层带 Timeout 即算超时 |

用例：`test_timeout_chain_and_timeout_band_are_recorded`（被包一层的 `ReadTimeout` 记成
`timeout`；1s vs 12s 两轮 `run_mismatch` 报 `http_timeout_ms`）。

## 16. 两个字幕界面仍有版本错配

| 反例 | 根因 | 改法 |
|---|---|---|
| 主面板拦住了迟到旧译，悬浮字幕条仍把它配给带条件的新原文 | 判据只写在主面板里 | 抽出 `ui/event_order.RowOrderGuard`，**两个界面共用同一份判据** |
| 旧原文最后抵达：原文被回退，新版译文配给旧原文 | 两个界面的原文分支都不看版本就覆盖 | 原文分支先 `stale_source`（`rev`/`vid` 任一更旧即丢）再写；`note_source` 发现原文升版时**清掉旧版译文**——否则"旧译挂新原文"在另一种到达顺序下照样错配 |

用例：`tests/test_ui_stale_translation.py` 扩到 6 条，覆盖两个界面 × 两种到达顺序
（旧译文迟到、旧原文迟到），外加"译文先上屏、原文升版后旧译被清"。

## 17. 仍未测（不填数）

真实模型盲评、同到达轨迹的首译/终译/丢失/显示改写、混元 `separate` 的实际遵守率。

---

# 第五轮收口（2026-11-09 下午）

离屏复验还有两处「同文/首版」边界，都是升版清屏与去重规则没对齐。

## 18. 新版返回同文时终译消失

| 反例 | 根因 | 改法 |
|---|---|---|
| 原文只改标点，两版都译成「阀门保持开启。」；`rev2` 到达时两个界面清掉旧译，随后 `rev2` 的译文被记 `mt_dup`，排空后两个界面都没有译文，`mt_rev` 停在 `rev1` | `same_text` 去重不分版本：新版返回同文也被当成重复挡掉，界面拿不回译文 | **同文去重只限同一原文版本**（`rev <= mt_rev`）；新版返回同文 → 更新 `mt_rev`、发事件通知两个界面、按新版结案（`mt_publish`） |

用例：`test_newer_version_with_same_text_publishes_again`（账本 `published=2 / duplicates=0`）、
`test_same_version_same_text_is_duplicate_terminal`（同版本同文仍算真重复），
以及引擎→双界面的 `test_newer_version_same_text_restores_translation_on_both_views`。

## 19. 首条定稿保留旧草稿

| 反例 | 根因 | 改法 |
|---|---|---|
| 首条 partial 没有 `rev`，草稿属于 `rev0`；带「仅当警报解除」的首条 `rev1` 定稿到达时，两个界面都保留无条件旧草稿，直到终译到达 | `note_source` 只在"已经记过原文版本"时才比译文版本；首条 final 时 `src_rev` 台账是空的 | **首条 final 也要比**：`dst_src_rev < rev` 即清；译文没记版本（来自不带 rev 的 partial）时，任何 `rev ≥ 1` 的定稿都算升版，同样清 |

用例：`test_first_final_clears_rev0_draft_on_both_views`（引擎→双界面：草稿上屏 → 首条
定稿清屏 → 终译到达后正常显示）。

## 20. 仍未测（不填数）

真实模型盲评、同到达轨迹的首译/终译/丢失/显示改写、混元 `separate` 的实际遵守率。

---

# 第六轮收口（2026-11-09 傍晚）

引擎→双界面的离屏复验又暴露两处「占位/自带草稿」边角。

## 21. 占位与真定稿同文时终译丢失

| 反例 | 根因 | 改法 |
|---|---|---|
| 占位事件先清掉草稿，随后同文真定稿被原文去重挡住：没有 `mt_submit`，封口后两个界面都没有译文 | `apply_source` 见同文一律拒绝，连**占位转真定稿**（原文状态确认）也挡掉；占位本身不入队翻译，这行就再没人翻 | 同文只在「占位 → 真定稿」时受理：不改文本、不 bump 版本号，但返回 `rev` 让调用方**触发一次终译**；其余同文仍拒绝 |

用例：`test_placeholder_then_same_text_final_still_gets_translation`（草稿 → 占位 → 同文
真定稿 → 封口）：断言真定稿被受理、账本有且只有 1 条 `mt_submit`、封口后两个界面都有
`T:阀门保持开启。`。

## 22. ASR 自带草稿挂在新版原文下

| 反例 | 根因 | 改法 |
|---|---|---|
| ASR 自带草稿事件**同时缺 `rev` 和 `seq`**，带条件的首条定稿到达后两个界面仍保留无条件旧草稿 | 清理判据用 `dst_seq` 推断"有没有译文"，缺 `seq` 的草稿就被漏掉 | 判据改成**界面实际持有**（`dst_present`）：`note_translation` 无条件登记；`note_source` 只要手里有译文且版本更旧（或没记版本）就清 |

用例：`test_asr_draft_without_rev_seq_cleared_by_first_final`（meta 只有 `src`/`by` 的真实
ASR 草稿事件）：首条 `rev1` 定稿到达时两个界面**立刻**清掉旧草稿，不等终译。

## 23. 仍未测（不填数）

真实模型盲评、同到达轨迹的首译/终译/丢失/显示改写、混元 `separate` 的实际遵守率。

---

# 第七轮收口（2026-11-09 夜）

同一音频段的占位与真定稿逆序时仍会出错：迟到占位能覆盖已确认正文。

## 24. 迟到占位覆盖真定稿

| 反例 | 根因 | 改法 |
|---|---|---|
| 暂停占位提交，先送达带「仅当警报解除」的真定稿；放行后旧占位拿到**更高的 `rev`**，覆盖带条件正文，真定稿的译文被判过期，封口后两个界面都没有译文 | `apply_source` 对占位/定稿一视同仁：文本不同就 bump 版本、覆盖状态 | **真定稿优先**：行一旦确认（收过非占位原文），迟到占位一律拒绝受理——不改原文、不让译文过期 |
| 即使占位与真定稿同文，仅让占位事件晚送达，也会把两个界面切回占位状态 | 同文时 rev 不变，光比版本拦不住；界面不认"是否已确认" | `RowOrderGuard.src_confirmed`：收到**真定稿**（非占位且带 `rev`）即确认；已确认的行再收到占位事件一律拦（`stale_source`）。partial 不算确认，否则正常的占位也会被拦 |

两条并发回归（均断言封口后**确认原文 + 终译保留**在两个界面上）：
- `test_late_placeholder_submission_cannot_overwrite_confirmed`（**提交前挂起**）：
  迟到占位的 `apply_source` 返回 `None`，`_src_raw` 仍是带条件正文、`_dst_raw` 仍是终译；
- `test_late_placeholder_event_cannot_switch_back_to_placeholder`（**送达前挂起**）：
  占位事件已发出但晚送达，两个界面都不得切回占位态，终译保留。

## 25. 仍未测（不填数）

真实模型盲评、同到达轨迹的首译/终译/丢失/显示改写、混元 `separate` 的实际遵守率。

---

# 第八轮收口（2026-11-09 夜 · 二）

上一轮"真定稿优先"按**行**记确认，把两段拼一行时**下一段**的正常占位也拦掉了；
迟到判定又发生在 `_rows.commit()` 之后。两处一起改。

## 26. 下一段的正常占位被拦

| 反例 | 根因 | 改法 |
|---|---|---|
| 两段拼在同一行：第一段的确认状态让第二段的占位被拒，新原文继续配着旧终译 | 确认状态挂在**行**（`ev.seg_id`）上，而一行可由多个音频段拼成 | 确认状态按**音频段**记录：界面用 `meta.seg` 当键（`RowOrderGuard.order_key`），引擎按 `seg.id`/`seg_id` 记 `_seg_confirmed`。下一段的段号不同，占位照常显示 |
| 连带：`Line.apply_source` 的"行已确认就拒占位"也误伤下一段 | 同上 | 这条行级规则**删除**；迟到占位改由引擎按音频段在拼行之前拦 |

## 27. 旧占位被拒前已改写拼行状态

| 反例 | 根因 | 改法 |
|---|---|---|
| `_rows.commit()` 先执行、迟到判定随后才生效：旧占位把行的累积文本改短，下一段续写时已确认的「仅当警报解除」会丢 | 拦截点在 `apply_source`（commit 之后） | 同段迟到占位的判定**提到 `_rows.commit()` 之前**：不进拼行、不发事件、不动行状态 |

两条回归都走**正常拼行路径**（`_rows.commit`，非 `independent`）：
- `test_next_segment_placeholder_shows_after_row_confirmed`：段 101 确认后，段 102 的
  正常占位显示为占位态（新原文），随后段 102 的真定稿照常确认并出译文；
- `test_rejected_placeholder_keeps_row_assembly_for_next_segment`：段 101 的迟到占位被拒后，
  段 102 续写仍拼在同一行，**已确认条件「仅当警报解除」保留**，封口后两个界面一致。

## 28. 仍未测（不填数）

真实模型盲评、同到达轨迹的首译/终译/丢失/显示改写、混元 `separate` 的实际遵守率。

---

# 第九轮收口（2026-11-09 夜 · 三）

离屏复验还剩两处阻断：占位在"检查通过"与"拼行"之间被真定稿超车；真定稿与上一段
同文时错误预览纠正不了。两处的共同点是**确认与受理不在同一个临界区**。

## 29. 占位通过检查后仍能抢在真定稿之后写入

| 反例 | 根因 | 改法 |
|---|---|---|
| 在检查结束、拼行开始前暂停占位，先提交带条件的真定稿；放行后旧占位仍拿到 `rev2`，`rev1` 终译在发布核对时被判过期（原文已变回无条件版），两个界面封口后都没有译文 | 同段确认检查、`_rows.commit()`、`apply_source`、确认登记是四步，任意两步之间都能插进另一条落句 | 四步放进同一个短临界区（`Engine._publish_lock`）；`_emit` 与 `_enqueue_mt` 留在锁外，不占锁做 IO |

回归 `test_placeholder_paused_after_check_cannot_overtake_final`：占位在
`_rows.commit` 里挂起，真定稿线程 0.5 秒内不得结案；放行后终稿是带条件正文、
终译保留，两个界面封口后都有译文。

## 30. 真定稿与上一段同文时错误预览不纠正

| 反例 | 根因 | 改法 |
|---|---|---|
| 第二段预览多出「仅当警报解除」，真定稿恢复为上一段已确认的正文；行级同文去重提前返回，第二段既未登记确认，两个界面也一直显示错误预览 | `apply_source` 同文返回 `None`，被当成"什么都没发生"：`_seg_confirmed` 没登记、纠正事件也没发 | `Line.apply_source_ex` 返回原因码（`ok`/`empty`/`same`/`confirmed`）；真定稿**先按音频段登记确认**；`same` 且来自新的音频段时，把拼行钉回权威正文并发一条纠正定稿。`Line.src_seg` 区分"同段重复下发"（不重发）与"下一段同文"（要纠正）；按标点切行的空增量路径同样走 `repair` |

回归：
- `test_same_text_final_corrects_bad_preview_and_reuses_translation`：双界面原文纠正为
  「阀门保持开启。」、终译复用（`mt_submit` 不增加）、`102` 登记确认、迟到占位被拦；
- `test_same_text_final_in_phrase_mode_repairs_preview`：`_diff_text` 剥成空增量的
  中文按标点切行路径，同样纠正预览并复用终译。

## 31. 仍未测（不填数）

真实模型盲评、同到达轨迹的首译/终译/丢失/显示改写、混元 `separate` 的实际遵守率。

---

# 第十轮收口（2026-11-09 夜 · 四）

第九轮把"同文真定稿"按新音频段当作要纠正，但三处边界没分清：纠正取错了正文、
`vid` 仍在锁外算、同文占位也被当成"已对账"。

## 32. 中文纠正路径把错误占位转成真定稿

| 反例 | 根因 | 改法 |
|---|---|---|
| 段 102 先占位为「阀门保持开启，仅当警报解除」，真定稿只回「阀门保持开启」；`_diff_text` 剥成空增量后，纠正分支从 `line.source` 取回**占位正文**，按真定稿发布并送翻，两个界面都保留错误条件 | `line.source` 已被占位覆盖，不是已确认正文 | `Line.confirmed_source` 只记**非占位**受理的正文；空增量纠正改用它，不用 `line.source` |

回归 `test_phrase_repair_uses_confirmed_body_not_placeholder`：占位把界面切成灰字后，
真定稿把原文纠回「阀门保持开启」、条件消失、译文为 `T:阀门保持开启`（双界面）。

## 33. 并发时 `rev` 与 `vid` 反序

| 反例 | 根因 | 改法 |
|---|---|---|
| 旧正文拿到 `rev1/vid2`、新正文拿到 `rev2/vid1`：界面按 `vid` 拒掉新版原文，却收下新版译文（`src_rev` 更新），最终配错 | `rev` 在 `_publish_lock` 里分配，`vid` 在锁外算；旧正文被调度拖后就能拿到更大的 `vid` | `vid` 移进同一临界区，**按同一提交顺序**分配；事件仍带锁内取到的值，`_emit` 留在锁外 |

回归 `test_concurrent_final_rev_and_vid_follow_commit_order`：在旧正文的 `vid` 分配处挂起，
新正文线程 0.5 秒内不得结案；放行后两条 final 的 `rev`/`vid` 同序（1/1、2/2），
双界面最终是带条件的新正文 + 新译文。

## 34. 下一段同文占位吞掉真定稿事件

| 反例 | 根因 | 改法 |
|---|---|---|
| 段 142 的占位与已确认正文同文：占位先发了一条灰字事件并把 `src_seg` 记成 142，随后真定稿被当成"同段重复"静默丢掉；引擎里已确认，两个界面停在占位态 | "占位登记"与"真定稿去重"共用 `Line.src_seg`/`note_segment` | 同文占位直接返回：**不发事件、不登记**；只有真定稿才写 `note_segment`。下一段同文真定稿照常送达确认，已有终译复用（不入队） |

回归 `test_same_text_placeholder_does_not_swallow_final`：同文占位 0 条事件、界面不转灰；
真定稿发出确认事件、`142` 进 `_seg_confirmed`、`mt_submit` 不增加（双界面）。

## 35. 仍未测（不填数）

真实模型盲评、同到达轨迹的首译/终译/丢失/显示改写、混元 `separate` 的实际遵守率。

---

# 第十一轮收口（2026-11-09 夜 · 五）

第十轮把空增量纠正收敛到"有已确认正文的行"；没有已确认正文的**新行**被留下，
封口后仍显示真定稿里没有的内容。

## 36. 空增量确认留下错误的新行

| 反例 | 根因 | 改法 |
|---|---|---|
| 第一段确认「阀门保持开启。」并收口；第二段预览多出「仅当警报解除」，另起一行占位；真定稿只重复第一句。新行没有 `confirmed_source`，纠正分支登记确认就返回，封口后两个界面仍显示「仅当警报解除」 | 新行只有本段的预览/占位，没有已确认正文可纠；旧实现只确认不撤行 | `RowAssembler.retract`：只在**当前活跃行**且无已确认正文时撤行——删 `_seg_row` 指向它的段号，`_row` 回到 `_prev`（上一行），下一段累积全文仍并回上一行；引擎锁外发新增的 `retract` 事件，两个界面删块并标退休。该段仍登记 `_seg_confirmed`，迟到占位不得把行画回来；延迟指标一并丢掉（这一段没有可见字幕） |

回归：
- `test_empty_increment_retracts_phantom_row_on_both_views`：第一行收口 → 错误占位
  另起一行 → 空增量真定稿 → 封口；两个界面都不再有该行（块、`_src_raw`/`_dst_raw`、
  `_flat` 全清），上一行的真定稿与终译原样保留；
- `test_empty_increment_retracts_preview_only_row`：连占位正文都没有、只有 partial
  预览的新行，同样撤掉；`_rows.current` 回到上一行。

## 37. 仍未测（不填数）

真实模型盲评、同到达轨迹的首译/终译/丢失/显示改写、混元 `separate` 的实际遵守率。

---

# 第十二轮收口（2026-11-09 夜 · 六）

撤行只认"当前活跃行"和"回退一行"，下一行已出现、硬收口改过 `_cut`、以及基准口径
三处都没覆盖。本轮把撤行做成**按音频段 + 三条件 + 回退前缀**，并让基准/离线识别。

## 38. 下一行已出现时仍能撤掉历史错行

| 反例 | 根因 | 改法 |
|---|---|---|
| 第三段「请立即撤离现场。」先出现，第二段才返回空增量真定稿；错行永远撤不掉，封口后两个界面都留着错误条件 | `retract` 只在 `row.id == self._row.id` 时动作 | 按**音频段** `row_of(seg_id)` 找行。三条件：本段真定稿无新增正文、该行无 `confirmed_source`、`only_segment`（段映射只有本段）。当前行：`_row` 回退 + `_cut` 恢复；历史行：只把链上指向它的回退引用接到它的上一行，**当前行与 `_cut` 不动**。清段映射，重复确认不再发 `retract`；事件锁外发 |

回归 `test_retract_historical_phantom_keeps_active_row`：R1 确认并出终译；R2 错误
占位；R3 只出预览、成为当前行；R2 空增量真定稿后**只撤 R2**，R1 原文/终译保留，
R3 继续接收真定稿与终译；封口后 R2 迟到占位不复活；同一确认重复到达只发一次
`retract`。对照两处：`test_retract_keeps_row_with_other_segment_content`（同一行还接
过另一段的预览）、`test_retract_keeps_row_with_confirmed_source`（行内已有已确认正文）。

## 39. 撤当前错行时恢复切分前缀

| 反例 | 根因 | 改法 |
|---|---|---|
| 长错误占位触发硬收口，`_cut` 被改成长占位正文；撤行后下一段累积全文从错误水位剥前缀，新行重抄已显示正文 | `_start_new` 清 `_cut` 前没保存，`retract` 只回退 `_row` | `Row.prev` / `prev_cut` 在**换行前**保存上一行与当时的 `_cut`（可能比上一行可见正文更长）；撤当前行时在同一次状态更新里同时恢复 `_row` 与 `_cut` |

回归 `test_retract_restores_cut_prefix_for_next_accumulated_text`：`_cut` 从长占位
正文恢复到「阀门保持开启。」；下一段输入累积全文「阀门保持开启。请立即撤离现场。」，
新行只显示「请立即撤离现场。」（双界面）。

## 40. 基准与离线复算识别 `retract`

| 项 | 改法 |
|---|---|
| 事件日志 | `Collector` 收 `retract`：行号、音频段、时刻、原因，并写 `event(ev="retract")` |
| 分母 | 新增 `bench.l3_eligible`：有过 final（含占位）且**未被撤行**才进 L3/L3p/L3_minus 分母。未定稿的占位仍留在分母里记缺测；撤行的值集合同步剔除，避免 `n > eligible` |
| 单列统计 | `summary["rows_retracted"]`、`summary["retract"]`（`n` / `events` / `drawn` / `by_reason`） |
| 显示变更 | 不从 `display` 扣除：撤行实际画过的版本按绘制证据计入（`retract_drawn` 单独计数） |
| 离线 | `rescore.collect` 收撤行；按 final + `seg_clock` 重算 L3（不需要文本），用同一个 `bench.l3_eligible` 输出 `summary["L3"]` |

回归（`tests/test_bench_retract.py`）：
- `test_retract_excluded_from_l3_and_counted_separately`：有效真定稿 + 已撤占位 →
  `eligible=1 / valid=1 / missing=0`，撤行 1，`drawn=1`，显示 append 仍计 1；
- `test_open_placeholder_stays_in_denominator_as_missing`：再加未撤占位 →
  `eligible=2 / valid=1 / missing=1`；
- `test_offline_rescore_matches_live_retract_predicate`：两种输入下现场与离线
  的 eligible/valid/missing/撤行数逐项一致。

## 41. 仍未测（不填数）

真实模型盲评、同到达轨迹的首译/终译/丢失/显示改写、混元 `separate` 的实际遵守率。

---

# 第十三轮收口（2026-11-09 夜 · 七）

第三段先定稿后，第二段的迟到短包仍用**全局水位**判增量，会把累计前缀当成新内容；
基准侧的离线复算也还没读现场的 `paint` 证据。

## 42. 第三段已定稿后，第二段的迟到真定稿仍要撤行

| 反例 | 根因 | 改法 |
|---|---|---|
| R1 定稿、R2 单独占位、R3 已定稿并出终译；此时 R2 才回一个只有累计前缀「阀门保持开启。」的短包。全局 `_delivered` 已是 R3 的正文，短包被判成新内容，重开 R2 并再翻一遍，首句出现两次 | 增量判定只看全局 `_delivered`；旧段的迟到回调用的是**别人**的水位 | 新增 `_seg_prefix[(run, 音频段)]`：段开始（`_begin`）/首次占位时保存"这一段开口前已交付的全文"，同段每次真定稿推进它。`_publish_final_phrases` 用**本段前缀**判空增量；空增量走 `repair`，不推进全局 `_delivered`。全局水位只由当前段推进；`_finalize` 的 `_pending_strip` 也只在真交付时推进 |

回归 `test_late_final_after_next_segment_confirmed_still_retracts`：
事件顺序 = R1 final/终译 → R2 占位 → R3 final/终译 → R2 迟到短包 → **一条 `retract`**；
两个界面只剩 R1、R3，首句只出现一次，R3 原文/终译保留，R2 新增 `mt_submit=0`；
同一确认重复送达不再发 `retract`。对照 `test_late_final_with_new_tail_is_delivered_once`：
R2 迟到短包带新尾句时照常交付一次并翻译。

## 43. 现场与离线用同一份证据复算撤行和显示变更

| 项 | 改法 |
|---|---|
| 离线读取 | `rescore.collect` 从现场 JSONL 读 `event(ev="retract")` 与 `paint`；撤行记行号/段/时刻/原因 |
| 绘制去重 | 两端都按 `(which, v)` 只留**最早**一次（现场 `_route` / 离线 `collect` 同一规则），再按 `v` 排序取 `op`，走 `bench.displayed_rewrite_counts` |
| 撤行保留显示统计 | 已画过的撤行不扣 `display`；`retract.drawn` 单列 |
| 缺测 | 没有 `paint` 记录的行 `display_missing=True`，两端同名；`rows_display_missing` 汇总 |
| L3 | `bench.l3_eligible` 两端共用，撤行剔除 |

回归 `test_offline_retract_and_display_match_live_from_same_artifacts`：1 条有效定稿 +
2 条已撤占位（一条画过一次 `append` 并注入同版本重绘、一条未画）+ 1 条未撤未定稿占位。
两端均为 `L3 eligible=2 / valid=1 / missing=1`、`retract n=2 / events=2 / drawn=1 /
by_reason={phantom_preview:2}`、`display.src.appends=1`；逐行 `display_missing` 一致。

## 44. 仍未测（不填数）

真实模型盲评、同到达轨迹的首译/终译/丢失/显示改写、混元 `separate` 的实际遵守率。

---

# 第十四轮收口（2026-11-09 夜 · 八）

上一版把"段开口时的全局水位"拍成本段前缀，解决不了两种真实顺序：前一段在本段开口
后才确认；空闲时旧段补尾句。两处都沿实际起段 / 落句入口复验。

## 45. 前一段在下一段开口后才确认，增量判错

| 反例 | 根因 | 改法 |
|---|---|---|
| 段 1 先占位，段 2 开口（此时全局水位为空），段 1 才确认「阀门保持开启。」；段 2 回累计全文时，首句又被发布/翻译一次 | `_begin` 把空前缀拍死；段 1 的迟到定稿又不推进全局水位（"只有当前段能推进"） | 前缀改为**按段号动态取链**：本段交付过用本段累计正文；否则取同一连接里段号更小、最近一个已交付段的累计正文；都没有才退回全局。`_delivered_seg` 记录全局前缀对应的段号，段 1 的迟到定稿（1 ≥ 0）照常推进，段 2 首次定稿就能用到它 |

回归 `test_next_segment_increment_uses_late_prior_final`（正常 `_begin` + `_on_asr_final`）：
段 2 的 final 只有「请立即撤离现场。」，`mt_submit` 只有 `(402, rev1)` 一条；双界面
首句各出现一次。

## 46. 空闲时旧段新尾句回退全局前缀

| 反例 | 根因 | 改法 |
|---|---|---|
| 段 3 已定稿，系统空闲；段 2 补回「请注意脚下。」，尾句正确交付，但 `_delivered` 被换成段 2 的正文；段 4 的累计全文因此重发首句和段 3 正文 | 上一版用 `_seg is None or _seg.id == seg.id` 判推进：空闲时 `_seg` 为空，旧段也能写全局 | 全局前缀记录 `_delivered_seg`，**按段号顺序**推进：只有 `seg.id >= _delivered_seg` 才更新；旧段只更新自己的累计前缀。`_delivered`/`_seg_prefix` 都存**累计正文**（增量型引擎把新尾句接在前缀后），覆盖空闲与累计两种回包 |

回归 `test_idle_old_tail_does_not_regress_global_prefix`：旧尾句交付/翻译各一次；
`_delivered` 与 `_delivered_seg` 保持段 3；段 4 的 final 只有「在集合点等候。」，
双界面首句与段 3 正文各出现一次。

# 第十五轮收口（2026-11-09 夜 · 九）

上一版的前缀链只在同一识别连接内按段号取，且没有前序段时退回全局水位。替身走实际
起段、落句和降级入口复验，两处仍丢正文。

## 48. 首段迟到借用后段前缀

| 反例 | 根因 | 改法 |
|---|---|---|
| 段 1 先占位；段 2 先确认并翻译「阀门保持开启。请立即撤离现场。」；段 1 的真定稿共三句（前两句与段 2 相同）。段 1 只发布/翻译了最后一句 | `_seg_prefix_for` 找不到本段或更小段号的已交付结果时退回 `_delivered`——那是段 2 的正文，首段真正的前两句被当"已交付"剥掉 | 无合格前序时返回**空前缀**：只接受本段已交付结果，或**同一连接内段号更小**的已交付结果。保留动态取前缀（前一段在本段开口后才确认仍能用上） |

回归 `test_late_first_final_does_not_borrow_later_prefix`（正常 `_begin` + `_on_asr_final`）：
`_seg_prefix_for(401) == ""`，段 1 的 final 依次为三句，三句都进翻译（`mt_submit`
`(401,1)/(403,1)/(404,1)/(405,1)`，第二句因段 2 已出终译而复用），段 2 的
`_delivered`/`_delivered_seg` 保持不动，双界面三句都有译文。

## 49. 降级后仍用旧识别器的前缀剥字

| 反例 | 根因 | 改法 |
|---|---|---|
| 阿里先确认「阀门保持开启。」；降级到本机后，本机首段返回「阀门保持开启。请立即撤离现场。」，首句被剥掉，只发/译第二句（受控剥离开、关两档均复现） | 前缀键是 `(run, seg_id)`：降级同属一场，`run` 不变；`_delivered` 清了，`_seg_prefix` 还留着阿里的账。旧连接的迟到回调还会用当前 `run` 写账，污染新连接 | 新增 `_link_no`（识别连接号）：`start` 与**降级安装**各 +1；前缀键改为 `(link, seg_id)`；`_bind_asr_final` 在绑定那一刻把连接号封进回调，`_on_asr_final`/`_publish_final`/`_publish_final_phrases` 逐层带下去。新连接只读自己的账，旧回调只写旧连接的账 |

回归 `test_fallback_prefix_is_scoped_to_recognition_link[False/True]`（真实
`AliyunNlsAsr` + `bind_final_sink` + `_fallback_asr`）：降级后 `_link_no` +1、
`_delivered == ""`、本机首段前缀为空、两句都进 final（第二句进翻译）；旧连接
迟到回调后 `_delivered` 不变、只写 `(old_link, 900)`；本机下一段前缀仍只含本机
已交付正文，累计全文只新增「在集合点等候。」。

## 50. 验证

| 项 | 结果 |
|---|---|
| `pytest tests -q` | **788 passed / 2 xfailed**（785 + 3 条本轮回归） |
| `test_ui_stale_translation.py` | 33 passed（含上一轮两条前缀链路） |
| 离屏 `regress_all.py --quick` | **38 项：37 通过 / 0 失败 / 1 跳过** |
| `git diff --check` | 干净 |

`tests/test_p4_07_final_queue.py` 三处替身签名加了 `**_kw`（它们替换
`_on_asr_final` 做队列时序验证，断言未改）——引擎内部多带一个 `link` 关键字。

# 第十六轮收口（2026-11-10 凌晨）

上一轮把前缀按识别连接隔离了，但拼行和译文路由仍按"当前识别器"判断。替身走
实际起段、同步落句和降级入口，两处仍出错。

## 52. 新连接首段说同一句，被并回旧连接的行

| 反例 | 根因 | 改法 |
|---|---|---|
| 阿里确认并翻译「阀门保持开启。」；降级到本机后，首段同步 `result()` 返回「阀门保持开启。请立即撤离现场。」。首句虽发出 final，却沿用阿里旧行与旧 `rev`；新连接只为第二句提交翻译，界面上两次独立发言合成一次 | 前缀已按连接隔离，但 `RowAssembler._ensure` 的"内容相同就并回"不分连接；同文并回后 `apply_source_ex` 返回 `same`，`_publish_final_one` 按"同文复用终译"跳过入队 | `Row` 记录 `link`（识别连接号）；`commit`/`preview` 把连接号带进 `_ensure`；`row.link != link` 时**另起一行**。降级安装调用 `RowAssembler.set_link()`，同时清掉旧连接的 `_cut`（旧已交付全文不能从新音频里剥字）。旧行原文/终译原样保留 |

回归 `test_new_connection_first_segment_gets_own_row[False/True × 无/有 partial]`
（真实 `AliyunNlsAsr` + `_fallback_asr` + `_finalize_sync`）：

| 项 | 值（strip 开/关、有无 partial 四组同形） |
|---|---|
| 连接 / 段 / 行 | link0：seg 901 → row 901；link1：seg 902 → **row 902**（partial 也落在 902） |
| `final` | `(901, rev1, 阀门保持开启。)`、`(902, rev1, 阀门保持开启。)`、`(903, rev1, 请立即撤离现场。)` |
| 译文 | 三行各一条 `by=mt`（901 是阿里连接的外部 MT；902/903 是新连接） |
| `mt_submit` / `mt_publish` | `(901,1) (902,1) (903,1)`，提交与发布各三次 |
| 双界面 | 901、902、903 都在；两次独立说出的首句各占一行、各有终译 |

## 53. 旧一体识别的自带译文被外部 MT 再译

| 反例 | 根因 | 改法 |
|---|---|---|
| Azure 一体识别留一段待补，降级到本机后放行 Azure 旧回调（带原文+译文）：同一行先收 `by=asr`、又收 `by=mt`；账本一次提交、两次发布；旧回调还把当前连接的 `_delivered` 改掉 | 普通回调绑定时只带了连接号、没带原识别器：`_on_asr_final` 用 `self._asr`（本机）判"没有自带译文"，`_publish_final_one` 照常入队；`_publish_final_phrases` 里 `asr is self._asr` 恒真，旧回调推进了全局前缀 | `plain_final`/`guarded_final` 绑定 `source_asr=asr`（连同 `link`）；`_publish_final_one` 用**产出这段定稿的识别器**的 `provides_translation` 决定是否入队；`_finalize_async/_sync` 也把捕获的实例传下去。全局前缀仍只由 `asr is self._asr` 的定稿推进 |

回归 `test_old_integrated_callback_uses_its_own_translation`（`_AzureAsr` +
`_fallback_asr` + 真实绑定 sink）：

| 项 | 值 |
|---|---|
| 旧连接 / 段 / 行 | link0，seg 801 → row 801，`final rev1` |
| 译文 | 仅 `(801, by=asr, rev1, valve stays open.)` |
| `mt_submit` / 外部 MT 调用 | **0 / 0**；`mt_publish` 恰好 1 次 |
| 当前连接前缀 | 旧回调后仍为 `""`；旧连接的账单独写在 `(0, 801)` |
| 本机首段 | link1，seg 802 → row 802，`mt_submit (802,1)`，译文 `by=mt`，`_delivered` 推进为「阀门保持开启。」 |
| 双界面 | 801 保留 `valve stays open.`，802 为 `T:阀门保持开启。` |

## 54. 验证

| 项 | 结果 |
|---|---|
| `pytest tests -q` | **793 passed / 2 xfailed**（788 + 5 条本轮回归） |
| `test_ui_stale_translation.py` | 38 passed |
| 离屏 `regress_all.py --quick` | **38 项：37 通过 / 0 失败 / 1 跳过** |
| `git diff --check` | 干净 |

`tests/test_ui_stale_translation.py` 的 `slow_commit` 替身签名补 `**_kw` 并转发给
真实 `commit`（引擎现在多带 `link`，并发断言未改）。

# 第十七轮收口（2026-11-10 晚）

上一轮把"新连接首段独立成行"和"旧自带译文只交付一次"修好了，但新旧连接**交错**
时仍有两处：旧回调抢活跃行、自带终译混进外部 MT 账本。

## 56. 旧连接迟到定稿抢走新连接正在续写的行

| 反例 | 根因 | 改法 |
|---|---|---|
| 本机原文已从「The valve stays open」续到「only if the alarm clears」，Azure 旧定稿到达后活跃行切回旧连接；随后本机定稿另起一行，只把条件从句送去翻译，两个界面都多出一条条件从句 | `_ensure` 的连接边界只区分"不同"，不区分先后：旧连接（link 更小）进来也走 `_start_new`，把 `_row` 和 `_cut` 一起改掉 | 旧连接（`link_id < row.link`）**不改活跃行**：先按音频段找它自己的历史行（`_historical_row`）原地更新；没有历史行才 `_detach` 出一行独立交付（不进 `_row` 回退链）。`commit` 只在 `row is self._row` 时改 `_cut` |

回归 `test_late_old_final_updates_its_own_row_not_active`（Azure 待补段 + 降级 +
本机续写）：

| 项 | 交错前 | 交错后 |
|---|---|---|
| 活跃行 | 702 | **702（不变）** |
| `_cut` | `""` | **`""`（不变）** |
| 旧段 701 | 部分结果 | 更新为完整句；`by=asr` 一条 |
| 本机 702 | 预览已是完整句 | 定稿仍是完整句；`mt` 输入 `[The valve stays open, The valve stays open only if the alarm clears]` |
| `mt_submit` / `mt_publish` | — | `(702,1) (702,2)` / 同 |
| `asr_publish` | — | `(701,1)` |
| 双界面 | — | 701、702 都是完整句；**没有**只含「only if the alarm clears」的行 |

## 57. 自带终译混进外部 MT 账本

| 反例 | 根因 | 改法 |
|---|---|---|
| 两条外部 MT + 一条 Azure 自带终译：`submitted=2 / published=3 / unknown=1 / ok=false` | `_publish_translation_ex` 不区分来源，`by=asr` 也写 `mt_publish`；它没有 `mt_submit`，对账就多出一条"凭空结案" | 只有 `by="mt"` 写 `mt_publish`；`by="asr"` 写独立的 `asr_publish`。`Collector` 单独收 `asr_publishes`，摘要给 `translation_sources={mt, asr}`；事件、timing 与体验采样不变 |

回归 `test_ledger_pairs_external_mt_and_keeps_asr_separate`（真实 `Collector` +
`bench.bind/subscribe/_route`）：

| 账本 | 值 |
|---|---|
| 外部 MT | `applicable=true / submitted=2 / published=2 / unknown=0 / missing=0 / duplicate=0 / ok=true` |
| 自带终译 | `asr_publishes` 1 条（`(801,1)`），事件恰好一次 `by=asr` |
| `translation_sources` | `{mt: 2, asr: 1}` |

`test_ledger_not_applicable_when_only_asr_translation`：纯自带译文轮
`applicable=false / unknown=0 / submitted=0 / published=0`，`asr_publishes` 仍为 1。

## 58. 验证

| 项 | 结果 |
|---|---|
| `pytest tests -q` | **796 passed / 2 xfailed**（793 + 3 条本轮回归） |
| `test_ui_stale_translation.py` | 39 passed（含原降级回归） |
| `test_bench_translation_sources.py` | 2 passed |
| 离屏 `regress_all.py --quick` | **38 项：37 通过 / 0 失败 / 1 跳过** |
| `git diff --check` | 干净 |

# 第十八轮收口（2026-11-10 深夜）

上一轮旧回调已能保住新连接的活跃行，但**共享历史行**里各段没有文本边界：
较早音频段的纠正被追加到整行末尾。

## 60. 旧连接共享行：早段纠正被追加到行尾

| 反例 | 根因 | 改法 |
|---|---|---|
| 旧连接段 1「The valve stays open」+ 段 2「only if the alarm clears」已拼成一行；降级后段 1 的迟到定稿纠正为「The valve remains open」，却追加在条件从句后面，整行变成两句叠加，外部 MT 也收到重复内容 | `_update_historical` 只按 `seg_id == target.seg_id` 区分"同段/异段"；异段一律当续写追加，不知道这一行里哪截是段 1 的 | `Row.parts` 记录**每段贡献的文本片段**（按首次加入顺序）；拼行各分支维护它；`_update_historical` 用 `_note_part` 替换本段片段，`_rebuild_parts` 按原顺序拼回整行并重算 `tail_from`。行号不变，正文变化时 `Line.apply_source` 推进一次 `rev`，整行送翻 |

回归 `test_shared_historical_row_replaces_own_segment_fragment`（Aliyun 英文旧连接 +
`_fallback_asr` + 本机同步落句）：

| 项 | 纠正前 | 纠正后 |
|---|---|---|
| 行号 | 901 | **901（沿用）** |
| 段归属 `parts` | `[(901, The valve stays open), (902, only if the alarm clears)]` | `[(901, The valve remains open), (902, only if the alarm clears)]` |
| 整行正文 | `The valve stays open only if the alarm clears` | `The valve remains open only if the alarm clears` |
| `rev` | 2 | **3（只推进一次）** |
| 外部 MT | `(901,2)` 旧版 | 新增 `(901,3)` 一条提交/发布；输入是重组后的完整句 |
| 重复纠正 | — | 提交次数 **+0** |
| 活跃行 / `_cut` | 903 / `""` | **903 / `""`（不变）** |
| 双界面 | — | 旧行只显示纠正后的完整句、条件从句出现一次、旧版 `The valve stays open` 不再出现；本机 903 原文与终译保留 |

## 61. 原降级交错与账本

- `test_late_old_final_updates_its_own_row_not_active`：活跃行 702、`_cut` 不变；
  MT 输入 `[The valve stays open, The valve stays open only if the alarm clears]`。
- `test_bench_translation_sources.py`：混合账本
  `submitted=2 / published=2 / unknown=0 / missing=0 / duplicate=0 / ok=true`，
  `translation_sources={mt:2, asr:1}`；纯自带译文 `applicable=false / unknown=0`。

## 62. 验证

| 项 | 结果 |
|---|---|
| `pytest tests -q` | **797 passed / 2 xfailed**（796 + 1 条本轮回归） |
| `test_ui_stale_translation.py` | 40 passed |
| `test_bench_translation_sources.py` | 2 passed |
| 离屏 `regress_all.py --quick` | **38 项：37 通过 / 0 失败 / 1 跳过** |
| `git diff --check` | 干净 |

# 第十九轮收口（2026-11-11 上午）

上一轮共享历史行按段替换已生效；沿实际起段、落句和降级入口复验，累计承接与
原文恢复两处仍会把分段边界写坏。

## 64. 后段返回累计全文，把前段边界覆盖

| 反例 | 根因 | 改法 |
|---|---|---|
| 段 1 占位「The valve stays open」，段 2 定稿返回整句「The valve stays open only if the alarm clears」；`parts` 把整行都记在段 2 名下。降级后段 1 纠正「The valve remains open」，两个界面与 MT 收到旧整句 + 纠正句 | `_cont`（累计续写）分支直接 `parts=[(seg_id, view)]`，把前序各段边界抹掉 | 保留已有 `parts`；用 `strip_head(old_full, view)` 取出可归属的新增尾部，只给本段登记 `(seg_id, tail)`，`tail_from=len(view)-len(tail)`。整行重发（同 skeleton）也不重置边界 |

回归 `test_cumulative_later_segment_keeps_earlier_parts`（Aliyun 英文 + 降级 + 本机落句）：

| 项 | 纠正前 | 纠正后 |
|---|---|---|
| `parts` | `[(901, The valve stays open), (902, only if the alarm clears)]` | `[(901, The valve remains open), (902, only if the alarm clears)]` |
| 整行正文 | `The valve stays open only if the alarm clears` | `The valve remains open only if the alarm clears` |
| `rev` | 2 | **3** |
| MT 输入 | 旧整句 | 新增一条重组后的完整句；`(901,3)` 提交/发布各一次 |
| 活跃行 / `_cut` | 903 / `""` | 903 / `""`（不变） |
| 双界面 | — | 旧行完整句、本机 903 保留；旧整句不再出现 |

## 65. 原文纠正后，错误预览留在 `parts` 里

| 反例 | 根因 | 改法 |
|---|---|---|
| 中文真定稿把预览多出的「仅当警报解除」撤回，界面已正确；后来旧段纠正「阀门应保持开启」时，按段重组又把条件从句带回界面和 MT | `restore` 只恢复 `row.full`，`parts` 仍留着 partial 的片段 | `Row` 保存最近一次**真定稿**的快照（`confirmed_full/parts/tail_from`），`commit(confirmed=True)` 时留档；`restore` 在正文与快照一致时把 `parts`/`tail_from` 一起恢复 |

回归 `test_restore_resets_parts_with_confirmed_body`：

| 阶段 | `parts` | 正文 |
|---|---|---|
| 真定稿确认 | `[(901, 阀门保持开启)]` | `阀门保持开启` |
| 下一段预览 | `[(901, 阀门保持开启), (902, 仅当警报解除)]` | `阀门保持开启仅当警报解除` |
| 空增量纠正 | `[(901, 阀门保持开启)]` | `阀门保持开启`（撤回条件） |
| 旧段纠正 | `[(901, 阀门应保持开启)]` | `阀门应保持开启`（`rev2`） |

双界面与 MT 最后一条均为「阀门应保持开启」，任何 `parts` 重组都不再带回
「仅当警报解除」；本机行 903「请保持通道畅通。」保留。

## 66. 验证

| 项 | 结果 |
|---|---|
| `pytest tests -q` | **799 passed / 2 xfailed**（797 + 2 条本轮回归） |
| `test_ui_stale_translation.py` | 42 passed（含原尾句式共享行回归） |
| `test_bench_translation_sources.py` | 2 passed |
| 离屏 `regress_all.py --quick` | **38 项：37 通过 / 0 失败 / 1 跳过** |
| `git diff --check` | 干净 |

# 第二十轮收口（2026-11-11 下午）

上一轮修好共享行按段替换；继续沿同段更新与恢复快照复验，两处仍写坏正文。

## 68. 同段累计定稿改写句首，旧句首被拼进去

| 反例 | 根因 | 改法 |
|---|---|---|
| 段 2 的累计 partial 以尾句身份并入共享行（`tail_from` 指向条件从句）；累计 final 把 `stays` 改成 `remains` 后，界面与 MT 同时出现两个句首 | 同段分支只要有 `tail_from` 就只替换游标之后那截，把累计全文当成尾句 | 先判 `covers_row`：不比整行短，或与已确认句首共享 ≥6 字前缀 → 视为累计全文，整行归本段（`parts=[(seg_id, view)]`、`tail_from=0`）；否则仍按尾句只换游标之后 |

回归 `test_same_segment_cumulative_final_rewrites_head`：

| 阶段 | `parts` | `tail_from` | 正文 |
|---|---|---|---|
| 段 2 累计 partial | `[(901, The valve stays open), (902, only if the alarm clears)]` | 21 | `The valve stays open only if the alarm clears` |
| 段 2 累计 final | `[(902, The valve remains open only if the alarm clears)]` | 0 | `The valve remains open only if the alarm clears` |

事件顺序：`final(901,rev1,The valve stays open)` → `partial(901,…)` →
`final(901,rev2,The valve remains open …)` → `translation(rev2, T:…)`。
MT 提交只有 `(901,2)` 一条，输入是完整新句；双界面均为该句。

## 69. `restore` 后同段补尾句，覆盖已确认正文

| 反例 | 根因 | 改法 |
|---|---|---|
| 空增量纠正恢复「阀门保持开启并保持通道畅通」后，同段补「并通知值班员」，界面/MT 只剩尾句，已确认的「并保持通道畅通」丢失 | `restore` 直接采用确认快照的 `tail_from`（0），当前段没有片段时，同段分支把尾句当成整行替换 | 恢复 `parts` 后按**当前音频段**重算 `tail_from`：本段在快照中有片段则用 `_part_start`，没有则取 `len(row.full)`，尾句从恢复正文末尾接入 |

回归 `test_restore_then_same_segment_tail_keeps_confirmed_body`：

| 阶段 | `parts` | `tail_from` | 正文 |
|---|---|---|---|
| 确认 | `[(901, 阀门保持开启并保持通道畅通)]` | 0 | 全句 |
| 下一段预览 | `+ (902, 仅当警报解除)` | 13 | 全句 + 条件 |
| 空增量恢复 | `[(901, 全句)]` | **13（行尾）** | 全句 |
| 同段补尾句 | `[(901, 全句), (902, 并通知值班员)]` | 13 | 全句 + 尾句 |

事件顺序：`final(rev1,全句)` → `partial(全句+条件)` → `final(rev1,全句)` →
`translation(rev1)` → `final(rev2,全句+尾句)` → `translation(rev2)`。
MT 输入 `[全句, 全句+尾句]`；双界面正文含「阀门保持开启 / 并保持通道畅通 /
并通知值班员」三部分，不再出现已撤回的条件。

## 70. 验证

| 项 | 结果 |
|---|---|
| `pytest tests -q` | **801 passed / 2 xfailed**（799 + 2 条本轮回归） |
| `test_ui_stale_translation.py` | 44 passed |
| `test_bench_translation_sources.py` | 2 passed |
| 离屏 `regress_all.py --quick` | **38 项：37 通过 / 0 失败 / 1 跳过** |
| `git diff --check` | 干净 |

## 71. 仍未测（不填数）

真实模型盲评、同到达轨迹的首译/终译/丢失/显示改写、混元 `separate` 的实际遵守率。
