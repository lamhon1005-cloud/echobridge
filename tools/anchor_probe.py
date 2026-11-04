"""只读验证：**同一个原文字符**在真实控件里的屏幕位置。

要回答的问题不是"映射表对不对"（那有 `tests/test_ui_anchor.py`），而是：
把"原文第 N 个字"换算成屏幕矩形之后，框住的到底是不是那个字——在宽窗、窄窗、
块内换行、块被拆开/合并这几种情况下都成立。

做法：
1. 用**真实控件**（`ControlPanel` + 真实字体）跑一次 `final`，让它自己排版；
2. 对每个宽度 `panel.resize()` + `_reflow_all()`（只读重排，不动滚动条）；
3. 用 `anchor.locate()` 把原文下标换成 `(块, 块内偏移)`，再用标签自己的
   `QFontMetrics` + 对齐方式算出字符矩形；
4. 把矩形画到渲染图上存 PNG——**图是给眼睛验的**，坐标在 JSON 里可复算。

不改滚动、不改字号语义、不改渲染路径；只是读几何。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from PySide6.QtCore import QPoint, QRect, Qt  # noqa: E402
from PySide6.QtGui import QColor, QFontMetrics, QPainter, QPen, QPixmap  # noqa: E402

import ui_baseline as U  # noqa: E402
from echobridge.events import Event  # noqa: E402
from echobridge.ui import anchor as A  # noqa: E402
#: 直接用**产品里的那份实现**，不在这里另写一份——否则验的是副本，不是产品。
from echobridge.ui.panel import _label_char_rect as char_rect  # noqa: E402

#: 被测文本。中文这段既有带标点的句子（句子是原子单位，宽度只影响块内换行），
#: 也有一长串**没有标点**的话（窄窗下会被按行拆成更多块）——两种都要覆盖。
TEXTS = {
    "zh": (
        "第一句讲的是安全检查的整改情况。"
        "第二句讲的是隐患整改的完成率比上个月提高了十二个百分点。"
        "所以我们现在看到的就是市场在这个位置反复震荡没有明确方向"
        "而且成交额一直上不去说明增量资金没有进来观望情绪比较浓"
        "这个时候最怕的就是追高因为一旦回落很容易被套住"
        "所以我们建议还是等一个明确的信号再动手不要着急"
    ),
    # 最后一句**故意不收口、也不带逗号**：宽度一窄，`textflow` 会按行把它拆成更多块，
    # 正好用来验"块被拆开后同一个字还能不能定位"。
    "en": (
        "There are hundreds of outlets on this campus and they open every single day. "
        "So the queue is long in the morning and nobody has the right to skip it "
        "because the staff are checking every single badge at the gate and the "
        "system is very slow when too many people arrive at the same time in the rain "
        "while the line keeps growing and nobody knows when it will finally end "
        "and the security team is doing what they can with the people they have "
        "so please be patient and keep your badge ready before you reach the gate"
    ),
}

#: 面板的最小宽是 900（左侧卡片占位），所以这三档都是**用户真能拖出来**的宽度。
#: 文本宽度分别是 ~546 / ~406 / ~346——跨度足够让长句在窄档被拆成更多块。
WIDTHS = (1180, 1000, 900)


def pick_anchors(raw: str, fracs=(0.05, 0.3, 0.55, 0.8)) -> list[int]:
    """挑几个**实字**当锚点（跳过空白与标点）。

    空白在折行处会被 `textflow` 吞掉，标点则常常单独落在行尾——两者都能定位，
    但拿它们当"这个字在哪"的样例读起来不直观。用 `isalnum()` 一挡即可
    （汉字、英文字母、数字都是 True）。
    """
    out: list[int] = []
    for frac in fracs:
        i = int(len(raw) * frac)
        while i < len(raw) and not raw[i].isalnum():
            i += 1
        if i < len(raw) and i not in out:
            out.append(i)
    return out


def blocks_of(panel, seg: int, ch: str = "src") -> list[str]:
    rows = panel._blocks.get(seg) or []
    return [(r.src if ch == "src" else r.dst).text() for r in rows]


def row_of(panel, seg: int, idx: int):
    rows = panel._blocks.get(seg) or []
    return rows[idx] if 0 <= idx < len(rows) else None


def probe_width(app, seg: int, raw: str, anchors: list[int], width: int) -> dict:
    """在一个宽度下算出每个锚点的 `(块, 偏移)` 与屏幕矩形。"""
    panel = app.panel
    panel.resize(width, 1600)
    # 面板默认最小宽 900（左侧卡片需要），窄窗场景要先把下限放开，
    # 否则 resize(360) 会被夹回 900，""窄窗"" 根本没测到。
    if panel.minimumWidth() > width:
        panel.setMinimumWidth(width)
    panel._reflow_all()                   # 只做排版，不动滚动条
    panel.stream.activate()
    app.app.processEvents()

    blocks = blocks_of(panel, seg)
    out = {"width": width, "panel_width": panel.width(),
           "text_width": panel._text_width(), "blocks": len(blocks),
           "anchors": []}
    for anchor in anchors:
        item = {"anchor": anchor, "char": raw[anchor] if 0 <= anchor < len(raw) else None}
        spot = A.locate(raw, blocks, anchor)
        if spot is None:
            item["ok"] = False
            item["reason"] = "locate_failed"
            out["anchors"].append(item)
            continue
        block_idx, offset = spot
        row = row_of(panel, seg, block_idx)
        if row is None:
            item.update(ok=False, reason="row_missing")
            out["anchors"].append(item)
            continue
        rect = char_rect(row.src, offset)
        if rect is None:
            item.update(ok=False, reason="rect_unavailable")
            out["anchors"].append(item)
            continue
        abs_rect = QRect(rect)
        abs_rect.moveTopLeft(row.src.geometry().topLeft() + rect.topLeft() + row.geometry().topLeft())
        item.update(
            ok=blocks[block_idx][offset] == raw[anchor],
            block=block_idx,
            offset=offset,
            block_text_head=blocks[block_idx][:24],
            rect_in_label=[rect.x(), rect.y(), rect.width(), rect.height()],
            rect_in_content=[abs_rect.x(), abs_rect.y(), abs_rect.width(), abs_rect.height()],
            baseline_y=rect.y() + QFontMetrics(row.src.font()).ascent(),
        )
        out["anchors"].append(item)
    return out


def render_with_markers(app, seg: int, results: dict, out_dir: Path, label: str) -> Path | None:
    """把每个锚点的矩形画到内容图上，存 PNG（给眼睛验，不参与判定）。"""
    panel = app.panel
    rows = [r for r in (panel._blocks.get(seg) or []) if r.isVisible()]
    if not rows:
        return None
    height = max(r.geometry().bottom() for r in rows) + 1
    width = panel.scroll.widget().width()
    pm = QPixmap(width, min(height, 2600))
    pm.fill(QColor("#ffffff"))
    painter = QPainter(pm)
    for row in rows:
        painter.save()
        painter.translate(0, row.geometry().y())
        row.render(painter, QPoint(0, 0))
        painter.restore()

    painter.setPen(QPen(QColor("#e02424"), 2))
    for item in results["anchors"]:
        if not item.get("ok"):
            continue
        x, y, w, h = item["rect_in_content"]
        painter.drawRect(QRect(x, y, w, h))
        painter.drawLine(x, y + h, x + w, y + h)      # 基线，便于看是否贴着字的底
    painter.end()

    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{label}_w{results['width']}.png"
    pm.save(str(path))
    return path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="docs/quality/ui_baseline/anchor_probe")
    ap.add_argument("--seg", type=int, default=1)
    ap.add_argument("--lang", default="zh,en")
    args = ap.parse_args()

    out_dir = ROOT / args.out
    app = U.make_app()
    app.panel.setMinimumWidth(260)        # 让窄窗真的窄下来（只影响这次探针）
    app.panel.show()
    app.app.processEvents()

    report: dict = {"widths": list(WIDTHS), "langs": {}}
    for lang in filter(None, args.lang.split(",")):
        raw = TEXTS[lang]
        app.panel.clear_stream()
        app.app.processEvents()
        ev = Event(kind="final", seg_id=args.seg, text=raw,
                   meta={"rev": 1, "closed": True, "finished": True})
        app.panel.apply_event(ev)
        app.app.processEvents()

        anchors = pick_anchors(raw)
        runs = []
        for width in WIDTHS:
            res = probe_width(app, args.seg, raw, anchors, width)
            res["lang"] = lang
            png = render_with_markers(app, args.seg, res, out_dir, lang)
            res["png"] = str(png.relative_to(ROOT)) if png else None
            runs.append(res)
            print(f"  {lang} w={width:5d} 实际 {res['panel_width']:4d} 文本宽 {res['text_width']:4d} 块 {res['blocks']:2d} "
                  f"锚点 " + " ".join(
                      f"{a['anchor']}:{'✓' if a.get('ok') else '✗'}" for a in res["anchors"]))

        block_counts = sorted({r["blocks"] for r in runs})
        all_ok = all(a.get("ok") for r in runs for a in r["anchors"])
        report["langs"][lang] = {
            "text": raw,
            "anchors": anchors,
            "runs": runs,
            "block_counts": block_counts,
            "all_anchors_ok": all_ok,
            "block_split_observed": len(block_counts) > 1,
        }
        print(f"  {lang}: 全部锚点命中 {all_ok}；块数变化 {block_counts}")

    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "anchor_positions.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"结果：{path}")

    ok = all(v["all_anchors_ok"] and v["block_split_observed"] for v in report["langs"].values())
    print("结论：" + ("通过（每个宽度都能定位到同一个字）" if ok else "不通过"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
