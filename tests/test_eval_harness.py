"""评测输出骨架 —— 发送日志、冷启动与失败分母。

A 的复核点：
  - 日志只能写实际发送的参数，不能把数据集上下文写成"已发送"；
  - 冷启动保留在执行账目，但移出暖调用分位；
  - 超时填上限的视图是**惩罚统计**，不是实际 P95，也不是最坏上界；
  - 空结果、普通错误、超时各有自己的分母。

这里用可控时钟复算，不依赖真实耗时。
"""

from __future__ import annotations

import json

from echobridge.eval.harness import IdentityStub, MixedStub, RunConfig, run


class SeqClock:
    def __init__(self, values):
        self._it = iter(values)

    def __call__(self) -> float:
        return next(self._it)


class ScriptedStub:
    name = "scripted"

    def __init__(self, actions):
        self.actions = list(actions)
        self.i = 0

    def translate(self, text: str, context=None, *, terms=None) -> str:
        action = self.actions[self.i]
        self.i += 1
        if action == "ok":
            return "译文"
        if action == "empty":
            return ""
        if action == "timeout":
            raise TimeoutError("stub timeout")
        if action == "error":
            raise ValueError("stub error")
        raise AssertionError(action)


class Spy:
    name = "spy"

    def __init__(self):
        self.calls = []

    def translate(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return args[0]


def _run(tmp_path, translator, records, *, clock=None, timeout_ms=12000, switches=None):
    cfg = RunConfig(
        run_id="t",
        timeout_ms=timeout_ms,
        switches=switches or {"glossary": False, "context": False},
    )
    kwargs = {"clock": clock} if clock is not None else {}
    return run(records, translator, cfg, tmp_path, **kwargs), tmp_path


def test_identity_stub_cold_start_excluded_from_warm(tmp_path):
    from echobridge.eval import load_all

    rows = load_all()[:12]
    report, out = _run(tmp_path, IdentityStub(), rows)
    lines = (out / "run.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 12
    first = json.loads(lines[0])
    assert first["status"] == "ok"
    assert first["cold_start"] is True
    assert first["switches"] == {"glossary": False, "context": False}
    assert report["counts"]["total"] == 12
    assert report["counts"]["ok"] == 12
    from echobridge.eval import EVAL_VERSION

    assert report["eval_version"] == EVAL_VERSION
    assert report["harness_version"].startswith("p4-harness-")

    lat = report["latency_ms"]
    assert lat["complete"]["n"] == 11, "冷启动必须移出暖调用分位"
    assert lat["complete"]["cold_start_excluded"] is True
    assert lat["cold_start"]["status"] == "ok"
    assert lat["cold_start"]["included_in_warm"] is False
    # n<20 只报中位数
    assert lat["complete"]["p95"] is None
    assert lat["complete"]["p95_note"] == "样本不足（n<20）"


def test_mixed_stub_denominators_and_timeout_detail(tmp_path):
    from echobridge.eval import load_all

    rows = load_all()[:40]
    report, out = _run(tmp_path, MixedStub(), rows, timeout_ms=12000)
    c = report["counts"]
    assert c["total"] == 40
    assert c["ok"] + c["empty"] + c["timeout"] + c["error"] == c["total"]
    assert c["empty"] > 0 and c["timeout"] > 0

    lat = report["latency_ms"]
    diag = report["diagnostics"]
    assert lat["complete"]["n"] == c["ok"] - 1, "首条成功也不进暖调用分位"
    assert "timeout_penalty" not in lat, "惩罚统计必须在诊断区，不进主表"
    assert diag["timeout_penalty"]["n"] == (c["ok"] - 1) + c["timeout"]
    assert diag["timeout_penalty"]["timeout_ceiling"] == 12000
    assert diag["timeout_penalty"]["kind"] == "penalty"
    assert "不是实际完成耗时 P95" in diag["timeout_penalty"]["note"]
    assert diag["timeout_penalty"]["p95"] == 12000

    assert len(diag["timeout_detail"]) == c["timeout"]
    assert all(d["ceiling_ms"] == 12000 for d in diag["timeout_detail"])
    assert all(d["cold_start"] is False for d in diag["timeout_detail"])

    assert len(diag["failures"]["empty"]) == c["empty"]
    assert len(diag["failures"]["timeout"]) == c["timeout"]
    assert len(diag["failures"]["error"]) == c["error"]

    assert report["coverage"]["failure_rate"] == round((40 - c["ok"]) / 40, 4)
    assert report["human"]["n"] == 0
    assert report["terms"]["strict"] is None, "未实现时不得写 0"
    assert report["suspected"]["status"] == "pending_p4_05"
    assert report["rewrite"] is None
    assert len((out / "run.jsonl").read_text(encoding="utf-8").strip().splitlines()) == 40


def test_context_log_matches_actual_send(tmp_path):
    """日志说没发上下文，替身也必须确实只收到 source。"""
    from echobridge.eval import load_all

    by_id = {r["id"]: r for r in load_all()}
    records = [by_id["FIN-E-015"], by_id["MED-E-002"]]
    spy = Spy()
    report, out = _run(tmp_path, spy, records)

    assert spy.calls == [((r["source"],), {}) for r in records], "只应传 source，不传上下文"
    rows = [json.loads(l) for l in (out / "run.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["context_sent"] for r in rows] == [[], []]
    assert rows[0]["context_available"] == records[0]["context"]
    assert rows[0]["context_available"] != rows[0]["context_sent"]
    assert report["switches"]["context"] is False


def test_cold_start_success_removed_from_warm_percentiles(tmp_path):
    from echobridge.eval import load_all

    records = load_all()[:3]
    # 每条调用两次 clock：冷启动 5000ms，暖调用 10ms、20ms
    clock = SeqClock([0.0, 5.0, 5.0, 5.01, 5.01, 5.03])
    report, _ = _run(tmp_path, ScriptedStub(["ok", "ok", "ok"]), records, clock=clock)
    lat = report["latency_ms"]
    assert lat["cold_start"] == {
        "n": 1,
        "status": "ok",
        "value_ms": 5000.0,
        "included_in_warm": False,
    }
    assert lat["complete"]["n"] == 2
    assert lat["complete"]["p50"] == 10.0
    assert lat["complete"]["p95"] is None  # n=2


def test_cold_start_timeout_counted_but_not_in_warm(tmp_path):
    from echobridge.eval import load_all

    records = load_all()[:2]
    clock = SeqClock([0.0, 12.0, 12.0, 12.01])
    report, _ = _run(tmp_path, ScriptedStub(["timeout", "ok"]), records, clock=clock)
    c = report["counts"]
    assert c["timeout"] == 1 and c["ok"] == 1

    lat = report["latency_ms"]
    diag = report["diagnostics"]
    assert lat["cold_start"]["status"] == "timeout"
    assert lat["cold_start"]["value_ms"] == 12000.0
    assert lat["complete"]["n"] == 1, "冷启动超时不得进暖调用"
    assert diag["timeout_penalty"]["n"] == 1, "暖调用只有一个成功"
    assert len(diag["timeout_detail"]) == 1
    assert diag["timeout_detail"][0]["cold_start"] is True
    assert diag["failures"]["timeout"] == [records[0]["id"]]


def test_empty_and_error_have_their_own_denominators(tmp_path):
    from echobridge.eval import load_all

    records = load_all()[:3]
    # 冷启动空结果 500ms；普通错误 100ms；暖调用成功 20ms
    clock = SeqClock([0.0, 0.5, 0.5, 0.6, 0.6, 0.62])
    report, _ = _run(
        tmp_path, ScriptedStub(["empty", "error", "ok"]), records, clock=clock
    )
    c = report["counts"]
    assert (c["ok"], c["empty"], c["error"], c["timeout"]) == (1, 1, 1, 0)

    lat = report["latency_ms"]
    diag = report["diagnostics"]
    assert lat["cold_start"]["status"] == "empty"
    assert lat["complete"]["n"] == 1
    assert lat["complete"]["p50"] == 20.0
    assert diag["timeout_penalty"]["n"] == 1, "空/错误不进超时惩罚视图"
    assert len(diag["timeout_detail"]) == 0

    assert diag["failures"]["empty"] == [records[0]["id"]]
    assert diag["failures"]["timeout"] == []
    assert diag["failures"]["error"][0]["item_id"] == records[1]["id"]


def test_context_switch_actually_sends_and_logs(tmp_path):
    """打开 context 后，替身必须真的收到上文，日志也要写"已发送"。"""
    from echobridge.eval import load_all

    by_id = {r["id"]: r for r in load_all()}
    rec = by_id["FIN-E-015"]
    assert rec["context"], "这条样本必须带上文，否则测不到"

    spy = Spy()
    _report, out = _run(
        tmp_path, spy, [rec], switches={"glossary": False, "context": True}
    )
    args, kwargs = spy.calls[0]
    assert args == (rec["source"],)
    assert kwargs["context"] == rec["context"]

    row = json.loads((out / "run.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert row["context_sent"] == rec["context"]
    assert row["context_sent"] == row["context_available"]
    assert row["input_sha1"]


def test_on_off_input_digest_pairs_only_when_input_is_same(tmp_path):
    """开关对照的输入指纹：带上文的行两轮不同，无上下文的行两轮相同。"""
    from echobridge.eval import load_all

    by_id = {r["id"]: r for r in load_all()}
    ctx_rec = by_id["FIN-E-015"]
    plain = next(r for r in load_all() if not r.get("context"))

    def _sha(records, ctx_on):
        out = tmp_path / f"d{ctx_on}"
        out.mkdir()
        _report, _ = _run(
            out, Spy(), records,
            switches={"glossary": False, "context": ctx_on},
        )
        rows = [json.loads(l) for l in
                (out / "run.jsonl").read_text(encoding="utf-8").splitlines()]
        return {r["item_id"]: r["input_sha1"] for r in rows}

    off = _sha([ctx_rec, plain], False)
    on = _sha([ctx_rec, plain], True)
    assert off[ctx_rec["id"]] != on[ctx_rec["id"]], "发没发上下文，输入指纹必须不同"
    assert off[plain["id"]] == on[plain["id"]], "没上下文的行不应被开关影响"


def test_glossary_switch_sends_terms(tmp_path):
    """术语必须是 TermHint 才能发出去；标注 dict 直接进请求层会当场抛错。"""
    from echobridge.eval import load_all
    from echobridge.mt.glossary import TermHint

    rec = next(r for r in load_all() if r.get("terms"))
    spy = Spy()
    _report, out = _run(
        tmp_path, spy, [rec], switches={"glossary": True, "context": False}
    )
    _args, kwargs = spy.calls[0]
    hints = kwargs["terms"]
    assert all(isinstance(h, TermHint) for h in hints), "标注必须先转成 TermHint"
    assert [h.source for h in hints] == [t["source"] for t in rec["terms"]]
    assert [h.mandatory for h in hints] == [bool(t.get("mandatory")) for t in rec["terms"]]

    row = json.loads((out / "run.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert row["request_sent"] is True
    assert [t["source"] for t in row["terms_sent"]] == [t["source"] for t in rec["terms"]]
    assert row["status"] == "ok", row["error"]


def test_broken_term_annotation_is_not_logged_as_sent(tmp_path):
    """标注坏掉时请求根本没发出：terms_sent 必须为空，request_sent=False。"""
    rec = {
        "id": "FIN-E-901", "domain": "finance", "dir": "en>zh",
        "source": "hello", "context": [], "references": ["你好"],
        "ambiguous": False, "ambiguity_note": "", "facts": [],
        "terms": [{"source": "", "target": ""}],
    }
    spy = Spy()
    _report, out = _run(
        tmp_path, spy, [rec], switches={"glossary": True, "context": False}
    )
    assert spy.calls == [], "归一失败就不该调到翻译器"
    row = json.loads((out / "run.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert row["status"] == "error"
    assert row["request_sent"] is False
    assert row["terms_sent"] == []


def test_term_annotation_keeps_target_variants_out_of_prompt() -> None:
    """`accept` 是**目标语**的不同写法，不能当原文别名塞进 prompt 左列。"""
    from echobridge.mt.glossary import TermHint

    h = TermHint.coerce(
        {
            "source": "Series B",
            "target": "B轮融资",
            "accept": ["B 轮融资", "B轮"],
            "mandatory": True,
        }
    )
    assert h.prompt_line() == "Series B → B轮融资"
    assert h.accept == ("B 轮融资", "B轮")
    assert h.as_dict()["accept"] == ["B 轮融资", "B轮"]
