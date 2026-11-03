"""量「事件进 GUI → 真正开始绘制」这一段（`L6`）。

为什么单独一个探针
------------------
`bench_e2e.py` 不建界面（界面会抢焦点、也不好自动化）。可 `L6` 恰恰只在界面里
才存在：`panel.apply_event()` → 50ms 攒批 → `_reflow()` → `setText` → Qt 绘制。
这里用离屏 Qt 把这条路径跑起来，注入**合成事件**，量每一步到 `QEvent.Paint` 的间隔。

必须说清楚的边界
----------------
* 量到的是**绘制事件开始**，不是屏幕光子；离屏模式没有真实合成器，光子更无从谈起。
* 事件是注入的，不是真实会议；但走的是与线上完全相同的 `apply_event` 代码。
* 因此 `L6` 只能回答"界面这一段自己占了多少毫秒"，不能代表端到端体感。

用法
----
    QT_QPA_PLATFORM=offscreen PYTHONPATH=src .venv/Scripts/python.exe tools/probe_paint.py
"""

from __future__ import annotations

import json
import os
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from echobridge import bench  # noqa: E402
from echobridge.config import CONFIG_PATH, AppConfig  # noqa: E402
from echobridge.events import Event  # noqa: E402
from echobridge.ui.panel import ControlPanel  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "quality" / "results"

ZH = "各位同事，今天上午我们讨论三件事：第三季度的安全检查结果、隐患整改的完成率，以及下个月的优先事项。"
EN = ("Good morning everyone. Let me walk you through three things this morning: "
      "the Q3 safety inspection results, the remediation completion rate, and next month's priorities.")


def spin(app: QApplication, ms: int) -> None:
    """跑事件循环 `ms` 毫秒（让 QTimer 攒批与 paint 都有机会发生）。"""
    end = time.perf_counter() + ms / 1000.0
    while time.perf_counter() < end:
        app.processEvents()
        time.sleep(0.004)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="eb_paint_"))
    cfg = AppConfig()
    if CONFIG_PATH.exists():
        shutil.copy2(CONFIG_PATH, tmp / "config.json")
        cfg = AppConfig.load(tmp / "config.json")

    OUT.mkdir(parents=True, exist_ok=True)
    jsonl = OUT / f"paint_probe_{time.strftime('%Y%m%d_%H%M%S')}.jsonl"
    paints: list[dict] = []
    bench.bind(jsonl, probe="paint", platform=sys.platform, qt="offscreen")
    bench.subscribe(paints.append)

    app = QApplication([])
    panel = ControlPanel(cfg)
    panel.resize(1000, 720)
    panel.show()
    spin(app, 120)

    samples: dict[str, list[float]] = {"partial": [], "final": [], "translation": []}
    for rep in range(6):
        rid = 100 + rep
        for step, (kind, text) in enumerate(
            (
                ("partial", (ZH if rep % 2 == 0 else EN)[: 18 + rep * 6]),
                ("final", (ZH if rep % 2 == 0 else EN)[: 40 + rep * 10]),
                ("translation", (EN if rep % 2 == 0 else ZH)[: 30 + rep * 8]),
            )
        ):
            # 译文事件要求这一行已经有原文，否则 panel 会直接 return
            if kind == "translation" and rid not in panel._src_raw:
                continue
            t_apply = bench.now()
            panel.apply_event(Event(kind, rid, text))
            before = len(paints)
            spin(app, 140)
            got = [p for p in paints[before:] if p.get("row") == rid and p["t"] >= t_apply]
            if got:
                samples[kind].append((got[0]["t"] - t_apply) * 1000)

    bench.close()
    shutil.rmtree(tmp, ignore_errors=True)

    out = {"platform": sys.platform, "qt": "offscreen", "injected_events": True}
    for k, vals in samples.items():
        if not vals:
            continue
        out[k] = {
            "n": len(vals),
            "p50": round(bench.pct(vals, 50), 1),
            "p95": round(bench.pct(vals, 95), 1),
            "max": round(max(vals), 1),
            "mean": round(statistics.fmean(vals), 1),
        }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    (OUT / f"paint_probe_{time.strftime('%Y%m%d_%H%M%S')}.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n原始记录：{jsonl}")
    print("注：绘制事件开始 ≠ 屏幕光子；事件是注入的，不是真实会议。")
    return 0 if any(samples.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
