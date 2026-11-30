"""评测版本号。

**金标版本与运行器版本必须分开**：语料勘误升 `EVAL_VERSION`，
harness 修 bug 升 `HARNESS_VERSION`。混成一个号，就分不清"结果变了"
是数据变了还是执行器变了。
"""

from __future__ import annotations

#: 固定集 + 校验规则 + 评分规范的版本。勘误必须升版本并留记录，不静默覆盖。
EVAL_VERSION = "p4-eval-v1.2"

#: 评测执行器版本。只影响怎么跑、怎么记，不改金标。
HARNESS_VERSION = "p4-harness-v1.2"

__all__ = ["EVAL_VERSION", "HARNESS_VERSION"]
