"""基准观测层的边界测试（纯逻辑，不需要 Qt、不需要网络）。

这一层是"尺子"，尺子错了后面所有结论都是错的。所以这里只测四类东西：
  1. 音频位置 ↔ 单调时间 的映射（含非实时回放的判定）；
  2. "稳定文本"的拐点判定（§3.3 那三条判据）；
  3. 前缀改写率（R1）的算法；
  4. 关闭状态下埋点必须什么都不做。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from echobridge import bench


@pytest.fixture()
def session(tmp_path):
    bench.clock.clear()          # 全局映射，测试之间必须隔离
    s = bench.bind(tmp_path / "bench.jsonl")
    yield s
    bench.close()
    bench.clock.clear()


# --------------------------------------------------------------------- 时钟映射
def test_clock_map_identity_when_realtime(session):
    """实时回放：音频秒数 ≈ 单调秒数，斜率 1。"""
    for i in range(0, 200):
        bench.clock.add(i * 0.02, i * 0.02)
    assert bench.clock.slope() == pytest.approx(1.0)
    assert bench.clock.realtime is True
    assert bench.clock.at(1.00) == pytest.approx(1.00)
    assert bench.clock.audio_at(1.00) == pytest.approx(1.00)


def test_clock_map_detects_fast_replay(session):
    """12 秒音频 30 毫秒灌完：斜率塌到 0.0025，必须判 invalid。"""
    for i in range(0, 600):
        bench.clock.add(i * 0.02, (i * 0.02) * 0.0025)
    assert bench.clock.realtime is False
    assert bench.clock.invalid_reason.startswith("fast_replay")


def test_clock_map_interpolates_between_samples(session):
    bench.clock.add(0.0, 10.0)
    bench.clock.add(1.0, 11.0)
    assert bench.clock.at(0.5) == pytest.approx(10.5)
    assert bench.clock.audio_at(10.25) == pytest.approx(0.25)


def test_clock_map_clamps_out_of_range(session):
    bench.clock.add(0.0, 10.0)
    bench.clock.add(1.0, 11.0)
    assert bench.clock.at(-5.0) == 10.0
    assert bench.clock.at(99.0) == 11.0
    assert bench.clock.audio_at(0.0) == 0.0
    assert bench.clock.audio_at(99.0) == 1.0


def test_clock_map_clear_resets(session):
    bench.clock.add(0.0, 0.0)
    bench.clock.clear()
    assert len(bench.clock) == 0
    assert bench.clock.at(0.0) is None


# --------------------------------------------------------------------- 稳定点
def _series(*pairs):
    return [(t, s) for t, s in pairs]


def test_stable_index_growing_text():
    """逐字增长：第一条 ≥6 字且后续仍是前缀的，就是稳定点。

    前两条分别 2 字、4 字，都不到门槛；第 3 条 6 字才是第一个可读片段。
    """
    s = _series(
        (0.10, "各位"),
        (0.22, "各位同事"),
        (0.34, "各位同事今天"),
        (0.46, "各位同事今天上午"),
    )
    # 稳定点要求观察满 300ms：序列在 0.46s 结束，须显式给出句尾 0.70s，
    # 否则最后一条之后只观察到 120ms，不能算 window。
    assert bench.stable_index(s, t_end=0.70) == 2


def test_stable_index_rejects_rewrite():
    """中间被改写（不是前缀扩展）→ 这个点不算稳定，往后找。"""
    s = _series(
        (0.10, "各位同事"),
        (0.22, "各位同事今天"),
        (0.30, "个位同事今天"),      # 首字被改写，前两条都不再是前缀
        (0.40, "个位同事今天上午"),
        (0.52, "个位同事今天上午我们"),
    )
    assert bench.stable_index(s, t_end=0.80) == 2


def test_stable_index_ignores_trailing_punctuation():
    """云端补的句号又吃掉，不该判成改写。"""
    s = _series(
        (0.10, "we should focus"),
        (0.22, "we should focus on"),
        (0.34, "we should focus on the"),
    )
    # 同上：须给出句尾，证明这 400ms 真的被观察到
    assert bench.stable_index(s, t_end=0.50) == 0
    assert bench.norm_key("we should focus.") == "we should focus"


def test_stable_index_needs_a_followup_event():
    """只有一条 partial，无从证明"没被改写"，不能算稳定。"""
    assert bench.stable_index([(0.5, "这是一句足够长的话")]) == -1


def test_stable_index_long_gap_counts_as_stable():
    """下一条超出 300ms 窗口 → 说明已经稳了更久，仍算稳定。"""
    s = _series((0.10, "各位同事今天"), (1.50, "各位同事今天上午"))
    assert bench.stable_index(s) == 0


def test_stable_index_short_text_never_stable():
    s = _series((0.1, "好的"), (0.2, "好的"), (0.3, "好的"))
    assert bench.stable_index(s) == -1


# --------------------------------------------------------------------- 改写率
def test_revision_flags_and_rate():
    flags = bench.revision_flags(["各位同事", "各位同事今天", "个位同事今天"])
    assert flags == [False, True, False]
    # 第一条不参与统计：可比两次，被改写一次 → 0.5
    assert bench.stability_rate(flags) == pytest.approx(0.5)


def test_stability_rate_single_sample_is_none():
    assert bench.stability_rate([False]) is None


# --------------------------------------------------------------------- 分位数
def test_pct_uses_linear_interpolation():
    vals = [1.0, 2.0, 3.0, 4.0]
    assert bench.pct(vals, 50) == pytest.approx(2.5)
    assert bench.pct(vals, 95) == pytest.approx(3.85)
    assert bench.pct([], 50) is None


# --------------------------------------------------------------------- 关闭态
def test_disabled_note_is_noop(tmp_path):
    bench.close()
    assert bench.ENABLED is False
    bench.note("paint", row=1, which="src")       # 不抛异常、不建文件
    bench.clock.add(1.0, 1.0)
    assert len(bench.clock) == 0
    assert not (tmp_path / "should_not_exist.jsonl").exists()


def test_session_writes_valid_jsonl(session, tmp_path):
    for i in range(70):                            # 跨过 64 条缓冲刷盘
        bench.note("event", i=i)
    bench.close()
    lines = (tmp_path / "bench.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) >= 70
    recs = [json.loads(x) for x in lines]
    assert recs[0]["kind"] == "session"
    assert recs[-1]["kind"] == "session_end"
    assert all("t" in r for r in recs)


def test_digest_is_stable_and_short():
    a = bench.digest("各位同事今天上午")
    assert a == bench.digest("各位同事今天上午")
    assert len(a) == 8
    assert a != bench.digest("各位同事今天下午")


# --------------------------------------------------------------------- L4：首个可读译文
def test_first_readable_prefers_earliest_across_draft_and_final():
    """草稿和定稿一起排序：谁先到可读长度就算谁，不能只认草稿。"""
    ev = [
        (2.0, "好的", "draft"),          # 太短
        (2.2, "大家早上好", "draft"),
        (1.8, "早上好各位", "final"),     # 更早，且够长
    ]
    assert bench.first_readable(ev, 4) == (1.8, "final")


def test_first_readable_returns_none_when_all_short():
    assert bench.first_readable([(1.0, "好", "draft"), (2.0, "嗯", "final")], 4) is None


def test_first_readable_ignores_whitespace_only():
    assert bench.first_readable([(1.0, "   ", "draft")], 1) is None


# --------------------------------------------------------------------- L5：精确 rev 配对
def _fin(t, rev):
    return (t, "text", False, {"rev": rev})


def test_rev_index_requires_exact_match():
    finals = [_fin(1.0, 1), _fin(2.0, 2), _fin(3.0, 4)]
    assert bench.rev_index(finals, 2) == 1
    # 3 没有对应版本：不能退化成"最近的更早版本"
    assert bench.rev_index(finals, 3) is None
    assert bench.rev_index(finals, 9) is None
    assert bench.rev_index(finals, None) is None


def test_rev_index_takes_last_duplicate():
    finals = [_fin(1.0, 2), _fin(2.0, 2)]
    assert bench.rev_index(finals, 2) == 1


# --------------------------------------------------------------------- 比率必须带分母
def test_revision_counts_pairs_numerator_with_denominator():
    flags = [False, True, False, True]
    assert bench.revision_counts(flags) == (1, 3)
    assert bench.stability_rate(flags) == pytest.approx(1 - 1 / 3)


def test_revision_counts_single_sample_is_zero_zero():
    assert bench.revision_counts([False]) == (0, 0)


# --------------------------------------------------------------------- L4 适用条件
def test_l4_applicable_only_checks_onset():
    """分母只看"有没有自己的开口"，不看译文成不成——失败也要留在分母里。"""
    assert bench.l4_applicable("partial", 1.0) is True
    assert bench.l4_applicable("final", 1.0) is False
    assert bench.l4_applicable("partial", None) is False


def test_l4_reason_rejects_split_born_row():
    """被标点切出来的行没有自己的开口，不能拿父段的开口算。"""
    assert bench.l4_reason("final", 1.0, True, True) == "born_by_final"


def test_l4_reason_accepts_draft_only_row():
    """只有草稿、没有定稿：仍在分母内——否则会出现 n > eligible。"""
    assert bench.l4_reason("partial", 1.0, True, True) == ""


def test_l4_reason_marks_missing_translation_and_unreadable():
    assert bench.l4_reason("partial", 1.0, False, False) == "no_translation"
    assert bench.l4_reason("partial", 1.0, True, False) == "no_readable"
    assert bench.l4_reason("partial", None, True, True) == "no_onset"


def test_l4_failure_is_not_the_same_as_not_applicable():
    """失败留在分母里，不适用才踢出去——两者不能混。"""
    assert bench.l4_reason_is_failure("no_translation") is True
    assert bench.l4_reason_is_failure("no_readable") is True
    assert bench.l4_reason_is_failure("born_by_final") is False
    assert bench.l4_reason_is_failure("no_onset") is False


# --------------------------------------------------------------------- 离线重算的映射
def test_map_audio_interpolates_like_the_clock_map():
    samples = [[0.0, 10.0], [1.0, 11.0]]
    assert bench.map_audio(samples, 0.5) == pytest.approx(10.5)
    assert bench.map_audio(samples, -1.0) == pytest.approx(10.0)   # 夹到端点
    assert bench.map_audio(samples, 9.0) == pytest.approx(11.0)
    assert bench.map_audio([], 1.0) is None


# --------------------------------------------------------------------- 分析层（端到端口径）
def _analyze(
    born: str = "partial",
    mt_rev: int = 1,
    mt_len: int = 5,
    with_mt: bool = True,
    with_draft: bool = False,
    rev_in_final: int = 1,
):
    """构造一行并跑真正的 `analyze()`。默认：首条 partial + 一句 final + 一条定稿译文。"""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import bench_e2e

    col = bench_e2e.Collector()
    col.rows = {
        1: {
            "partial": [(1.0, "abcdef"), (1.2, "abcdefgh")] if born == "partial" else [],
            "final": [(2.0, "abcdefgh", False,
                       {"rev": rev_in_final, "dur_s": 1.0, "finalize_ms": 100.0})],
            "draft": [(2.1, "x" * mt_len)] if with_draft else [],
            "mt": [(2.5, "x" * mt_len, mt_rev)] if with_mt else [],
            "first": born,
        }
    }
    col.clocks = {1: [(0.9, 1.9)]}        # 帧时钟：开口 0.9s，句尾 1.9s
    col.paints = {1: [(1.05, "src")]}

    bench.clock.clear()
    bench.ENABLED = True
    try:
        bench.clock.add(0.0, 0.0)         # 音频位置 0 ↔ 单调时间 0
        bench.clock.add(10.0, 10.0)
        return bench_e2e.analyze(col, 1, True), col
    finally:
        bench.ENABLED = False


def test_analyze_pairs_translation_by_exact_rev():
    """rev 对得上：L5 以那一版的句尾为基准（2.5 − 1.9 = 600ms）。"""
    r = _analyze(mt_rev=1)[0][0]
    assert r["mt_paired"] is True
    assert r["L5_mt_final_ms"] == pytest.approx(600.0, abs=1.0)
    # L4 认的是"最先可读的译文"：没有草稿时由定稿顶上（2.5 − 0.9）
    assert r["L4_kind"] == "final"
    assert r["L4_mt_first_ms"] == pytest.approx(1600.0, abs=1.0)
    assert r["L4_applicable"] is True
    assert r["L4_na_reason"] == ""


def test_analyze_marks_unpaired_rev_instead_of_guessing():
    """rev 对不上：L5 留空，不拿别的段顶替。"""
    r = _analyze(mt_rev=7)[0][0]
    assert r["L5_mt_final_ms"] is None
    assert r["mt_paired"] is False


def test_analyze_l4_excludes_split_born_row_but_keeps_draft_only():
    split = _analyze(born="final")[0][0]
    assert split["L4_applicable"] is False
    assert split["L4_na_reason"] == "born_by_final"
    assert split["L4_mt_first_ms"] is None

    draft_only = _analyze(with_mt=False, with_draft=True)[0][0]
    assert draft_only["L4_applicable"] is True
    assert draft_only["L4_kind"] == "draft"
    assert draft_only["L5_mt_final_ms"] is None      # 没有定稿，L5 不评


def test_analyze_reports_r1_with_denominator():
    r = _analyze(mt_rev=1)[0][0]
    assert r["R1_compared"] == 1          # 2 条 partial → 1 次可比
    assert r["R1_rewritten"] in (0, 1)


def test_summarize_reports_eligible_denominators():
    """分母必须写清楚：L1 只对可测行，R1 另给池化分子/分母。"""
    rows, col = _analyze(mt_rev=1)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import bench_e2e

    s = bench_e2e.summarize(rows, True, "", col, 0, 0.0)
    assert s["metrics"]["L1_first_char_ms"]["n"] == 1
    assert s["metrics"]["L1_first_char_ms"]["eligible"] == 1
    assert s["metrics"]["R1_prefix_stable"]["rewritten"] == 0
    assert s["metrics"]["R1_prefix_stable"]["compared"] == 1
    assert s["rows_mt_unpaired"] == 0
    assert s["l4_not_applicable"]["born_by_final"] == 0


def test_summarize_l4_eligible_excludes_split_born():
    rows, col = _analyze(born="final")
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import bench_e2e

    s = bench_e2e.summarize(rows, True, "", col, 0, 0.0)
    assert s["metrics"].get("L4_mt_first_ms", {}).get("n", 0) == 0
    assert s["l4_not_applicable"]["born_by_final"] == 1
    assert s["metrics"].get("L4_mt_first_ms", {}).get("eligible", 0) == 0


def test_summarize_l4_counts_failure_in_denominator():
    """适用但没译出来：分母是 1、成功是 0、失败是 1——不许把分母缩成 0。"""
    rows, col = _analyze(with_mt=False, with_draft=False)
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    import bench_e2e

    s = bench_e2e.summarize(rows, True, "", col, 0, 0.0)
    m = s["metrics"]["L4_mt_first_ms"]
    assert m["eligible"] == 1
    assert m["n"] == 0
    assert m["failed"] == 1
    assert s["l4_failed"]["no_translation"] == 1
    assert rows[0]["L4_applicable"] is True
    assert rows[0]["L4_failed"] is True
