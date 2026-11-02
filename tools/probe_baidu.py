"""命令行包装：逻辑在 echobridge.probe，这里只做入口。

    python tools/probe_baidu.py [--wav x.wav] [--skip-asr]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from echobridge.probe import run  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--wav", default="samples/speech_zh.mp3")
    ap.add_argument("--skip-asr", action="store_true")
    a = ap.parse_args()
    return run(wav=a.wav, skip_asr=a.skip_asr)


if __name__ == "__main__":
    raise SystemExit(main())
