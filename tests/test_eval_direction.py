"""双向评测的语向核验：按样本语向选翻译器，并从实际请求核验目标语。

A 的反例：14 条探针混两个方向，两轮各有 9 条标着 `zh>en`，请求里却要求输出中文；
A/B 只比样本标签，照样判通过。
"""

from __future__ import annotations

import json

from echobridge.config import MtConfig
from echobridge.eval import load_probes
from echobridge.eval.harness import (
    RunConfig,
    expected_target,
    pair_by_id,
    run,
)
from echobridge.mt.llm import LlmTranslator


class SpyLlm(LlmTranslator):
    """不联网，但把**实际组装的请求**记下来，供拦截核验。"""

    def __init__(self, cfg: MtConfig) -> None:
        super().__init__(cfg)
        self.calls: list[dict] = []

    def translate(self, text, context=None, *, terms=None):  # 不发 HTTP
        self.calls.append(self.prepare_request(text, context, terms=terms))
        return "T:" + text


def _tr(source_lang: str, target_lang: str) -> SpyLlm:
    return SpyLlm(
        MtConfig(
            api_key="x",
            base_url="http://127.0.0.1:1",
            model="m",
            source_lang=source_lang,
            target_lang=target_lang,
            context_turns=2,
        )
    )


def _factory() -> dict:
    cache: dict[str, SpyLlm] = {}

    def build(dir_str: str) -> SpyLlm:
        if dir_str not in cache:
            src, _, dst = dir_str.partition(">")
            cache[dir_str] = _tr(src, dst)
        return cache[dir_str]

    return cache, build


def test_per_sample_translator_keeps_request_direction(tmp_path) -> None:
    """按语向建翻译器后，每条请求的目标语必须与样本语向一致。"""
    cache, build = _factory()
    out = tmp_path / "dir"
    run(
        load_probes(),
        build("en>zh"),
        RunConfig(
            run_id="dir",
            provider="spy",
            model="m",
            switches={"context": False},
            translator_for=build,
        ),
        out,
    )

    rows = [
        json.loads(l)
        for l in (out / "run.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(rows) == len(load_probes())
    for row in rows:
        assert row["dir_ok"] is True, (row["item_id"], row["dir"], row["target_lang"])
        assert row["target_lang"] == expected_target(row["dir"])

    # 拦截：每个语向的翻译器只收到自己方向的样本
    for dir_str, tr in cache.items():
        want = expected_target(dir_str)
        assert tr.calls, dir_str
        assert all(c["target_lang"] == want for c in tr.calls), dir_str


def test_single_translator_on_mixed_direction_is_flagged(tmp_path) -> None:
    """A 的反例：一个目标语定死的翻译器跑混向集 → 一半样本语向错。"""
    tr = _tr("zh", "en")          # 只会中译英
    out = tmp_path / "mix"
    run(
        load_probes(),
        tr,
        RunConfig(run_id="mix", provider="spy", model="m", switches={"context": False}),
        out,
    )
    rows = [
        json.loads(l)
        for l in (out / "run.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    wrong = [r for r in rows if r["dir_ok"] is False]
    assert wrong, "混向集必须有一批样本语向对不上"
    assert all(r["dir"] == "en>zh" for r in wrong), "错的是要求输出中文的那批"

    # A/B 不能因为标签一致就放行：请求语向必须逐条核
    report = pair_by_id(rows, rows)
    assert report["verified"] is False


def test_ab_rejects_when_request_direction_mismatches_sample(tmp_path) -> None:
    """两轮都用错语向（标签一致）：`dir_ok=False`，配对不得通过。"""
    cache, build = _factory()
    rows = []
    for tag in ("a", "b"):
        out = tmp_path / tag
        run(
            load_probes(),
            _tr("zh", "en"),
            RunConfig(
                run_id=tag,
                provider="spy",
                model="m",
                switches={"context": tag == "a"},
                translator_for=None,
            ),
            out,
        )
        rows.append(
            [
                json.loads(l)
                for l in (out / "run.jsonl").read_text(encoding="utf-8").splitlines()
            ]
        )
    report = pair_by_id(rows[0], rows[1], expect="context")
    assert report["verified"] is False
    assert any(not p["dir_ok"] for p in report["pairs"])
