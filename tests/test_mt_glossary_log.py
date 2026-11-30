"""P4-04 术语日志的文本边界。

A 的实证：`ALLOW_TEXT=False` 时 `mt_glossary` 仍写入完整 `原词→译法`，
冲突详情也可能含原文。脱敏必须在**构造字段**时完成——订阅者和落盘拿的是同一份
record，不能指望写盘层再过滤。
"""

from __future__ import annotations

import json

import pytest

from echobridge import bench
from echobridge.engine import glossary_bench_fields
from echobridge.mt.glossary import Glossary, Term, plan_injection


@pytest.fixture(autouse=True)
def _clean_bench():
    old = bench.ALLOW_TEXT
    bench.close()
    yield
    bench.close()
    bench.ALLOW_TEXT = old


def _plan_with_alias_and_preferred():
    g = Glossary(
        [
            Term("Project Heron", "鹭计划", "en", "zh", "general", True, ("HN-17",)),
            Term("yield", "收益率", "en", "zh", "general", False),
        ]
    )
    return plan_injection(
        g, "HN-17 yield", src_lang="en", dst_lang="zh", domain="general", provider_mode="prompt"
    )


def _plan_conflict():
    g = Glossary(
        [
            Term("yield", "产量", "en", "zh", "general", True),
            Term("yield", "收益率", "en", "zh", "finance", True),
        ]
    )
    return plan_injection(
        g, "yield", src_lang="en", dst_lang="zh", domain="finance", provider_mode="prompt"
    )


def _read(path):
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


def test_logging_redacts_terms_and_keeps_counts(tmp_path):
    plan = _plan_with_alias_and_preferred()
    assert plan.sent == 2

    captured = []
    bench.bind(tmp_path / "b.jsonl", probe="mt_glossary")
    bench.subscribe(captured.append)
    bench.ALLOW_TEXT = False
    fields = glossary_bench_fields(
        plan, row=1, seg=1, provider="fake", context_sent=2, prepare_ms=1.2
    )
    bench.note("mt_glossary", **fields)
    bench.close()

    disk = [r for r in _read(tmp_path / "b.jsonl") if r["kind"] == "mt_glossary"][0]
    sub = [r for r in captured if r["kind"] == "mt_glossary"][0]
    assert disk == sub, "落盘与订阅者必须是同一份脱敏 record"

    for rec in (disk, sub):
        text = json.dumps(rec, ensure_ascii=False)
        for secret in ("Project Heron", "HN-17", "鹭计划", "yield", "收益率"):
            assert secret not in text
        assert rec["terms_digest"] and len(rec["terms_digest"]) == 2
        assert rec["selected"] == 2 and rec["sent"] == 2
        assert rec["context_sent"] == 2
        assert rec["prepare_ms"] == 1.2
        assert "terms" not in rec


def test_logging_redacts_conflict_detail(tmp_path):
    plan = _plan_conflict()
    assert plan.reason == "conflict"

    captured = []
    bench.bind(tmp_path / "c.jsonl", probe="mt_glossary")
    bench.subscribe(captured.append)
    bench.ALLOW_TEXT = False
    bench.note(
        "mt_glossary",
        **glossary_bench_fields(
            plan, row=2, seg=2, provider="fake", context_sent=0, prepare_ms=0.3
        ),
    )
    bench.close()

    disk = [r for r in _read(tmp_path / "c.jsonl") if r["kind"] == "mt_glossary"][0]
    sub = [r for r in captured if r["kind"] == "mt_glossary"][0]
    assert disk == sub
    for rec in (disk, sub):
        text = json.dumps(rec, ensure_ascii=False)
        for secret in ("yield", "产量", "收益率"):
            assert secret not in text
        assert rec["conflict_code"] == "glossary_conflict"
        assert rec["conflict_digest"]
        assert "conflict" not in rec


def test_logging_allows_text_only_when_explicit(tmp_path):
    plan = _plan_with_alias_and_preferred()
    bench.bind(tmp_path / "t.jsonl", probe="mt_glossary")
    bench.ALLOW_TEXT = True
    bench.note(
        "mt_glossary",
        **glossary_bench_fields(
            plan, row=3, seg=3, provider="fake", context_sent=0, prepare_ms=0.0
        ),
    )
    bench.close()
    rec = [r for r in _read(tmp_path / "t.jsonl") if r["kind"] == "mt_glossary"][0]
    assert "HN-17 → 鹭计划（原词：Project Heron）" in rec["terms"]
    assert "yield → 收益率" in rec["terms"]
