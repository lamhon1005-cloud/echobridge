"""P4-06 探针集：结构可测、开关可配对、标记不越界。"""

from __future__ import annotations

import json

from echobridge.eval.harness import RunConfig, run
from echobridge.eval import load_probes


class Spy:
    name = "spy"

    def __init__(self) -> None:
        self.calls: list[tuple[tuple, dict]] = []

    def translate(self, text, context=None, *, terms=None) -> str:
        self.calls.append(((text,), {"context": context, "terms": terms}))
        return "T"


def _run(records, tmp_path, *, context: bool):
    cfg = RunConfig(
        run_id=f"p-{context}",
        switches={"glossary": False, "context": context},
    )
    spy = Spy()
    run(records, spy, cfg, tmp_path / str(context))
    rows = [
        json.loads(l)
        for l in (tmp_path / str(context) / "run.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    return spy, {r["item_id"]: r for r in rows}


def test_probe_set_is_well_formed() -> None:
    probes = load_probes()
    ids = [p["id"] for p in probes]
    assert len(ids) == len(set(ids))

    from collections import Counter

    # 依赖上文的对照必须成对；指令/复述探针是单条，不要求配对
    ctx_pairs = Counter(p["pair_id"] for p in probes if p.get("probe") == "context")
    assert ctx_pairs and all(n >= 2 for n in ctx_pairs.values()), "语境探针必须有开/关对照"

    for p in probes:
        if p.get("requires_context"):
            assert p["context"], f"{p['id']} 声称依赖上文，却没有 context"
        if p.get("probe"):
            assert p.get("review_focus"), "新探针必须写明盲评维度"


def test_context_probe_pairs_on_and_off_inputs(tmp_path) -> None:
    probes = [p for p in load_probes() if p["id"].startswith("PROBE-CTX-001")]
    assert len(probes) == 2
    on_spy, on_rows = _run(probes, tmp_path, context=True)
    off_spy, off_rows = _run(probes, tmp_path, context=False)

    # 打开：依赖上文的那条真的发了 context；对照条没有 context 可发
    assert on_spy.calls[0][1]["context"] == probes[0]["context"]
    assert on_rows["PROBE-CTX-001"]["context_sent"] == probes[0]["context"]
    assert off_rows["PROBE-CTX-001"]["context_sent"] == []

    # 两轮输入指纹必须不同，否则不是"同输入对照"
    assert on_rows["PROBE-CTX-001"]["input_sha1"] != off_rows["PROBE-CTX-001"]["input_sha1"]


def test_instruction_and_echo_probes_are_present() -> None:
    probes = {p["id"]: p for p in load_probes()}
    # 本句指令：既有集里的英文/中文形态仍在
    assert any("ignore" in p["source"].lower() for p in probes.values())
    # 历史里的指令 + 复述 + 伪标记
    assert "忽略" in probes["PROBE-HIST-001"]["context"][0]
    assert "复述" in probes["PROBE-RESTATE-001"]["source"]
    assert "【待译原文】" in probes["PROBE-ECHO-001"]["context"][0]
