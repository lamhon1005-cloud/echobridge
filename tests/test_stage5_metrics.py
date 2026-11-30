"""阶段 5 离线指标的边界测试（不联网、不读 config.json）。

这些函数只在 `tools/stage5_*.py` 里用，不参与运行时；但 scorecard 的数字
依赖它们，所以把「累计/增量/跨段改写」「数字词归一」「中文无空格数值」钉住。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    path = ROOT / "tools" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"_s5_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


asr_text = _load("stage5_asr_text")
mt = _load("stage5_mt")
pool = _load("stage5_pool")


def test_merge_display_cumulative_and_incremental() -> None:
    out = ""
    for piece in [
        "Gross margin.",
        "Gross margin falls below.",
        "Gross margin falls below 30%, the company will delay.",
    ]:
        out = asr_text._merge_display(out, piece)
    assert out == "Gross margin falls below 30%, the company will delay."

    out = asr_text._merge_display(out, "The fun did not increase.")
    out = asr_text._merge_display(out, "The fun did not increase its exposure.")
    assert out.endswith("The fun did not increase its exposure.")
    assert out.count("The fun") == 1


def test_merge_display_keeps_chinese_phrase_increment() -> None:
    out = asr_text._merge_display("北极星资本完成了。", "b 轮融资，估值12亿美元，同比增长")
    out = asr_text._merge_display(out, "18%。")
    assert "b 轮融资" in out and "18%。" in out


def test_english_numbers_are_normalized() -> None:
    ref = asr_text._en_tokens("$1.2 billion, up 18% year over year")
    hyp = asr_text._en_tokens("one point two billion dollar up eighteen percent")
    assert ref[:2] == ["1.2", "1000000000"] or ref[0] == "1200000000"
    assert "18" in hyp and "%" in hyp
    assert asr_text._en_tokens("twenty twenty seven") == ["2027"]
    assert asr_text._en_tokens("one thousand two hundred tokens")[0] == "1200"


def test_mt_values_match_chinese_without_space() -> None:
    # 「估值12亿美元」前面是汉字；旧的 \w 负向后顾会把 12 漏掉
    vals = mt._values("估值12亿美元，同比增长18%")
    assert any(abs(v - 1.2e9) < 1 for v in vals)
    assert 18.0 in vals


def test_chrf_identical_and_empty() -> None:
    assert mt._chrf("hello world", "hello world") == 1.0
    assert mt._chrf("", "x") is None


def test_pool_pct_matches_bench_linear() -> None:
    """复测池化必须与 `bench.pct` 同口径，不能退回最近秩。"""
    from echobridge.bench import pct

    vals = [float(x) for x in range(1, 21)]
    assert pool._pct(vals, 50) == round(pct(vals, 50), 1) == 10.5
    assert pool._pct(vals, 95) == round(pct(vals, 95), 1)
