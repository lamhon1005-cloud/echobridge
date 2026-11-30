# P4-03 · 术语表模型与本地导入导出

> 2026-11-04 · 执行 Agent B · **只做模型与文件 I/O，不接 engine、不改请求体**
> 配套：`STAGE4_TASKCARD.md` v1.1；本批不涉及自动重译。

## 1. 边界：术语 ≠ 识别热词

| | ASR 热词 | MT 术语（本模块） |
|---|---|---|
| 作用点 | 识别结果 | 翻译输出 |
| 配置位置 | `azure.phrases` / `aliyun.vocabulary_id` / `volc.boosting_table_name` / `google.phrases` / `dashscope.phrases` | `Glossary` 对象 / 本地 JSON、CSV |
| 失败方式 | 听错、误触发 | 译名不一致、术语被改写 |
| 本批是否改 | **否** | 新增，但未接线 |

`mt/glossary.py` **不 import `config`、不读写 `config.json`、不碰任何 ASR 字段**。
"一张隐式表同时喂识别和翻译"被明确禁止：两边的失败方式不同，混在一起无法归因。

## 2. 字段

| 字段 | 必填 | 说明 |
|---|---|---|
| `source` | 是 | 原词/短语；拉丁词按词边界匹配，CJK 按子串匹配 |
| `target` | 是 | 指定译法；命中别名也用它 |
| `src_lang` | 否 | 源语言，默认 `auto`（不限定） |
| `dst_lang` | 否 | 目标语言，默认 `auto` |
| `domain` | 否 | 默认 `general`；`general` 对任何领域生效 |
| `mandatory` | 否 | `true` 进严格命中率；`false` 只报偏好 |
| `aliases` | 否 | 也算命中的写法；不改变指定译法 |
| `note` | 否 | 给人看的备注，不参与匹配 |

语言码：`auto / zh / en / ja / ko / fr / de / es / ru / yue`。
`src_lang == dst_lang` 且非 `auto` 视为无效（不会产生翻译）。

## 3. 文件格式

### JSON

```json
{
  "version": 1,
  "terms": [
    {"source": "Series B", "target": "B轮融资", "src_lang": "en", "dst_lang": "zh",
     "domain": "finance", "mandatory": true, "aliases": ["B 轮", "B round"], "note": ""}
  ]
}
```

也接受裸数组 `[{...}]`（version 按 1 处理）。顶层与术语对象的**未知字段一律报错**，
防止把 `hotword` 之类误写进 MT 表。

### CSV

```csv
source,target,src_lang,dst_lang,domain,mandatory,aliases,note
Series B,B轮融资,en,zh,finance,true,B 轮|B round,融资轮次
```

- `aliases` 用 `|` 分隔；**别名本身含 `|` 时拒绝导出 CSV**（无法无损表示），请改用 JSON。
- 逗号、引号由 CSV 引号机制处理，往返无损；
- 写出时带 UTF-8 BOM，Excel 直接打开不乱码；读入兼容有/无 BOM；
- 未知列报错，不做静默忽略。

示例：`docs/quality/examples/glossary.example.json` / `docs/quality/examples/glossary.example.csv`（8 条，内容等价）。

## 4. 匹配规则

1. **方向**：`src_lang`/`dst_lang` 为 `auto` 时通配；两边都指定时必须相等。
2. **领域**：不给 `domain` 时**只取 `general`**（避免跨领域假阳性）；给具体领域时取
   `general` + 该领域；只有 `all` / `*` 才跨领域全取。
3. **别名**：任一别名命中即算命中，但返回的仍是 `source → target`，不会用别名当原词。
4. **拉丁词边界**：`API` 不命中 `CAPITAL`；`API gateway` 可命中 `the API gateway`。
5. **CJK 子串**：`肝功能不全` 命中 `严重肝功能不全患者`。
6. **冲突**：同一**实际命中面**、同一有效方向/领域下出现不同译法 → `GlossaryConflictError`，
   **停止生成注入结果**；同译法可去重。冲突按本次文本的实际命中的写法判断，不是全表扫描：
   `yield→产量/general` 与 `yield→收益率/finance` 在 medicine 下不冲突，在 finance 下才冲突。
   **目标译法按原样比较**（只把连续空白折叠为一个空格，**不删除空格、不改大小写**）：
   `mW` 与 `MW` 是冲突，`mW` 与 `m W` 也是冲突；只有 `m W` 与 `m  W` 这类连续空白差异
   才视为同一译法。
7. **选择顺序（P4-04）**：冲突检查 → 强制优先 → **实际命中面长度** → 原词命中优先于
   仅别名命中 → 稳定排序 → 截断。同一命中面 + 同一译法只注入一条。
   冲突检查必须早于截断，不能因为冲突项排在 8 条之外就把矛盾藏掉。
8. **截断**：`Selection` 带 `total / truncated / truncated_mandatory`；强制项被截断必须
   如实上报，不得宣称"全部强制术语已注入"。前缀里未命中的长别名不参与排序。

## 5. 校验

`Glossary.validate()` 返回错误列表；`save()` 先校验再落盘，非法表不会写出去。覆盖：

- 空 `source` / `target`、超长（>120 字）、含换行；
- 非法语言码、源=目标且非 auto；
- 空领域、非法 `mandatory`；
- 同方向/领域/原词重复；
- 术语数超过 2000 条。

**校验只保结构，不保语义**：`Series B → B轮融资` 是否正确，仍需人工看。
**运行期冲突不在 `validate()` 里判**：同一张表在 medicine 下可能不冲突、finance 下才冲突，
由 `Glossary.conflicts()` / `pairs()` 按实际文本和有效领域报出。

## 6. CLI

```bash
# 校验
PYTHONPATH=src .venv/Scripts/python.exe tools/glossary.py \
    --file docs/quality/examples/glossary.example.json --validate

# 试匹配（只打印，不改请求）
PYTHONPATH=src .venv/Scripts/python.exe tools/glossary.py \
    --file docs/quality/examples/glossary.example.json \
    --match "The Series B closed." --src en --dst zh --domain finance

# JSON ↔ CSV
PYTHONPATH=src .venv/Scripts/python.exe tools/glossary.py \
    --convert docs/quality/examples/glossary.example.json test video/eval_out/glossary.out.csv

# 生成模板
PYTHONPATH=src .venv/Scripts/python.exe tools/glossary.py --init my-glossary.json
```

`--match` 不给 `--domain` 时按 `general` 匹配；有命中冲突会打到 stderr 并以退出码 1 结束。

## 7. 兼容与未做

- **未改** engine / config / UI / 字幕 / 时间基线；未新增依赖。
- **未接** 请求体：P4-04 才把命中项注入 MT prompt，且默认关闭、开关关闭时旧请求逐字节等价。
  P4-04 必须用 `select()` 拿 `truncated / truncated_mandatory`，不能只用 `pairs()` 丢掉截断信息。
  **冲突回退**：P4-04 捕获 `GlossaryConflictError` 后，本句**跳过术语注入、继续正常翻译**，
  记录冲突原因与截断数量；不得因为术语冲突丢掉当前句。
- **未做** 自动重译：P4-05 只做保真检查，首轮只报告。
- **未做** ASR 热词迁移：现有热词字段一个都没动，避免"改术语把识别改坏"。

## 8. 风险

- 术语表由用户维护，可能写出语义错误的指定译法；结构校验挡不住。
- 同一命中面出现不同译法时，`pairs()` 会拒绝生成；这是**阻断**而不是自动择一，
  P4-04 必须把错误报给用户，不能静默丢弃其中一条。
- CSV 的别名含 `|` 时拒绝导出；这类术语只能用 JSON，文档与错误信息都要说明。
- 命中项与上下文在 P4-04 会发给 MT 服务，设置页必须明示；关闭开关即不发送。
- 拉丁词边界是严格的：`APIs` 不会命中 `API`；需要时把复数写进 `aliases`。
- 2000 条上限只是防失控，不保证 prompt 不变长；P4-04 还要按命中数限流（默认 ≤8），
  强制项被截断时必须记录数量。

## 9. 延期项

- **D-02 重叠命中面**：`yield` 与 `yield curve` 不因包含关系一律判冲突；本轮只判
  "相同命中面"。实际发现矛盾或系统性漏命中时再扩规则。
- **D-03 目标大小写的用户提示**：`mW` / `MW` 现在会报冲突（符合指令），但 CLI/设置页
  尚未提示"大小写不同即不同译法"；等 P4-04 接线时一并补提示。
