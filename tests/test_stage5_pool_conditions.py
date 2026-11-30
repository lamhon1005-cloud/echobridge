"""跨轮汇总的分组与有效轮筛选。

A 的三条反例：
1. `stage1-v1.2` 与 `stage1-v1.3` 各 10 行，不能混成一个 20 行的池；
2. 只有一轮"完成关账"，另一轮排空超时，不能算 2 个贡献轮次；
3. 只有两轮都有效、各 10 行，才算 `n≥20` 且 `轮次≥2`。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

from echobridge import bench

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

CSV_HEADER = (
    "L1_first_char_ms,L2_stable_ms,L4_mt_first_ms,L5_mt_final_ms,"
    "R1_rewritten,R1_compared\n"
)


def _write_round(
    root: Path,
    name: str,
    *,
    version: str = bench.METRIC_VERSION,
    n: int = 10,
    evidence_complete: bool = True,
    clip_sha1: str = "abcd1234",
    mt_stub: bool = False,
    stub_fast_ms: float | None = None,
    stub_block: str = "",
    no_draft: bool = False,
    pacing: str = "realtime",
    prefill_finals: int = 0,
    vad_silence_ms: int | None = 650,
    cold_start: bool = True,
    provider: str = "volc",
    run_conditions: dict | None = None,
) -> None:
    conditions = run_conditions if run_conditions is not None else {
        "capture_mode": f"replay_{pacing}",
        "cold_start": cold_start,
        "prefill_finals": prefill_finals,
        "vad": {"min_silence_ms": vad_silence_ms},
        "interim": {"enabled": not no_draft},
        "stub": {"fast_ms": stub_fast_ms, "block": stub_block} if mt_stub else None,
    }
    summary = {
        "provider": provider,
        "mt_provider": "baidu",
        "src": "zh",
        "dst": "en",
        "clip": "same.wav",
        "clip_dur": 120.0,
        "clip_sha1": clip_sha1,
        "rows": n,
        "clock_ok": True,
        "evidence_ok": True,
        "evidence_complete": evidence_complete,
        "drain_ok": evidence_complete,
        "dropped_frames": 0,
        "metric_version": version,
        "run_conditions": conditions,
        "condition_id": bench.condition_fingerprint(conditions),
        "mt_stub": mt_stub,
        "stub_fast_ms": stub_fast_ms,
        "stub_block": stub_block,
        "no_draft": no_draft,
        "pacing": pacing,
        "prefill_finals": prefill_finals,
        "vad_silence_ms": vad_silence_ms,
        "cold_start": cold_start,
        "metrics": {
            "L4_mt_first_ms": {"eligible": n, "failed": 0, "p50": 2000.0, "p95": 3000.0}
        },
        "errors": [],
    }
    (root / f"{name}_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False), encoding="utf-8"
    )
    lines = [CSV_HEADER]
    for i in range(n):
        v = 1000.0 + i
        lines.append(f"{v},{v},{2000.0 + i},{2100.0 + i},1,2\n")
    (root / f"{name}.csv").write_text("".join(lines), encoding="utf-8-sig")
    (root / f"{name}.jsonl").write_text("", encoding="utf-8")


def _run(tmp_path: Path) -> dict:
    import stage5_pool

    out = tmp_path / "pool.json"
    assert stage5_pool.main(["--dir", str(tmp_path), "--out", str(out)]) == 0
    return json.loads(out.read_text(encoding="utf-8"))


def test_metric_versions_do_not_mix(tmp_path: Path) -> None:
    _write_round(tmp_path, "r1", version="stage1-v1.2")
    _write_round(tmp_path, "r2", version="stage1-v1.3")

    pooled = _run(tmp_path)["pooled"]
    assert len(pooled) == 2, "不同口径必须分成两个池"
    for p in pooled.values():
        assert p["rounds"] == 1
        assert p["l4_n"] == 10
        assert p["l4_p95_usable"] is False, "单轮 10 行不能判 P95 可用"


def test_incomplete_round_is_not_a_contributing_round(tmp_path: Path) -> None:
    _write_round(tmp_path, "r1", evidence_complete=True)
    _write_round(tmp_path, "r2", evidence_complete=False)   # 排空超时/未关账

    pooled = _run(tmp_path)["pooled"]
    assert len(pooled) == 1
    p = next(iter(pooled.values()))
    assert p["rounds"] == 1, "未完成关账的轮次不能凑数"
    assert p["l4_n"] == 10
    assert p["l4_p95_usable"] is False


def test_two_valid_rounds_make_p95_usable(tmp_path: Path) -> None:
    _write_round(tmp_path, "r1")
    _write_round(tmp_path, "r2")

    pooled = _run(tmp_path)["pooled"]
    assert len(pooled) == 1
    p = next(iter(pooled.values()))
    assert p["rounds"] == 2
    assert p["l4_n"] == 20
    assert p["l4_p95_usable"] is True
    assert p["l4_rounds"] == 2


def test_different_clip_fingerprint_does_not_mix(tmp_path: Path) -> None:
    _write_round(tmp_path, "r1", clip_sha1="aaaa")
    _write_round(tmp_path, "r2", clip_sha1="bbbb")

    pooled = _run(tmp_path)["pooled"]
    assert len(pooled) == 2, "同名不同指纹的素材不能混池"


def test_real_service_and_stub_do_not_mix(tmp_path: Path) -> None:
    """同一素材、同一版本，真实服务档与压力替身档必须分池。"""
    _write_round(tmp_path, "real")
    _write_round(tmp_path, "stub", mt_stub=True, stub_fast_ms=300.0)

    pooled = _run(tmp_path)["pooled"]
    assert len(pooled) == 2, "替身档不能并进真实服务档"
    for p in pooled.values():
        assert p["rounds"] == 1
        assert p["l4_p95_usable"] is False


def test_stub_load_parameters_split_pools(tmp_path: Path) -> None:
    """替身负载不同（快档 300ms vs 慢档 1200ms）也不是同一条件。"""
    _write_round(tmp_path, "fast", mt_stub=True, stub_fast_ms=300.0)
    _write_round(tmp_path, "slow", mt_stub=True, stub_fast_ms=1200.0)

    pooled = _run(tmp_path)["pooled"]
    assert len(pooled) == 2
    assert all(p["mt_stub"] is True for p in pooled.values())


def test_draft_policy_and_pacing_split_pools(tmp_path: Path) -> None:
    _write_round(tmp_path, "a", no_draft=False, pacing="realtime")
    _write_round(tmp_path, "b", no_draft=True, pacing="fast")

    pooled = _run(tmp_path)["pooled"]
    assert len(pooled) == 2


def test_prefill_load_splits_pools(tmp_path: Path) -> None:
    """预填 0 条 vs 12 条：负载不同，不能合成一个 20 行可用池。"""
    _write_round(tmp_path, "normal", prefill_finals=0)
    _write_round(tmp_path, "prefill", prefill_finals=12)

    pooled = _run(tmp_path)["pooled"]
    assert len(pooled) == 2
    for p in pooled.values():
        assert p["rounds"] == 1
        assert p["l4_n"] == 10
        assert p["l4_p95_usable"] is False


def test_vad_and_cold_start_split_pools(tmp_path: Path) -> None:
    _write_round(tmp_path, "cold", vad_silence_ms=650, cold_start=True)
    _write_round(tmp_path, "warm", vad_silence_ms=500, cold_start=False)

    pooled = _run(tmp_path)["pooled"]
    assert len(pooled) == 2
    assert all(p["rounds"] == 1 for p in pooled.values())


def test_prepared_model_region_and_hard_cut_split_pools(tmp_path: Path, monkeypatch) -> None:
    from bench_e2e import _run_conditions

    from echobridge import engine
    from echobridge.config import AppConfig

    monkeypatch.setattr(engine, "build_translator", lambda cfg: SimpleNamespace(name="baidu"))
    args = SimpleNamespace(pacing="realtime", quiet_s=3, max_wait_s=30, drain_timeout=20)

    for model, region, preferred_cut, effective_cut in (
        ("long", "global", 30, 6), ("chirp_3", "us", 30, 6), ("chirp_3", "us", 4, 4),
    ):
        cfg = AppConfig()
        cfg.asr.provider = "google"
        cfg.mt.provider = "baidu"
        cfg.mt.source_lang = "en"
        cfg.google.model, cfg.google.area = model, region
        cfg.google.access_token = "private-credential-for-test"
        adapter = SimpleNamespace(
            name="google", preferred_min_silence_ms=1200, preferred_max_segment_s=preferred_cut,
        )
        monkeypatch.setattr(engine, "build_asr", lambda cfg, on_error: adapter)
        eng = engine.Engine(cfg, lambda ev: None)
        eng.prepare()

        conditions = _run_conditions(args, eng, 2, None, {"platform": "test"})
        assert conditions["asr"] == {"provider": "google", "model": model, "region": region}
        assert conditions["vad"]["max_segment_s"] == effective_cut
        assert conditions["vad"]["min_silence_ms"] == 1200
        assert "private-credential-for-test" not in json.dumps(conditions)
        _write_round(tmp_path, f"{model}_{effective_cut}", provider="google", run_conditions=conditions)

    pooled = _run(tmp_path)["pooled"]
    assert len(pooled) == 3
    assert all(p["l4_n"] == 10 and not p["l4_p95_usable"] for p in pooled.values())


def test_unverified_run_conditions_cannot_contribute(tmp_path: Path) -> None:
    _write_round(tmp_path, "valid")
    _write_round(tmp_path, "missing")
    _write_round(tmp_path, "mismatched")
    missing = tmp_path / "missing_summary.json"
    summary = json.loads(missing.read_text(encoding="utf-8"))
    summary.pop("condition_id")
    missing.write_text(json.dumps(summary), encoding="utf-8")
    mismatched = tmp_path / "mismatched_summary.json"
    summary = json.loads(mismatched.read_text(encoding="utf-8"))
    summary["run_conditions"]["prefill_finals"] = 12
    mismatched.write_text(json.dumps(summary), encoding="utf-8")

    out = _run(tmp_path)
    assert len(out["rounds"]) == 3
    assert len(out["pooled"]) == 1
    p = next(iter(out["pooled"].values()))
    assert p["l4_rounds"] == 1 and p["l4_n"] == 10 and not p["l4_p95_usable"]
