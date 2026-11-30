# P4-07-C 真机预算校准

> 2026-11-07 · 执行 Agent B · 状态：**完成，结论：15 / 12 / 20 秒维持不变**
> 前置：C 已由 A 验收通过（`STAGE4_P4-07C_TASKCARD.md` §5）。
> 目的：用真机（火山识别 + 百度翻译）测「发起停止 → 结案」的实际耗时，
> 确认 GUI 15s / CLI 12s / 基准 20s 三个预算的余量，并记录超时时的积压。

## 1. 方法

| 项 | 取值 |
|---|---|
| 机器 | 用户工作机（Windows，Realtek 声卡；本轮全部走文件回放，`capture=False`） |
| 识别 / 翻译 | `volc` + `baidu`（`doctor` 显示账号就绪） |
| 素材 | `samples/speech_zh.mp3`（12.2s）、`samples/speech_en.mp3` |
| 入口 | `tools/run_provider.py`（与 GUI 同一个 `stop_and_wait` 引擎路径）；`tools/bench_e2e.py` 两轮 |
| 计时 | `stop_and_wait` 内部：`t0` 在**发起停止之前**，`drain_ms = 结案时刻 − t0`，覆盖生产者等待、`asr.close()`、MT 排空、收尾 |
| 预算 | 校准轮给 30s（只为拿到真实耗时）；判定按 GUI 15s / CLI 12s / 基准 20s 回看 |

GUI 的关窗流程与 CLI 共用 `stop_and_wait`，差别只在预算（15s）；离屏环境下无法点真实
设备关窗，因此这里用同一引擎路径采样，Qt 关窗状态机本身由 `regress_all.py`
「关窗：重复点关闭 / 继续等待 / 确认强退」覆盖。

## 2. 实测（`drain_ms`）

| 方向 | n | 中位数 | P95 | 最大 | 超本入口预算 | **本入口预算余量** |
|---|---:|---:|---:|---:|---:|---:|
| 中→英 | 8 | **632.1** | **6043.3** | **7430.4** | 0 | 4570 ms |
| 英→中 | 9 | **609.4** | **5331.6** | **8220.7** | 0 | 3779 ms |
| 基准（zh→en，20s 预算） | 2 | 672.9 | 690.3 | **692.2** | 0 | 19308 ms |

逐次原始值（ms）：

- 中→英：652.8 / 3467.4 / 611.5 / 7430.4 / 589.8 / 601.2 / 609.2 / 1057.1
- 英→中：590.9 / 998.0 / 8220.7 / 591.1 / 609.4 / 630.5 / 630.1 / 589.4 / 590.6
- 基准：692.2 / 653.6

> P95 用 `echobridge.bench.pct`（线性插值），与项目其它分位数同口径。
> n 较小，P95 只作量级参考，结论以最大值与余量为主。

## 3. 结论

1. **三个预算都够用，维持 15 / 12 / 20 秒。** 本批共 **19 次**：17 次 `run_provider`
   （中→英 8、英→中 9）+ 2 轮基准，没有一次超时。最坏 8.2s（英→中），
   12s 预算仍余 3.8s；GUI 15s 余 6.8s；基准 20s 余 19.3s。
2. **绑定项是英→中的尾部。** 两次 ~7–8s 的离群值都出现在 MT 收尾（不是 `close()`），
   说明预算主要是在等翻译队列，而不是等识别器关闭。中→英也有一次 7.4s。
3. **本批超时样本为 0。** 正常结案后队列清空，超时积压留空（—）；
   基准摘要里的 `queued_finals` 只在超时才写，因此本轮没有该字段。
4. **CLI 的 12s 是最紧的一档。** 若现场网络更差、或长音频把 MT 队列压得更深，
   先触顶的会是 CLI。建议保留 12s，并在日志里盯 `drain_timeout`：
   一旦出现，优先把 CLI 预算提到 15s（与 GUI 一致），不要先动基准的 20s。

## 4. 复现

```bash
# 单轮：看 停机结案 一行（drain_ok / drain_ms / budget_ms / queued_finals）
PYTHONPATH=src .venv/Scripts/python.exe tools/run_provider.py volc samples/speech_en.mp3 \
    --lang=en --drain-timeout=30 | grep 停机结案

# 基准：两轮，摘要里的 drain_ms / drain_ok
PYTHONPATH=src .venv/Scripts/python.exe tools/bench_e2e.py samples/speech_zh.mp3 \
    --provider volc --lang zh --dst en --rounds 2 --pacing realtime --quiet-s 2
```

## 5. 局限

- 素材只有 12s 左右，MT 队列深度有限；更长会议（数分钟连续讲话）的尾部可能更重，
  本轮没有覆盖。
- 只测了 `volc + baidu`；其它引擎组合的 `close()` 行为不同，预算需另测。
- 文件回放不经过采集设备，`cap.join` 的 2s 上限没有参与；真实麦克风场景应再采一轮。
