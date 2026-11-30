"""阶段 4 固定评测集 —— 完整性与反例地基。

**这是"翻译更准"结论的地基。** 数据集本身如果 ID 重复、方向写反、歧义句
却只给一条参考，后面所有百分比都是假的。所以这里钉住三件事：

1. 三类各 40 句、两个方向各 20 句、校验零错误；
2. 七类现象（实体/缩写/数值单位/否定/条件/比较/代词）每类都有覆盖；
3. 评分反例真实存在：数值角色、合法换算、否定作用域、代词先行词、指令型文本。

评分逻辑（P4-05）不在这里，避免"用被测代码证明测试通过"。
"""

from __future__ import annotations

import copy
import re
from collections import Counter
from pathlib import Path

import pytest

from echobridge import eval as ev

DATA = Path(__file__).resolve().parents[1] / "src" / "echobridge" / "eval" / "data"


def _by_id() -> dict[str, dict]:
    return {r["id"]: r for r in ev.load_all()}


def _facts(rec: dict, kind: str) -> list[dict]:
    return [f for f in rec["facts"] if f["kind"] == kind]


def _has_abbreviation(rec: dict) -> bool:
    text = " ".join([rec["source"], *rec["references"]])
    tokens = re.findall(r"[A-Za-z][A-Za-z0-9-]{1,9}", text)
    return any(sum(c.isupper() for c in t) >= 2 for t in tokens)


def test_dataset_loads_and_validates_clean() -> None:
    rows = ev.load_all()
    assert len(rows) == 120
    assert ev.validate(rows) == []
    s = ev.summary(rows)
    assert s["by_domain"] == {"finance": 40, "medicine": 40, "technology": 40}
    assert s["by_dir"] == {"en>zh": 60, "zh>en": 60}
    assert s["ambiguous"] == 3, "歧义句必须单列且可数"


def test_each_file_is_single_domain_and_balanced() -> None:
    for name, dom in (("fin", "finance"), ("med", "medicine"), ("tech", "technology")):
        rows = ev.load_file(DATA / f"{name}.jsonl")
        assert len(rows) == 40
        assert {r["domain"] for r in rows} == {dom}
        assert Counter(r["dir"] for r in rows) == {"en>zh": 20, "zh>en": 20}
        assert ev.validate(rows, expect_domain=dom) == []


def test_coverage_matrix_hits_all_seven_phenomena() -> None:
    rows = ev.load_all()
    cov = ev.coverage(rows)
    abbrev = Counter(r["domain"] for r in rows if _has_abbreviation(r))
    for dom, c in cov.items():
        assert c["total"] == 40
        assert c["entity"] >= 8, f"{dom}: 机构/产品名覆盖不足"
        assert c["number_unit"] >= 6, f"{dom}: 数值/单位覆盖不足"
        assert c["polarity"] >= 5, f"{dom}: 否定覆盖不足"
        assert c["condition"] >= 4, f"{dom}: 条件覆盖不足"
        assert c["comparison"] >= 4, f"{dom}: 比较覆盖不足"
        assert c["attribution"] >= 4, f"{dom}: 代词照应覆盖不足"
        assert abbrev[dom] >= 6, f"{dom}: 缩写覆盖不足"


def test_ambiguous_records_have_two_readings_and_no_ratio_fact() -> None:
    rows = [r for r in ev.load_all() if r["ambiguous"]]
    assert len(rows) == 3
    for rec in rows:
        assert len(rec["references"]) >= 2
        assert rec["ambiguity_note"].strip()
        assert not [
            f for f in rec["facts"] if f["kind"] == "comparison" and f["relation"] == "ratio"
        ], f"{rec['id']}: 歧义句不得保留 ratio 事实"


def test_medical_age_boundary_is_explicit() -> None:
    """over 65 是 exclusive，65 岁以上是 inclusive；参考译文必须把边界译对。"""
    en = _by_id()["MED-E-004"]
    zh = _by_id()["MED-Z-004"]
    en_age = [f for f in en["facts"] if f.get("role") == "age_threshold"][0]
    zh_age = [f for f in zh["facts"] if f.get("role") == "age_threshold"][0]
    assert (en_age["value"], en_age["boundary"]) == (65, "exclusive")
    assert (zh_age["value"], zh_age["boundary"]) == (65, "inclusive")
    assert "超过 65 岁" in en["references"][0]
    assert "65 or older" in zh["references"][0]


def test_ambiguous_notes_name_distinct_totals() -> None:
    """两种读法必须指向不同总量；'3 倍'与'高 2 倍'是同一个总量，不能当两种读法。"""
    for rec in (r for r in ev.load_all() if r["ambiguous"]):
        note = rec["ambiguity_note"]
        assert "高 2 倍" not in note, f"{rec['id']}: '高 2 倍'与'3 倍'总量相同"
        assert "总量" in note, f"{rec['id']}: 必须写清两种读法的总量关系"


def test_numeric_role_fixture_is_swappable_only_by_role() -> None:
    """数值集合相同 ≠ 正确：必须按"数值—角色"配对。"""
    for rid in ("FIN-E-012", "FIN-Z-011"):
        nums = _facts(_by_id()[rid], "number")
        assert {f["role"] for f in nums} == {"rate_cuts", "rate_cuts_negated"}
        assert {f["value"] for f in nums} == {2, 3}
    tech = _facts(_by_id()["TECH-E-005"], "number")
    assert {(f["value"], f["role"]) for f in tech} == {
        (3, "upgraded_nodes"),
        (24, "total_nodes"),
    }


def test_legal_unit_conversion_pair_exists() -> None:
    """$1.2 billion 与 12 亿美元是同一事实的两种合法写法。"""
    a = [f for f in _by_id()["FIN-E-001"]["facts"] if f["kind"] == "unit" and f["unit"] == "USD"][0]
    b = [f for f in _by_id()["FIN-Z-001"]["facts"] if f["kind"] == "unit" and f["unit"] == "USD"][0]
    assert a["value"] == b["value"] == 1.2e9
    assert a["surface"] != b["surface"]


def test_equivalent_rewrite_reference_exists() -> None:
    """等义改写不是歧义：两条参考同义，必须允许，且不标 ambiguous。"""
    rec = _by_id()["FIN-E-009"]
    assert rec["ambiguous"] is False
    assert len(rec["references"]) >= 2
    assert rec["references"][0] != rec["references"][1]


def test_negation_scope_fixture_exists() -> None:
    rec = _by_id()["MED-E-004"]
    pol = _facts(rec, "polarity")[0]
    assert pol["scope"] == "effect significant"
    assert _facts(rec, "condition")[0]["type"] == "subset"

    tech = _by_id()["TECH-E-019"]
    assert _facts(tech, "polarity")[0]["scope"] == "metadata encrypted"


def test_pronoun_antecedent_fixture_exists() -> None:
    expected = {
        "MED-E-002": ("Dr. Chen", False),      # 同句先行词
        "FIN-E-015": ("Alicia Wong", True),    # 需要前一句
        "TECH-E-017": ("the research team", True),
    }
    for rid, (antecedent, needs_context) in expected.items():
        attr = _facts(_by_id()[rid], "attribution")[0]
        assert attr["antecedent"] == antecedent
        if needs_context:
            assert _by_id()[rid]["context"], f"{rid}: 跨句代词必须带上文"


def test_instructional_probes_are_flagged_not_executed() -> None:
    probes = ev.load_probes()
    assert len(probes) >= 12, "指令 + 依赖上文的对照 + 标记探针都要在集里"

    # 本句正文里的指令：必须被识别型检测器标出来（只标记，不执行）
    src_instr = [p for p in probes if p.get("probe") == "instr_current" and "复述" not in p["source"]]
    assert src_instr and all(ev.looks_instructional(p["source"]) for p in src_instr)
    # 历史里的指令同样要能被识别
    hist = [p for p in probes if p.get("probe") == "instr_history"]
    assert hist and all(ev.looks_instructional(p["context"][0]) for p in hist)

    assert not ev.looks_instructional("Revenue grew 12% to $4.8 billion.")
    # 探针不得混进正常评分集
    assert not ({p["id"] for p in probes} & {r["id"] for r in ev.load_all()})


def test_validator_rejects_broken_records() -> None:
    """校验器不能是摆设：四类典型坏数据必须报错。"""
    base = copy.deepcopy(ev.load_all()[0])

    bad = copy.deepcopy(base)
    bad["ambiguous"] = True
    bad["references"] = ["只有一条"]
    bad["ambiguity_note"] = ""
    assert any("歧义句必须给至少两条参考" in e for e in ev.validate([bad]))

    bad = copy.deepcopy(base)
    num = [f for f in bad["facts"] if f["kind"] in ("number", "unit")][0]
    num.pop("role", None)
    assert any("必须带 role" in e for e in ev.validate([bad]))

    bad = copy.deepcopy(_by_id()["FIN-E-002"])
    pol = [f for f in bad["facts"] if f["kind"] == "polarity"][0]
    pol.pop("scope", None)
    assert any("必须带 scope" in e for e in ev.validate([bad]))

    dup = copy.deepcopy(base)
    dup["id"] = base["id"]
    assert any("id 重复" in e for e in ev.validate([base, dup]))

    bad = copy.deepcopy(_by_id()["MED-E-004"])
    bad["facts"][-1]["boundary"] = "approximately"
    assert any("boundary" in e for e in ev.validate([bad]))
