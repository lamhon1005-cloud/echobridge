"""P4-02 冻结清单：金标、校验规则、评分规范的完整 SHA-256。

**为什么把 dataset.py 和评分规范也纳入哈希**：
只锁 JSONL 挡不住"规则悄悄改了"——同一批语料，校验器放宽一条，
"通过率"就变了。所以金标哈希覆盖三类文件：

  1. `data/*.jsonl`（主集参与评分，`probes.jsonl` 不参与）；
  2. `dataset.py`（校验规则）；
  3. `STAGE4_P4-02_SPEC.md`（评分规范）。

运行器（`harness.py`）**不进金标哈希**，只在运行产物里记 `harness_version`，
避免"修了执行器"被误读成"语料变了"。勘误必须升 `EVAL_VERSION` 并留记录，
不静默覆盖。
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .dataset import EVAL_VERSION, load_all, load_probes, summary
from .version import HARNESS_VERSION

ROOT = Path(__file__).resolve().parents[3]
MANIFEST_PATH = ROOT / "docs" / "quality" / "STAGE4_MANIFEST.json"
SHA_PATH = ROOT / "docs" / "quality" / "STAGE4_MANIFEST.sha256"

#: `scored=True` 参与评分；`False` 只作探针；`None` 是规则/规范，不参与评分。
GOLD_FILES: tuple[dict[str, Any], ...] = (
    {"path": "src/echobridge/eval/data/fin.jsonl", "role": "gold_corpus", "scored": True},
    {"path": "src/echobridge/eval/data/med.jsonl", "role": "gold_corpus", "scored": True},
    {"path": "src/echobridge/eval/data/tech.jsonl", "role": "gold_corpus", "scored": True},
    {"path": "src/echobridge/eval/data/probes.jsonl", "role": "probe", "scored": False},
    {"path": "src/echobridge/eval/dataset.py", "role": "validation_rules", "scored": None},
    {"path": "docs/quality/STAGE4_P4-02_SPEC.md", "role": "scoring_spec", "scored": None},
)


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_manifest(root: str | Path = ROOT) -> dict[str, Any]:
    base = Path(root)
    data_dir = base / "src" / "echobridge" / "eval" / "data"
    rows = load_all(data_dir)
    probes = load_probes(data_dir)
    entries: list[dict[str, Any]] = []
    for item in GOLD_FILES:
        p = base / item["path"]
        if not p.exists():
            raise FileNotFoundError(f"冻结清单缺少文件：{p}")
        entries.append(
            {
                **item,
                "sha256": sha256_file(p),
                "bytes": p.stat().st_size,
            }
        )
    return {
        "eval_version": EVAL_VERSION,
        "frozen_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "counts": {
            "total": len(rows),
            "ambiguous": sum(1 for r in rows if r.get("ambiguous")),
            "probes": len(probes),
            "by_domain": dict(Counter(r["domain"] for r in rows)),
            "by_dir": dict(Counter(r["dir"] for r in rows)),
        },
        "gold": entries,
        "runtime": {
            "harness_version": HARNESS_VERSION,
            "note": "运行器版本不参与金标哈希；运行产物里另记，避免与语料版本混淆",
        },
        "errata": [],
        "policy": "金标勘误必须升 eval_version 并写入 errata，不静默覆盖",
    }


def _sha_lines(manifest: dict[str, Any]) -> str:
    return "".join(f"{e['sha256']}  {e['path']}\n" for e in manifest["gold"])


def write_manifest(
    root: str | Path = ROOT,
    manifest_path: str | Path | None = None,
    sha_path: str | Path | None = None,
) -> dict[str, Any]:
    """写 JSON 清单 + 传统 `.sha256` 文本，返回 manifest。"""
    manifest = build_manifest(root)
    mp = Path(manifest_path) if manifest_path else MANIFEST_PATH
    sp = Path(sha_path) if sha_path else SHA_PATH
    mp.parent.mkdir(parents=True, exist_ok=True)
    mp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    sp.write_text(_sha_lines(manifest), encoding="utf-8", newline="\n")
    return manifest


def load_manifest(path: str | Path | None = None) -> dict[str, Any]:
    p = Path(path) if path else MANIFEST_PATH
    return json.loads(p.read_text(encoding="utf-8"))


def verify_entry(root: str | Path, entry: dict[str, Any]) -> list[str]:
    """校验单个条目；路径不存在、哈希或字节数不符都算错。"""
    p = Path(root) / entry.get("path", "")
    if not p.exists():
        return [f"缺少文件：{entry.get('path')}"]
    actual = sha256_file(p)
    errors: list[str] = []
    if actual != entry.get("sha256"):
        errors.append(f"哈希不符：{entry.get('path')}（期望 {entry.get('sha256')}，实际 {actual}）")
    if "bytes" in entry and p.stat().st_size != entry["bytes"]:
        errors.append(f"字节数不符：{entry.get('path')}（期望 {entry['bytes']}，实际 {p.stat().st_size}）")
    return errors


def check_manifest(
    root: str | Path = ROOT,
    manifest_path: str | Path | None = None,
    sha_path: str | Path | None = None,
) -> list[str]:
    """返回错误列表；空 = 冻结状态与文件一致。"""
    base = Path(root)
    mp = Path(manifest_path) if manifest_path else MANIFEST_PATH
    if not mp.exists():
        return [f"清单不存在：{mp}（先运行 tools/eval_manifest.py --write）"]
    try:
        manifest = load_manifest(mp)
    except Exception as exc:
        return [f"清单无法解析：{type(exc).__name__}: {exc}"]

    errors: list[str] = []
    if manifest.get("eval_version") != EVAL_VERSION:
        errors.append(
            f"版本不一致：清单 {manifest.get('eval_version')!r}，代码 {EVAL_VERSION!r}；"
            "勘误后必须升版本并重建清单"
        )
    entries = manifest.get("gold") or []
    if not entries:
        errors.append("清单没有 gold 条目")
    for entry in entries:
        errors.extend(verify_entry(base, entry))

    # 条数与歧义数也钉住：只换内容不改文件数时，哈希会抓到；这里防"清单本身写错"。
    data_dir = base / "src" / "echobridge" / "eval" / "data"
    rows = load_all(data_dir)
    probes = load_probes(data_dir)
    counts = {
        "total": len(rows),
        "ambiguous": sum(1 for r in rows if r.get("ambiguous")),
        "probes": len(probes),
        "by_domain": dict(Counter(r["domain"] for r in rows)),
        "by_dir": dict(Counter(r["dir"] for r in rows)),
    }
    recorded = manifest.get("counts") or {}
    for key, value in counts.items():
        if recorded.get(key) != value:
            errors.append(f"条数不一致：{key} 清单 {recorded.get(key)!r}，实际 {value!r}")

    # `.sha256` 文本必须与 JSON 清单同步，避免两份清单各说各话。
    sp = Path(sha_path) if sha_path else SHA_PATH
    if sp.exists():
        want = _sha_lines(manifest)
        got = sp.read_text(encoding="utf-8")
        if got != want:
            errors.append(f"`.sha256` 与 JSON 清单不一致：{sp}")
    else:
        errors.append(f"缺少 `.sha256`：{sp}")
    return errors


def manifest_summary(manifest: dict[str, Any]) -> str:
    """一行摘要，给 CLI 用。"""
    s = summary(load_all())
    return (
        f"{manifest.get('eval_version')} · {s['total']} 句 / {s['ambiguous']} 歧义 · "
        f"{len(manifest.get('gold', []))} 项哈希 · harness "
        f"{manifest.get('runtime', {}).get('harness_version')}"
    )
