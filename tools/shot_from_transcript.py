"""把一次 transcribe 的日志回放到字幕面板，离屏截图验收。

    PYTHONPATH=src .venv/Scripts/python.exe -m echobridge transcribe 音频 --realtime > run.log 2>&1
    QT_QPA_PLATFORM=offscreen PYTHONPATH=src .venv/Scripts/python.exe tools/shot_from_transcript.py run.log

按日志里的顺序喂 final / translation 事件，最后 grab 一张图，并逐块打印。
好处是不用重跑识别（云端调用要钱），也能对比任何一次历史运行。
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

from PySide6.QtWidgets import QApplication  # noqa: E402

from echobridge.config import AppConfig  # noqa: E402
from echobridge.events import Event  # noqa: E402
from echobridge.ui.fonts import apply_ui_font  # noqa: E402
from echobridge.ui.panel import ControlPanel  # noqa: E402

OUT = Path(__file__).resolve().parents[1] / "docs"

#    23.29s  ■ #24 Every single day ...   {'dur_s': 1.3, ...}
#    26.31s  译 #24 每天都有机会向总统提问。
_FINAL = re.compile(r"^\s*[\d.]+s\s+■(?:草稿)?\s+#(\d+)\s+(.*?)\s+\{.*?'rev':\s*\d+", re.S)
_FINAL_NOMETA = re.compile(r"^\s*[\d.]+s\s+■(?:草稿)?\s+#(\d+)\s+(.*?)\s*$")
_TRANS = re.compile(r"^\s*[\d.]+s\s+译(?:·临时)?\s+#(\d+)\s+(.*?)\s*$")


def parse(log: Path) -> list[tuple[str, int, str]]:
    out: list[tuple[str, int, str]] = []
    for raw in log.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = _TRANS.match(raw)
        if m:
            out.append(("translation", int(m.group(1)), m.group(2).strip()))
            continue
        m = _FINAL.match(raw) or _FINAL_NOMETA.match(raw)
        if m:
            out.append(("final", int(m.group(1)), m.group(2).strip()))
    return out


def main() -> int:
    if len(sys.argv) < 2:
        print("用法: shot_from_transcript.py <run.log> [输出.png]")
        return 2
    log = Path(sys.argv[1])
    dst = Path(sys.argv[2]) if len(sys.argv) > 2 else OUT / "shot_from_transcript.png"
    events = parse(log)
    print(f"解析到 {len(events)} 条事件")

    app = QApplication(sys.argv)
    apply_ui_font(app)
    cfg = AppConfig.load()
    cfg.asr.language = "en"

    panel = ControlPanel(cfg)
    panel.resize(780, 820)
    panel.set_running(True)
    panel.show()
    app.processEvents()

    for kind, seg, text in events:
        panel.apply_event(Event(kind, seg, text))
    app.processEvents()

    blocks = list(panel._flat)
    print(f"共 {len(blocks)} 块")
    for i, b in enumerate(blocks, 1):
        print(f"--- 块 {i} (row {b.seg_id}) ---")
        print("原文:", b.src.text().replace("\n", " / "))
        print("译文:", b.dst.text().replace("\n", " / "))

    panel.grab().save(str(dst))
    print("saved:", dst)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
