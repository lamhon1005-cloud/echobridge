# 阶段 1 产物清单（v1.0 冻结）

> **冻结时间**：2026-11-03 20:22（UTC+8）· **执行**：Agent B
> **代码基线**：git `master@56a4b0d` + 阶段 1 改动，版本标签 **`stage1-baseline-v1.0`**
> **校验**：`sha256sum -c docs/quality/MANIFEST.sha256`（在 `echobridge/` 下执行）
> 本清单只描述**产出了什么、没被改过**，不重复报告结论。

## 一、交付物

| 类别 | 文件 | 字节 | SHA-256（前 16 位） |
|---|---|---:|---|
| 报告 | `docs/quality/BASELINE.md` | 18,289 | `328ab5c62702cd32` |
| 报告 | `docs/quality/STAGE1_TASKCARD.md` | 22,569 | `c9ed90f00c25ac26` |
| 原始事件流（不可再生成） | `docs/quality/results/20261103_142203_smoke_en_aliyun_en-zh_r1.jsonl` | 28,030 | `319b761bd3455311` |
| 原始事件流（不可再生成） | `docs/quality/results/20261103_142420_zh_smoke_aliyun_zh-en_r1.jsonl` | 11,673 | `73e74076099bb42a` |
| 原始事件流（不可再生成） | `docs/quality/results/paint_probe_20261103_141800.jsonl` | 6,204 | `8ab0184df57d2d80` |
| 逐行指标（交付口径） | `docs/quality/results/20261103_142203_smoke_en_aliyun_en-zh_r1_rows_v2.csv` | 539 | `3067a8e8dd2f300a` |
| 逐行指标（交付口径） | `docs/quality/results/20261103_142420_zh_smoke_aliyun_zh-en_r1_rows_v2.csv` | 903 | `eceed22aabd657c2` |
| 摘要（交付口径） | `docs/quality/results/20261103_142203_smoke_en_aliyun_en-zh_r1_summary_v2.json` | 1,153 | `27dd32781ab099b7` |
| 摘要（交付口径） | `docs/quality/results/20261103_142420_zh_smoke_aliyun_zh-en_r1_summary_v2.json` | 1,152 | `db2e4691a0d77bd6` |
| 绘制探针结果 | `docs/quality/results/paint_probe_20261103_141800.json` | 392 | `1ea2134e6235b932` |
| 测量代码 | `src/echobridge/bench.py` | 14,847 | `ce30774ec22f11d2` |
| 测量代码 | `src/echobridge/engine.py` | 73,282 | `121e7d665aa2cd41` |
| 测量代码 | `src/echobridge/ui/panel.py` | 51,528 | `2a91f34e10bf1bd7` |
| 工具 | `tools/bench_e2e.py` | 26,793 | `8fdad573b860537a` |
| 工具 | `tools/rescore.py` | 11,282 | `e3d04b52aaf228d4` |
| 工具 | `tools/probe_paint.py` | 4,603 | `8cddf6bf7df232b6` |
| 测试 | `tests/test_bench_metrics.py` | 14,446 | `fef9dd5da4fb2343` |
| 配置指纹（仅哈希） | `config.json` | 3,551 | `58e630b660a3e122` |

> `MANIFEST.md`（本文件）不在表中；它的完整哈希在 `MANIFEST.sha256` 里。

## 二、怎么校验

```bash
# Git Bash / WSL，在 echobridge/ 下
sha256sum -c docs/quality/MANIFEST.sha256

# Windows 自带命令（逐文件比对，示例）
Get-FileHash docs/quality/BASELINE.md -Algorithm SHA256
```

全部 `OK` 才说明这一版没被动过；任何一行 `FAILED` 都意味着产物已变。

## 三、冻结范围与例外

- **不含密钥内容**：`config.json` 只登记哈希，用来证明本阶段没有改动它；文件内容不入库。
- **不含样本音频**：`test video/`、`samples/` 体积大且不属工程，未纳入冻结。
- **不含云端数据**：请求/响应原文不落盘，日志只存长度与 8 位指纹。
- **不含早期口径文件**：同目录不带 `_v2` 的 csv/summary 仅作对照，不在交付口径内。

## 四、变更规则

1. 交付物任何改动 → 升 **v1.1**，重算哈希，旧版目录保留。
2. **不得原地修改 v1.0**；需要修口径时新建版本，并在报告头部写明差异。
3. 本版已入库并打标签 `stage1-baseline-v1.0`；冻结核对以 `MANIFEST.sha256` 为准，标签只负责定位提交。
