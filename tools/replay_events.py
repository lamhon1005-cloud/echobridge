"""同源回包隔离显示层：把已录 events.jsonl 按原相对时间送入主面板与悬浮窗。

不调用任何云端接口。保留真实 Qt 定时器、绘制与排空过程，逐帧记录两窗可见原文/译文
控件的文字和几何位置，并按《字幕连续阅读优化方案》的口径复算"同段迁移"。

用法（在 echobridge 目录，项目虚拟环境）：
    $env:PYTHONPATH="src"; $env:ECHOBRIDGE_HOME="<临时目录>"
    .venv\\Scripts\\python.exe tools\\replay_events.py <run目录> --out <输出目录>

run 目录需包含 events.jsonl 与 report.json（trace.py 产物）。输出：
    paints.jsonl   每次有效绘制（时间、窗口、段号、块序号、组标识、文字、可见矩形、触发原因）
    metrics.json   迁移数 / 新增块、每分钟迁移、首绘延迟、基线漂移、漏画
诊断默认只存范围与位置；完整文字只写入调用方指定的受控输出目录。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_TUPLE_KEYS = ("spoken_breaks", "spoken_numbers", "caption_previous", "spoken_groups")


def _tuples(value):
    if isinstance(value, list):
        return tuple(_tuples(v) for v in value)
    return value


def load_events(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        meta = item.get("meta") or {}
        for key in _TUPLE_KEYS:
            if key in meta:
                meta[key] = _tuples(meta[key])
        item["meta"] = meta
        out.append(item)
    return out


# ---------------------------------------------------------------------------- 统计口径
_PUNCT = re.compile(r"[\s\W_]+", re.UNICODE)


def squash(text: str) -> str:
    """统一大小写并去掉空白（折行会把中文中间插入换行）。"""
    return "".join((text or "").split()).casefold()


def effective_len(text: str) -> int:
    return len(_PUNCT.sub("", text or ""))


def count_migrations(paints: list[dict], kind: str = "src") -> dict:
    """方案第 117 行口径。

    按窗口、识别段和块序号整理 src 绘制。分母取段内首次画出的非首块数。新块出现时，
    确认前一块在 200 毫秒内刚缩短。向前回查 1.5 秒，若被移走的尾部与新块开头一致，
    且至少有 4 个有效字符，就计 1 次。另报"任意时刻"口径：已有块缩短且尾部在 200ms
    内出现在下一块开头（不要求下一块是新块）。
    """
    series: dict[tuple, list[tuple[float, str]]] = {}
    for p in paints:
        if p.get("kind") != kind:
            continue
        key = (p["view"], p["row"], p["idx"])
        text = squash(p["text"])
        hist = series.setdefault(key, [])
        if not hist or hist[-1][1] != text:
            hist.append((p["t"], text))

    def text_at(hist, t):
        cur = None
        for at, txt in hist:
            if at > t:
                break
            cur = txt
        return cur

    result: dict[str, dict] = {}
    events: list[dict] = []
    for view in sorted({k[0] for k in series}):
        new_blocks = moved = moved_any = 0
        for (v, row, idx), hist in sorted(series.items()):
            if v != view:
                continue
            prev = series.get((v, row, idx - 1)) if idx > 0 else None
            if idx > 0:
                new_blocks += 1
                t_new, head = hist[0]
                if prev and _moved(prev, t_new, head):
                    moved += 1
                    events.append(dict(view=v, row=row, idx=idx, t=t_new, rule="new_block"))
            # 任意时刻口径：后续变化（非首次出现）也检查
            if prev:
                for t_cur, head in hist[1:]:
                    if _moved(prev, t_cur, head, require_new_head=True, mine=hist):
                        moved_any += 1
                        events.append(dict(view=v, row=row, idx=idx, t=t_cur, rule="existing_block"))
        result[view] = dict(new_blocks=new_blocks, migrations=moved, migrations_existing=moved_any)
    result["events"] = events
    return result


def _moved(prev_hist, t_new, head, *, require_new_head=False, mine=None) -> bool:
    shrink = None
    for i in range(1, len(prev_hist)):
        at, txt = prev_hist[i]
        if abs(at - t_new) <= 0.2 and len(txt) < len(prev_hist[i - 1][1]):
            shrink = i
    if shrink is None:
        return False
    at, short = prev_hist[shrink]
    window = [txt for t, txt in prev_hist[:shrink] if at - 1.5 <= t <= at] or [prev_hist[shrink - 1][1]]
    for old in window:
        if not old.startswith(short) or len(old) <= len(short):
            continue
        tail = old[len(short):]
        n = min(len(tail), len(head))
        probe_tail, probe_head = tail[:max(n, 0)], head[:max(n, 0)]
        if require_new_head and mine is not None:
            # 下一块原本已有这段开头则不算新迁入
            before = [txt for t, txt in mine if t < t_new]
            if before and before[-1].startswith(probe_head):
                continue
        if n and probe_tail == probe_head and effective_len(probe_tail) >= 4:
            return True
    return False


def first_paint_latency(events: list[dict], paints: list[dict]) -> dict:
    """有效新增原文文字从事件到首绘的延迟（按窗口），按段拼接各块避免跨组误判漏画。"""
    out: dict[str, dict] = {}
    for view in ("panel", "overlay"):
        # 按时间推进维护每段各块最新绘制文本，生成 (t, joined_row_text) 序列
        snapshots: dict[int, list[tuple[float, str]]] = {}
        latest_blocks: dict[int, dict[int, str]] = {}
        for p in paints:
            if p["view"] == view and p["kind"] == "src":
                row = p["row"]
                blocks = latest_blocks.setdefault(row, {})
                blocks[p["idx"]] = squash(p["text"])
                joined = "".join(blocks[i] for i in sorted(blocks))
                snapshots.setdefault(row, []).append((p["t"], joined))
        lat, missed = [], 0
        last_text: dict[int, str] = {}
        for ev in events:
            if ev["kind"] not in ("partial", "final") or not ev["text"].strip():
                continue
            row = ev["seg_id"]
            shown = squash(ev["meta"].get("spoken_source", ev["text"]))
            prior = last_text.get(row, "")
            last_text[row] = shown
            # 忽略标点微调（如云端逗号改句号），只核对有效文字是否准时绘制
            eff_shown = _PUNCT.sub("", shown)
            eff_prior = _PUNCT.sub("", prior)
            if not eff_shown or len(eff_shown) <= len(eff_prior) or not eff_shown.startswith(eff_prior[: max(0, len(eff_prior) - 2)]):
                continue
            probe = eff_shown[-min(4, len(eff_shown)):]
            hit = next((t for t, txt in snapshots.get(row, ()) if t >= ev["t"] - 1e-3 and probe in _PUNCT.sub("", txt)), None)
            if hit is None:
                missed += 1
            else:
                lat.append((hit - ev["t"]) * 1000)
        lat.sort()
        p95 = lat[min(len(lat) - 1, int(len(lat) * 0.95))] if lat else None
        out[view] = dict(samples=len(lat), p50=lat[len(lat) // 2] if lat else None, p95=p95, missed=missed)
    return out


def baseline_drift(paints: list[dict]) -> dict:
    """窗口未满、无主动操作时，保留块首行基线的纵坐标漂移（逻辑像素，分列 src 与 dst）。"""
    out = {}
    for view in ("panel", "overlay"):
        worst_src = 0
        worst_dst = 0
        tops: dict[tuple, list[tuple[float, int, str]]] = {}
        for p in paints:
            if p["view"] == view and p.get("rect") and not p.get("full"):
                tops.setdefault((p["kind"], p["row"], p["idx"]), []).append((p["t"], p["rect"][1], p.get("reason", "")))
        for (kind, _row, _idx), items in tops.items():
            ys = [y for _, y, why in items if why not in ("scroll", "resize", "user")]
            if len(ys) > 1:
                span = max(ys) - min(ys)
                if kind == "src":
                    worst_src = max(worst_src, span)
                else:
                    worst_dst = max(worst_dst, span)
        out[view] = dict(src=worst_src, dst=worst_dst)
    return out


# ---------------------------------------------------------------------------- 回放
def replay(run: Path, out: Path, *, speed: float = 1.0, tail_s: float = 3.0, seconds: float | None = None) -> dict:
    report = json.loads((run / "report.json").read_text(encoding="utf-8"))
    events = load_events(run / "events.jsonl")
    if seconds:
        events = [e for e in events if e["t"] <= seconds]
    os.environ.setdefault("QT_QPA_PLATFORM", "windows" if os.name == "nt" else "offscreen")

    from PySide6.QtCore import QEvent, QObject, QPoint, Qt
    from PySide6.QtGui import QFontInfo
    from PySide6.QtWidgets import QApplication, QLabel

    from echobridge import capabilities as caps
    from echobridge.config import AppConfig
    from echobridge.events import Event
    from echobridge.ui.overlay import Overlay, SubtitleRow
    from echobridge.ui.panel import ControlPanel, SegmentItem

    app = QApplication.instance() or QApplication([])
    cfg_path = ROOT / "config.json"
    cfg = AppConfig.load(cfg_path) if cfg_path.exists() else AppConfig()
    lang = report.get("lang", "zh")
    target = "en" if lang == "zh" else "zh"
    cfg.mode = "interp"
    cfg.asr.provider = report.get("provider", "gemini_transcribe")
    cfg.mt.provider = report.get("mt", "deepseek")
    caps.apply_to(cfg, cfg.asr.provider, lang, target)
    cfg.asr.language = "auto" if cfg.asr.provider == "gemini_transcribe" else lang
    cfg.azure.language = cfg.mt.source_lang = lang
    cfg.mt.target_lang = target
    cfg.deepseek.interpreter = True
    cfg.ui.motion, cfg.ui.motion_ms = "soft", 720
    cfg.save = lambda *a, **kw: None

    panel, overlay = ControlPanel(cfg), Overlay(cfg)
    ow, oh = report.get("overlay_size") or (919, 434)
    for view, w, h in ((panel, 780, 820), (overlay, ow, oh)):
        view.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        view.resize(w, h)
        view.set_running(True)
        view.show()
    app.processEvents()

    out.mkdir(parents=True, exist_ok=True)
    paints: list[dict] = []
    t0 = [time.perf_counter()]
    reason = {"panel": "", "overlay": ""}

    def viewport(view):
        return panel.scroll.viewport() if view is panel else overlay.view

    class PaintObserver(QObject):
        def eventFilter(self, obj, ev):
            if ev.type() != QEvent.Type.Paint or not isinstance(obj, QLabel):
                return False
            row = obj.parentWidget()
            if not isinstance(row, (SegmentItem, SubtitleRow)):
                return False
            kind = "src" if obj is row.src else "dst" if obj is row.dst else ""
            if not kind or obj.visibleRegion().isEmpty():
                return False
            view = panel if isinstance(row, SegmentItem) else overlay
            items = view._blocks.get(row.seg_id, [])
            if row not in items:
                return False
            vp = viewport(view)
            top = obj.mapTo(vp, QPoint(0, 0))
            bound = obj.visibleRegion().boundingRect()
            name = "panel" if view is panel else "overlay"
            if view is overlay:
                shown = overlay._visible_rows()
                full = sum(r.height() for r in shown) + 12 * max(0, len(shown) - 1) >= overlay.view.height() * 0.9
            else:
                full = panel.scroll.verticalScrollBar().maximum() > 0
            paints.append(dict(
                t=round(time.perf_counter() - t0[0], 4), view=name, row=row.seg_id, idx=items.index(row),
                gid=getattr(row, "group_key", None), kind=kind, text=obj.text(),
                rect=[top.x(), top.y(), obj.width(), obj.height()],
                clip=[bound.x(), bound.y(), bound.width(), bound.height()],
                full=full, reason=reason[name],
            ))
            return False

    observer = PaintObserver()
    app.installEventFilter(observer)
    pending = list(events)
    t0[0] = time.perf_counter()
    last_event_t = pending[-1]["t"] / speed if pending else 0
    while pending or time.perf_counter() - t0[0] < last_event_t + tail_s:
        now = time.perf_counter() - t0[0]
        while pending and pending[0]["t"] / speed <= now:
            item = pending.pop(0)
            ev = Event(item["kind"], item.get("seg_id", 0), item.get("text", ""), meta=dict(item["meta"]))
            why = "translation" if ev.kind in ("draft_translation", "translation") else "source"
            reason["panel"] = reason["overlay"] = why
            panel.apply_event(ev)
            overlay.apply_event(ev)
        app.processEvents()
        time.sleep(0.004)
    app.removeEventFilter(observer)

    with (out / "paints.jsonl").open("w", encoding="utf-8") as fh:
        for p in paints:
            fh.write(json.dumps(p, ensure_ascii=False) + "\n")
    duration_min = max(1e-6, (events[-1]["t"] if events else 1) / 60)
    mig = count_migrations(paints)
    metrics = dict(
        run=run.name, lang=lang, font=QFontInfo(app.font()).family(),
        overlay=[overlay.width(), overlay.height()], panel=[panel.width(), panel.height()],
        overlay_font_px=overlay.font_px, panel_font_px=panel.stream_font_px,
        overlay_avail=overlay.view.height(), panel_avail=panel.scroll.viewport().height(),
        migrations={k: v for k, v in mig.items() if k != "events"},
        per_minute={v: round(mig[v]["migrations"] / duration_min, 2) for v in ("panel", "overlay") if v in mig},
        migration_events=mig["events"],
        dst_migrations={k: v for k, v in count_migrations(paints, "dst").items() if k != "events"},
        latency=first_paint_latency(events, paints),
        drift=baseline_drift(paints),
        final_blocks={
            "panel": [[r.seg_id, i, r.src.text().replace("\n", ""), r.dst.text().replace("\n", " ")]
                      for sid in sorted(panel._blocks) for i, r in enumerate(panel._blocks[sid])],
            "overlay": [[r.seg_id, i, r.caption[0], r.caption[2]]
                        for sid in sorted(overlay._blocks) for i, r in enumerate(overlay._blocks[sid])],
        },
    )
    (out / "metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=2), encoding="utf-8")
    panel.close()
    overlay.close()
    app.processEvents()
    return metrics


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("run", type=Path)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--seconds", type=float, default=None)
    ap.add_argument("--src", type=Path, default=ROOT / "src", help="被测代码的 src 目录（基线快照或当前工作区）")
    args = ap.parse_args()
    sys.path.insert(0, str(args.src.resolve()))
    m = replay(args.run, args.out, speed=args.speed, seconds=args.seconds)
    mig = m["migrations"]
    print(f"[{m['run']}] panel {mig.get('panel')} overlay {mig.get('overlay')} "
          f"latency {json.dumps(m['latency'])} drift {m['drift']}", flush=True)


if __name__ == "__main__":
    main()
