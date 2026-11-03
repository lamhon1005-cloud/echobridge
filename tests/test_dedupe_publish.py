"""阶段 2 受控剥离：在 **Engine 发布路径**上做确定性验证（不联网、不跑 VAD）。

和 `test_dedupe_shadow.py` 的分工：
- 那边测纯函数 `dedupe.plan()` 的判据；
- 这边测"开关接进 `_diff_text` 之后，真正发出去的字幕行是什么样"——
  用 `_publish_final_phrases` 走完整的落句/装行/发事件链路，
  同一串文本分别跑 开/关 两遍，比较 `final` 事件的条数与文本。

红线两条：
1. **开关关着时，输出必须与今天逐字相同**（否则就不是"受控"了）。
2. **开关打开后只允许少发重复**，任何新句子（含数字、否定词、短句）都不能被删。
"""

from __future__ import annotations

import types

from echobridge.config import AppConfig
from echobridge.engine import Engine

P1 = "啊，我们都知道就是说A股它有每年都有很多交易的机会。"
P2 = "啊，所以呢我们说呃这个呃A股3800左右呢，我们会呃看到一个比较好的监察机会。"
P3 = "那这个这个主要还是讲的是交易交易型的机会吧。"
T1 = "那我们之前有了一波从4300到3800的这么一个回调，大概500点左右。"
T2 = "对，500点左右。"


def _engine(strip: bool | None, provider: str = "aliyun") -> tuple[Engine, list]:
    cfg = AppConfig()
    cfg.asr.provider = provider
    cfg.azure.language = "zh"          # 中文 → 短语模式，才会走 _diff_text
    cfg.mt.provider = "passthrough"
    cfg.mode = "interp"
    seen: list = []
    eng = Engine(cfg, seen.append)
    eng._rows = eng._new_rows()
    if strip is not None:          # None = 保留构造时的判定（用来验"仅阿里"）
        eng._dedupe_strip = strip
    return eng, seen


def _say(eng: Engine, texts: list[str]) -> None:
    """按真实节奏逐步落句：每一步换一个新段号（VAD 就是这么给的）。"""
    for i, text in enumerate(texts, start=1):
        seg = types.SimpleNamespace(id=i, t_onset=0.0, t_last_audio=0.0, text="")
        eng._publish_final_phrases(seg, text, float(i), float(i), False)


def _finals(seen: list) -> list[str]:
    return [e.text for e in seen if e.kind == "final"]


# 改写放在句子**中间**：末字不变 → 结束位置唯一 → 仍可切。
# 末字被换掉的那类会判"结尾同分歧义"并退回原路径（见 test_dedupe_shadow）。
REVISED = (
    P1
    + P2.replace("监察", "建仓的")
    + P3.replace("主要还是", "主要是")
)


def test_switch_off_reproduces_todays_duplicate():
    """关着 = 今天的行为：第二步把前三句原样重发一遍（3+4+1 = 8 条）。"""
    eng, seen = _engine(False)
    _say(eng, [P1 + P2 + P3, REVISED + T1, T2])
    texts = _finals(seen)
    assert len(texts) == 8, texts
    assert texts.count(P1) == 2


def test_switch_on_drops_only_the_duplicate():
    """打开 = 第二步只发新尾巴（3+1+1 = 5 条），一句新内容都不少。"""
    eng, seen = _engine(True)
    _say(eng, [P1 + P2 + P3, REVISED + T1, T2])
    texts = _finals(seen)
    assert len(texts) == 5, texts
    assert texts.count(P1) == 1
    assert T1 in texts and T2 in texts
    for p in (P1, P2, P3):
        assert any(p.startswith(x) or x.startswith(p) for x in texts), p


def test_numbers_negation_and_short_tail_survive_exactly():
    """数字 / 否定词 / 短句必须**逐字**留在新内容里，不能被切点吃掉一个字。"""
    tails = ["不是3800点，而是40%。", "没有。", "500点不是顶。", "对。"]
    for tail in tails:
        eng, seen = _engine(True)
        _say(eng, [P1 + P2 + P3, REVISED + tail])
        texts = _finals(seen)
        assert texts[-1] == tail, (tail, texts[-1])


def test_single_delivered_phrase_never_eats_a_new_sentence():
    """只交付过一句时，锚点必须就在开头：新句子 + 那一句，不许删新句子。"""
    new_sentence = "这是一句全新的话。"
    eng, seen = _engine(True)
    _say(eng, [P3, new_sentence + P3])
    texts = _finals(seen)
    assert new_sentence in texts, texts


def test_strip_is_aliyun_only():
    """开关是"仅阿里启用"：换火山时即便全局 STRIP=True 也不生效。"""
    from echobridge import dedupe

    old = dedupe.STRIP
    dedupe.STRIP = True
    try:
        eng, _ = _engine(None, provider="volc")
        assert eng._dedupe_strip is False
        eng2, _ = _engine(None, provider="aliyun")
        assert eng2._dedupe_strip is True
    finally:
        dedupe.STRIP = old


def test_repeat_within_new_content_is_kept():
    """新内容里连说几句时，每一句都要在——剥离只能少发前缀，不能吃掉后面的话。"""
    second = "这个位置很关键。"
    eng, seen = _engine(True)
    _say(eng, [P1 + P2 + P3, REVISED + T2 + second])
    texts = _finals(seen)
    assert T2 in texts and second in texts, texts


def test_end_ambiguity_falls_back_and_keeps_new_content():
    """结尾同分歧义 → 候选被拒 → 退回原路径，新内容整段保留（含否定词与数字）。"""
    anchor = "甲乙丙丁戊己庚辛"
    for new_text in ("不保证收益。", "9000万。", "不超过3800点。"):
        eng, seen = _engine(True)
        _say(eng, [anchor, anchor[:-1] + new_text])
        texts = _finals(seen)
        # 退回旧路径：整段（含已交付前缀）重新发出，新内容一个字不少
        assert texts[-1].endswith(new_text), (new_text, texts)
        assert new_text in texts[-1]
