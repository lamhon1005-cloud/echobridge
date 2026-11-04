# 阶段 3 · B 轮审校包：英文字幕条末行裁切

> 同一份英文 fixture 的结构回放，`EB_UI_FIT_CLIP=0/1` 是唯一变量。
> 不追加云端采集，不改 50ms 批处理、分块与 `Event` 契约。

## 1. 现象与定位

`docs/quality/ui_baseline/fixtures/en_aliyun_baidu.jsonl` 在 **t = 62.60s**
（`seg 57`，344 字译文、8 行）出现首个 `clip=True`：字幕条只剩约 4 行，
最后一行是半截字。改前图 `clip_probe/before/t62.60_overlay.png` 肉眼可见。

现场几何：

| 项 | 值 |
|---|---|
| `ui.overlay_height` | 267（`_manual_h=True`，用户定过高度） |
| `history_lines` | 1（`_shown=1`） |
| 内容宽 / 窗口 | 1490 / 1536×267 |
| 译文标签高度 | **152px**（需要 312px） |
| `_content_height()` | 436 |
| `max_h` / 单行上限 | 336 / 470 |

**根因（两处，都在布局刷新链上）**：

1. `_flush_layout → _trim_rows()` 的 `while self._shown > 1 and _content_height() > budget`
   在只剩一段时**短路**，`_content_height()` 没人调用；而它正是给标签重新钉高度的地方。
   于是译文变长了，标签还停在上一版的 152px。
2. `_fit_height()` 遇到 `_manual_h` 直接 `return`，窗口硬钉在 267，
   即使内容要 436 也不肯长高。

## 2. 关键 diff

`src/echobridge/ui/overlay.py`：

```python
+ FIT_CLIP_FIX = os.environ.get("EB_UI_FIT_CLIP", "1") != "0"

  def _fit_height(self):
      limit = self.max_h if len(self._visible_ids) > 1 else int(self.max_h * 1.4)
-     if self._manual_h:
-         return
+     if self._manual_h and not FIT_CLIP_FIX:
+         return                          # 旧行为，回滚开关
+     need = self._content_height()       # 会顺带把标签高度刷到当前文本
+     if self._manual_h:
+         target = max(self.overlay_h, min(need, limit))   # 用户高度当下限
+         if self.height() != target:
+             self.resize(self.width(), target)
+         return
      ...
```

`SubtitleRow.fit_height()` 里补一步：

```python
+ for lab in (self.src, self.dst):
+     lab.setMinimumHeight(0)
+     lab.setMaximumHeight(16777215)
```

`setFixedHeight()` 会把 `QLabel.heightForWidth()` 的**下限**也钉住；不先松开，
译文变短时量到的还是旧高度，窗口永远缩不回去。

## 3. 改前 / 改后（同一时刻 t=62.60）

| 指标 | 关（旧行为） | 开 |
|---|---:|---:|
| 窗口 | 1536×**267** | 1536×**436** |
| 译文标签 | **152 / 312px** | **312 / 312px** |
| 裁切率 | **100%** | **0%** |
| 越界 / 按钮遮挡 | 0% / 0% | 0% / 0% |
| 末行 | 半截字 | 「我认为他们看到了创新。」完整 |

帧图：`clip_probe/before/t62.60_overlay.png` 与 `clip_probe/after/t62.60_overlay.png`
（逐行合成；整窗 `render()` 在离屏半透明窗上会叠上一帧，是截图假象，已排除）。

## 4. 全素材回归（同一 fixture，中英各一轮）

| 指标 | 关 | 开 |
|---|---:|---:|
| 英文字幕条裁切率 | **1.5%** | **0.0%** |
| 英文 越界 / 遮挡 | 0% / 0% | 0% / 0% |
| 中文 裁切 / 越界 / 遮挡 | 0 / 0 / 0 | 0 / 0 / 0 |
| 中英 块数、停留、改写次数 | 不变 | 不变 |
| 主面板 裁切 / 改写次数 | 不变 | 不变 |
| 采样量化差（原文 / 译文） | 中 20/26ms 英 31/29ms | 完全相同 |

真定时器（`--no-frames`，9s 窗口）：逐次更新 p50 中文 **62.5ms**、英文 **10.0ms**，
与改前 62.5 / 11.2ms 同量级；负值、未闭合、陈旧绘制均为 0。
行级每路 n=1，单次值有波动，不用来下性能结论。

## 5. 定向检查

| 项 | 结果 |
|---|---|
| 遮挡（右上角两个按钮 + 行越界） | 无相交、无越界 |
| 迟到草稿译文（sealed 段） | 内容不变、裁切率不变 |
| 长句（344 字 / 8 行） | 末行完整 |
| 缩放 w1536 | 裁切 0% / 越界 0% |
| 缩放 w720 | 裁切 0%，但 **越界 100%** —— 窄到 720 时该句需要的高度超过 `max_h*1.4`（470），窗口被上限卡住 |

**w720 是保留的残留**：本轮只修"标签高度没刷新 + 手动高度硬钉"这一处。
窄窗下一整句独占整窗属于「不要让特别长的一句独占整个悬浮窗」（目标 4），
要动分块/展示策略，不在这轮单变量里做，登记为后续项。

## 6. 回滚

- `EB_UI_FIT_CLIP=0` 立刻回到旧行为（窗口硬钉、多出来的行裁掉），A/B 证据就是用它跑的。
- 整个改动仅 `overlay.py` 两处 + README 一行说明 + 工具/测试/文档，单提交可 revert。
- 修完后 `pytest tests -q` → **454 passed / 2 xfailed**；
  `regress_all.py --quick` → **34 pass / 1 skip / 0 fail**。
