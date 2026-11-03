"""合成钟零点恢复（R3）。

三条要证明的事：
1. 尾块（最后一小块不足 `block_ms`）不再混进零点；
2. 尾块差额与"映射残差"分开说明，不互相冒充；
3. 非恒等 `ClockMap` 下，离线重算与现场分析给出**同一个**音频坐标与 L4/L5，
   差异只允许来自记录精度（这里断言到 0.1ms），不能用 20ms 容差盖住固定偏移。

全部离线、确定性，不依赖网络与实时时钟。
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

import rescore  # noqa: E402

SR = 16000
BLOCK_MS = 20
BLOCK_FRAMES = SR * BLOCK_MS // 1000      # 320 帧 = 20ms


def _blocks_for(seconds: float) -> int:
    """引擎按帧推进：`push()` 最后不足一块也照样推一个 block_ms。"""
    total = round(seconds * SR)
    return (total + BLOCK_FRAMES - 1) // BLOCK_FRAMES


# ------------------------------------------------------------------ 1. 尾块
@pytest.mark.parametrize(
    "seconds, expect_blocks, expect_tail_ms",
    [
        (12.16, 608, 0.0),          # 刚好整块
        (12.168, 609, 12.0),        # 本批中文样本（尾块 12ms）
        (32.485, 1625, 15.0),       # 本批英文样本（尾块 15ms）
    ],
)
def test_tail_block_is_kept_out_of_origin(seconds, expect_blocks, expect_tail_ms):
    """零点按"块数 × block_ms"反推；尾块差额单独报出来。"""
    blocks = _blocks_for(seconds)
    assert blocks == expect_blocks
    advance = blocks * BLOCK_MS / 1000.0
    feed = {
        "frame_clock": 1000.0 + advance,
        "frame_blocks": blocks,
        "block_ms": BLOCK_MS,
        "audio_end": round(seconds, 3),
    }
    a0, mode, tail = rescore.origin_from_feed(feed)
    assert mode == "blocks"
    assert a0 == pytest.approx(1000.0, abs=1e-9)          # 零点精确回到合成钟原点
    assert tail == pytest.approx(expect_tail_ms, abs=1e-6)


def test_explicit_origin_is_preferred():
    """日志直接记了 frame_zero 时，不再做任何反推。"""
    feed = {
        "frame_clock": 1012.18,
        "frame_zero": 1000.0,
        "frame_blocks": 609,
        "block_ms": BLOCK_MS,
        "audio_end": 12.168,
    }
    a0, mode, _tail = rescore.origin_from_feed(feed)
    assert mode == "explicit" and a0 == 1000.0


def test_old_log_without_blocks_is_marked_approx_not_guessed():
    """旧产物只有 audio_end：标 approx，并且**确实**带着尾块误差。"""
    feed = {"frame_clock": 1012.18, "audio_end": 12.168}
    a0, mode, tail = rescore.origin_from_feed(feed)
    assert mode == "approx"
    assert tail is None                                   # 不知道块数就不猜
    assert a0 - 1000.0 == pytest.approx(0.012, abs=1e-9)  # 12ms 的固定偏移


# ------------------------------------------------------------------ 2. 现场 vs 离线
def _write_case(tmp: Path, *, use_zero: bool) -> Path:
    """造一份最小日志 + 旧表，时钟映射是**非恒等**的：mono = 50 + 2 × audio。"""
    t0 = 50.0
    z = 1000.0                       # 合成钟原点（绝对）
    blocks = _blocks_for(12.168)
    advance = blocks * BLOCK_MS / 1000.0
    frame_clock = z + advance

    def mono(a: float) -> float:      # 相对时间（就是日志里的 t）
        return 50.0 + 2.0 * a

    samples = [[round(i * 0.02, 6), round(mono(i * 0.02), 6)] for i in range(0, 160)]

    feed = {
        "kind": "feed_done",
        "t": 0.0,
        "wall": t0,
        "frame_clock": round(frame_clock, 4),
        "frame_blocks": blocks,
        "block_ms": BLOCK_MS,
        "audio_end": 12.168,
    }
    if use_zero:
        feed["frame_zero"] = z
    recs = [
        {"kind": "session", "t": 0.0, "clip": "synthetic"},
        feed,
        {"kind": "clock_map", "every": 1, "samples": samples},
        {"kind": "event", "ev": "final", "row": 1, "t": mono(1.0), "n": 12, "ph": False, "rev": 1},
        {"kind": "event", "ev": "mt", "row": 1, "t": mono(3.0), "n": 8, "rev": 1},
        {"kind": "seg_clock", "row": 1, "t_onset": z + 1.0, "t_end": z + 2.0},
    ]
    jsonl = tmp / "case.jsonl"
    jsonl.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n", encoding="utf-8")

    with (tmp / "case.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(
            f,
            fieldnames=[
                "row", "born_by", "n_partial", "R1_prefix_stable",
                "a_on", "n_final_mt", "n_draft_mt",
            ],
        )
        w.writeheader()
        w.writerow(
            {
                "row": 1, "born_by": "partial", "n_partial": 2,
                "R1_prefix_stable": 0.5, "a_on": 1.0,
                "n_final_mt": 1, "n_draft_mt": 0,
            }
        )
    return jsonl


def test_non_identity_clockmap_round_trips_exactly(tmp_path):
    """非恒等映射下：a_on 精确回到 1.0s，L4 = 4000ms，L5 = 2000ms。"""
    from echobridge import bench

    # 现场分析那条路：同一份映射样本、同一批时刻
    samples = [[round(i * 0.02, 6), round(50.0 + 2.0 * i * 0.02, 6)] for i in range(0, 160)]
    insitu_l4 = (bench.map_audio(samples, 3.0) - bench.map_audio(samples, 1.0)) * 1000
    insitu_l5 = (bench.map_audio(samples, 3.0) - bench.map_audio(samples, 2.0)) * 1000
    assert insitu_l4 == pytest.approx(4000.0, abs=1e-9)
    assert insitu_l5 == pytest.approx(2000.0, abs=1e-9)

    jsonl = _write_case(tmp_path, use_zero=True)
    rows, summary = rescore.rescore(jsonl)
    assert summary["clock_origin"]["mode"] == "explicit"
    row = rows[0]
    assert float(row["a_on"]) == pytest.approx(1.0, abs=1e-9)
    # 离线重算必须与现场分析同值；只允许记录精度（0.1ms 取整）的差
    assert float(row["L4_mt_first_ms"]) == pytest.approx(insitu_l4, abs=0.05)
    assert float(row["L5_mt_final_ms"]) == pytest.approx(insitu_l5, abs=0.05)


def test_old_formula_would_be_off_by_more_than_20ms(tmp_path):
    """用旧公式（减 audio_end）会差 12ms 的零点，经斜率 2 放大成 24ms。

    这条用来证明：**20ms 的容差会把这个固定偏移整个盖住**，所以不能用它兜底。
    """
    jsonl = _write_case(tmp_path, use_zero=False)
    _rows, summary = rescore.rescore(jsonl)
    assert summary["clock_origin"]["mode"] == "blocks"     # 有块数 → 仍然精确

    # 同一份数据，只按旧公式（frame_clock − audio_end）恢复
    a0_old, mode, _ = rescore.origin_from_feed({"frame_clock": 1012.18, "audio_end": 12.168})
    assert mode == "approx"
    # 旧公式零点比真实零点晚 12ms；映射斜率 2 → 时间差 24ms
    assert (a0_old - 1000.0) * 1000 == pytest.approx(12.0, abs=1e-6)
    assert abs((a0_old - 1000.0) * 2 * 1000) > 20


# -------------------------------------------------- 3. 现场分析接入同一个零点
def _seed_clock_map(base: float = 50.0, slope: float = 2.0) -> list[list[float]]:
    """把非恒等映射 seed 进 `bench.clock`：mono = base + slope × audio。"""
    from echobridge import bench

    samples = [[round(i * 0.02, 6), round(base + slope * i * 0.02, 6)] for i in range(0, 160)]
    bench.ENABLED = True
    bench.clock.clear()
    for a, m in samples:
        bench.clock.add(a, m)
    return samples


def _clear_clock_map() -> None:
    from echobridge import bench

    bench.clock.clear()
    bench.ENABLED = False


def test_analyze_and_rescore_share_the_same_frame_zero(tmp_path):
    """现场 `analyze()` 与离线 `rescore()` 必须用同一个合成钟零点。

    故意让合成钟原点比 `ClockMap(0)` 晚 10ms，并叠加尾块（12.168s / 609 块）
    与非恒等映射（斜率 2）：
    - 用新零点：两条路径都得到 a_on=1.0s、L4=4000ms、L5=2000ms；
    - 用旧的 `clock.at(0)`：a_on=1.01s → L4=3980ms（差 20ms）。
    """
    from echobridge import bench

    import bench_e2e

    t0 = 50.0
    offset = 0.01                       # 合成钟原点比 ClockMap(0) 晚 10ms
    fz_rel = t0 + offset                # 相对口径 = 50.01
    fz_abs = t0 + fz_rel                # 100.01

    samples = _seed_clock_map(base=t0, slope=2.0)
    try:
        # ---- 现场路径：直接喂 Collector，调用真实的 analyze() ----
        col = bench_e2e.Collector()
        col.rows[1] = {
            "partial": [(50.0, "x" * 6)],
            "final": [(55.0, "y" * 12, False, {"rev": 1, "dur_s": 1.0, "finalize_ms": 0.0})],
            "draft": [],
            "mt": [(56.0, "z" * 8, 1)],
            "first": "partial",
        }
        col.clocks[1] = [(fz_rel + 1.0, fz_rel + 2.0)]
        live = bench_e2e.analyze(col, 1, True, frame_zero=fz_rel)[0]

        # 用旧原点（ClockMap(0)）对照：这就是"没有接入 frame_zero"时的结果
        legacy = bench_e2e.analyze(col, 1, True, frame_zero=None)[0]

        assert live["a_on"] == pytest.approx(1.0, abs=1e-6)
        assert live["L4_mt_first_ms"] == pytest.approx(4000.0, abs=0.1)
        assert live["L5_mt_final_ms"] == pytest.approx(2000.0, abs=0.1)
        # 10ms 零点差 × 斜率 2 → 20ms，正是 20ms 容差会盖住的固定偏移
        assert legacy["L4_mt_first_ms"] == pytest.approx(3980.0, abs=0.2)
    finally:
        _clear_clock_map()

    # ---- 离线路径：同一批数字写进日志再重算 ----
    blocks = _blocks_for(12.168)
    advance = blocks * BLOCK_MS / 1000.0
    recs = [
        {"kind": "session", "t": 0.0, "clip": "gap"},
        {
            "kind": "feed_done", "t": 0.0, "wall": t0,
            "frame_clock": round(fz_abs + advance, 4),
            "frame_zero": round(fz_abs, 6),
            "frame_blocks": blocks, "block_ms": BLOCK_MS,
            "audio_end": 12.168, "tail_block_ms": 12.0,
        },
        {"kind": "clock_map", "every": 1, "samples": samples},
        {"kind": "event", "ev": "final", "row": 1, "t": 55.0, "n": 12, "ph": False, "rev": 1},
        {"kind": "event", "ev": "mt", "row": 1, "t": 56.0, "n": 8, "rev": 1},
        {"kind": "seg_clock", "row": 1, "t_onset": round(fz_abs + 1.0, 6), "t_end": round(fz_abs + 2.0, 6)},
    ]
    jsonl = tmp_path / "gap.jsonl"
    jsonl.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in recs) + "\n", encoding="utf-8")
    with (tmp_path / "gap.csv").open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["row", "born_by", "n_partial", "R1_prefix_stable", "a_on", "n_final_mt", "n_draft_mt"],
        )
        w.writeheader()
        w.writerow(
            {"row": 1, "born_by": "partial", "n_partial": 2, "R1_prefix_stable": 0.5,
             "a_on": 1.0, "n_final_mt": 1, "n_draft_mt": 0}
        )

    _rows, summary = rescore.rescore(jsonl)
    assert summary["clock_origin"]["mode"] == "explicit"
    offline = _rows[0]
    assert float(offline["a_on"]) == pytest.approx(float(live["a_on"]), abs=1e-6)
    assert float(offline["L4_mt_first_ms"]) == pytest.approx(float(live["L4_mt_first_ms"]), abs=0.05)
    assert float(offline["L5_mt_final_ms"]) == pytest.approx(float(live["L5_mt_final_ms"]), abs=0.05)
