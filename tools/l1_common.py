"""L1 判定的唯一事实源：现场 `bench_e2e.py` 与离线 `l1_recheck.py` 共用。

**单段三态**（任务卡 §3.1）：`seg_state` 看全部 partial / final；已确认跨段
（≥2 个不同段号）记 `cross`，否则只要还有任何一条缺段号就记 `unknown`，
全部有段号且相同才是 `single`。

**主窗覆盖**（任务卡 §3.5-1b）：
- 时段端点用**原始采样值**（`audio_pos`），报告里取整到 0.1s 的展示值不参与判定；
- `a_on` **显式判 `None`**：`0.0s` 开口是有效样本，不能被 `a_on or -1` 丢掉；
- 满队轮**只有** `win_coverage_ok is True` 才纳入；`False`（有入样行在区间外）
  与 `None`（常态档无积压 / 未采到 pending）都不算通过。

本模块只依赖标准库，不触碰运行时、不调供应商，离线复算可以直接导入。
"""

from __future__ import annotations

#: 与 `tools/bench_e2e.py` 原常量一致；两个工具都从这里取，避免阈值分叉。
FULL_FINALS = 8
MTQ_CAP = 12


def spans_of(samples: list[dict], pred) -> list[list[float]]:
    """把满足 `pred` 的采样折成时段，端点是**原始** `audio_pos`，不取整。

    段尾取「最后一个满足的采样」：积压在相邻两次采样之间结束时，不能把
    第一次不满足的采样点算进积压里。
    """
    spans: list[list[float]] = []
    start = None
    prev = None
    for smp in samples:
        ok = pred(smp)
        if ok and start is None:
            start = smp["audio_pos"]
        if not ok and start is not None:
            spans.append([start, prev["audio_pos"] if prev else smp["audio_pos"]])
            start = None
        prev = smp
    if start is not None and samples:
        spans.append([start, samples[-1]["audio_pos"]])
    return spans


def seg_state(psegs: list, fsegs: list) -> str:
    """单段三态：已确认跨段 -> `cross`；否则仍有缺段号 -> `unknown`；否则 `single`。

    判定看**全部** partial / final，不只看首条：一行后半截的 final 缺段号，
    同样不能证明与首段同段（`segments=len(clocks)` 不是段号）。
    `cross` 优先：只要出现 ≥2 个不同段号就已经确认跨段，哪怕还有条目缺段号。
    现场与离线共用这一份实现，避免同一行在两条路径上判出不同状态。
    """
    parts = list(psegs) + list(fsegs)
    known = {s for s in parts if isinstance(s, int)}
    if len(known) > 1:
        return "cross"
    if not psegs or not fsegs:
        return "unknown"
    if any(not isinstance(s, int) for s in parts):
        return "unknown"
    return "single" if len(known) == 1 else "unknown"


def in_spans(a_on: float | None, spans: list[list[float]]) -> bool:
    """逐行覆盖：`None` 是缺值（未覆盖），`0.0` 是有效开口。"""
    return a_on is not None and any(a <= a_on <= b for a, b in spans)


def coverage_verdict(in_win_onsets, spans: list[list[float]] | None) -> dict:
    """主窗覆盖三态。`spans` 为空 = 没有积压观测，覆盖不适用（记 None）。"""
    onsets = list(in_win_onsets)
    covered = [x for x in onsets if in_spans(x, spans or [])]
    ok = (bool(onsets) and len(covered) == len(onsets)) if spans else None
    return {
        "win_covered_n": len(covered),
        "win_outside_n": len(onsets) - len(covered),
        "win_coverage_ok": ok,
        "full_round_admitted": ok is True,
    }


def full_round_admitted(summary: dict) -> bool:
    """满队轮纳入的严格口径：只有 `win_coverage_ok is True`。

    不要用 `if not False` / `bool(...)`：常态档的 `None`（N/A）与
    缺字段一样不能当"满队轮覆盖通过"。
    """
    return summary.get("win_coverage_ok") is True


def round_admissible(summary: dict, full_queue: bool = False) -> bool:
    """该轮能否纳入四格配对 —— **覆盖维度**（任务卡 §3.5-1b）。

    满队轮只有 `win_coverage_ok is True` 才纳入；`None`（没采到积压证据）
    与 `False`（有入样行落在积压区间外）一律作废、不换窗。
    常态档没有积压，覆盖记 N/A，不按满队条件卡它。

    其它作废条件（`clock_ok=false` / 丢帧 / 主窗单段 n=0 / 满队轮峰值 <8）
    仍按 §3.5-4 由配对阶段单独判，不在这里混算
    （现场入口见 `bench_e2e.should_admit_round`）。
    """
    return full_round_admitted(summary) if full_queue else True
