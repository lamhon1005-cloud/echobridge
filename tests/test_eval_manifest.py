"""P4-02 冻结清单 —— 防静默覆盖。

清单必须覆盖：
  - 三类主集 + 探针（探针标注不参与评分）；
  - `dataset.py` 校验规则；
  - 评分规范 `STAGE4_P4-02_SPEC.md`。

运行器版本只记在 `runtime`，不参与金标哈希。
"""

from __future__ import annotations

from echobridge.eval import EVAL_VERSION, check_manifest, load_manifest, sha256_file, verify_entry
from echobridge.eval.manifest import MANIFEST_PATH, SHA_PATH


def test_manifest_exists_and_passes() -> None:
    assert MANIFEST_PATH.exists(), "先运行 tools/eval_manifest.py --write"
    assert SHA_PATH.exists()
    assert check_manifest() == []


def test_manifest_records_versions_and_scoring_flags() -> None:
    m = load_manifest()
    assert m["eval_version"] == EVAL_VERSION
    assert m["runtime"]["harness_version"].startswith("p4-harness-")
    assert m["counts"]["total"] == 120
    assert m["counts"]["ambiguous"] == 3
    assert m["counts"]["probes"] >= 12, "探针集含依赖上文的对照与指令/标记探针"

    roles = {e["role"]: e for e in m["gold"]}
    assert {"gold_corpus", "probe", "validation_rules", "scoring_spec"} <= set(roles)
    assert roles["probe"]["scored"] is False
    assert all(e["scored"] is True for e in m["gold"] if e["role"] == "gold_corpus")
    assert roles["validation_rules"]["scored"] is None
    assert roles["scoring_spec"]["scored"] is None


def test_hash_mismatch_is_detected(tmp_path) -> None:
    p = tmp_path / "sample.txt"
    p.write_bytes(b"gold")
    entry = {"path": "sample.txt", "sha256": sha256_file(p), "bytes": 4}
    assert verify_entry(tmp_path, entry) == []

    p.write_bytes(b"changed")
    errors = verify_entry(tmp_path, entry)
    assert any("哈希不符" in e for e in errors)
    assert any("字节数不符" in e for e in errors)
