"""术语表本地工具（P4-03）。

    # 校验
    PYTHONPATH=src .venv/Scripts/python.exe tools/glossary.py \
        --file docs/quality/examples/glossary.example.json --validate

    # 试匹配（只打印命中，不改任何请求）
    PYTHONPATH=src .venv/Scripts/python.exe tools/glossary.py \
        --file docs/quality/examples/glossary.example.json --match "Series B closed" --src en --dst zh

    # JSON ↔ CSV
    PYTHONPATH=src .venv/Scripts/python.exe tools/glossary.py \
        --convert docs/quality/examples/glossary.example.json test video/eval_out/glossary.out.csv

**不读写 config.json，不碰 ASR 热词，不接 engine。**
"""

from __future__ import annotations

import argparse
import sys

from echobridge.mt.glossary import Glossary, GlossaryError, Term


def _template() -> Glossary:
    return Glossary(
        terms=[
            Term("Series B", "B轮融资", "en", "zh", "finance", True, ("B 轮", "B round")),
            Term("adverse event", "不良事件", "en", "zh", "medicine", True, ("adverse events",)),
        ]
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="翻译术语表（仅 MT，不碰 ASR 热词）")
    ap.add_argument("--file", help="术语表 .json / .csv")
    ap.add_argument("--validate", action="store_true", help="校验术语表")
    ap.add_argument("--match", metavar="TEXT", help="在给定文本上试匹配")
    ap.add_argument("--src", default="auto", help="源语言，默认 auto")
    ap.add_argument("--dst", default="auto", help="目标语言，默认 auto")
    ap.add_argument("--domain", default=None, help="领域过滤，如 finance")
    ap.add_argument("--limit", type=int, default=8, help="最多返回几条（默认 8）")
    ap.add_argument("--convert", nargs=2, metavar=("IN", "OUT"), help="JSON ↔ CSV 转换")
    ap.add_argument("--init", metavar="OUT", help="写一份示例术语表")
    args = ap.parse_args(argv)

    if args.init:
        try:
            _template().save(args.init)
        except GlossaryError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已写入示例术语表：{args.init}")
        return 0

    if args.convert:
        src, dst = args.convert
        try:
            g = Glossary.load(src)
            g.save(dst)
        except GlossaryError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已转换 {src} → {dst}（{len(g)} 条）")
        return 0

    if not args.file:
        ap.print_help()
        return 2

    try:
        g = Glossary.load(args.file)
    except GlossaryError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    errors = g.validate()
    if args.validate:
        print(f"{args.file}: {len(g)} 条（强制 {sum(1 for t in g if t.mandatory)} 条）")
        if errors:
            print(f"不合法：{len(errors)} 处", file=sys.stderr)
            for e in errors[:20]:
                print(f"  - {e}", file=sys.stderr)
            return 1
        print("校验通过。")
        return 0

    if errors:
        print(f"术语表不合法：{len(errors)} 处（先跑 --validate）", file=sys.stderr)
        return 1

    if args.match is not None:
        hits = g.match(
            args.match,
            src_lang=args.src,
            dst_lang=args.dst,
            domain=args.domain,
            limit=args.limit,
        )
        conflicts = g.conflicts(
            args.match, src_lang=args.src, dst_lang=args.dst, domain=args.domain
        )
        if args.domain in (None, ""):
            domain_label = "general（默认，不跨领域）"
        elif str(args.domain).lower() in ("all", "*"):
            domain_label = f"{args.domain}（跨领域诊断）"
        else:
            domain_label = args.domain
        print(f"命中 {len(hits)} 条（{args.src}>{args.dst}，领域 {domain_label}）")
        for t in hits:
            flag = "强制" if t.mandatory else "偏好"
            print(f"  [{flag}] {t.source} → {t.target}  ({t.term_id})")
        if conflicts:
            print(f"发现 {len(conflicts)} 处命中冲突（不会生成注入结果）：", file=sys.stderr)
            for c in conflicts:
                print(f"  ! {c}", file=sys.stderr)
            return 1
        return 0

    ap.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
