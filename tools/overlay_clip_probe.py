"""P3-B 验证：英文字幕条在真实裁切时刻（t=62.60）的改前/改后证据。

用 `EB_UI_FIT_CLIP=0/1` 分别跑，产物写到不同目录，帧图直接可比。
只读回放固定 fixture，不改配置、不改事件契约、不追加云端采集。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtGui import QColor, QPainter, QPixmap  # noqa: E402

import ui_baseline as U  # noqa: E402
from echobridge.events import Event  # noqa: E402

FIXTURE = ROOT / "docs/quality/ui_baseline/fixtures/en_aliyun_baidu.jsonl"
#: 结构回放里第一个 clip=True 的时刻。
CLIP_T = 62.60


def replay_to(app, script, t_end: float) -> None:
    panel, overlay = app.panel, app.overlay
    i, t = 0, 0.0
    while t <= t_end + 1e-6:
        while i < len(script) and script[i]["t"] <= t:
            e = script[i]
            i += 1
            ev = Event(kind=e["kind"], seg_id=e["seg_id"], text=e.get("text", ""),
                       t=t, meta=dict(e.get("meta") or {}))
            panel.apply_event(ev)
            overlay.apply_event(ev)
        U._flush(app)
        t = round(t + U.TICK, 3)


def shot(ov, path: Path) -> None:
    """逐行合成，不用整窗 `render()`。

    半透明无边框窗在 offscreen 平台上 `render()` 会把**上一帧**一起画出来，
    看上去像"两行字压在一起"——那是截图假象（同一时刻的行几何并不重叠）。
    这里只把当前可见的每一行画到各自的 y 上，背景给个实色便于读字。
    """
    pm = QPixmap(ov.size())
    pm.fill(QColor("#242932"))
    painter = QPainter(pm)
    for row in ov._flat:
        if id(row) not in ov._visible_ids:
            continue
        y = row.mapTo(ov, QPoint(0, 0)).y()
        row.render(painter, QPoint(0, y))
    painter.end()
    path.parent.mkdir(parents=True, exist_ok=True)
    pm.save(str(path))


def measure(app, tag: str) -> dict:
    ov = app.overlay
    rows = [r for r in ov._flat if id(r) in ov._visible_ids]
    out = {
        "tag": tag,
        "window": [ov.width(), ov.height()],
        "content_width": ov._content_width,
        "max_h": ov.max_h,
        "manual_h": ov._manual_h,
        "shown": ov._shown,
        "visible_rows": len(rows),
        "rows": [],
    }
    # **先读标签现状**：`_content_height()` 会顺手把标签高度刷到当前文本，
    # 先调它等于把"改前的裁切"抹掉。所有行记完再算内容高。
    for r in rows:
        g = r.geometry()
        need_src = r.src.heightForWidth(g.width()) if r.src.isVisible() and r.src.text() else 0
        need_dst = r.dst.heightForWidth(g.width()) if r.dst.text() else 0
        rec = {
            "seg": r.seg_id,
            "row_h": r.height(),
            "src_h": r.src.height(), "src_need": need_src,
            "dst_h": r.dst.height(), "dst_need": need_dst,
            "dst_lines": (r.dst.text().count("\n") + 1) if r.dst.text() else 0,
            "dst_chars": len(r.dst.text()),
            "dst_tail": r.dst.text()[-28:],
            "clipped": (r.src.height() < need_src - 1 if need_src else False)
                       or (r.dst.height() < need_dst - 1 if need_dst else False),
            "outside": r.mapTo(ov, __import__("PySide6.QtCore", fromlist=["QPoint"]).QPoint(0, 0)).y()
                       + r.height() > ov.height() - 1,
            "overlap_buttons": U._hits_buttons(ov, g),
        }
        out["rows"].append(rec)
    out["content_height_after_refresh"] = ov._content_height()
    out["clip_rate"] = sum(1 for x in out["rows"] if x["clipped"]) / max(1, len(rows))
    out["outside_rate"] = sum(1 for x in out["rows"] if x["outside"]) / max(1, len(rows))
    out["overlap_rate"] = sum(1 for x in out["rows"] if x["overlap_buttons"]) / max(1, len(rows))
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="docs/quality/ui_baseline/clip_probe")
    ap.add_argument("--label", default="after")
    args = ap.parse_args()

    out_dir = ROOT / args.out / args.label
    app = U.make_app()
    app.panel.show()
    app.overlay.show()
    app.app.processEvents()
    U.reset(app)
    script = U.load_script(FIXTURE)

    replay_to(app, script, CLIP_T)
    report: dict = {"fixture": str(FIXTURE.relative_to(ROOT)), "at": CLIP_T,
                    "fix_on": os.environ.get("EB_UI_FIT_CLIP", "1") != "0"}
    report["clip_moment"] = measure(app, "t62.60")
    shot(app.overlay, out_dir / "t62.60_overlay.png")

    # 长句：此刻的译文就是 344 字的长句，末行能不能看到，看 clipped/outside
    long_row = max((x for x in report["clip_moment"]["rows"]), key=lambda x: x["dst_chars"])
    report["long_sentence"] = {"chars": long_row["dst_chars"], "lines": long_row["dst_lines"],
                               "tail": long_row["dst_tail"],
                               "clipped": long_row["clipped"], "outside": long_row["outside"]}

    # 缩放：用户能拖的两档宽度，各自重新排版后再量
    resize = {}
    for width in (720, 1536):
        app.cfg.ui.overlay_width = width
        app.overlay.apply_ui_settings()
        U._flush(app)
        resize[str(width)] = measure(app, f"w{width}")
        shot(app.overlay, out_dir / f"w{width}_overlay.png")
    report["resize"] = resize
    app.cfg.ui.overlay_width = 1536
    app.overlay.apply_ui_settings()
    U._flush(app)

    # 迟到译文：给一个已经 sealed 的段塞草稿，内容不应变、也不该裁
    sealed = sorted(getattr(app.overlay, "_sealed", set()) or {1})
    seg = sealed[-1] if sealed else 1
    before = measure(app, "before_late")
    app.panel.apply_event(Event(kind="draft_translation", seg_id=seg,
                                text="late draft that must not overwrite", meta={"rev": 0}))
    app.overlay.apply_event(Event(kind="draft_translation", seg_id=seg,
                                  text="late draft that must not overwrite", meta={"rev": 0}))
    U._flush(app)
    after = measure(app, "after_late")
    report["late_translation"] = {
        "seg": seg,
        "text_unchanged": [x["dst_tail"] for x in before["rows"]]
                          == [x["dst_tail"] for x in after["rows"]],
        "clip_before": before["clip_rate"], "clip_after": after["clip_rate"],
        "outside_before": before["outside_rate"], "outside_after": after["outside_rate"],
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "clip_probe.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")

    cm = report["clip_moment"]
    print(f"  fix_on={report['fix_on']}  窗口 {cm['window']}  内容高 {cm['content_height_after_refresh']}"
          f"  裁切 {cm['clip_rate']:.0%}  越界 {cm['outside_rate']:.0%}  遮挡 {cm['overlap_rate']:.0%}")
    for r in cm["rows"]:
        print(f"    段{r['seg']}: dst {r['dst_h']}/{r['dst_need']}px  {r['dst_lines']} 行 "
              f"末行 {r['dst_tail']!r}")
    print(f"  缩放：" + " ".join(f"w{w}={v['clip_rate']:.0%}/{v['outside_rate']:.0%}"
                                for w, v in resize.items()))
    print(f"  迟到译文：内容不变 {report['late_translation']['text_unchanged']}")
    print(f"  产物 {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
