"""从 transcribe 日志里提取 final 文本序列，离线重放 RowAssembler，定位分叉点。"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from echobridge.subtitle import (  # noqa: E402
    RowAssembler,
    ends_with_sentence,
    extends,
    sentence_state,
    starts_new_sentence,
)

LINE = re.compile(r"^\s*([\d.]+)s\s+■\s+#(\d+)\s+(.*?)\s+\{'dur_s'.*?'seg':\s*(\d+)", re.S)


def parse(log: Path) -> list[tuple[float, int, str]]:
    out = []
    for raw in log.read_text(encoding="utf-8", errors="ignore").splitlines():
        m = LINE.match(raw)
        if m:
            out.append((float(m.group(1)), int(m.group(2)), m.group(3).strip()))
    return out


def main() -> None:
    log = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/vt1.log")
    seq = parse(log)
    print(f"共 {len(seq)} 条 final\n")

    r = RowAssembler()
    prev_row = None
    for i, (ts, logged_row, text) in enumerate(seq, 1):
        row = r._row
        before = row.full if row else ""
        rid, full, closed = r.commit(i, text)
        jump = ""
        if prev_row is not None and rid != prev_row:
            jump = f"   <<< 换行 {prev_row} -> {rid}"
        prev_row = rid
        mark = "" if rid == logged_row else f"  (日志是 #{logged_row})"
        print(f"{ts:6.2f}s seg{i:<3} row{rid}{mark}{jump}")
        if jump:
            print(f"        上一行: {before[-60:]!r}")
            print(f"        新文本: {text[-60:]!r}")
            print(f"        extends(prev,new)={extends(before, text)} "
                  f"state(prev)={sentence_state(before)} "
                  f"newstart={starts_new_sentence(text)} "
                  f"closed(prev)={row.closed if row else None} "
                  f"end={ends_with_sentence(before)}")
        print(f"        现在: {full[-60:]!r}  len={len(full)}")


if __name__ == "__main__":
    main()
