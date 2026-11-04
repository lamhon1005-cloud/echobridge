"""阶段 3 · UI 体验基线：把冻结的事件流回放进**真实控件**，逐拍量屏幕稳定性。

两种回放，用途不同，**不能混着看**：

* **结构回放（默认）**：每 40ms 一拍，把该拍的事件一次性投递，并直接调用刷新函数。
  它量的是「文本与布局怎么变」——改写、跳位、裁切、交接。
  它**不量延迟**：定时器被绕过了，算出来的"事件→首次可见"只是采样量化差。
* **实时回放（`--realtime-*`）**：按记录时刻用真定时器投递，不碰内部刷新函数，
  用绘制事件当代理，量「事件到第一次绘制」的真实间隔，并按帧截窗口。

用法::

    QT_QPA_PLATFORM=offscreen .venv/Scripts/python.exe tools/ui_baseline.py \\
        --fixtures docs/quality/ui_baseline/fixtures --label baseline --shots
    ... --realtime-stem=zh_aliyun_baidu --realtime-at=10 --realtime-dur=8

指标口径见 `docs/quality/STAGE3_BASELINE.md`；本文只负责量，不负责解释。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

# 必须在 import Qt 之前设置：offscreen 下 QWidget.render() 也能出图。
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QColor, QPainter, QPixmap  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# 字位度量要复用产品里的换算，不能在工具里另写一份
from echobridge.ui import anchor as anchor_mod          # noqa: E402
from echobridge.ui.panel import _label_char_rect        # noqa: E402

#: 结构回放的拍长。50ms 脏标记 + 16ms 布局合并都在这个量级。
TICK = 0.04

#: 一段在屏幕上待不足这么久的，算"一闪而过"（等于没读到）。
FLASH_S = 0.6

#: 可见比例低于它就算"没真正看到"（贴着视口边缘的那几像素不算）。
VISIBLE_EPS = 0.02

VIEWS = ("panel", "overlay")

#: 结果格式版本。口径一变就升，旧结果不能跟新结果直接比。
VERSION = "ui-baseline/2"


# --------------------------------------------------------------------- 纯函数
def common_prefix(a: str, b: str) -> int:
    """两个字符串的公共前缀长度（按字符）。"""
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def classify_change(old: str, new: str) -> tuple[str, int, int]:
    """一次文本变化属于哪类，各动了多少字。

    返回 ``(kind, changed, added)``：

    * ``append``  —— 新文本以旧文本开头，只是往后长（正常出字），changed=0
    * ``shrink``  —— 新文本是旧文本的前缀，短了（云端回退），changed=被删字数
    * ``rewrite`` —— 中间变了（改写），changed=被替换的旧字数，added=替换后的新字数

    ``changed`` 只算**公共前缀之后**的旧字符：这正是「已稳定的前缀被动了多少」。
    """
    if old == new:
        return "same", 0, 0
    n = common_prefix(old, new)
    if n == len(old):
        return "append", 0, len(new) - n
    if n == len(new):
        return "shrink", len(old) - n, 0
    return "rewrite", len(old) - n, len(new) - n


def fold(snapshots: list[dict]) -> dict[tuple, list[dict]]:
    """把逐拍快照折成「每个块一条时间线」。key = (view, seg, idx)。"""
    out: dict[tuple, list[dict]] = {}
    for s in snapshots:
        out.setdefault((s["view"], s["seg"], s["idx"]), []).append(s)
    return out


def _jump_bucket(prev: dict, cur: dict) -> str | None:
    """这一对相邻快照里，块"在屏幕上"动了吗？返回桶名或 None。

    **只看屏幕坐标 `y_view`**，不看内容坐标：用户滚动、内容被顶走但恰好停在原处，
    这些都不该算成"观众看到它跳了"。五种桶分开记，别混成一个数：

    * ``visible``      —— 两次都看得见、没缩放没滚动：**这一个是验收口径**
    * ``op``           —— 缩放/改字号那一拍引起的位移（用户自己触发的，单列）
    * ``scroll``       —— 滚动位置变了（用户翻页或自动贴底），是视口在动，不是布局在动
    * ``offscreen``    —— 至少一次不在视口里，纯诊断
    * ``content_only`` —— 内容坐标变了但屏幕位置没变（被滚动抵消），不该计数
    """
    if prev["src"] != cur["src"] or prev["dst"] != cur["dst"]:
        return None
    if prev["y_view"] == cur["y_view"]:
        if prev["y_content"] != cur["y_content"]:
            return "content_only"
        return None
    if cur.get("op"):
        return "op"
    if prev.get("scroll") != cur.get("scroll"):
        return "scroll"
    if prev["vis"] <= VISIBLE_EPS or cur["vis"] <= VISIBLE_EPS:
        return "offscreen"
    return "visible"


def _bucket_stats(hits: dict[str, list[int]]) -> dict:
    return {
        k: {
            "count": len(v),
            "avg_px": round(sum(v) / len(v), 1) if v else 0.0,
            "max_px": max(v) if v else 0,
        }
        for k, v in hits.items()
    }


def multi_block(snapshots: list[dict], ticks: list[float]) -> dict:
    """字幕条上「同时有几个展示块」。

    用词：**展示块** = `SubtitleRow`（内部可折成多行文字）；**UI 行** = `seg_id`。
    逐拍数：可见展示块数、配置想要几块（`want`）、预算裁完实留几块（`shown`）、
    这一拍实际存在几块（`avail`）。

    `trim_ratio` = "实际有 ≥2 块可用、却被高度预算退到 1 块"的拍占比。
    **`1 - trim_ratio` 不是"第二块保留率"**：它的补集里还包含"本来只有一块可用"的拍，
    那些拍没有第二块可留，却会被算进这 100%。要真正的保留率，
    分母必须限定为 `avail >= 2` 的拍。
    """
    per_tick: dict[float, set[int]] = {}
    want_shown: dict[float, tuple[int, int, int]] = {}
    for s in snapshots:
        if s["view"] != "overlay":
            continue
        per_tick.setdefault(s["t"], set()).add(int(s["seg"]))
        if s.get("want") is not None:
            want_shown[s["t"]] = (int(s["shown"]), int(s["want"]), int(s.get("avail") or s["shown"]))
    if not per_tick:
        return {"n": 0}
    counts = {t: len(v) for t, v in per_tick.items()}
    two_plus = [t for t, n in counts.items() if n >= 2]
    # "想要 2 块"要和**实际存在几块**比：只有一句话时 `want=2` 但只有 1 行，
    # 那不是被预算裁掉，不能算进 trim。
    trimmed = [t for t, (sh, wt, av) in want_shown.items() if sh < min(wt, av)]

    # 「一条都没显示」的拍：字幕条空着。`handover.gap` 是相邻段之间的空档，
    # 段被预算裁掉时它会把"没出现过"算成空档，两者不要混。
    known = set(counts)
    empty_ticks = [t for t in ticks if t not in known]
    longest = cur = 0
    prev_t = None
    for t in ticks:
        if t in known:
            cur = 0
        else:
            cur += 1
            longest = max(longest, cur)
        prev_t = t

    # 每段在屏幕上待了多久。**一闪而过的段**（< 0.6s）等于没读到，
    # 只留一块时最容易出现这种——它还没来得及被看一眼就被下一句顶掉。
    seg_ticks: dict[int, int] = {}
    for t, segs in per_tick.items():
        for seg in segs:
            seg_ticks[seg] = seg_ticks.get(seg, 0) + 1
    flash = sorted(seg for seg, c in seg_ticks.items() if c * TICK < FLASH_S)
    return {
        "n": len(counts),
        "max_simultaneous": max(counts.values()),
        "ticks_2plus": len(two_plus),
        "two_block_ratio": round(len(two_plus) / len(counts), 4),
        "co_visible_total_s": round(len(two_plus) * TICK, 2),
        "want_blocks": max((wt for _sh, wt, _av in want_shown.values()), default=0),
        "trim_ticks": len(trimmed),
        "trim_ratio": round(len(trimmed) / max(1, len(want_shown)), 4),
        "shown_min": min((sh for sh, _wt, _av in want_shown.values()), default=0),
        "empty_ticks": len(empty_ticks),
        "empty_max_s": round(longest * TICK, 2),
        "segments_seen": len(seg_ticks),
        "min_visible_s": round(min((c * TICK for c in seg_ticks.values()), default=0), 2),
        "flash_segments": len(flash),
    }


def handover(snapshots: list[dict], ticks: list[float]) -> dict:
    """字幕条上「上一句 → 下一句」是怎么换的。

    只看**可见的拍**：把一个段的可见拍集合与下一个段的可见拍集合比。

    * ``overlap`` —— 两段同屏过（读者有对照）
    * ``replace`` —— 无缝替换：上一段最后一个可见拍的下一拍，正好是下一段的第一个可见拍
    * ``gap``     —— 中间有空拍（屏幕上什么都没有）

    旧版用"最后采样点 − 首次采样点"，无缝替换会算出 −40ms，被误读成"断档"。
    """
    vis: dict[int, set[int]] = {}
    for s in snapshots:
        if s["view"] != "overlay" or s["vis"] <= VISIBLE_EPS:
            continue
        vis.setdefault(s["seg"], set()).add(int(round(s["t"] / TICK)))
    order = sorted(vis, key=lambda seg: min(vis[seg]))
    overlap: list[float] = []
    replace: list[float] = []
    gap: list[float] = []
    for a, b in zip(order, order[1:]):
        ta, tb = vis[a], vis[b]
        both = ta & tb
        if both:
            overlap.append(round(len(both) * TICK, 2))
            continue
        last_a, first_b = max(ta), min(tb)
        if first_b == last_a + 1:
            replace.append(0.0)
        else:
            gap.append(round((first_b - last_a - 1) * TICK, 2))
    reappear = 0
    for seg, ts in vis.items():
        idxs = sorted(ts)
        if any(b - a > 1 for a, b in zip(idxs, idxs[1:])):
            reappear += 1
    out = {
        "segments": len(order),
        "overlap_count": len(overlap),
        "overlap_total_s": round(sum(overlap), 2),
        "overlap_max_s": max(overlap) if overlap else 0.0,
        "overlap_median_s": sorted(overlap)[len(overlap) // 2] if overlap else 0.0,
        "replace_count": len(replace),
        "gap_count": len(gap),
        "gap_max_s": max(gap) if gap else 0.0,
        "reappear_count": reappear,
    }
    if overlap:
        xs = sorted(overlap)
        out["overlap_p50_s"] = xs[len(xs) // 2]
        out["overlap_max_s"] = xs[-1]
    return out


def summarize(snapshots: list[dict], ticks: list[float], events: list[dict]) -> dict:
    """从逐拍快照算全部指标。**纯函数**，不依赖 Qt，便于单测。"""
    series = fold(snapshots)
    sealed_at = {int(e["seg_id"]): float(e["t"]) for e in events if e["kind"] == "sealed"}
    per_view: dict[str, dict] = {}

    for view in VIEWS:
        keys = [k for k in series if k[0] == view]
        stats = {
            ch: {"rewrite": 0, "rewrite_chars": 0, "added_chars": 0,
                 "shrink": 0, "append": 0, "max_rewrite_chars": 0}
            for ch in ("src", "dst")
        }
        buckets: dict[str, list[int]] = {
            b: [] for b in ("visible", "visible_settled", "op", "scroll",
                            "offscreen", "content_only")
        }
        sealed_moves = 0
        dwell: list[float] = []
        clip_ticks = clip_total = outside_ticks = overlap_ticks = 0
        vis_blocks = vis_sum = 0

        for k in keys:
            pts = series[k]
            # 展示槽位存续区间：同一 `(视图, 段, 块号)` 首末快照之差。
            # **不是有效阅读时间**——期间块里的文字可能被改写、槽位也可能被复用。
            dwell.append(pts[-1]["t"] - pts[0]["t"])
            for prev, cur in zip(pts, pts[1:]):
                for ch in ("src", "dst"):
                    kind, changed, added = classify_change(prev[ch], cur[ch])
                    if kind == "same":
                        continue
                    st = stats[ch]
                    st[kind] = st.get(kind, 0) + 1
                    if kind == "rewrite":
                        st["rewrite_chars"] += changed
                        st["max_rewrite_chars"] = max(st["max_rewrite_chars"], changed)
                    else:
                        st["added_chars"] += added
                bucket = _jump_bucket(prev, cur)
                if bucket:
                    dy = abs(cur["y_view"] - prev["y_view"])
                    buckets[bucket].append(dy)
                    # 当前句自己长高把下面的块推下去是必然的；**已说完的块还在动**才是
                    # "历史被重排"，单列一档当验收口径。
                    if bucket == "visible" and not cur.get("active"):
                        buckets["visible_settled"].append(dy)
                    if bucket in ("visible", "op") and sealed_at.get(cur["seg"], 1e9) <= cur["t"]:
                        sealed_moves += 1

        for s_ in snapshots:
            if s_["view"] != view:
                continue
            clip_total += 1
            clip_ticks += bool(s_.get("clip"))
            outside_ticks += bool(s_.get("outside"))
            overlap_ticks += bool(s_.get("overlap"))
            vis_blocks += 1
            vis_sum += s_["vis"] > VISIBLE_EPS

        out: dict = {
            "blocks": len(keys),
            "jump": _bucket_stats(buckets),
            "jump_visible_count": len(buckets["visible"]),
            "jump_visible_settled": len(buckets["visible_settled"]),
            "jump_sealed_moves": sealed_moves,
            "dwell_avg_s": round(sum(dwell) / len(dwell), 2) if dwell else 0.0,
            "dwell_min_s": round(min(dwell), 2) if dwell else 0.0,
            "clip_rate": round(clip_ticks / max(1, clip_total), 4),
            "outside_rate": round(outside_ticks / max(1, clip_total), 4),
            "overlap_rate": round(overlap_ticks / max(1, clip_total), 4),
            # 可见块占比：防止"把内容藏起来让跳动变少"这种假优化
            "visible_block_ratio": round(vis_sum / max(1, vis_blocks), 4),
        }
        for ch, st in stats.items():
            out[ch] = {
                **st,
                "change_events": st["append"] + st["shrink"] + st["rewrite"],
                "rewrite_ratio": round(
                    st["rewrite_chars"] / max(1, st["rewrite_chars"] + st["added_chars"]), 4
                ),
            }
        per_view[view] = out

    hidden: list[int] = []
    seen_segs: set[int] = set()
    for bucket in _by_tick(snapshots, ticks):
        seen_segs |= {s_["seg"] for s_ in bucket if s_["view"] == "panel"}
        shown = {s_["seg"] for s_ in bucket
                 if s_["view"] == "overlay" and s_["vis"] > VISIBLE_EPS}
        hidden.append(len(seen_segs - shown))

    mismatch = compared = 0
    for seg in sorted({s_["seg"] for s_ in snapshots}):
        pn = len({s_["idx"] for s_ in snapshots if s_["view"] == "panel" and s_["seg"] == seg})
        on = len({s_["idx"] for s_ in snapshots if s_["view"] == "overlay" and s_["seg"] == seg})
        if pn and on:
            compared += 1
            mismatch += pn != on

    return {
        "version": VERSION,
        "ticks": len(ticks),
        "duration_s": round(ticks[-1], 2) if ticks else 0.0,
        "panel": per_view["panel"],
        "overlay": per_view["overlay"],
        "occlusion": {
            "hidden_avg": round(sum(hidden) / len(hidden), 2) if hidden else 0.0,
            "hidden_max": max(hidden) if hidden else 0,
            "handover": handover(snapshots, ticks),
            "multi_block": multi_block(snapshots, ticks),
        },
        "cross_view": {
            "segments_compared": compared,
            "block_count_mismatch": mismatch,
            "mismatch_rate": round(mismatch / compared, 4) if compared else 0.0,
        },
        # 结构回放量不了延迟：这里只是"事件时刻 → 第一个把它显示出来的采样拍"，
        # 上限就是一个拍长。真实延迟看 `--realtime-*` 的 paint_latency。
        "sample_quantization": {
            "note": "结构回放绕过定时器，只表示采样量化差，不是 UI 延迟",
            "src": _quant(snapshots, events, "src", ("partial", "final")),
            "dst": _quant(snapshots, events, "dst", ("translation", "draft_translation")),
        },
    }


def _quant(snapshots: list[dict], events: list[dict], ch: str, kinds: tuple) -> dict:
    first_ev: dict[int, float] = {}
    for e in events:
        if e["kind"] in kinds:
            first_ev.setdefault(int(e["seg_id"]), float(e["t"]))
    first_vis: dict[int, float] = {}
    for s_ in snapshots:
        if not s_[ch] or s_["vis"] <= VISIBLE_EPS:
            continue
        if ch == "dst" and not s_["dst"].strip("… ."):
            continue
        first_vis.setdefault(s_["seg"], s_["t"])
    xs = sorted(round((first_vis[seg] - t) * 1000, 1)
                for seg, t in first_ev.items() if seg in first_vis)
    if not xs:
        return {"n": 0}
    return {
        "n": len(xs),
        "p50_ms": xs[len(xs) // 2],
        "p90_ms": xs[min(len(xs) - 1, int(len(xs) * 0.9))],
        "max_ms": xs[-1],
    }


def scroll_hold(snapshots: list[dict], ops: list[tuple[float, str]]) -> dict:
    """用户上翻之后，同一块文字在屏幕上还稳不稳。

    取"上翻后第一拍里最靠上的可见块"当锚点，逐拍找同一 `(seg, idx)`，
    统计它 `y_view` 的最大漂移。理想值 0（锚住），有值就是"读着读着自己跑了"。
    回到底部之后不计——那时跟随新内容是对的。
    """
    tops = [t for t, how in ops if how in ("top", "mid")]
    bottoms = [t for t, how in ops if how == "bottom"]
    if not tops:
        return {"n": 0}
    t0 = tops[0]
    t1 = bottoms[0] if bottoms else 10 ** 9
    panel = [s for s in snapshots if s["view"] == "panel" and t0 <= s["t"] < t1]
    if not panel:
        return {"n": 0}
    by_tick: dict[float, list[dict]] = {}
    for s in panel:
        by_tick.setdefault(s["t"], []).append(s)
    first_tick = min(by_tick)
    visible = [s for s in by_tick[first_tick] if s["vis"] > VISIBLE_EPS]
    if not visible:
        return {"n": 0}
    # 取**视口中线**附近那块：最顶上那块在 scroll=0 时天然不动，选它等于没测
    mid = max(s["y_view"] + s["h"] / 2 for s in visible) / 2
    anchor = min(visible, key=lambda s: abs(s["y_view"] + s["h"] / 2 - mid))
    key = (anchor["seg"], anchor["idx"])
    drift = []
    for t in sorted(by_tick):
        for s in by_tick[t]:
            if (s["seg"], s["idx"]) == key:
                drift.append(abs(s["y_view"] - anchor["y_view"]))
                break
    return {
        "n": len(drift),
        "anchor": {"seg": key[0], "idx": key[1]},
        "max_drift_px": max(drift) if drift else 0,
        "avg_drift_px": round(sum(drift) / len(drift), 1) if drift else 0.0,
        "drifted_ticks": sum(1 for d in drift if d),
    }


def _text_anchor_y(app, state):
    """锚点那个字现在在视口里的 y。锚不住返回 None。

    和产品里的补偿用**同一个**换算（`locate` + `_label_char_rect`），
    所以这里量的就是"补偿想钉住的那个东西"。
    """
    if state is None:
        return None
    seg, anchor, _y0, _old = state
    raw, _ = app.panel._src_raw.get(seg, ("", False))
    rows = app.panel._blocks.get(seg) or []
    blocks = [r.src.text() for r in rows]
    spot = anchor_mod.locate(raw, blocks, anchor)
    if spot is None or not (0 <= spot[0] < len(rows)):
        return None
    rect = _label_char_rect(rows[spot[0]].src, spot[1])
    if rect is None:
        return None
    return rows[spot[0]].src.mapTo(app.panel.scroll.viewport(), rect.topLeft()).y()


def scroll_hold_text(track: list[tuple[float, int | None]]) -> dict:
    """用户上翻之后，**同一个字**在屏幕上还稳不稳。

    `track` 是逐拍的 `(t, y)`；`y` 为 None 表示那一刻锚不上（字被改写/删掉）。
    理想值 0；有值就是"读着读着自己跑了"。
    """
    valid = [(t, y) for t, y in track if y is not None]
    if len(valid) < 2:
        return {"n": len(valid), "lost": len(track) - len(valid)}
    y0 = valid[0][1]
    drift = [abs(y - y0) for _t, y in valid]
    # 逐拍"不在原位"会把"一次位移之后一直没再动"也数成几百拍，
    # 那读起来像"一直在抖"。真正该数的是**动了几下**。
    steps = [abs(b[1] - a[1]) for a, b in zip(valid, valid[1:])]
    return {
        "n": len(valid),
        "lost": len(track) - len(valid),
        "max_drift_px": max(drift),
        "avg_drift_px": round(sum(drift) / len(drift), 1),
        "drifted_ticks": sum(1 for d in drift if d),
        "change_count": sum(1 for x in steps if x),
        "max_step_px": max(steps) if steps else 0,
    }


def _by_tick(snapshots: list[dict], ticks: list[float]) -> list[list[dict]]:
    buckets: dict[float, list[dict]] = {t: [] for t in ticks}
    for s in snapshots:
        buckets.setdefault(s["t"], []).append(s)
    return [buckets[t] for t in ticks]


# --------------------------------------------------------------------- 回放
def load_script(path: Path) -> list[dict]:
    """读事件流。

    **只按时间稳定排序，不再按事件种类重排**：同一毫秒里 partial 与 final 的先后
    是抓取时真实发生的顺序，重排会改变"先占位还是先定稿"，测出来的改写次数就变了。
    """
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    out.sort(key=lambda r: r["t"])      # Python 排序稳定，等时刻保持文件顺序
    return out


def _resize_plan(app, with_width: bool = True):
    """固定脚本里的缩放/字号动作。时间点写死，保证可复现。

    `with_width=False` 时跳过 12s/20s 的宽度切换：那两个动作会在中途把用户
    指定的宽度改回 720/1536，做"宽度单变量"对照时必须关掉，否则所有组跑的是
    同一条宽度时间线（这一版之前就是这样，八组数字完全一样）。
    """
    def narrow():
        app.cfg.ui.overlay_width = 720
        app.overlay.apply_ui_settings()

    def widen():
        app.cfg.ui.overlay_width = 1536
        app.overlay.apply_ui_settings()

    def font_up():
        app.cfg.ui.overlay_font_px = 40
        app.overlay.apply_ui_settings()

    def font_down():
        app.cfg.ui.overlay_font_px = 31
        app.overlay.apply_ui_settings()

    ops = [
        ("字号→40", 28.0, font_up),
        ("字号→31", 34.0, font_down),
    ]
    if with_width:
        ops = [("overlay→720", 12.0, narrow), ("overlay→1536", 20.0, widen)] + ops
    return ops


def apply_script(app, script: list[dict], seg_offset: int = 0, shots: Path | None = None,
                 scroll_ops: list[tuple[float, str]] | None = None,
                 resize_ops=None):
    """结构回放：按拍投递 + 立即刷新 + 读几何。

    返回 `(逐拍快照, 拍时间, 事件, 字位跟踪)`；最后一项是上翻之后逐拍的
    "那个字在屏幕上的 y"（见 `scroll_hold_text`）。
    """
    from echobridge.events import Event

    panel, overlay = app.panel, app.overlay
    end = max((e["t"] for e in script), default=0.0) + 0.6
    ticks = [round(k * TICK, 3) for k in range(int(end / TICK) + 1)]
    snapshots: list[dict] = []
    idx = 0
    active: int | None = None
    text_anchor = None
    track: list[tuple[float, int | None]] = []
    plan = _resize_plan(app) if resize_ops is None else resize_ops

    for t in ticks:
        touched = False
        op: str | None = None
        while idx < len(script) and script[idx]["t"] <= t:
            e = script[idx]
            idx += 1
            if not e.get("text") and e["kind"] not in ("sealed",):
                continue
            ev = Event(kind=e["kind"], seg_id=int(e["seg_id"]) + seg_offset,
                       text=e.get("text", ""), t=t, meta=dict(e.get("meta") or {}))
            panel.apply_event(ev)
            overlay.apply_event(ev)
            if e["kind"] in ("partial", "final"):
                active = int(e["seg_id"]) + seg_offset
            touched = True

        for name, at, fn in plan:
            if abs(t - at) < TICK / 2:
                fn()
                op = name
                touched = True

        # 模拟用户翻页：上翻之后不许被拉回；回到底部后恢复跟随
        for at, how in (scroll_ops or []):
            if abs(t - at) < TICK / 2:
                bar = panel.scroll.verticalScrollBar()
                if how == "top":
                    bar.setValue(0)
                elif how == "mid":
                    bar.setValue(int(bar.maximum() * 0.4))
                else:
                    bar.setValue(bar.maximum())
                if how in ("top", "mid"):
                    # 上翻的那一刻记下"视口最上面那个字"，之后逐拍看它跑没跑
                    text_anchor = panel._viewport_anchor()
                else:
                    text_anchor = None
                touched = True

        if touched:
            _flush(app)
        if text_anchor is not None and t >= (scroll_ops[0][0] if scroll_ops else 0):
            track.append((t, _text_anchor_y(app, text_anchor)))
        if _shots_at(shots, t):
            _grab(app, shots, t)
        snapshots.extend(_snapshot(app, t, active, op))
    return snapshots, ticks, script, track


def _shots_at(dir_: Path | None, t: float) -> bool:
    return bool(dir_) and any(abs(t - at) < TICK / 2 for at in (4.0, 12.4, 24.0))


def _grab(app, dir_: Path, t: float) -> Path:
    """截图。两条都不能用 `QWidget.grab()`：

    * 字幕条是半透明无边框窗（`WA_TranslucentBackground`），`grab()` 会把前后两帧
      叠在一起，看上去像"两行字压着"——那是截图假象，同一时刻的控件几何并不重叠；
    * 主面板包着 `QScrollArea`，整个窗口 `render()` 会把滚动区里的子控件**重复绘制**
      一遍。

    所以主面板**逐块合成**：每个 `SegmentItem` 单独 render 到自己的 y 上。
    这是**内容样例**，不能代替视口证据（视口坐标另记在快照里）。
    """
    items = [i for i in app.panel._flat if i.isVisible()]
    w = app.panel.scroll.widget()
    height = max(1, max((i.geometry().bottom() for i in items), default=0) + 1)
    pm = QPixmap(w.width(), min(height, 2400))
    pm.fill(QColor("#ffffff"))
    painter = QPainter(pm)
    for item in items:
        g = item.geometry()
        if g.y() >= pm.height():
            break
        item.render(painter, QPoint(0, g.y()))
    painter.end()
    path = dir_ / f"t{t:05.2f}_stream.png"
    pm.save(str(path))

    ov = QPixmap(app.overlay.size())
    ov.fill(Qt.GlobalColor.transparent)
    app.overlay.render(ov)
    ov.save(str(dir_ / f"t{t:05.2f}_overlay.png"))
    return path


def _flush(app) -> None:
    """把定时器该做的事立刻做掉：结构回放里"一拍"= 一次确定的刷新。"""
    app.panel._flush_dirty()
    app.overlay._flush_dirty()
    app.overlay._flush_layout()
    app.app.processEvents()


def _snapshot(app, t: float, active: int | None = None, op: str | None = None) -> list[dict]:
    panel, overlay = app.panel, app.overlay
    # **必须先强制布局收敛再读几何**：`processEvents()` 之后仍可能是"半算完"的状态，
    # 读到的 y 比最终值小几十像素，于是下一拍又"跳回去"——那是假的。
    # 实测 750 拍里有 6 拍会这样，足够制造几十次幽灵跳动。
    panel.stream.activate()
    overlay.box.activate()
    scroll = panel.scroll.verticalScrollBar()
    viewport = panel.scroll.viewport()
    text_width = panel._text_width()
    out: list[dict] = []

    for item in panel._flat:
        if not item.isVisible():
            continue
        g = item.geometry()
        y_view = item.mapTo(viewport, QPoint(0, 0)).y()
        out.append(_row(
            t, "panel", item.seg_id, panel._blocks.get(item.seg_id, []).index(item),
            item.src.text(), item.dst.text(),
            y_content=g.y(), y_view=y_view, h=g.height(), w=g.width(),
            vis=_visible_ratio(y_view, g.height(), viewport.height()),
            clip=_clipped(item.src, g.width()) or _clipped(item.dst, g.width()),
            outside=y_view + g.height() > viewport.height(),
            overlap=False, active=item.seg_id == active, op=op,
            scroll=scroll.value(), scroll_max=scroll.maximum(),
            scroll_visible=scroll.maximum() > 0, text_width=text_width,
        ))

    rects = []
    for row in overlay._flat:
        if id(row) not in overlay._visible_ids:
            continue
        g = row.geometry()
        y_view = row.mapTo(overlay, QPoint(0, 0)).y()
        rects.append(g)
        out.append(_row(
            t, "overlay", row.seg_id, overlay._blocks.get(row.seg_id, []).index(row),
            row.src.text(), row.dst.text(),
            y_content=g.y(), y_view=y_view, h=g.height(), w=g.width(),
            vis=_visible_ratio(y_view, g.height(), overlay.height() - 1),
            clip=_clipped(row.src, g.width()) or _clipped(row.dst, g.width()),
            outside=y_view + g.height() > overlay.height() - 1,
            overlap=_hits_buttons(overlay, g), active=row.seg_id == active, op=op,
            scroll=0, scroll_max=0, scroll_visible=False, text_width=overlay._content_width,
            # 受高度预算裁到几块 / 配置要几块——「两块能不能稳定保留」就看这两个数
            shown=overlay._shown, want=overlay.history, avail=len(overlay._flat),
        ))

    for i in range(len(rects)):
        for j in range(i + 1, len(rects)):
            if rects[i].intersects(rects[j]):
                for rec in out:
                    if rec["view"] == "overlay":
                        rec["overlap"] = True
    return out


def _visible_ratio(y: int, h: int, viewport_h: int) -> float:
    if h <= 0 or viewport_h <= 0:
        return 0.0
    top = max(0, y)
    bottom = min(viewport_h, y + h)
    return max(0.0, (bottom - top) / h)


def _row(t, view, seg, idx, src, dst, y_content, y_view, h, w, vis, clip, outside,
         overlap, active, op, scroll, scroll_max, scroll_visible, text_width,
         shown=None, want=None, avail=None) -> dict:
    return {
        "t": t, "view": view, "seg": int(seg), "idx": int(idx),
        "src": src, "dst": dst,
        "y_content": int(y_content), "y_view": int(y_view),
        "h": int(h), "w": int(w), "vis": round(float(vis), 3),
        "clip": bool(clip), "outside": bool(outside), "overlap": bool(overlap),
        "active": bool(active), "op": op,
        "scroll": int(scroll), "scroll_max": int(scroll_max),
        "scroll_visible": bool(scroll_visible), "text_width": int(text_width),
        # 两块策略的两个关键数：配置要几块、预算裁完实留几块
        "shown": None if shown is None else int(shown),
        "want": None if want is None else int(want),
        "avail": None if avail is None else int(avail),
    }


def _clipped(lab, width: int) -> bool:
    """标签被钉的高度 < 这个宽度实际需要的高度 → 末行被裁。"""
    if not lab.text() or not lab.isVisible():
        return False
    return lab.height() < lab.heightForWidth(max(40, width)) - 1


def _hits_buttons(overlay, g) -> bool:
    from PySide6.QtCore import QRect

    r = QRect(g)
    for btn in (getattr(overlay, "btn_back", None), getattr(overlay, "btn_run", None)):
        if btn is None or not btn.isVisible():
            continue
        if r.intersects(QRect(btn.geometry())):
            return True
    return False


# --------------------------------------------------------------------- 实时回放
class Dispatch:
    """一次**可见更新**的配对生命周期。

    "一次投递"和"一次可见更新"不是一回事：
    * 同一次刷写会把一句话摊成好几块，`set_source` 被连调多次——这些块是**同时出现的内容**，
      不是彼此的"新版本"，必须合成一条记录；
    * 反过来，同一条通道连着来两次 partial 时，前一次确实会被后一次取代、屏幕上一次都没画。

    所以：同一个批次内的写合并；跨批次才谈取代。来源也分开记：
    `origin="event"` 才有事件起点，`origin="update"`（比如窗口缩放、只改原文却重写旧译文）
    只进账目，**不进事件延迟**。
    """

    __slots__ = ("id", "view", "seg", "ch", "origin", "event_at", "update_at",
                 "changed", "batch", "state", "paint_at", "note")

    def __init__(self, id_: int, view: str, seg: int, ch: str, origin: str,
                 event_at: float | None, update_at: float, batch: int) -> None:
        self.id = id_
        self.view = view
        self.seg = seg
        self.ch = ch
        self.origin = origin
        self.event_at = event_at
        self.update_at = update_at
        self.changed: dict[int, str] = {}
        self.batch = batch
        self.state = "open"
        self.paint_at: float | None = None
        self.note = ""

    @property
    def at(self) -> float:
        """计时起点：有事件就用事件时刻，否则退到控件更新时刻。"""
        return self.event_at if self.event_at is not None else self.update_at

    def key(self) -> tuple[str, int, str]:
        return self.view, self.seg, self.ch

    def as_dict(self, base: float | None = None) -> dict:
        def rel(x):
            return None if x is None else round((x - (base or 0.0)) * 1000, 2)

        return {
            "id": self.id, "view": self.view, "seg": self.seg, "ch": self.ch,
            "origin": self.origin, "batch": self.batch, "state": self.state,
            "changed_blocks": sorted(self.changed),
            "event_ms": rel(self.event_at), "update_ms": rel(self.update_at),
            "paint_ms": rel(self.paint_at),
            "event_to_paint_ms": (round((self.paint_at - self.at) * 1000, 2)
                                  if self.paint_at is not None else None),
            "note": self.note,
        }


class PaintProbe(QObject):
    """配对「一次可见更新 → 它对应的那次自然绘制」。

    闭合条件（缺一不可）：
    1. 绘制发生在这次更新之后；
    2. 画的是**这次改过的某一块**；
    3. 那一块此刻的文本**正好等于这次写进去的**。

    同批次的多块写合并成一条（`changed` 里可能有多个块号），
    最先画出来的那一块就算这条记录闭合——这正是"行首次可见文字绘制"。
    """

    def __init__(self, owners: dict | None = None) -> None:
        super().__init__()
        self.owners = owners or {}
        self.open: dict[tuple[str, int, str], Dispatch] = {}
        self.all: list[Dispatch] = []
        self.stale: list[dict] = []
        self.skipped: list[dict] = []
        self.paints = 0
        self.ignored = 0
        self._suspend = 0
        self._seq = 0
        self.base = 0.0
        #: 事件已到、控件还没被写
        self.pending_event: dict[tuple[str, int, str], float] = {}
        #: 每条待处理登记的身份。结案只能清**本次投递自己建的**那几条：
        #: 用全局"有没有新记录"来判会把别的行正在等 50ms 刷新的 partial 一起清掉。
        self._tok = 0
        self._tok_of: dict[tuple[str, int, str], int] = {}
        self._tok_key: dict[int, tuple[str, int, str]] = {}
        self.batch = 0
        self._batch_depth = 0

    # ---- 批次：一次刷写 = 一次可见更新 ---------------------------------
    def begin_batch(self) -> None:
        self._batch_depth += 1
        if self._batch_depth == 1:
            self.batch += 1

    def end_batch(self) -> None:
        self._batch_depth = max(0, self._batch_depth - 1)

    # ---- 事件登记（必须早于控件更新）-----------------------------------
    def note_event(self, view: str, seg: int, ch: str, at: float) -> int | None:
        """记下事件时刻，返回**本次登记的身份**（没有新建则 None）。

        同一条通道连着来两次 partial 时，只保留**最早**那个起点——那才是"这段文字
        第一次开始变"的时刻。第二次不新建登记，也就不拥有它，结案时不许清。

        旧版在这里就写 `first_event`，结果是：字幕条一开始还没显示这一段，
        事件时刻照样被记下、又没有对应绘制，行级延迟被算成 279ms / 493ms 那种假数。
        """
        key = (view, int(seg), ch)
        if key in self.pending_event:
            self.pending_event[key] = min(self.pending_event[key], at)
            return None
        self._tok += 1
        self.pending_event[key] = at
        self._tok_of[key] = self._tok
        self._tok_key[self._tok] = key
        return self._tok

    def _forget(self, key: tuple[str, int, str]) -> None:
        tok = self._tok_of.pop(key, None)
        if tok is not None:
            self._tok_key.pop(tok, None)

    def drop_event(self, view: str, seg: int, ch: str, why: str, token: int) -> None:
        """撤销登记。**必须给本次投递的 token**。

        重复 partial 不会产生新 token，也就不该撤销任何东西——第一次那条登记仍要
        等 50ms 刷新。旧版无条件 `pop` 会把别人的登记一起删掉，事件来源就丢了。
        """
        key = (view, int(seg), ch)
        if self._tok_of.get(key) != token:
            self.skipped.append({"view": view, "seg": seg, "ch": ch,
                                 "reason": "not_owned_by_this_dispatch"})
            return
        self.pending_event.pop(key, None)
        self._forget(key)
        self.skipped.append({"view": view, "seg": seg, "ch": ch, "reason": why})

    def unconsumed(self) -> list[dict]:
        return [{"view": v, "seg": sg, "ch": c, "reason": "event_without_update"}
                for (v, sg, c) in self.pending_event]

    # ---- 控件更新登记 --------------------------------------------------
    def note_update(self, view: str, seg: int, ch: str, idx: int, text: str) -> Dispatch | None:
        key = (view, int(seg), ch)
        now = time.perf_counter()
        cur = self.open.get(key)
        # 同一批次里同一条通道的多次写 = 同一次可见更新，合并
        if cur is not None and cur.batch == self.batch and cur.state == "open":
            cur.changed[idx] = text
            cur.update_at = now
            return cur
        if not text.strip():
            self.skipped.append({"view": view, "seg": seg, "ch": ch, "reason": "empty_text"})
            return None
        at = self.pending_event.pop(key, None)
        if at is not None:
            self._forget(key)         # 这条登记已经被消费，身份作废
        origin = "event" if at is not None else "update"
        if cur is not None and cur.state == "open":
            # 跨批次：前一次还没画出来就被新内容盖掉，这才是"被取代"
            cur.state = "superseded"
            cur.note = f"被 #{self._seq + 1} 取代"
        self._seq += 1
        d = Dispatch(self._seq, view, int(seg), ch, origin, at, now, self.batch)
        d.changed[idx] = text
        self.open[key] = d
        self.all.append(d)
        return d

    def settle_after(self, tokens: list[int], immediate: bool) -> None:
        """`apply_event` 之后收尾：本次投递建的登记若一块都没写，就说明没有可见变化。

        **只清自己那几条**。用"这次有没有新增记录"（全局 `_seq`）来判是错的：
        行 2 来一条无变化的译文事件时，行 1 正在等 50ms 刷新的 partial 会被一并清掉，
        之后行 1 的原文更新就丢了事件来源——样本被静默吞掉。

        partial 例外——它要等 50ms 批处理，此刻还没写是正常的，事件时刻必须留着。
        """
        if not immediate:
            return
        for tok in tokens:
            key = self._tok_key.get(tok)
            if key is None or self._tok_of.get(key) != tok:
                continue          # 已被后续事件接管 / 已经被更新消费
            self.pending_event.pop(key, None)
            self._forget(key)
            self.skipped.append({"view": key[0], "seg": key[1], "ch": key[2],
                                 "reason": "no_visible_change"})

    def suspend(self) -> None:
        self._suspend += 1

    def resume(self) -> None:
        self._suspend = max(0, self._suspend - 1)

    # ---- 识别绘制属于谁 -----------------------------------------------
    def _identify(self, obj):
        name = getattr(obj, "objectName", lambda: "")().lower()
        if "src" in name:
            ch = "src"
        elif "dst" in name:
            ch = "dst"
        else:
            return None
        if not getattr(obj, "isVisible", lambda: True)():
            return None
        text = getattr(obj, "text", lambda: "")() or ""
        if not text.strip():
            return None
        parent = obj.parent()
        for _ in range(5):
            if parent is None:
                return None
            cls = parent.__class__.__name__
            seg = getattr(parent, "seg_id", None)
            if seg is not None and cls in ("SegmentItem", "SubtitleRow"):
                view = "panel" if cls == "SegmentItem" else "overlay"
                owner = self.owners.get(view)
                idx = -1
                if owner is not None:
                    rows = owner._blocks.get(int(seg)) or []
                    try:
                        idx = rows.index(parent)
                    except ValueError:
                        idx = -1
                return view, int(seg), ch, idx, text
            parent = parent.parent()
        return None

    def eventFilter(self, obj, ev) -> bool:  # noqa: N802
        if self._suspend or ev.type() != QEvent.Type.Paint:
            return False
        who = self._identify(obj)
        if who is None:
            self.ignored += 1
            return False
        view, seg, ch, idx, text = who
        d = self.open.get((view, seg, ch))
        if d is None:
            self.ignored += 1
            return False
        if idx not in d.changed:
            self.stale.append({"dispatch": d.id, "view": view, "seg": seg, "ch": ch,
                               "idx": idx, "reason": "unchanged_block"})
            return False
        if text != d.changed[idx]:
            self.stale.append({"dispatch": d.id, "view": view, "seg": seg, "ch": ch,
                               "idx": idx, "reason": "old_text"})
            return False
        d.state = "painted"
        d.paint_at = time.perf_counter()
        self.paints += 1
        self.open.pop((view, seg, ch), None)
        return False


def _stat(xs: list[float]) -> dict:
    if not xs:
        return {"n": 0}
    xs = sorted(xs)
    return {"n": len(xs), "p50_ms": xs[len(xs) // 2],
            "p90_ms": xs[min(len(xs) - 1, int(len(xs) * 0.9))],
            "max_ms": xs[-1], "values": xs}


def summarize_dispatch(probe: PaintProbe, still_visible=None) -> dict:
    """核对账目 + 两条延迟口径，**每条路径都查负值**。

    * `dispatch_latency`：逐条事件来源的更新，事件 → 首次绘制；
    * `row_first`：**行首次可见文字绘制代理**——每个 `(视图,段,通道)` 只取最早那一次，
      样本数是"行数"，另给未配对行数。这条才是对外的延迟口径。

    `origin="update"` 的记录（缩放、只改原文却重写旧译文）只进账目，不进任何延迟。
    """
    counts = {"registered": len(probe.all), "painted": 0, "superseded": 0, "open": 0,
              "event_origin": 0, "update_origin": 0}
    per: dict[str, dict[str, list[float]]] = {v: {"src": [], "dst": []} for v in ("panel", "overlay")}
    negatives: list[dict] = []

    for d in probe.all:
        counts[d.state] = counts.get(d.state, 0) + 1
        counts["event_origin" if d.origin == "event" else "update_origin"] += 1
        if d.state != "painted" or d.paint_at is None or d.origin != "event":
            continue
        ms = round((d.paint_at - d.at) * 1000, 2)
        if ms < 0:
            negatives.append({"scope": "dispatch", "id": d.id, "view": d.view,
                              "seg": d.seg, "ch": d.ch, "ms": ms})
            continue
        per[d.view][d.ch].append(ms)

    # 行级：**行首次可见文字绘制**——每个 `(视图,段,通道)` 取最早画出来的那次事件来源更新，
    # 用它自己的事件时刻算。不能拿"第一次事件"配"第一次绘制"：
    # 中间那几条可能被取代、一次都没上屏，会把延迟算成几百毫秒的假数。
    rows: dict[str, dict[str, list[float]]] = {v: {"src": [], "dst": []} for v in ("panel", "overlay")}
    best: dict[tuple[str, int, str], tuple[float, float]] = {}
    seen_keys: set[tuple[str, int, str]] = set()
    for d in probe.all:
        if d.origin != "event":
            continue
        key = (d.view, d.seg, d.ch)
        seen_keys.add(key)
        if d.state != "painted" or d.paint_at is None:
            continue
        if key not in best or d.paint_at < best[key][0]:
            best[key] = (d.paint_at, d.paint_at - d.at)

    unpaired: list[dict] = []
    for key in sorted(seen_keys):
        if key not in best:
            unpaired.append({"view": key[0], "seg": key[1], "ch": key[2]})
            continue
        _paint, delta = best[key]
        ms = round(delta * 1000, 2)
        if ms < 0:
            negatives.append({"scope": "row", "view": key[0], "seg": key[1], "ch": key[2], "ms": ms})
            continue
        rows[key[0]][key[2]].append(ms)

    unclosed = [d.as_dict(probe.base) for d in probe.all if d.state == "open"]
    unconsumed = probe.unconsumed()
    if still_visible is not None:
        for rec in unclosed:
            rec["still_visible"] = bool(still_visible(rec["view"], rec["seg"]))
        for rec in unconsumed:
            rec["still_visible"] = bool(still_visible(rec["view"], rec["seg"]))

    return {
        "counts": counts,
        "dispatch_latency": {v: {ch: _stat(xs) for ch, xs in chs.items()} for v, chs in per.items()},
        "row_first": {v: {ch: _stat(xs) for ch, xs in chs.items()} for v, chs in rows.items()},
        "row_first_unpaired": unpaired,
        "negative": negatives,
        "stale": probe.stale[:10],
        "stale_count": len(probe.stale),
        "skipped": probe.skipped[:10],
        "skipped_count": len(probe.skipped),
        "unconsumed_events": unconsumed[:10],
        "unclosed": unclosed[:10],
        "dispatch_table": [d.as_dict(probe.base) for d in probe.all],
    }


def clip_band(y: int, h: int, top: int, viewport_h: int) -> tuple[int, int] | None:
    """内容坐标里的一块，在视口里落在哪一段。返回 `(视口 y, 可见高度)`；完全在外返回 None。

    单独抽出来是为了能测"滚到 4000px 以外"这种位置——旧实现按内容高度建图再裁，
    内容一长就建不出图，只能截前 4000px。
    """
    vy = y - top
    if vy >= viewport_h or vy + h <= 0:
        return None
    return vy, h


def _panel_viewport_pixmap(app) -> QPixmap:
    """主面板**真实视口**的画面。

    **画布就是视口大小**，按每块映射到视口的位置逐块绘制，相交才画、超出自然裁掉。
    旧实现先按内容高度建图再裁切：内容超过 4000px 就截断，长历史下根本取不到
    用户正在看的那一段；空内容时还会得到 1px 高的图。
    """
    viewport = app.panel.scroll.viewport()
    w, h = max(1, viewport.width()), max(1, viewport.height())
    pm = QPixmap(w, h)
    pm.fill(QColor("#ffffff"))
    top = app.panel.scroll.verticalScrollBar().value()
    painter = QPainter(pm)
    for item in app.panel._flat:
        if not item.isVisible():
            continue
        g = item.geometry()
        band = clip_band(g.y(), g.height(), top, h)
        if band is None:
            continue
        vy, _vh = band
        painter.save()
        painter.setClipRect(0, max(0, vy), w, min(h, vy + g.height()) - max(0, vy))
        item.render(painter, QPoint(0, vy))
        painter.restore()
    painter.end()
    return pm


def _view_text(app, view: str, seg: int, ch: str) -> str:
    """某个视图里，这一段的某个通道**当前应有的全文**。

    必须读 `_src_raw` / `_dst_raw` 而不是标签：
    主面板与字幕条的 partial 走 50ms 脏标记批处理，投递那一刻标签还没更新。
    拿标签比对会得出"没变化"，于是永远不登记（旧版 src 一直 0 样本就是这个）。
    """
    owner = app.panel if view == "panel" else app.overlay
    raw = owner._src_raw if ch == "src" else owner._dst_raw
    item = raw.get(seg)
    return item[0] if item else ""


def _overlay_shows(app, seg: int) -> bool:
    return any(
        id(row) in app.overlay._visible_ids for row in app.overlay._blocks.get(seg, [])
    )


#: 当前正在观测的探针。钩子只装一次，靠这个指针切换——
#: 旧实现每次回放都重新 `setattr`，包装会一层层套上去（第 N 次回放记 N 遍）。
_ACTIVE: "PaintProbe | None" = None
_HOOKED = False


def install_update_hooks(probe: "PaintProbe") -> None:
    """把「文字真的被写进控件」这件事接出来，并给每次刷写打批次号。

    为什么要钩子而不是只看事件/绘制：
    * 看事件不够——partial 先进 50ms 批处理，投递那一刻标签还没变；
    * 看绘制也不够——一次绘制可能对应好几次投递。

    `set_source` / `set_target` 是标签文本被改写的唯一入口；`_reflow` 是一次刷写的边界。
    批次号让"同一句话摊成几块"的多写合成一条记录，而不是互相标成"被取代"。
    """
    global _ACTIVE, _HOOKED
    _ACTIVE = probe
    if _HOOKED:
        return

    from echobridge.ui.overlay import Overlay, SubtitleRow
    from echobridge.ui.panel import ControlPanel, SegmentItem

    def wrap_setter(cls, method: str, view: str, ch: str) -> None:
        orig = getattr(cls, method)

        def patched(self, text, *a, **kw):
            label = self.src if ch == "src" else self.dst
            before = label.text()
            orig(self, text, *a, **kw)
            after = label.text()
            probe_ = _ACTIVE
            if probe_ is None:
                return
            if after == before:
                # 文字没变（典型：只改了原文，译文仍被重写一遍旧内容）——
                # 这不会产生"新内容上屏"，登记它只会造出配不上的记录
                probe_.skipped.append({"view": view, "seg": int(self.seg_id), "ch": ch,
                                       "reason": "same_text"})
                return
            owner = probe_.owners.get(view)
            idx = -1
            if owner is not None:
                rows = owner._blocks.get(int(self.seg_id)) or []
                try:
                    idx = rows.index(self)
                except ValueError:
                    idx = -1
            if idx < 0:
                probe_.skipped.append({"view": view, "seg": int(self.seg_id), "ch": ch,
                                       "reason": "block_not_found"})
                return
            probe_.note_update(view, int(self.seg_id), ch, idx, after)

        patched.__name__ = method
        setattr(cls, method, patched)

    def wrap_batch(cls, method: str) -> None:
        orig = getattr(cls, method)

        def patched(self, *a, **kw):
            probe_ = _ACTIVE
            if probe_ is not None:
                probe_.begin_batch()
            try:
                return orig(self, *a, **kw)
            finally:
                if probe_ is not None:
                    probe_.end_batch()

        patched.__name__ = method
        setattr(cls, method, patched)

    wrap_setter(SegmentItem, "set_source", "panel", "src")
    wrap_setter(SegmentItem, "set_target", "panel", "dst")
    wrap_setter(SubtitleRow, "set_source", "overlay", "src")
    wrap_setter(SubtitleRow, "set_target", "overlay", "dst")
    # `_reflow` 在**容器**上（一次刷写 = 一次可见更新），不在行控件上
    wrap_batch(ControlPanel, "_reflow")
    wrap_batch(Overlay, "_reflow")
    _HOOKED = True


def uninstall_update_hooks() -> None:
    global _ACTIVE
    _ACTIVE = None


def _view_text(app, view: str, seg: int, ch: str) -> str:
    """某个视图里，这一段的某个通道**当前应有的全文**。

    必须读 `_src_raw` / `_dst_raw` 而不是标签：
    主面板与字幕条的 partial 走 50ms 脏标记批处理，投递那一刻标签还没更新。
    拿标签比对会得出"没变化"，于是永远不登记（旧版 src 一直 0 样本就是这个）。
    """
    owner = app.panel if view == "panel" else app.overlay
    raw = owner._src_raw if ch == "src" else owner._dst_raw
    item = raw.get(seg)
    return item[0] if item else ""


def _overlay_shows(app, seg: int) -> bool:
    return any(
        id(row) in app.overlay._visible_ids for row in app.overlay._blocks.get(seg, [])
    )


def replay_realtime(app, script: list[dict], at: float, dur: float,
                    frames: Path | None = None, fps: int = 10,
                    seg_offset: int = 0, scroll_at: list[tuple[float, str]] | None = None) -> dict:
    """按记录时刻用**真定时器**投递，不碰内部刷新函数。

    `frames` 目录里除了帧图，还会写 `frames.json`：逐帧实际时刻 + 每次投递的时刻，
    这样 73 帧不是"按 10fps 假装还原"，而是有真实时间戳可核。
    """
    from PySide6.QtCore import QEventLoop
    from echobridge.events import Event

    panel, overlay = app.panel, app.overlay
    for e in script:                     # 预热到窗口起点（这些绘制不该被计时）
        if e["t"] >= at:
            break
        ev = Event(kind=e["kind"], seg_id=int(e["seg_id"]) + seg_offset,
                   text=e.get("text", ""), meta=dict(e.get("meta") or {}))
        panel.apply_event(ev)
        overlay.apply_event(ev)
    app.app.processEvents()

    probe = PaintProbe({"panel": panel, "overlay": overlay})
    install_update_hooks(probe)
    probe.base = time.perf_counter()
    app.app.installEventFilter(probe)
    loop = QEventLoop()
    queue = [e for e in script if at <= e["t"] < at + dur]
    start = time.perf_counter()
    dispatched: list[dict] = []
    frames_meta: list[dict] = []
    scroll_log: list[dict] = []
    if frames:
        frames.mkdir(parents=True, exist_ok=True)
        for old in frames.glob("frame_*.png"):
            old.unlink()

    ticker = QTimer()
    ticker.setInterval(5)

    def _dispatch(e: dict) -> None:
        ev = Event(kind=e["kind"], seg_id=int(e["seg_id"]) + seg_offset,
                   text=e.get("text", ""), meta=dict(e.get("meta") or {}))
        now = time.perf_counter()
        ch = "src" if e["kind"] in ("partial", "final") else "dst"
        seg = int(e["seg_id"]) + seg_offset
        before = {v: _view_text(app, v, seg, ch) for v in ("panel", "overlay")}
        # **事件时刻必须先落账，再 apply_event**：译文走立即重排，`apply_event` 里就会
        # 调 `set_target`；反过来做的话，钩子先跑、拿不到事件时刻，只能记成"无来源更新"，
        # 事件时刻还会残留下来污染下一次（上一版 −2616ms 就是这么来的）。
        owned: dict[str, int] = {}
        for view in ("panel", "overlay"):
            tok = probe.note_event(view, seg, ch, now)
            if tok is not None:
                owned[view] = tok
        panel.apply_event(ev)
        overlay.apply_event(ev)
        # partial 走 50ms 批处理，这一刻没写是正常的；其它事件是立即重排，
        # 一块都没写就说明"这次事件没有可见变化"。**只结案自己建的登记**。
        probe.settle_after(list(owned.values()), immediate=e["kind"] != "partial")
        # 只撤销**本次自己新建**、且模型确实没变的那条。
        # 重复 partial 没有 token → 一条都不撤，最早的起点继续等刷新。
        for view, tok in owned.items():
            if _view_text(app, view, seg, ch) == before[view]:
                probe.drop_event(view, seg, ch, "model_unchanged", tok)
        # **不在这里判断字幕条是否显示**：投递当下第一次刷新还没跑，"尚未显示"
        # 本来就是正常状态。显示与否等刷新完成后，在汇总里按可见性标注。
        dispatched.append({
            "t_ms": round((now - start) * 1000, 2),
            "kind": e["kind"], "seg": seg, "chars": len(e.get("text", "")),
        })

    def _on_tick() -> None:
        now = time.perf_counter() - start
        while queue and queue[0]["t"] - at <= now:
            _dispatch(queue.pop(0))
        if not queue and now > dur:
            loop.quit()

    ticker.timeout.connect(_on_tick)
    ticker.start()

    grabber = None
    if frames:
        grabber = QTimer()
        grabber.setInterval(int(1000 / max(1, fps)))
        counter = {"i": 0}

        def _frame() -> None:
            probe.suspend()                       # 截图触发的绘制不能计入延迟
            marks = {}
            try:
                t0 = time.perf_counter()
                pm = QPixmap(overlay.size())
                pm.fill(Qt.GlobalColor.transparent)
                overlay.render(pm)
                t1 = time.perf_counter()
                pm.save(str(frames / f"frame_{counter['i']:04d}_overlay.png"))
                t2 = time.perf_counter()
                _panel_viewport_pixmap(app).save(
                    str(frames / f"frame_{counter['i']:04d}_panel.png"))
                t3 = time.perf_counter()
                marks = {"overlay_ms": round((t1 - t0) * 1000, 2),
                         "panel_ms": round((t3 - t2) * 1000, 2)}
            finally:
                probe.resume()
            frames_meta.append({"i": counter["i"],
                                "t_ms": round((time.perf_counter() - start) * 1000, 2),
                                "overlay_draw_ms": marks.get("overlay_ms"),
                                "panel_draw_ms": marks.get("panel_ms"),
                                "scroll": panel.scroll.verticalScrollBar().value()})
            counter["i"] += 1

        grabber.timeout.connect(_frame)
        grabber.start()

    for when, how in (scroll_at or []):
        def _do(how=how):
            bar = panel.scroll.verticalScrollBar()
            bar.setValue(0 if how == "top" else bar.maximum())
            scroll_log.append({"t_ms": round((time.perf_counter() - start) * 1000, 2),
                               "action": how, "value": bar.value()})
        QTimer.singleShot(int(when * 1000), _do)

    QTimer.singleShot(int(dur * 1000) + 200, loop.quit)
    loop.exec()
    ticker.stop()
    if grabber:
        grabber.stop()
    app.app.removeEventFilter(probe)
    uninstall_update_hooks()

    # ---- 配对：每个被登记过的 (视图,段,通道) 找它投递之后的第一次绘制 ----
    account = summarize_dispatch(
        probe, still_visible=lambda v, sg: (_overlay_shows(app, sg) if v == "overlay" else True)
    )

    if frames:
        (frames / "frames.json").write_text(
            json.dumps({"fps": fps, "window": {"from_s": at, "dur_s": dur},
                        "frames": frames_meta, "dispatched": dispatched,
                        "scroll_ops": scroll_log},
                       ensure_ascii=False, indent=1),
            encoding="utf-8",
        )

    return {
        "window": {"from_s": at, "dur_s": dur, "fps": fps, "capture": bool(frames)},
        "dispatched_events": len(dispatched),
        "paints": probe.paints,
        "ignored_paints": probe.ignored,
        "stale_paints": account["stale_count"],
        "stale_detail": account["stale"][:6],
        "skipped": account["skipped"],
        "skipped_count": account["skipped_count"],
        "unconsumed_events": account["unconsumed_events"],
        "negative": account["negative"],
        "counts": account["counts"],
        "dispatch_latency": account["dispatch_latency"],
        "row_first": account["row_first"],
        "row_first_unpaired": account["row_first_unpaired"],
        "unclosed": account["unclosed"],
        "dispatch_table": account["dispatch_table"],
        "frames": len(frames_meta),
    }


def contact_sheet(frames_dir: Path, out: Path, cols: int = 6, scale: float = 0.45) -> Path | None:
    """把帧序列拼成一张对照图（环境里没有 ffmpeg，录屏以帧序列 + 拼图呈现）。"""
    files = sorted(frames_dir.glob("frame_*.png")) if frames_dir else []
    if not files:
        return None
    sample = QPixmap(str(files[0]))
    tw, th = max(1, int(sample.width() * scale)), max(1, int(sample.height() * scale))
    rows = (len(files) + cols - 1) // cols
    sheet = QPixmap(cols * tw, rows * th)
    sheet.fill(QColor("#20242c"))
    painter = QPainter(sheet)
    for i, f in enumerate(files):
        pm = QPixmap(str(f)).scaled(tw, th, Qt.AspectRatioMode.KeepAspectRatio,
                                    Qt.TransformationMode.SmoothTransformation)
        painter.drawPixmap((i % cols) * tw, (i // cols) * th, pm)
    painter.end()
    sheet.save(str(out))
    return out


# --------------------------------------------------------------------- 装配
_FONT_FILES = (
    r"C:/Windows/Fonts/msyh.ttc",
    r"C:/Windows/Fonts/msyh.ttf",
    r"C:/Windows/Fonts/Deng.ttf",
    r"C:/Windows/Fonts/NotoSansSC-VF.ttf",
)


class _Ctx:
    """面板 + 字幕条 + 事件的轻量壳。不建 Engine，也不接任何信号。"""

    def __init__(self, cfg, qapp, panel, overlay) -> None:
        self.cfg = cfg
        self.app = qapp
        self.panel = panel
        self.overlay = overlay


def make_app(overrides: dict | None = None):
    """隔离配置 + 装字体 + 关掉落盘：基线工具绝不能改用户 config.json。

    `overrides` 只改**本进程内存里的配置副本**（`ui.history_lines` /
    `ui.overlay_width` / `ui.overlay_height`），用来做单变量对照；
    磁盘上的 `config.json` 一个字节都不动。
    """
    import shutil
    import tempfile

    from PySide6.QtGui import QFontDatabase
    from PySide6.QtWidgets import QApplication

    from echobridge.config import CONFIG_PATH, AppConfig
    from echobridge.ui.fonts import apply_ui_font
    from echobridge.ui.overlay import Overlay
    from echobridge.ui.panel import ControlPanel

    # 测试里可能已经有 QApplication（别的用例先建了），复用它；
    # 否则 Qt 会抛 "Please destroy the QApplication singleton" 。
    qapp = QApplication.instance() or QApplication(sys.argv)
    loaded = []
    for path in _FONT_FILES:
        if not Path(path).exists():
            continue
        fid = QFontDatabase.addApplicationFont(path)
        if fid >= 0:
            loaded += QFontDatabase.applicationFontFamilies(fid)
        if loaded:
            break
    family = apply_ui_font(qapp)

    tmp = Path(tempfile.mkdtemp(prefix="eb_uibase_"))
    dst = tmp / "config.json"
    if CONFIG_PATH.exists():
        shutil.copy2(CONFIG_PATH, dst)
    cfg = AppConfig.load(dst)
    cfg.save = lambda *a, **kw: None
    for key, val in (overrides or {}).items():
        if not hasattr(cfg.ui, key):
            raise SystemExit(f"未知的 ui 配置项：{key}")
        setattr(cfg.ui, key, val)

    ctx = _Ctx(cfg, qapp, ControlPanel(cfg), Overlay(cfg))
    screen = qapp.primaryScreen()
    ctx.env = {
        "font_family": family,
        "font_loaded": loaded,
        "font_families": len(QFontDatabase.families()),
        "dpi": round(screen.logicalDotsPerInch(), 1) if screen else 0,
        "screen": f"{screen.size().width()}x{screen.size().height()}" if screen else "",
        "ui": {
            "stream_font_px": cfg.ui.stream_font_px,
            "stream_block_lines": cfg.ui.stream_block_lines,
            "overlay_font_px": cfg.ui.overlay_font_px,
            "overlay_src_px": getattr(cfg.ui, "overlay_src_px", 0),
            "overlay_width": cfg.ui.overlay_width,
            "overlay_height": getattr(cfg.ui, "overlay_height", 0),
            "history_lines": cfg.ui.history_lines,
            "show_source": cfg.ui.show_source,
        },
    }
    return ctx


def reset(app) -> None:
    app.panel.show()
    app.overlay.show()
    app.app.processEvents()
    app.panel.clear_stream()
    app.panel._sealed.clear()
    app.overlay.clear()
    app.overlay._sealed.clear()
    app.panel.resize(1180, 780)
    app.overlay.resize(app.overlay.overlay_w, 267)


def freeze(path: Path, env: dict, ops: list[list]) -> dict:
    return {
        "fixture": path.name,
        "fixture_sha256": hashlib.sha256(path.read_bytes()).hexdigest()[:16],
        "tick_ms": int(TICK * 1000),
        "ops": ops,
        "env": env,
    }


def run_one(app, fixture: Path, shots: Path | None = None,
            scroll_ops: list[tuple[float, str]] | None = None,
            resize_ops=None) -> dict:
    reset(app)
    script = load_script(fixture)
    plan = _resize_plan(app) if resize_ops is None else resize_ops
    snaps, ticks, events, track = apply_script(
        app, script, shots=shots, scroll_ops=scroll_ops, resize_ops=plan
    )
    m = summarize(snaps, ticks, events)
    m["freeze"] = freeze(fixture, app.env, [[n, at] for n, at, _ in plan])
    m["events"] = len(script)
    if scroll_ops:
        m["scroll_hold"] = scroll_hold(snaps, scroll_ops)
        m["scroll_hold_text"] = scroll_hold_text(track)
        bottoms = [t for t, how in scroll_ops if how == "bottom"]
        m["scroll_probe"] = _scroll_probe(
            snaps, scroll_ops[0][0], bottoms[0] if bottoms else None
        )
    return m


def _scroll_probe(snapshots: list[dict], at: float, until: float | None = None) -> dict:
    """上翻之后、回到底部之前，自动贴底有没有把视口抢回去。"""
    end = until if until is not None else 10 ** 9
    after = [s for s in snapshots if s["view"] == "panel" and at < s["t"] < end]
    if not after:
        return {"n": 0}
    values = sorted({s["scroll"] for s in after})
    maximum = max(s["scroll_max"] for s in after)
    return {
        "n": len(after),
        "after_values": values[:6],
        "max": maximum,
        "pulled_back": bool(maximum) and any(v >= maximum - 8 for v in values),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixtures", default=str(ROOT / "docs/quality/ui_baseline/fixtures"))
    ap.add_argument("--out", default=str(ROOT / "docs/quality/ui_baseline/results"))
    ap.add_argument("--label", default="baseline")
    ap.add_argument("--shots", action="store_true")
    ap.add_argument("--scroll-probe", type=float, default=None,
                    help="在这一秒模拟用户上翻（等价于 --scroll-ops <t>:top）")
    ap.add_argument("--scroll-ops", default="",
                    help="翻页脚本，形如 60:top,90:bottom（秒）")
    ap.add_argument("--realtime-stem", default="")
    ap.add_argument("--realtime-at", type=float, default=10.0)
    ap.add_argument("--realtime-dur", type=float, default=8.0)
    ap.add_argument("--realtime-scroll", default="",
                    help="实时回放中模拟翻页，形如 top@2,bottom@6（秒）")
    ap.add_argument("--no-frames", action="store_true",
                    help="实时回放只量延迟、不截图（截图会占用界面线程，影响延迟）")
    # 单变量对照用：只改本进程内存里的配置副本，不动磁盘 config.json
    ap.add_argument("--history-lines", type=int, default=None,
                    help="覆盖 ui.history_lines（两展示块实验用，产品默认值不变）")
    ap.add_argument("--overlay-width", type=int, default=None,
                    help="覆盖 ui.overlay_width（窄窗/宽窗对照）")
    ap.add_argument("--overlay-height", type=int, default=None,
                    help="覆盖 ui.overlay_height（0=自动高度，>0=手动高度）")
    args = ap.parse_args()

    scroll_ops = []
    for part in filter(None, args.scroll_ops.split(",")):
        when, _, how = part.partition(":")
        scroll_ops.append((float(when), how.strip()))
    if args.scroll_probe is not None:
        scroll_ops.append((args.scroll_probe, "mid"))

    fixtures = sorted(Path(args.fixtures).glob("*.jsonl"))
    if not fixtures:
        print(f"没有事件流：{args.fixtures}", file=sys.stderr)
        return 2

    overrides = {}
    if args.history_lines is not None:
        overrides["history_lines"] = args.history_lines
    if args.overlay_width is not None:
        overrides["overlay_width"] = args.overlay_width
    if args.overlay_height is not None:
        overrides["overlay_height"] = args.overlay_height
    app = make_app(overrides)
    # 宽度一旦当自变量，就把脚本里的 12s/20s 宽度切换关掉（否则中途被改回去）
    resize_ops = _resize_plan(app, with_width=args.overlay_width is None)
    if args.overlay_width is not None:
        print(f"宽度固定为 {args.overlay_width}：已跳过脚本里的 12s/20s 宽度切换")
    print(f"配置：history_lines={app.cfg.ui.history_lines}"
          f" overlay={app.cfg.ui.overlay_width}×{app.cfg.ui.overlay_height or '自动'}"
          f"（磁盘 config.json 未改）")
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    results = {}
    for f in fixtures:
        shots = None
        if args.shots:
            shots = ROOT / "docs/quality/ui_baseline/shots" / f"{args.label}_{f.stem}"
            shots.mkdir(parents=True, exist_ok=True)
        m = run_one(app, f, shots, scroll_ops, resize_ops)
        results[f.stem] = m
        print(f"\n=== {f.stem}  {m['duration_s']}s / {m['ticks']} 拍 / {m['events']} 事件")
        for view in VIEWS:
            v = m[view]
            j = v["jump"]
            print(f"  {view:8s} 块 {v['blocks']:3d}  可见比 {v['visible_block_ratio']:.0%}"
                  f"  停留 {v['dwell_avg_s']:4.1f}s"
                  f"  跳动[屏上 {j['visible']['count']:3d} 次"
                  f"（历史 {j['visible_settled']['count']:3d}）/{j['visible']['avg_px']:.0f}px"
                  f" 缩放 {j['op']['count']:3d}"
                  f" 滚动 {j['scroll']['count']:3d}"
                  f" 屏外 {j['offscreen']['count']:3d}"
                  f" 仅内容 {j['content_only']['count']:3d}]"
                  f"  裁切 {v['clip_rate']:5.1%}  越界 {v['outside_rate']:5.1%}")
            for ch, name in (("src", "原文"), ("dst", "译文")):
                c = v[ch]
                print(f"           {name} 追加 {c['added_chars']:5d} 字 / {c['append']:3d} 次"
                      f"   改写 {c['rewrite_chars']:4d} 字 / {c['rewrite']:3d} 次"
                      f"（最大 {c['max_rewrite_chars']:3d}）  占比 {c['rewrite_ratio']:6.1%}")
        h = m["occlusion"]["handover"]
        mb = m["occlusion"]["multi_block"]
        print(f"  交接：同屏 {h['overlap_count']}（合计 {h['overlap_total_s']}s"
              f" 最长 {h['overlap_max_s']}s）/ 无缝替换 {h['replace_count']}"
              f" / 空拍 {h['gap_count']}（最长 {h['gap_max_s']}s）"
              f" / 旧句重现 {h['reappear_count']}  (段 {h['segments']})")
        print(f"  同屏展示块：最多 {mb['max_simultaneous']} 块"
              f"  两块的拍 {mb['ticks_2plus']}/{mb['n']}（{mb['two_block_ratio']:.1%}"
              f"，合计 {mb['co_visible_total_s']}s）"
              f"  想要 {mb['want_blocks']} 块  被预算淘汰 {mb['trim_ticks']} 拍"
              f"（{mb['trim_ratio']:.1%}）")
        sq = m["sample_quantization"]
        print(f"  采样量化差 原文 p50 {sq['src'].get('p50_ms', '-')}ms"
              f" / 译文 p50 {sq['dst'].get('p50_ms', '-')}ms（不是 UI 延迟）")
        if "scroll_probe" in m:
            sp = m["scroll_probe"]
            print(f"  上翻探针：视口取值 {sp['after_values']}  被抢回底部 {sp['pulled_back']}")
        if "scroll_hold" in m:
            sh = m["scroll_hold"]
            print(f"  阅读位置保持（按块）：锚点 {sh.get('anchor')}  最大漂移 {sh.get('max_drift_px', '-')}px"
                  f"  平均 {sh.get('avg_drift_px', '-')}px  有漂移的拍 {sh.get('drifted_ticks', '-')}/{sh.get('n', '-')}")
        if "scroll_hold_text" in m:
            st = m["scroll_hold_text"]
            print(f"  阅读位置保持（按字）：最大漂移 {st.get('max_drift_px', '-')}px"
                  f"  平均 {st.get('avg_drift_px', '-')}px"
                  f"  动 {st.get('change_count', '-')} 次（最大单步 {st.get('max_step_px', '-')}px）"
                  f"  锚不住 {st.get('lost', '-')}")

    if args.realtime_stem:
        f = next((x for x in fixtures if x.stem == args.realtime_stem), None)
        if f is None:
            print(f"找不到实时回放素材：{args.realtime_stem}", file=sys.stderr)
            return 2
        reset(app)
        frames = ROOT / "docs/quality/ui_baseline/shots" / f"{args.label}_{f.stem}_frames"
        scroll_at = []
        for part in filter(None, args.realtime_scroll.split(",")):
            how, _, when = part.partition("@")
            scroll_at.append((float(when or 0), how.strip()))
        rt = replay_realtime(app, load_script(f), args.realtime_at, args.realtime_dur,
                             None if args.no_frames else frames, scroll_at=scroll_at)
        results[f"{f.stem}::realtime"] = rt
        print(f"\n=== 实时回放 {f.stem}  {args.realtime_at}s 起 {args.realtime_dur}s")
        print("  行首次可见文字绘制（事件 → 该行第一次由事件来源画出来）")
        for view, vname in (("panel", "主面板"), ("overlay", "字幕条")):
            for ch, cname in (("src", "原文"), ("dst", "译文")):
                lat = rt["row_first"][view][ch]
                print(f"    {vname}·{cname}  n={lat['n']}  p50 {lat.get('p50_ms', '-')}ms"
                      f"  max {lat.get('max_ms', '-')}")
        if rt["row_first_unpaired"]:
            print(f"    未配对行 {len(rt['row_first_unpaired'])}："
                  f"{rt['row_first_unpaired'][:3]}")
        print("  逐次更新（事件来源，仅供诊断）")
        for view, vname in (("panel", "主面板"), ("overlay", "字幕条")):
            for ch, cname in (("src", "原文"), ("dst", "译文")):
                lat = rt["dispatch_latency"][view][ch]
                if lat["n"]:
                    print(f"    {vname}·{cname}  n={lat['n']}  p50 {lat['p50_ms']}ms"
                          f"  max {lat['max_ms']}")
        c = rt["counts"]
        print(f"  账目：登记 {c['registered']}（事件来源 {c['event_origin']} / 无来源 {c['update_origin']}）"
              f"  画出 {c['painted']}  被取代 {c['superseded']}  未闭合 {c['open']}")
        print(f"  其它：陈旧绘制 {rt['stale_paints']}  跳过 {rt['skipped_count']}"
              f"  事件未消费 {len(rt['unconsumed_events'])}  负值 {len(rt['negative'])}")
        print(f"  截图：{'关' if args.no_frames else '开'}  帧 {rt['frames']}"
              f"  绘制 {rt['paints']}  忽略 {rt['ignored_paints']}")
        if rt["negative"]:
            print(f"  ⚠ 负值：{rt['negative'][:3]}")
        sheet = None if args.no_frames else contact_sheet(
            frames, frames.parent / f"{frames.name}_sheet.png")
        if sheet:
            print(f"  拼图 {sheet}")

    path = out / f"{args.label}.json"
    path.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n结果：{path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
