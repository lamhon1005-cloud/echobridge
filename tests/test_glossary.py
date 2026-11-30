"""P4-03 术语表 —— 模型、方向/领域过滤、本地导入导出。

钉住四件事：
1. 术语表**只约束翻译**，不读写 ASR 配置；本文件不 import config/engine。
2. 方向与领域过滤正确，别名命中不改变指定译法。
3. 拉丁词按词边界匹配，CJK 按子串匹配。
4. JSON/CSV 往返无损；CSV 带 BOM，Excel 可直接打开。
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from echobridge.mt.glossary import Glossary, GlossaryConflictError, GlossaryError, Term

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_DIR = ROOT / "docs" / "quality" / "examples"
JSON_SAMPLE = EXAMPLE_DIR / "glossary.example.json"
CSV_SAMPLE = EXAMPLE_DIR / "glossary.example.csv"


def test_examples_load_validate_and_agree() -> None:
    j = Glossary.load(JSON_SAMPLE)
    c = Glossary.load(CSV_SAMPLE)
    assert j.validate() == []
    assert c.validate() == []
    assert len(j) == 8
    assert sorted(t.term_id for t in j) == sorted(t.term_id for t in c)
    assert j.to_dict()["terms"] == c.to_dict()["terms"]


def test_direction_filter() -> None:
    g = Glossary.load(JSON_SAMPLE)
    assert [t.source for t in g.match("Series B closed.", src_lang="en", dst_lang="zh", domain="finance")] == [
        "Series B"
    ]
    assert g.match("Series B closed.", src_lang="zh", dst_lang="en", domain="finance") == []
    # auto 是通配：不知道方向时仍能命中，但不改变指定译法
    assert [t.source for t in g.match("Series B", src_lang="auto", dst_lang="auto", domain="finance")] == [
        "Series B"
    ]


def test_domain_filter_and_general_fallback() -> None:
    g = Glossary(
        terms=[
            Term("dosage", "剂量", "en", "zh", "medicine", True),
            Term("protocol", "方案", "en", "zh", "general", False),
            Term("yield", "收益率", "en", "zh", "finance", True),
        ]
    )
    got = {t.source for t in g.match("dosage protocol yield", src_lang="en", dst_lang="zh", domain="medicine")}
    assert got == {"dosage", "protocol"}
    # 未给领域时只取 general，避免跨领域假阳性
    got_default = {t.source for t in g.match("dosage protocol yield", src_lang="en", dst_lang="zh")}
    assert got_default == {"protocol"}
    got_all = {
        t.source
        for t in g.match("dosage protocol yield", src_lang="en", dst_lang="zh", domain="all")
    }
    assert got_all == {"dosage", "protocol", "yield"}


def test_alias_hits_once_and_keeps_target() -> None:
    g = Glossary.load(JSON_SAMPLE)
    hits = g.match("The B round closed.", src_lang="en", dst_lang="zh", domain="finance")
    assert [t.source for t in hits] == ["Series B"]
    assert hits[0].target == "B轮融资"


def test_latin_word_boundary_and_cjk_substring() -> None:
    g = Glossary(
        terms=[
            Term("API", "接口", "en", "zh", "technology", True),
            Term("肝功能不全", "hepatic impairment", "zh", "en", "medicine", True),
        ]
    )
    assert g.match("CAPITAL", src_lang="en", dst_lang="zh", domain="all") == []
    assert [t.source for t in g.match("the API gateway", src_lang="en", dst_lang="zh", domain="technology")] == ["API"]
    assert [
        t.source for t in g.match("严重肝功能不全患者", src_lang="zh", dst_lang="en", domain="medicine")
    ] == ["肝功能不全"]


def test_longest_first_and_limit() -> None:
    g = Glossary(
        terms=[
            Term("API", "接口", "en", "zh", "technology", True),
            Term("API gateway", "API 网关", "en", "zh", "technology", True),
        ]
    )
    hits = g.match("the API gateway", src_lang="en", dst_lang="zh", domain="technology")
    assert [t.source for t in hits] == ["API gateway", "API"]
    assert [t.source for t in g.match("the API gateway", src_lang="en", dst_lang="zh", domain="technology", limit=1)] == [
        "API gateway"
    ]
    assert g.pairs("the API gateway", src_lang="en", dst_lang="zh", domain="technology") == [
        ("API gateway", "API 网关"),
        ("API", "接口"),
    ]


def test_json_and_csv_roundtrip(tmp_path) -> None:
    g = Glossary.load(JSON_SAMPLE)
    jp = tmp_path / "out.json"
    cp = tmp_path / "out.csv"
    g.save(jp)
    g.save(cp)

    assert cp.read_bytes().startswith(b"\xef\xbb\xbf"), "CSV 必须带 BOM，Excel 才不乱码"
    assert Glossary.load(jp).to_dict() == g.to_dict()
    assert Glossary.load(cp).to_dict() == g.to_dict()


def test_validation_rejects_common_mistakes(tmp_path) -> None:
    bad = Glossary(
        terms=[
            Term("", "x", "en", "zh"),
            Term("same", "same", "zh", "zh"),
            Term("dup", "一", "en", "zh", "finance", True),
            Term("dup", "二", "en", "zh", "finance", True),
        ]
    )
    errs = "\n".join(bad.validate())
    assert "source 不能为空" in errs
    assert "源语言与目标语言相同" in errs
    assert "重复" in errs
    with pytest.raises(GlossaryError):
        bad.save(tmp_path / "bad.json")


def test_unknown_fields_are_rejected(tmp_path) -> None:
    with pytest.raises(GlossaryError, match="未知字段"):
        Term.from_dict({"source": "a", "target": "b", "hotword": True})

    p = tmp_path / "bad.csv"
    p.write_text("source,target,hotword\na,b,true\n", encoding="utf-8")
    with pytest.raises(GlossaryError, match="未知列"):
        Glossary.load(p)


# ---------------------------------------------------------------- 冲突


def test_conflict_between_general_and_domain_term() -> None:
    g = Glossary(
        [
            Term("yield", "产量", "en", "zh", "general", True),
            Term("yield", "收益率", "en", "zh", "finance", True),
        ]
    )
    assert g.conflicts("yield", src_lang="en", dst_lang="zh", domain="medicine") == []
    conflicts = g.conflicts("yield", src_lang="en", dst_lang="zh", domain="finance")
    assert [c.surface for c in conflicts] == ["yield"]
    assert set(conflicts[0].targets) == {"产量", "收益率"}

    with pytest.raises(GlossaryConflictError):
        g.pairs("yield", src_lang="en", dst_lang="zh", domain="finance")
    with pytest.raises(GlossaryConflictError):
        g.pairs("yield", src_lang="en", dst_lang="zh", domain="all")
    assert g.pairs("yield", src_lang="en", dst_lang="zh", domain="medicine") == [("yield", "产量")]


def test_target_case_difference_is_a_conflict() -> None:
    """mW 与 MW 可能分别是毫瓦/兆瓦，不能折叠成一个译法。"""
    g = Glossary(
        [
            Term("unit", "mW", "en", "zh", "general", True),
            Term("unit", "MW", "en", "zh", "finance", True),
        ]
    )
    assert g.validate() == []
    conflicts = g.conflicts("unit", src_lang="en", dst_lang="zh", domain="finance")
    assert len(conflicts) == 1
    assert set(conflicts[0].targets) == {"mW", "MW"}
    with pytest.raises(GlossaryConflictError):
        g.pairs("unit", src_lang="en", dst_lang="zh", domain="finance")


def test_identical_target_still_deduped() -> None:
    g = Glossary(
        [
            Term("unit", "mW", "en", "zh", "general", True),
            Term("unit", "mW", "en", "zh", "finance", False),
        ]
    )
    assert g.conflicts("unit", src_lang="en", dst_lang="zh", domain="finance") == []
    sel = g.select("unit", src_lang="en", dst_lang="zh", domain="finance")
    assert sel.total == 1
    assert sel.pairs == [("unit", "mW")]


def test_target_case_conflict_is_not_hidden_by_truncation() -> None:
    terms = [Term(f"t{i}", f"T{i}", "en", "zh", "general", True) for i in range(8)]
    terms += [
        Term("unit", "mW", "en", "zh", "general", True),
        Term("unit", "MW", "en", "zh", "finance", True),
    ]
    g = Glossary(terms)
    text = " ".join(f"t{i}" for i in range(8)) + " unit"
    with pytest.raises(GlossaryConflictError):
        g.pairs(text, src_lang="en", dst_lang="zh", domain="finance", limit=1)


def test_conflict_via_shared_alias() -> None:
    g = Glossary(
        [
            Term("run rate", "年化收入", "en", "zh", "finance", True, ("ARR",)),
            Term("ARR", "应收账款", "en", "zh", "finance", True),
        ]
    )
    conflicts = g.conflicts("ARR grew 20%", src_lang="en", dst_lang="zh", domain="finance")
    assert len(conflicts) == 1
    assert conflicts[0].surface == "ARR"
    assert set(conflicts[0].targets) == {"年化收入", "应收账款"}


def test_conflict_with_wildcard_direction() -> None:
    g = Glossary(
        [
            Term("yield", "产量", "auto", "zh", "general", True),
            Term("yield", "收益率", "en", "zh", "finance", True),
        ]
    )
    with pytest.raises(GlossaryConflictError):
        g.pairs("yield", src_lang="en", dst_lang="zh", domain="finance")


def test_same_target_is_deduped_not_conflict() -> None:
    g = Glossary(
        [
            Term("yield", "收益率", "en", "zh", "general", True),
            Term("yield", "收益率", "en", "zh", "finance", False),
        ]
    )
    assert g.conflicts("yield", src_lang="en", dst_lang="zh", domain="finance") == []
    sel = g.select("yield", src_lang="en", dst_lang="zh", domain="finance")
    assert sel.pairs == [("yield", "收益率")]
    assert sel.total == 1 and sel.truncated == 0


def test_same_target_via_alias_is_deduped_and_prefers_source_term() -> None:
    """原词命中优先于仅别名命中；同面同译法只注入一条。"""
    g = Glossary(
        [
            Term("yield", "收益率", "en", "zh", "general", True),
            Term("return", "收益率", "en", "zh", "finance", True, ("yield",)),
        ]
    )
    sel = g.select("yield", src_lang="en", dst_lang="zh", domain="finance")
    assert sel.total == 1
    assert sel.pairs == [("yield", "收益率")]


def test_conflict_is_checked_before_truncation() -> None:
    terms = [Term(f"t{i}", f"T{i}", "en", "zh", "general", True) for i in range(8)]
    terms += [
        Term("yield", "产量", "en", "zh", "general", True),
        Term("yield", "收益率", "en", "zh", "general", True),
    ]
    g = Glossary(terms)
    text = " ".join(f"t{i}" for i in range(8)) + " yield"
    # limit=1 时冲突项本会被截掉；仍必须先报冲突
    with pytest.raises(GlossaryConflictError):
        g.pairs(text, src_lang="en", dst_lang="zh", domain="general", limit=1)


# ---------------------------------------------------------------- 排序与截断


def test_mandatory_first_then_actual_matched_length() -> None:
    g = Glossary(
        [
            # 长别名不在文本里，不能拿来抬高优先级
            Term("API", "接口", "en", "zh", "technology", False, ("API gateway cluster",)),
            Term("service", "服务", "en", "zh", "technology", True),
        ]
    )
    sel = g.select("API service", src_lang="en", dst_lang="zh", domain="technology", limit=1)
    assert sel.pairs == [("service", "服务")], "强制项优先，且不按未命中的长别名排序"
    assert sel.total == 2
    assert sel.truncated == 1
    assert sel.truncated_mandatory == 0


def test_actual_surface_length_decides_when_same_priority() -> None:
    g = Glossary(
        [
            Term("API", "接口", "en", "zh", "technology", False, ("API gateway cluster",)),
            Term("service", "服务", "en", "zh", "technology", False),
        ]
    )
    sel = g.select("API service", src_lang="en", dst_lang="zh", domain="technology", limit=2)
    assert sel.pairs == [("service", "服务"), ("API", "接口")]


def test_truncated_mandatory_is_counted() -> None:
    terms = [Term(f"t{i}", f"T{i}", "en", "zh", "general", True) for i in range(10)]
    g = Glossary(terms)
    text = " ".join(f"t{i}" for i in range(10))
    sel = g.select(text, src_lang="en", dst_lang="zh", domain="general", limit=8)
    assert sel.total == 10
    assert sel.truncated == 2
    assert sel.truncated_mandatory == 2, "必须如实记录强制项被截断的数量"


# ---------------------------------------------------------------- CSV 无损


def test_csv_refuses_alias_containing_pipe(tmp_path) -> None:
    g = Glossary([Term("x", "y", "en", "zh", "general", True, ("X|Y",))])
    assert g.validate() == []
    with pytest.raises(GlossaryError, match="无法无损导出"):
        g.save(tmp_path / "g.csv")

    jp = tmp_path / "g.json"
    g.save(jp)
    assert Glossary.load(jp).terms[0].aliases == ("X|Y",)


def test_csv_roundtrip_commas_and_quotes(tmp_path) -> None:
    g = Glossary([Term("x", "y", "en", "zh", "general", True, ('a,b', 'say "hi"'))])
    cp = tmp_path / "g.csv"
    g.save(cp)
    assert Glossary.load(cp).terms[0].aliases == ('a,b', 'say "hi"')


# ---------------------------------------------------------------- 示例交付


def test_examples_are_tracked_not_ignored() -> None:
    for path in (JSON_SAMPLE, CSV_SAMPLE):
        assert path.exists(), f"示例不在仓库内：{path}"
        r = subprocess.run(
            ["git", "check-ignore", "-q", str(path)],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        assert r.returncode == 1, f"{path} 仍被 gitignore 排除，检出环境会缺文件"
