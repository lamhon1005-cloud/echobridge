"""同一个事件流同时喂主面板和字幕条，逐块对比两边显示的内容。

    PYTHONPATH=src .venv/Scripts/python.exe tools/compare_views.py <run.log>

字幕条是「一段一块」，主面板是「一句一块」，块数本来就会不同；
要核对的是**拼起来的内容是否一致**：有没有哪边缺句、多句、顺序错、译文没跟上。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

from PySide6.QtWidgets import QApplication  # noqa: E402

from echobridge.config import AppConfig  # noqa: E402
from echobridge.events import Event  # noqa: E402
from echobridge.ui.fonts import apply_ui_font  # noqa: E402
from echobridge.ui.overlay import Overlay  # noqa: E402
from echobridge.ui.panel import ControlPanel  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
from shot_from_transcript import parse  # noqa: E402


def flat(text: str) -> str:
    return "".join(text.split())


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: compare_views.py <run.log>")
        return 2
    events = parse(Path(sys.argv[1]))
    print(f"事件 {len(events)} 条")

    app = QApplication(sys.argv)
    apply_ui_font(app)
    cfg = AppConfig.load()
    cfg.asr.language = "en"

    panel = ControlPanel(cfg)
    panel.resize(780, 820)
    panel.set_running(True)
    panel.show()

    ov = Overlay(cfg)
    ov.resize(int(cfg.ui.overlay_width), 320)
    # 截图用：临时宽到 3 句，才看得出"一句一块"和主面板一致
    ov.history = 3
    ov.show()
    app.processEvents()

    for kind, seg, text in events:
        ev = Event(kind, seg, text)
        panel.apply_event(ev)
        ov.apply_event(ev)
    app.processEvents()
    ov._flush_layout()
    app.processEvents()

    print("\n=== 主面板（一句一块）===")
    p_src = []
    p_dst = []
    for i, b in enumerate(panel._flat, 1):
        s = b.src.text().replace("\n", " ")
        d = b.dst.text().replace("\n", " ")
        p_src.append(s)
        p_dst.append(d)
        print(f"{i:2d} | {s}")
        print(f"   | {d}")

    print("\n=== 字幕条（一段一块，只显示最近几块）===")
    o_src = []
    o_dst = []
    for i, r in enumerate(ov._flat, 1):
        vis = "显示" if id(r) in ov._visible_ids else "隐藏"
        s = r.src.text().replace("\n", " ")
        d = r.dst.text().replace("\n", " ")
        o_src.append(s if vis == "显示" else "")
        o_dst.append(d if vis == "显示" else "")
        print(f"{i:2d} [{vis}] | {s}")
        print(f"          | {d}")

    print("\n=== 对比 ===")
    ps, pd_ = flat("".join(p_src)), flat("".join(p_dst))
    os_, od = flat("".join(o_src)), flat("".join(o_dst))
    print(f"主面板 原文 {len(ps)} 字 / 译文 {len(pd_)} 字")
    print(f"字幕条 原文 {len(os_)} 字 / 译文 {len(od)} 字（只算可见块）")
    print("字幕条原文是全量的尾部:", ps.endswith(os_) if os_ else "—")
    print("字幕条译文是全量的尾部:", pd_.endswith(od) if od else "—")
    if ps != os_ and not ps.endswith(os_):
        print("  ! 原文不一致")
        print("    面板:", ps[-120:])
        print("    字幕:", os_[-120:])

    tag = sys.argv[2] if len(sys.argv) > 2 else "view"
    out = Path(__file__).resolve().parents[1] / "docs"
    panel.grab().save(str(out / f"{tag}_panel.png"))
    ov.grab().save(str(out / f"{tag}_overlay.png"))
    print("\nsaved:", out / f"{tag}_panel.png", "|", out / f"{tag}_overlay.png")
    print(f"字幕条可见 {len(ov._visible_ids)} 块 / 共 {len(ov._flat)} 块，_shown={ov._shown}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
