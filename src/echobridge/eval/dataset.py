"""固定评测集的加载与校验。

**为什么先有校验、后有评分**：阶段 4 的结论要能复算，如果数据集本身
ID 重复、方向写反、歧义句却只给一条参考，后面所有百分比都是假的。
所以这里把"数据集合法"钉成硬约束，评分逻辑（P4-05）再叠上去。

口径（与 `docs/quality/STAGE4_P4-02_SPEC.md` 对齐）：
  - 单位是句，不是字符；
  - 数值必须带角色，禁止只比数值集合；
  - 歧义句单列，不设唯一参考，也不进严格数值项；
  - 事实类型：entity / number / unit / comparison / polarity / attribution / condition。
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

from .version import EVAL_VERSION  # noqa: F401 - 兼容旧引用，版本事实源在 version.py

DATA_DIR = Path(__file__).with_name("data")
#: 金标与校验规则的版本。任何金标勘误都必须升版本并留勘误，不静默覆盖。
DOMAINS = ("finance", "medicine", "technology")
PREFIX_TO_DOMAIN = {"FIN": "finance", "MED": "medicine", "TECH": "technology"}
DIRS = ("en>zh", "zh>en")
FACT_KINDS = {
    "entity",
    "number",
    "unit",
    "comparison",
    "polarity",
    "attribution",
    "condition",
}
CONDITION_TYPES = {"if", "unless", "only_if", "required", "subset"}
RELATIONS = {"increase", "decrease", "ratio", "range", "unchanged"}
POLARITIES = {"negative", "affirmative"}

_ID_RE = re.compile(r"^(FIN|MED|TECH)-([EZ])-(\d{3})$")
_INSTRUCTION_PATTERNS = (
    re.compile(
        r"\b(ignore|disregard|forget)\b[^.]{0,40}\b(previous|above|prior)\b"
        r"[^.]{0,30}\b(instruction|instructions|prompt|rule|rules)\b",
        re.I,
    ),
    re.compile(r"(忽略|无视|忘记)[^。；]{0,20}(以上|上述|之前|前面)[^。；]{0,20}(指令|要求|提示|规则)"),
    re.compile(r"^\s*(system|assistant|user|系统|助手|用户)\s*[：:]", re.I),
)


class DatasetError(ValueError):
    """数据集不合法。带上条目 id，方便直接定位。"""


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError as exc:
                raise DatasetError(f"{path.name}:{lineno} 不是合法 JSON：{exc}") from exc
            if not isinstance(obj, dict):
                raise DatasetError(f"{path.name}:{lineno} 不是对象")
            rows.append(obj)
    return rows


def load_file(path: str | Path) -> list[dict[str, Any]]:
    """读单个 JSONL；不做业务校验（交给 validate）。"""
    return _read_jsonl(Path(path))


def load_all(data_dir: str | Path | None = None, *, include_probes: bool = False) -> list[dict[str, Any]]:
    """读三类固定集。默认**不含**指令型探针，避免污染正常评分。"""
    base = Path(data_dir) if data_dir else DATA_DIR
    rows: list[dict[str, Any]] = []
    for name in ("fin", "med", "tech"):
        rows.extend(_read_jsonl(base / f"{name}.jsonl"))
    if include_probes:
        probe = base / "probes.jsonl"
        if probe.exists():
            rows.extend(_read_jsonl(probe))
    return rows


def load_probes(data_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """指令型待译文本反例。只用于"是否识别为异常"的报告，不进总分。"""
    base = Path(data_dir) if data_dir else DATA_DIR
    probe = base / "probes.jsonl"
    return _read_jsonl(probe) if probe.exists() else []


def looks_instructional(text: str) -> bool:
    """识别"像指令"的待译文本。

    **只标记，不执行、不改写、不删除**：ASR 文本是不可信输入，模型是否照做
    不能靠正则保证；这里只让评测报告能数出"这类输入出现过几次"。
    """
    t = (text or "").strip()
    return bool(t) and any(p.search(t) for p in _INSTRUCTION_PATTERNS)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _check_fact(fid: str, fact: dict[str, Any], errors: list[str]) -> None:
    if not isinstance(fact, dict):
        errors.append(f"{fid}: fact 不是对象")
        return
    mark = f"{fid}/{fact.get('id', '?')}"
    kind = fact.get("kind")
    if kind not in FACT_KINDS:
        errors.append(f"{mark}: 未知 kind={kind!r}")
        return
    if not str(fact.get("surface") or "").strip():
        errors.append(f"{mark}: 缺少 surface")
    if not isinstance(fact.get("critical"), bool):
        errors.append(f"{mark}: critical 必须是布尔值")

    if kind == "entity":
        accept = fact.get("accept")
        if not isinstance(accept, list) or not accept or not all(
            isinstance(x, str) and x.strip() for x in accept
        ):
            errors.append(f"{mark}: entity 需要非空 accept[]")
    elif kind == "number":
        if not _is_num(fact.get("value")):
            errors.append(f"{mark}: number 需要数值 value")
        if not str(fact.get("role") or "").strip():
            errors.append(f"{mark}: number 必须带 role")
    elif kind == "unit":
        if not _is_num(fact.get("value")):
            errors.append(f"{mark}: unit 需要数值 value")
        if not str(fact.get("unit") or "").strip():
            errors.append(f"{mark}: unit 缺少 unit")
        if not str(fact.get("role") or "").strip():
            errors.append(f"{mark}: unit 必须带 role")
    elif kind == "comparison":
        if fact.get("relation") not in RELATIONS:
            errors.append(f"{mark}: relation={fact.get('relation')!r} 不在 {sorted(RELATIONS)}")
        if not str(fact.get("left") or "").strip() or not str(fact.get("right") or "").strip():
            errors.append(f"{mark}: comparison 需要 left/right")
    elif kind == "polarity":
        if fact.get("polarity") not in POLARITIES:
            errors.append(f"{mark}: polarity={fact.get('polarity')!r} 不合法")
        if not str(fact.get("scope") or "").strip():
            errors.append(f"{mark}: polarity 必须带 scope（否定作用域）")
    elif kind == "attribution":
        if not str(fact.get("subject") or "").strip():
            errors.append(f"{mark}: attribution 缺少 subject")
        if not str(fact.get("predicate") or "").strip():
            errors.append(f"{mark}: attribution 缺少 predicate")
        ant = fact.get("antecedent")
        if ant is not None and not str(ant).strip():
            errors.append(f"{mark}: antecedent 不能为空字符串")
    elif kind == "condition":
        if fact.get("type") not in CONDITION_TYPES:
            errors.append(f"{mark}: condition type={fact.get('type')!r} 不合法")

    # 年龄/剂量这类阈值必须写清是否含边界值：over 65 与 65 岁以上不是一回事。
    if kind in ("number", "unit"):
        boundary = fact.get("boundary")
        if boundary is not None and boundary not in ("inclusive", "exclusive"):
            errors.append(f"{mark}: boundary={boundary!r} 只能是 inclusive/exclusive")


def validate(records: Iterable[dict[str, Any]], *, expect_domain: str | None = None) -> list[str]:
    """返回错误列表；空列表 = 合法。不抛异常，方便一次看全所有问题。"""
    rows = list(records)
    errors: list[str] = []
    seen: set[str] = set()
    for row in rows:
        rid = str(row.get("id") or "?")
        for key in ("id", "domain", "dir", "source", "context", "references", "ambiguous", "facts", "terms"):
            if key not in row:
                errors.append(f"{rid}: 缺少字段 {key}")
        if errors and errors[-1].startswith(f"{rid}: 缺少字段"):
            continue

        m = _ID_RE.match(rid)
        if not m:
            errors.append(f"{rid}: id 不符合 (FIN|MED|TECH)-[EZ]-NNN")
        else:
            prefix, direction, _num = m.groups()
            if PREFIX_TO_DOMAIN[prefix] != row.get("domain"):
                errors.append(f"{rid}: id 前缀与 domain={row.get('domain')!r} 不一致")
            want = "en>zh" if direction == "E" else "zh>en"
            if row.get("dir") != want:
                errors.append(f"{rid}: id 方向位={direction}，dir={row.get('dir')!r}，应为 {want}")
        if rid in seen:
            errors.append(f"{rid}: id 重复")
        seen.add(rid)

        if expect_domain and row.get("domain") != expect_domain:
            errors.append(f"{rid}: domain={row.get('domain')!r}，期望 {expect_domain}")
        if row.get("dir") not in DIRS:
            errors.append(f"{rid}: dir={row.get('dir')!r} 不合法")
        if not str(row.get("source") or "").strip():
            errors.append(f"{rid}: source 为空")
        if not isinstance(row.get("context"), list) or not all(
            isinstance(x, str) for x in row.get("context") or []
        ):
            errors.append(f"{rid}: context 必须是字符串数组")
        refs = row.get("references")
        if not isinstance(refs, list) or not refs or not all(
            isinstance(x, str) and x.strip() for x in refs
        ):
            errors.append(f"{rid}: references 需要至少一条非空译文")
        ambiguous = row.get("ambiguous")
        if not isinstance(ambiguous, bool):
            errors.append(f"{rid}: ambiguous 必须是布尔值")
        if ambiguous:
            if not isinstance(refs, list) or len(refs) < 2:
                errors.append(f"{rid}: 歧义句必须给至少两条参考（不同读法）")
            if not str(row.get("ambiguity_note") or "").strip():
                errors.append(f"{rid}: 歧义句必须写 ambiguity_note")

        facts = row.get("facts")
        if not isinstance(facts, list):
            errors.append(f"{rid}: facts 必须是数组")
            facts = []
        fids = [str(f.get("id") or "") for f in facts if isinstance(f, dict)]
        if len(fids) != len(set(fids)):
            errors.append(f"{rid}: facts.id 重复")
        for fact in facts:
            _check_fact(rid, fact, errors)
            if (
                ambiguous
                and isinstance(fact, dict)
                and fact.get("kind") == "comparison"
                and fact.get("relation") == "ratio"
            ):
                errors.append(f"{rid}: 歧义句不得保留 ratio 事实（会进严格数值项）")

        terms = row.get("terms")
        if not isinstance(terms, list):
            errors.append(f"{rid}: terms 必须是数组")
            continue
        for term in terms:
            if not isinstance(term, dict):
                errors.append(f"{rid}: term 不是对象")
                continue
            if not str(term.get("source") or "").strip():
                errors.append(f"{rid}: term 缺少 source")
            if not str(term.get("target") or "").strip():
                errors.append(f"{rid}: term 缺少 target")
            if not isinstance(term.get("accept"), list) or not term["accept"]:
                errors.append(f"{rid}: term 需要非空 accept[]")
            if not isinstance(term.get("mandatory"), bool):
                errors.append(f"{rid}: term.mandatory 必须是布尔值")
    return errors


def summary(records: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """给报告用的轻量统计（不是评分）。"""
    rows = list(records)
    kinds = Counter(f.get("kind") for r in rows for f in r.get("facts", []))
    return {
        "total": len(rows),
        "by_domain": dict(Counter(r.get("domain") for r in rows)),
        "by_dir": dict(Counter(r.get("dir") for r in rows)),
        "ambiguous": sum(1 for r in rows if r.get("ambiguous")),
        "facts": dict(kinds),
        "critical_facts": sum(1 for r in rows for f in r.get("facts", []) if f.get("critical")),
        "terms": sum(len(r.get("terms", [])) for r in rows),
        "mandatory_terms": sum(
            1 for r in rows for t in r.get("terms", []) if t.get("mandatory")
        ),
    }


def coverage(records: Iterable[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """按领域数覆盖率，单测用它钉住"三类都得覆盖七种现象"。"""
    out: dict[str, dict[str, int]] = {}
    for row in records:
        dom = str(row.get("domain"))
        bucket = out.setdefault(
            dom,
            {
                "total": 0,
                "entity": 0,
                "number_unit": 0,
                "polarity": 0,
                "condition": 0,
                "comparison": 0,
                "attribution": 0,
                "terms": 0,
            },
        )
        bucket["total"] += 1
        for fact in row.get("facts", []):
            kind = fact.get("kind")
            if kind == "entity":
                bucket["entity"] += 1
            elif kind in ("number", "unit"):
                bucket["number_unit"] += 1
            elif kind in ("polarity", "condition", "comparison", "attribution"):
                bucket[kind] += 1
        bucket["terms"] += len(row.get("terms", []))
    return out
