"""阶段 3 · UI 体验基线：把冻结的事件流回放进**真实控件**，逐拍量屏幕稳定性。

为什么不靠肉眼：字幕稳不稳，能算的部分是
「同一条已显示的文本被改了几次、一次改多少字、其它块被顶动了多少像素、
一句话在屏幕上活了多久、上一句多久被挤掉、有没有被裁」。
这些都能从控件几何里读出来，也不依赖用户主观感受。

用法（必须 offscreen，否则在服务器/CI 上会弹窗）::

    QT_QPA_PLATFORM=offscreen .venv/Scripts/python.exe tools/ui_baseline.py \\
        --fixtures docs/quality/ui_baseline/fixtures --label baseline

输入是 `run_provider.py --events-out=<jsonl>` 冻结下来的事件流：
同一段固定录音跑一次，之后所有对比都在这个文件上重放，
所以「改前 / 改后」的唯一变量就是界面代码。

指标口径（全部由 `snapshot()` 的逐拍快照算出，见 `summarize()`）：

===============  ==========================================================
改写次数          同一 (视图, 段, 块序号) 的文本在相邻两拍之间发生变化
改写字符数        变化点之后被替换掉的字数（公共前缀之后的旧字符数）
追加字符数        纯追加（新文本以旧文本开头）的字符数——这是正常出字
位置跳动          文本没变、块在容器里的 y 却变了（说明被上面的块顶动）
停留时长          块从出现到消失的秒数
历史遮挡          已经说过的段在字幕条上不可见的拍数占比
裁切              标签被钉的高度 < 该宽度实际需要的高度
越界              块的下沿超出字幕条窗口
跨视图不一致      同一段在主面板与字幕条上的块数不同
上屏延迟          事件到达 → 第一次出现在屏幕上（UI 自己引入的那部分）
===============  ==========================================================
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# 必须在 import Qt 之前设置：offscreen 下 QWidget.grab() 也能出图。
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt            # noqa: E402
from PySide6.QtGui import QColor, QPainter, QPixmap  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

#: 一拍多长。50ms 脏标记 + 16ms 布局合并的窗口都在这个量级，
#: 再细就变成"每个事件拍一张"，测出来的是实现细节而不是用户看到的东西。
TICK = 0.04

#: 观测的视图
VIEWS = ("panel", "overlay")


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


def summarize(snapshots: list[dict], ticks: list[float], events: list[dict]) -> dict:
    """从逐拍快照算全部指标。**纯函数**，不依赖 Qt，便于单测。

    原文与译文**分开统计**：同一个块里译文的到来不该算成"原文被改写"，
    反过来也一样。位置跳动、裁切、越界是块级属性，两个通道共用一份。
    """
    series = fold(snapshots)
    #: 每段什么时候 sealed（只有 sealed 之后仍在移动才算病态）
    sealed_at: dict[int, float] = {
        int(e["seg_id"]): float(e["t"]) for e in events if e["kind"] == "sealed"
    }
    per_view: dict[str, dict] = {}
    for view in VIEWS:
        keys = [k for k in series if k[0] == view]
        stats = {
            ch: {"rewrite": 0, "rewrite_chars": 0, "added_chars": 0,
                 "shrink": 0, "append": 0, "max_rewrite_chars": 0}
            for ch in ("src", "dst")
        }
        jump = {"active": [0, 0, 0], "settled": [0, 0, 0], "sealed": [0, 0, 0]}  # [次数, 累计px, 最大px]
        clip_ticks = clip_total = outside_ticks = overlap_ticks = 0
        dwell: list[float] = []
        for k in keys:
            pts = series[k]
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
                # 位置跳动只看"文本没变、位置却变了"——那才是被别人顶动。
                # 再按"这一块是不是当前句"分两档：当前句自己长高把后面的块往下推是必然的，
                # 已说完的块还在动才是"历史重排"。
                if prev["src"] == cur["src"] and prev["dst"] == cur["dst"] and prev["y"] != cur["y"]:
                    slot = jump["active" if cur.get("active") else "settled"]
                    dy = abs(cur["y"] - prev["y"])
                    slot[0] += 1
                    slot[1] += dy
                    slot[2] = max(slot[2], dy)
                    # 这一段已经 sealed 了还在动：这是最不该发生的一种
                    if sealed_at.get(cur["seg"], 1e9) <= cur["t"]:
                        jump["sealed"][0] += 1
                        jump["sealed"][1] += dy
                        jump["sealed"][2] = max(jump["sealed"][2], dy)
        for s_ in snapshots:
            if s_["view"] != view:
                continue
            clip_total += 1
            clip_ticks += bool(s_.get("clip"))
            outside_ticks += bool(s_.get("outside"))
            overlap_ticks += bool(s_.get("overlap"))
        def _j(slot: list[int]) -> dict:
            n, px, mx = slot
            return {"count": n, "avg_px": round(px / n, 1) if n else 0.0, "max_px": mx}

        out: dict = {
            "blocks": len(keys),
            "jump_active": _j(jump["active"]),
            "jump_settled": _j(jump["settled"]),
            "jump_sealed": _j(jump["sealed"]),
            "jump_count": jump["active"][0] + jump["settled"][0],
            "jump_avg_px": round(
                (jump["active"][1] + jump["settled"][1]) / max(1, jump["active"][0] + jump["settled"][0]), 1
            ),
            "jump_max_px": max(jump["active"][2], jump["settled"][2]),
            "dwell_avg_s": round(sum(dwell) / len(dwell), 2) if dwell else 0.0,
            "dwell_min_s": round(min(dwell), 2) if dwell else 0.0,
            "clip_rate": round(clip_ticks / max(1, clip_total), 4),
            "outside_rate": round(outside_ticks / max(1, clip_total), 4),
            "overlap_rate": round(overlap_ticks / max(1, clip_total), 4),
        }
        for ch, st in stats.items():
            out[ch] = {
                **st,
                "change_events": st["append"] + st["shrink"] + st["rewrite"],
                # 改写占比：被改写的字数 /（被改写字数 + 新增字数）
                "rewrite_ratio": round(
                    st["rewrite_chars"] / max(1, st["rewrite_chars"] + st["added_chars"]), 4
                ),
            }
        per_view[view] = out

    # ---- 历史遮挡：已经出过的段，在字幕条上还能看见几段 ----
    hidden: list[int] = []
    seen_segs: set[int] = set()
    for bucket in _by_tick(snapshots, ticks):
        seen_segs |= {s_["seg"] for s_ in bucket if s_["view"] == "panel"}
        shown = {s_["seg"] for s_ in bucket if s_["view"] == "overlay"}
        hidden.append(len(seen_segs - shown))
    occlusion = {
        "hidden_avg": round(sum(hidden) / len(hidden), 2) if hidden else 0.0,
        "hidden_max": max(hidden) if hidden else 0,
        "ticks_fully_hidden": sum(1 for h in hidden if h > 0),
        # 「上一条在下一句出现后还留多久」——这才是读不读得完的关键。
        # 负数表示新句出来时上一句已经没了（中间有个空档）。
        "handover_s": _handover(snapshots, ticks),
    }

    # ---- 跨视图一致性：同一段在两边的块数 ----
    mismatch = 0
    compared = 0
    for seg in sorted({s_["seg"] for s_ in snapshots}):
        pn = len({s_["idx"] for s_ in snapshots if s_["view"] == "panel" and s_["seg"] == seg})
        on = len({s_["idx"] for s_ in snapshots if s_["view"] == "overlay" and s_["seg"] == seg})
        if pn and on:
            compared += 1
            mismatch += pn != on

    # ---- 上屏延迟：每条通道**第一次**有字的那一拍，减去该通道第一个事件的时刻 ----
    latency = {"first_src": _latency(snapshots, events, "src", ("partial", "final")),
               "first_mt": _latency(snapshots, events, "dst", ("translation", "draft_translation"))}

    return {
        "ticks": len(ticks),
        "duration_s": round(ticks[-1], 2) if ticks else 0.0,
        "panel": per_view["panel"],
        "overlay": per_view["overlay"],
        "occlusion": occlusion,
        "cross_view": {
            "segments_compared": compared,
            "block_count_mismatch": mismatch,
            "mismatch_rate": round(mismatch / compared, 4) if compared else 0.0,
        },
        "ui_latency": latency,
    }


def _latency(snapshots: list[dict], events: list[dict], ch: str, kinds: tuple) -> dict:
    """某通道从「第一个事件到达」到「屏幕上第一次有字」的间隔。

    只取每个段的**第一个**事件：后面那些 partial 本来就是在同一行上长字，
    算进去会把延迟摊薄成一个没有意义的平均数。
    """
    first_ev: dict[int, float] = {}
    for e in events:
        if e["kind"] in kinds:
            first_ev.setdefault(int(e["seg_id"]), float(e["t"]))
    first_vis: dict[int, float] = {}
    for s_ in snapshots:
        if not s_[ch]:
            continue
        if ch == "dst" and not s_["dst"].strip("… ."):
            continue
        first_vis.setdefault(s_["seg"], s_["t"])
    xs = [
        round((first_vis[seg] - t) * 1000, 1)
        for seg, t in sorted(first_ev.items())
        if seg in first_vis
    ]
    if not xs:
        return {"n": 0}
    xs_sorted = sorted(xs)
    return {
        "n": len(xs),
        "p50_ms": round(xs_sorted[len(xs_sorted) // 2], 1),
        "p90_ms": round(xs_sorted[min(len(xs_sorted) - 1, int(len(xs_sorted) * 0.9))], 1),
        "max_ms": round(xs_sorted[-1], 1),
        "per_seg": xs,
    }


def _handover(snapshots: list[dict], ticks: list[float]) -> dict:
    """字幕条上「上一句 → 下一句」的交接时长。

    对每一段，找它**最后一次可见**的拍，减去**下一段第一次可见**的拍：
    正数 = 两句同时在屏幕上待了这么久（够读）；负数 = 中间断了，观众读到一半没了。
    """
    vis: dict[int, list[float]] = {}
    for s_ in snapshots:
        if s_["view"] != "overlay":
            continue
        vis.setdefault(s_["seg"], []).append(s_["t"])
    segs = sorted(vis)
    out: list[float] = []
    for cur, nxt in zip(segs, segs[1:]):
        end = max(vis[cur])
        start = min(vis[nxt])
        # 直接记"结束 − 开始"：正数=同屏多久，负数=中间空档多久（越负越糟）
        out.append(round(end - start, 2))
    if not out:
        return {"n": 0}
    out_sorted = sorted(out)
    return {
        "n": len(out),
        "p50_s": out_sorted[len(out_sorted) // 2],
        "min_s": out_sorted[0],
        "max_s": out_sorted[-1],
        "gap_count": sum(1 for x in out if x < 0),
    }


def _by_tick(snapshots: list[dict], ticks: list[float]) -> list[list[dict]]:
    """按拍把快照分组（快照的 t 就是拍时间）。"""
    buckets: dict[float, list[dict]] = {t: [] for t in ticks}
    for s in snapshots:
        buckets.setdefault(s["t"], []).append(s)
    return [buckets[t] for t in ticks]


# --------------------------------------------------------------------- 回放
def load_script(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    out.sort(key=lambda r: (r["t"], 0 if r["kind"] == "partial" else 1))
    return out


def apply_script(app, script: list[dict], seg_offset: int = 0, keep_shots: Path | None = None):
    """把事件流按拍喂进两个视图，返回 (逐拍快照, 拍时间, 事件列表)。"""
    from echobridge.events import Event

    panel, overlay = app.panel, app.overlay
    end = max((e["t"] for e in script), default=0.0) + 0.6
    n_ticks = int(end / TICK) + 1
    ticks = [round(k * TICK, 3) for k in range(n_ticks)]
    snapshots: list[dict] = []
    idx = 0
    active: int | None = None
    plan = _resize_plan(app)

    for k, t in enumerate(ticks):
        touched = False
        while idx < len(script) and script[idx]["t"] <= t:
            e = script[idx]
            idx += 1
            if not e.get("text") and e["kind"] not in ("sealed",):
                continue
            ev = Event(
                kind=e["kind"],
                seg_id=int(e["seg_id"]) + seg_offset,
                text=e.get("text", ""),
                t=t,
                meta=dict(e.get("meta") or {}),
            )
            panel.apply_event(ev)
            overlay.apply_event(ev)
            if ev.kind in ("partial", "final"):
                active = ev.seg_id
            touched = True

        # 手动触发窗口/字号变化，覆盖"缩放后不裁切"这条
        for _name, at, fn in plan:
            if abs(t - at) < TICK / 2:
                fn()
                touched = True

        if touched:
            _flush(app)
        # 截图必须在刷完之后：否则拍到的是上一拍的画面
        if _shots_at(keep_shots, t):
            _grab(app, keep_shots, t)
        snapshots.extend(_snapshot(app, t, active))

    return snapshots, ticks, script


def _resize_plan(app):
    """固定脚本里的缩放/字号动作。时间点写死，保证可复现。"""
    from echobridge.ui.textflow import BLOCK_SENTENCES  # noqa: F401  (只做可用性检查)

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

    return [
        ("overlay 720", 12.0, narrow),
        ("overlay 1536", 20.0, widen),
        ("字号 40", 28.0, font_up),
        ("字号 31", 34.0, font_down),
    ]


def _shots_at(dir_: Path | None, t: float) -> bool:
    return bool(dir_) and any(abs(t - at) < TICK / 2 for at in (4.0, 12.4, 24.0))


def _grab(app, dir_: Path, t: float) -> Path:
    """截图。两条都不能用 `QWidget.grab()`：

    * 字幕条是半透明无边框窗（`WA_TranslucentBackground`），`grab()` 会把前后两帧
      叠在一起，看上去像"两行字压着"——那是截图假象，同一时刻的控件几何并不重叠；
    * 主面板包着 `QScrollArea`，整个窗口 `render()` 会把滚动区里的子控件**重复绘制**
      一遍（上一版截图就是这个样子）。

    所以主面板**逐块合成**：每个 `SegmentItem` 单独 render 到自己的 y 上。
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
    """把定时器该做的事立刻做掉：这样"一拍"就是一次确定的刷新。"""
    app.panel._flush_dirty()
    app.overlay._flush_dirty()
    app.overlay._flush_layout()
    app.app.processEvents()


def _snapshot(app, t: float, active: int | None = None) -> list[dict]:
    from PySide6.QtCore import QRect

    out: list[dict] = []
    panel, overlay = app.panel, app.overlay
    visible_ids = overlay._visible_ids

    # ---- 主面板：内容坐标系里的块 ----
    for item in panel._flat:
        if not item.isVisible():
            continue
        g = item.geometry()
        out.append(
            _row(
                t, "panel", item.seg_id, panel._blocks.get(item.seg_id, []).index(item),
                item.src.text(), item.dst.text(), g.y(), g.height(), g.width(),
                clip=_clipped(item.src, g.width()) or _clipped(item.dst, g.width()),
                outside=False,
                overlap=False,
                visible=True,
                active=item.seg_id == active,
            )
        )

    # ---- 字幕条：只看真正显示的块 ----
    rects: list[tuple[QRect, int]] = []
    for row in overlay._flat:
        if id(row) not in visible_ids:
            continue
        g = row.geometry()
        rects.append((QRect(g), id(row)))
        bottom = g.y() + g.height()
        out.append(
            _row(
                t, "overlay", row.seg_id, overlay._blocks.get(row.seg_id, []).index(row),
                row.src.text(), row.dst.text(), g.y(), g.height(), g.width(),
                clip=_clipped(row.src, g.width()) or _clipped(row.dst, g.width()),
                outside=bottom > overlay.height() - 1,
                overlap=_hits_buttons(overlay, g),
                visible=True,
                active=row.seg_id == active,
            )
        )
    # 块与块重叠
    for i in range(len(rects)):
        for j in range(i + 1, len(rects)):
            if rects[i][0].intersects(rects[j][0]):
                for rec in out:
                    if rec["view"] == "overlay":
                        rec["overlap"] = True
    return out


def _row(t, view, seg, idx, src, dst, y, h, w, clip, outside, overlap, visible, active=False) -> dict:
    return {
        "t": t, "view": view, "seg": int(seg), "idx": int(idx),
        "text": f"{src}\u0001{dst}", "src": src, "dst": dst,
        "y": int(y), "h": int(h), "w": int(w),
        "clip": bool(clip), "outside": bool(outside), "overlap": bool(overlap),
        # 字幕条在译文没来时先摆一个「…」占位，那不是译文，不能算"译文已上屏"
        "visible": visible, "is_mt": bool(dst.strip("… .")),
        #: 这一块是不是"正在说话的那一段"——历史块被顶动才是问题，
        #: 当前句自己长高是正常的（它本来就在长）。
        "active": bool(active),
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


# --------------------------------------------------------------------- 入口
#: 受测字体。offscreen 平台上 `QFontDatabase.families()` 可能是**空的**，
#: 那样所有汉字都退化成等宽方块：截图是豆腐块，英文宽度也全错。
#: 这不是被测代码的问题，是测量环境缺字体——所以在这里显式装一份，
#: 并把装到的字族记进结果，避免拿"错误字体的指标"当结论。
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


def make_app():
    """隔离配置 + 装字体 + 关掉落盘：基线工具绝不能改用户 config.json。"""
    import shutil
    import tempfile

    from PySide6.QtGui import QFontDatabase
    from PySide6.QtWidgets import QApplication

    from echobridge.config import CONFIG_PATH, AppConfig
    from echobridge.ui.fonts import apply_ui_font
    from echobridge.ui.overlay import Overlay
    from echobridge.ui.panel import ControlPanel

    qapp = QApplication(sys.argv)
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
    cfg.save = lambda *a, **kw: None          # 双保险：不写盘

    ctx = _Ctx(cfg, qapp, ControlPanel(cfg), Overlay(cfg))
    ctx.font = {"family": family, "loaded": loaded, "families": len(QFontDatabase.families())}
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


def run_one(app, fixture: Path, shots: Path | None = None) -> dict:
    reset(app)
    script = load_script(fixture)
    snaps, ticks, events = apply_script(app, script, keep_shots=shots)
    m = summarize(snaps, ticks, events)
    m["fixture"] = fixture.name
    m["events"] = len(script)
    return m


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fixtures", default=str(ROOT / "docs/quality/ui_baseline/fixtures"))
    ap.add_argument("--out", default=str(ROOT / "docs/quality/ui_baseline/results"))
    ap.add_argument("--label", default="baseline")
    ap.add_argument("--shots", action="store_true")
    args = ap.parse_args()

    fixtures = sorted(Path(args.fixtures).glob("*.jsonl"))
    if not fixtures:
        print(f"没有事件流：{args.fixtures}", file=sys.stderr)
        return 2

    app = make_app()
    app.panel.show()
    app.overlay.show()
    app.app.processEvents()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    results = {}
    for f in fixtures:
        shots = None
        if args.shots:
            shots = ROOT / "docs/quality/ui_baseline/shots" / f"{args.label}_{f.stem}"
            shots.mkdir(parents=True, exist_ok=True)
        m = run_one(app, f, shots)
        results[f.stem] = m
        print(f"\n=== {f.stem}  {m['duration_s']}s / {m['ticks']} 拍 / {m['events']} 事件")
        for view in VIEWS:
            v = m[view]
            print(f"  {view:8s} 块 {v['blocks']:3d}  停留 {v['dwell_avg_s']:4.1f}s"
                  f"  跳动 当前句 {v['jump_active']['count']:3d}"
                  f"/历史块 {v['jump_settled']['count']:3d}"
                  f"/其中定稿后 {v['jump_sealed']['count']:3d}"
                  f"（最大 {v['jump_max_px']:3d}px）"
                  f"  裁切 {v['clip_rate']:5.1%}  越界 {v['outside_rate']:5.1%}")
            for ch, name in (("src", "原文"), ("dst", "译文")):
                c = v[ch]
                print(f"           {name} 追加 {c['added_chars']:5d} 字"
                      f" / {c['append']:3d} 次   改写 {c['rewrite_chars']:4d} 字"
                      f" / {c['rewrite']:3d} 次（单次最大 {c['max_rewrite_chars']:3d}）"
                      f"   改写占比 {c['rewrite_ratio']:6.1%}")
        oc = m["occlusion"]
        ho = oc["handover_s"]
        print(f"  历史遮挡 平均 {oc['hidden_avg']} 段 / 最多 {oc['hidden_max']} 段"
              f" | 上下句交接 p50 {ho.get('p50_s', '-')}s  最小 {ho.get('min_s', '-')}s"
              f"  断档 {ho.get('gap_count', '-')}/{ho.get('n', '-')}")
        print(f"  跨视图块数不一致 {m['cross_view']['block_count_mismatch']}"
              f"/{m['cross_view']['segments_compared']}")
        for ch, name in (("first_src", "原文上屏"), ("first_mt", "译文上屏")):
            l = m['ui_latency'][ch]
            print(f"  {name}延迟 p50 {l.get('p50_ms', '-')}ms  p90 {l.get('p90_ms', '-')}ms"
                  f"  max {l.get('max_ms', '-')}ms  (n={l['n']})")

    path = out / f"{args.label}.json"
    path.write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"\n结果：{path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
