"""阶段 4 的离线评测集。

这里只有**数据、校验与冻结清单**，不参与运行时链路：
  - `dataset.load_all()` 读三类固定集；
  - `dataset.validate()` 在单测与 `tools/eval_mt.py --validate` 里用；
  - `dataset.looks_instructional()` 只做标记，不改写任何文本；
  - `manifest.check_manifest()` 防静默覆盖，金标勘误必须升版本。

数据全部为虚构实体，不含患者信息、未公开财报或会议内容。
"""

from .dataset import (
    DatasetError,
    coverage,
    load_all,
    load_file,
    load_probes,
    looks_instructional,
    summary,
    validate,
)
from .manifest import (
    build_manifest,
    check_manifest,
    load_manifest,
    sha256_file,
    verify_entry,
    write_manifest,
)
from .version import EVAL_VERSION, HARNESS_VERSION

__all__ = [
    "DatasetError",
    "EVAL_VERSION",
    "HARNESS_VERSION",
    "build_manifest",
    "check_manifest",
    "coverage",
    "load_all",
    "load_file",
    "load_manifest",
    "load_probes",
    "looks_instructional",
    "sha256_file",
    "summary",
    "validate",
    "verify_entry",
    "write_manifest",
]
