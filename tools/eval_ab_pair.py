"""同一模型、同一输入的开关对照：按冻结样本 ID 配对两轮。

    PYTHONPATH=src .venv/Scripts/python.exe tools/eval_ab_pair.py \
        --a ../.review_tmp/p_on --b ../.review_tmp/p_off

配对键是 `item_id`（冻结样本 ID），**不是**输入指纹：按指纹配对时，
"输入确实变了"的那几条恰好配不上，全部漏掉。指纹用来核验两件事：
正文是否同一句（`source_sha1`），以及输入是否只在目标开关上不同
（`input_sha1` 的变化必须与实际发出的 context/terms 是否不同一致）。

输出 `ab_pairs.json`；`verified=false` 时返回码 1，可直接进 CI。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from echobridge.eval.harness import (  # noqa: E402
    contrast_report,
    load_run,
    pair_by_id,
)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--a", required=True, help="第一轮 run 目录（如 context=on）")
    ap.add_argument("--b", required=True, help="第二轮 run 目录（如 context=off）")
    ap.add_argument("--out", default="", help="报告路径；默认写到 --a 目录下 ab_pairs.json")
    ap.add_argument(
        "--expect", choices=["", "context", "terms", "glossary"], default="",
        help="只允许这一个开关变化（terms=glossary）；填了就按它核验，别的不许跟着变",
    )
    args = ap.parse_args()

    rows_a, rows_b = load_run(args.a), load_run(args.b)
    pairing = pair_by_id(rows_a, rows_b, expect=args.expect)
    # 题面检查是数据集属性：只在一轮内做。两轮合并会让同一 item 出现两次，
    # 每组变成 4 条，被判成"不是一开一关两条"。
    contrast = contrast_report(rows_a)

    report = {"pairing": pairing, "contrast": contrast}
    out = Path(args.out) if args.out else Path(args.a) / "ab_pairs.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(
        f"配对 {pairing['n_pairs']} 条｜输入变化 {pairing['n_changed_inputs']} 条｜"
        f"未配上 {len(pairing['unpaired'])} 条｜核验 {pairing['verified']}"
    )
    for reason in pairing.get("reasons") or []:
        print(f"  ✗ {reason}")
    for bad in pairing["run_mismatch"][:4]:
        print(f"  ✗ 运行条件 {bad['field']}：{bad['reason']}（{bad['a']} vs {bad['b']}）")
    dup = pairing.get("duplicates") or {}
    if dup.get("a") or dup.get("b"):
        print(f"  ✗ 重复样本 a={dup.get('a')} b={dup.get('b')}")
    for bad in pairing["violations"][:5]:
        print(f"  ✗ {bad['item_id']}: source_same={bad['source_same']} "
              f"changed={bad['input_changed']} expected={bad['expected_changed']}")
    if not contrast.get("applicable", True):
        # 术语 A/B 这类跑固定集的对照本来就没有语境探针：不适用 ≠ 不合格
        print(f"语境题面 不适用（{contrast.get('note', '')}）")
    else:
        print(f"语境题面 {'通过' if contrast['ok'] else '未通过'}（{len(contrast['pairs'])} 组）")
    return 0 if pairing["verified"] and contrast["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
