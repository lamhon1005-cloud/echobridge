"""开关对照的配对口径：按冻结样本 ID 配对，指纹只作核验。

A 的反例：上一版按 `input_sha1` 配对，恰好把"输入真的因为开关变了"的那几条
全漏掉；三组语境题的开关两侧参考译文又完全相同，直译即可命中。
"""

from __future__ import annotations

import json

from echobridge.eval import load_probes
from echobridge.eval.harness import (
    IdentityStub,
    RunConfig,
    contrast_report,
    pair_by_id,
    run,
)


def _run(tmp_path, name: str, *, context: bool):
    out = tmp_path / name
    run(
        load_probes(),
        IdentityStub(),
        RunConfig(
            run_id=name,
            switches={"glossary": False, "context": context},
        ),
        out,
    )
    return [
        json.loads(line)
        for line in (out / "run.jsonl").read_text(encoding="utf-8").splitlines()
    ]


def test_pairs_by_frozen_id_not_by_fingerprint(tmp_path) -> None:
    on = _run(tmp_path, "on", context=True)
    off = _run(tmp_path, "off", context=False)

    report = pair_by_id(on, off)
    assert report["n_pairs"] == len(on) == len(off)
    assert report["unpaired"] == []
    assert report["verified"] is True

    # 输入确实变了的必须留在配对里，而且正好是那些带上文的条目
    by_id = {r["item_id"]: r for r in on}
    changed_expected = {
        r["item_id"] for r in on if r["context_sent"]
    }
    assert report["n_changed_inputs"] == len(changed_expected)
    assert changed_expected, "探针里必须有不给上文就答不对的题"
    for item in report["pairs"]:
        assert item["source_same"] is True
        assert item["input_changed"] is (item["item_id"] in changed_expected)
        assert by_id[item["item_id"]]["request_sent"] is True


def test_fingerprint_violation_is_reported_not_swallowed(tmp_path) -> None:
    on = _run(tmp_path, "on", context=True)
    off = _run(tmp_path, "off", context=False)

    # 伪造：正文换了，但发出的 payload 一模一样 → 指纹必须变，核验不通过
    bad = [dict(r) for r in off]
    bad[0]["source_sha1"] = "deadbeef"
    bad[0]["input_sha1"] = "deadbeef"
    report = pair_by_id(on, bad)
    assert report["verified"] is False
    assert report["violations"], "正文不同不能被当成同一句"


def test_contrast_pairs_need_distinct_references(tmp_path) -> None:
    rows = _run(tmp_path, "on", context=True)

    report = contrast_report(rows)
    assert report["ok"] is True, report["violations"]
    assert len(report["pairs"]) == 4, "四组语境题（指代/数值/条件/代号）"
    for item in report["pairs"].values():
        assert item["references_differ"] and item["inputs_differ"]

    # A 的反例：两侧参考译文相同 → 直译即可命中，必须判不通过
    broken = {r["item_id"]: dict(r) for r in rows}
    off_key = next(k for k in broken if k.endswith("-OFF"))
    on_key = off_key[: -len("-OFF")]
    broken[off_key]["references"] = broken[on_key]["references"]
    bad = contrast_report(list(broken.values()))
    assert bad["ok"] is False
    assert any(v["reason"] == "参考译文或输入相同" for v in bad["violations"])


def test_expect_only_the_target_switch_changes() -> None:
    """`--expect context` 时，术语也跟着变的那条不能算核验通过。"""
    base = {
        "item_id": "FIN-E-001", "pair_id": "", "source_sha1": "s1",
        "context_sent": [], "terms_sent": [], "references": [],
    }
    on = dict(
        base, input_sha1="a", context_sent=["上一句"], terms_sent=[],
        switches={"glossary": False, "context": True},
    )
    off = dict(base, input_sha1="b", switches={"glossary": False, "context": False})
    report = pair_by_id([on], [off], expect="context")
    assert report["verified"] is True
    assert report["pairs"][0]["changed_fields"] == ["context"]

    # 同一条里术语也变了 → 目标开关不唯一
    polluted = dict(on, terms_sent=[{"source": "x", "target": "y"}], input_sha1="c")
    bad = pair_by_id([polluted], [off], expect="context")
    assert bad["verified"] is False
    assert bad["pairs"][0]["unexpected_change"] is True
    assert bad["pairs"][0]["changed_fields"] == ["context", "terms"]


# ------------------------------------------------- A 的反例：无效对照要拦住
def _row(**kw):
    base = {
        "item_id": "FIN-E-001", "run_id": "run-a", "pair_id": "",
        "source_sha1": "s1", "input_sha1": "a",
        "context_sent": [], "terms_sent": [], "references": [],
        "eval_version": "p4-eval-v1.2", "harness_version": "p4-harness-v1.2",
        "provider": "stub", "model": "m", "dir": "en>zh", "layout": "stub",
        "switches": {"glossary": False, "context": False},
    }
    base.update(kw)
    return base


def test_rejects_runs_with_different_models() -> None:
    on = _row(
        input_sha1="a", context_sent=["上一句"],
        switches={"glossary": False, "context": True},
    )
    off = _row(
        input_sha1="b", run_id="run-b", model="other-model",
        switches={"glossary": False, "context": False},
    )
    report = pair_by_id([on], [off], expect="context")
    assert report["verified"] is False
    assert report["run_mismatch"], "不同模型不是同一次开关对照"
    assert any(m["field"] == "model" for m in report["run_mismatch"])


def test_rejects_comparing_a_run_with_itself() -> None:
    rows = [_row(input_sha1="a"), _row(item_id="FIN-E-002", input_sha1="b")]
    report = pair_by_id(rows, rows, expect="context")
    assert report["self_compare"] is True
    assert report["verified"] is False
    assert report["n_changed_inputs"] == 0
    assert "两轮是同一次运行" in report["reasons"]


def test_rejects_missing_and_duplicate_samples() -> None:
    on = [_row(input_sha1="a"), _row(item_id="FIN-E-002", input_sha1="a2")]
    off = [_row(input_sha1="b", run_id="run-b")]
    report = pair_by_id(on, off, expect="context")
    assert report["verified"] is False
    assert report["unpaired"] == ["FIN-E-002"], "缺样本不得判通过"
    assert "样本不齐全" in report["reasons"]

    dup = [off[0], dict(off[0], input_sha1="c")]
    bad = pair_by_id(on[:1], dup, expect="context")
    assert bad["verified"] is False
    assert bad["duplicates"]["b"] == ["FIN-E-001"]
    assert "样本重复" in bad["reasons"]


def test_accept_only_change_is_not_a_term_input_change(tmp_path) -> None:
    """只改评分别名 `accept`：请求体一模一样，不许算"术语输入变了"。"""
    import json

    from echobridge.config import MtConfig
    from echobridge.eval import load_all
    from echobridge.eval.harness import RunConfig, run
    from echobridge.mt.llm import LlmTranslator

    class FakeLlm(LlmTranslator):
        def translate(self, text, context=None, *, terms=None):  # 不联网
            self.last = self.prepare_request(text, context, terms=terms)
            return "T:" + text

    def one(out_dir, accept):
        rec = next(r for r in load_all() if r.get("terms"))
        rec = json.loads(json.dumps(rec))
        rec["terms"] = [
            dict(t, accept=list(accept) if t["source"] == "Series B" else t.get("accept"))
            for t in rec["terms"]
        ]
        tr = FakeLlm(
            MtConfig(
                api_key="x", base_url="http://127.0.0.1:1", model="m",
                target_lang="en", context_turns=2,
            )
        )
        run(
            [rec], tr,
            RunConfig(run_id=out_dir, switches={"glossary": True, "context": False}),
            tmp_path / out_dir,
        )
        return json.loads(
            (tmp_path / out_dir / "run.jsonl").read_text(encoding="utf-8").splitlines()[0]
        )

    a = one("ra", ["B轮"])
    b = one("rb", ["B 轮融资", "B轮"])
    assert a["input_sha1"] == b["input_sha1"], "请求体没变，指纹必须相同"
    assert a["terms_sent"] == b["terms_sent"], "`accept` 不进 `*_sent`"
    assert a["terms_ref"] != b["terms_ref"], "评分别名要单独存"

    report = pair_by_id([a], [b], expect="terms")
    assert report["n_changed_inputs"] == 0
    assert report["verified"] is False, "没翻转目标开关的对照不算数"


def test_context_sent_reflects_what_was_actually_requested(tmp_path) -> None:
    """`context_turns=1` 时数据集给了两轮，日志也只能记一轮。"""
    import json

    from echobridge.config import MtConfig
    from echobridge.eval import load_probes
    from echobridge.eval.harness import RunConfig, run
    from echobridge.mt.llm import LlmTranslator

    class FakeLlm(LlmTranslator):
        def translate(self, text, context=None, *, terms=None):
            return "T:" + text

    rec = next(r for r in load_probes() if len(r.get("context") or []) >= 1)
    two = json.loads(json.dumps(rec))
    two["context"] = ["上一句甲。", "上一句乙。"]
    tr = FakeLlm(
        MtConfig(
            api_key="x", base_url="http://127.0.0.1:1", model="m",
            target_lang="en", context_turns=1,
        )
    )
    run([two], tr, RunConfig(run_id="cut", switches={"context": True}), tmp_path / "cut")
    row = json.loads((tmp_path / "cut" / "run.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert row["context_sent"] == ["上一句乙。"], "只发了最后一轮（原样记）"
    assert row["context_available"] == ["上一句甲。", "上一句乙。"]


def test_same_switch_state_is_not_a_valid_contrast(tmp_path) -> None:
    """A 的反例：两轮都是 `context=on`，只把上文保留轮数 1→2，`--expect context` 不能过。"""
    import json

    from echobridge.config import MtConfig
    from echobridge.eval import load_probes
    from echobridge.mt.llm import LlmTranslator

    class FakeLlm(LlmTranslator):
        def translate(self, text, context=None, *, terms=None):
            return "T:" + text

    def one(tag, turns):
        out = tmp_path / tag
        tr = FakeLlm(
            MtConfig(
                api_key="x", base_url="http://127.0.0.1:1", model="m",
                target_lang="en", context_turns=turns,
            )
        )
        run(
            load_probes(), tr,
            RunConfig(run_id=tag, provider="fake", model="m",
                      switches={"glossary": False, "context": True}),
            out,
        )
        return [
            json.loads(l)
            for l in (out / "run.jsonl").read_text(encoding="utf-8").splitlines()
        ]

    a, b = one("a", 1), one("b", 2)
    report = pair_by_id(a, b, expect="context")
    assert report["verified"] is False
    assert any("目标开关没翻转" in r for r in report["switch_problems"]), report
    assert any("context_turns" in str(m) for m in report["run_mismatch"]), (
        "上文轮数属于运行条件，两轮必须一致"
    )


# ------------------------------------------------- A 的反例：术语 A/B 过不了验收
def test_full_set_glossary_ab_passes_with_expect_terms(tmp_path) -> None:
    """完整 120 条固定集、两轮只翻 `--glossary`：`--expect terms` 必须过。"""
    import json
    import os
    import subprocess
    import sys

    from echobridge.eval import load_all

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = dict(os.environ, PYTHONPATH=os.path.join(root, "src"))
    on, off = tmp_path / "g_on", tmp_path / "g_off"
    for out, flag in ((on, "on"), (off, "off")):
        subprocess.run(
            [sys.executable, "tools/eval_mt.py", "--glossary", flag, "--out", str(out)],
            cwd=root, env=env, capture_output=True, text=True, check=True,
        )

    rows_on = [
        json.loads(l)
        for l in (on / "run.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    rows_off = [
        json.loads(l)
        for l in (off / "run.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(rows_on) == len(rows_off) == len(load_all()) == 120

    report = pair_by_id(rows_on, rows_off, expect="terms")
    assert report["expect_switch"] == "glossary", "terms 要映射到 glossary 开关"
    assert report["n_changed_inputs"] == 116, report["n_changed_inputs"]
    assert report["verified"] is True, report["reasons"]

    # 固定集没有语境探针：题面检查是"不适用"，不许拖累退出码
    from echobridge.eval.harness import contrast_report

    contrast = contrast_report(rows_on)
    assert contrast["applicable"] is False and contrast["ok"] is True

    done = subprocess.run(
        [sys.executable, "tools/eval_ab_pair.py",
         "--a", str(on), "--b", str(off), "--expect", "terms"],
        cwd=root, env=env, capture_output=True, text=True,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "不适用" in done.stdout


def test_timeout_chain_and_timeout_band_are_recorded(tmp_path) -> None:
    """超时要沿异常链认；实际 HTTP 超时档位不同就不算同条件。"""
    import json

    from echobridge.config import MtConfig
    from echobridge.eval import load_all
    from echobridge.eval.harness import is_timeout
    from echobridge.mt.base import TranslationError

    class FakeTimeout(Exception):
        pass

    wrapped = TranslationError("翻译失败: ReadTimeout: timed out")
    wrapped.__cause__ = FakeTimeout("ReadTimeout: timed out")
    assert is_timeout(wrapped) is True, "被包进 TranslationError 也要认出来"
    assert is_timeout(RuntimeError("boom")) is False

    from echobridge.mt.llm import LlmTranslator

    class TimeoutLlm(LlmTranslator):
        def translate(self, text, context=None, *, terms=None):
            err = TranslationError("翻译失败: ReadTimeout: timed out")
            err.__cause__ = type("ReadTimeout", (Exception,), {})("timed out")
            raise err

    def one(tag, timeout_s):
        out = tmp_path / tag
        tr = TimeoutLlm(
            MtConfig(
                api_key="x", base_url="http://127.0.0.1:1", model="m",
                target_lang="en", context_turns=2, timeout_s=timeout_s,
            )
        )
        run(
            [next(r for r in load_all() if not r.get("context"))], tr,
            RunConfig(run_id=tag, provider="fake", model="m", switches={}),
            out,
        )
        return json.loads(
            (out / "run.jsonl").read_text(encoding="utf-8").splitlines()[0]
        )

    a = one("fast", 1.0)      # 实际读取超时 1s
    b = one("slow", 12.0)     # 实际读取超时 12s
    assert a["status"] == "timeout" and b["status"] == "timeout", (
        "ReadTimeout 被包一层也要记成 timeout，不是 error"
    )
    assert a["http_timeout_ms"] == 1000 and b["http_timeout_ms"] == 12000
    assert a["timeout_ms"] == b["timeout_ms"] == 12000, "harness 上限相同，不代表同条件"

    report = pair_by_id([a], [b], expect="context")
    assert report["verified"] is False
    assert any(m["field"] == "http_timeout_ms" for m in report["run_mismatch"]), (
        report["run_mismatch"]
    )
