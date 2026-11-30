"""P4-02 冻结清单的写入与校验。

    # 冻结（写出 JSON + .sha256）
    PYTHONPATH=src .venv/Scripts/python.exe tools/eval_manifest.py --write

    # 复核（任何金标/规则/规范被改都会红）
    PYTHONPATH=src .venv/Scripts/python.exe tools/eval_manifest.py --check

清单覆盖：三类主集 + 探针 + `dataset.py` 校验规则 + 评分规范。
运行器（harness）版本只写进清单的 `runtime`，不参与金标哈希。
"""

from __future__ import annotations

import argparse
import sys

from echobridge.eval.manifest import (
    MANIFEST_PATH,
    SHA_PATH,
    check_manifest,
    load_manifest,
    manifest_summary,
    write_manifest,
)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="P4-02 冻结清单")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--write", action="store_true", help="重建清单（会覆盖旧清单）")
    g.add_argument("--check", action="store_true", help="校验清单与文件是否一致")
    args = ap.parse_args(argv)

    if args.write:
        m = write_manifest()
        print(f"已写入 {MANIFEST_PATH}")
        print(f"已写入 {SHA_PATH}")
        print(manifest_summary(m))
        return 0

    errors = check_manifest()
    if errors:
        print(f"清单不通过：{len(errors)} 处", file=sys.stderr)
        for e in errors[:20]:
            print(f"  - {e}", file=sys.stderr)
        return 1
    print(f"清单通过：{manifest_summary(load_manifest())}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
