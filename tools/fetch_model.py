"""拉取 sherpa-onnx 流式识别模型。

    python tools/fetch_model.py                      # 默认中英双语（小、快）
    python tools/fetch_model.py --repo csukuangfj/sherpa-onnx-streaming-zipformer-zh-xlarge-int8-2025-06-30

自动从仓库文件清单里挑出 transducer 需要的四件套（tokens / encoder / decoder / joiner），
优先 int8，省带宽也省内存。
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

DEFAULT_REPO = "csukuangfj/sherpa-onnx-streaming-zipformer-bilingual-zh-en-2023-02-20"
MIRRORS = ["https://hf-mirror.com", "https://huggingface.co"]


def listing(repo: str) -> list[str]:
    for base in MIRRORS:
        try:
            with urllib.request.urlopen(f"{base}/api/models/{repo}", timeout=30) as r:
                data = json.load(r)
            return [s["rfilename"] for s in data.get("siblings", [])]
        except Exception as e:
            print(f"  列目录失败（{base}）: {e}")
    raise SystemExit("无法读取仓库清单")


def pick(files: list[str]) -> list[str]:
    want: list[str] = []

    def first(pred) -> str | None:
        for f in files:
            if pred(f):
                return f
        return None

    enc = first(lambda f: f.startswith("encoder") and f.endswith(".int8.onnx")) or first(
        lambda f: f.startswith("encoder") and f.endswith(".onnx")
    )
    dec = first(lambda f: f.startswith("decoder") and f.endswith(".int8.onnx")) or first(
        lambda f: f.startswith("decoder") and f.endswith(".onnx")
    )
    joi = first(lambda f: f.startswith("joiner") and f.endswith(".int8.onnx")) or first(
        lambda f: f.startswith("joiner") and f.endswith(".onnx")
    )
    for x in (enc, dec, joi, "tokens.txt", "bpe.model"):
        if x and x in files:
            want.append(x)
    want += [f for f in files if f.startswith("test_wavs/") and f.endswith(".wav")][:2]
    return want


def download(url: str, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".part")
    with urllib.request.urlopen(url, timeout=60) as r, tmp.open("wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done = 0
        while chunk := r.read(1 << 20):
            f.write(chunk)
            done += len(chunk)
            if total:
                print(f"\r  {dst.name}: {done/1e6:6.1f}/{total/1e6:.1f} MB ({done*100/total:5.1f}%)", end="")
            else:
                print(f"\r  {dst.name}: {done/1e6:6.1f} MB", end="")
        print()
    tmp.replace(dst)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="models")
    ap.add_argument("--repo", default=DEFAULT_REPO)
    args = ap.parse_args()

    target = Path(args.out).resolve() / args.repo.split("/")[-1]
    print(f"仓库 {args.repo}\n目标 {target}")
    files = pick(listing(args.repo))
    print("文件:", ", ".join(files))

    for rel in files:
        dst = target / rel
        if dst.exists() and dst.stat().st_size > 1024:
            print(f"  跳过 {rel}（{dst.stat().st_size/1e6:.1f} MB）")
            continue
        ok = False
        for base in MIRRORS:
            try:
                download(f"{base}/{args.repo}/resolve/main/{rel}", dst)
                ok = True
                break
            except Exception as e:
                print(f"  失败 {rel}: {e}")
        if not ok:
            print(f"无法下载 {rel}", file=sys.stderr)
            return 2

    print("\n完成：")
    for p in sorted(target.rglob("*")):
        if p.is_file():
            print(f"  {str(p.relative_to(target)):48s} {p.stat().st_size/1e6:8.1f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
