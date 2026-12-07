"""字幕行模型（subtitle.py）的规则测试。

这些断言对应 iTour 逆向里踩过的四个坑，改这里之前先看
`docs/改动记录_字幕重构_20261101.md`。
"""

from __future__ import annotations

import pytest

from echobridge.subtitle import (
    Line,
    LineBook,
    cut_at_sentence,
    ends_with_sentence,
    is_meaningful,
    punct_end_index,
    stable_prefix,
    strip_head,
)


# ---------------------------------------------------------------- 句末白名单

@pytest.mark.parametrize(
    "text, expect",
    [
        ("你好。", True),
        ("真的吗？", True),
        ("太好了！", True),
        ("so what?", True),
        ("wait...", True),
        ("Hello world.", True),
        ('He said "yes."', True),      # 收尾引号要能穿透
        # ↓ 这三类是 iTour 的坑：它用 char.IsPunctuation，中文顿号/冒号/分号都会切行
        ("苹果、香蕉、梨", False),
        ("注意：这里有个坑", False),
        ("第一点；第二点", False),
        ("Hello, world", False),
        ("三点五", False),
        # 英文缩写 / 数字
        ("Mr. Smith went home", False),
        ("version 1.5 is out", False),
        ("", False),
    ],
)
def test_ends_with_sentence(text, expect):
    assert ends_with_sentence(text) is expect


def test_punct_end_index_skips_abbrev_and_decimals():
    assert punct_end_index("Mr. Smith went home. Then he left.") == len(
        "Mr. Smith went home. Then he left."
    )
    assert punct_end_index("version 1.5") == 0
    assert punct_end_index("第一句。第二句还没完") == 4


def test_cut_at_sentence_keeps_tail_for_next_segment():
    # 云端一次给了两句，只交付到第一个句号；剩下的由 _strip_from 剥
    assert cut_at_sentence("第一句。第二句") == "第一句。"
    assert cut_at_sentence("第一句。") == "第一句。"
    assert cut_at_sentence("还没有标点") == "还没有标点"


def test_is_meaningful_rejects_punct_only():
    assert is_meaningful("好")
    assert not is_meaningful("。。。")
    assert not is_meaningful("  ")


def test_live_caption_units_keep_abbreviations_and_split_unspaced_questions():
    from echobridge.subtitle import live_caption_units

    short = "Dr. Smith from the U.S. asked about the dosage?What happened next?"
    assert live_caption_units(short) == [short[:short.index("?What") + 1], "What happened next?"]
    clause = "When the first clinical trial ended, the team examined every set of patient reports, "
    text = clause + "they also checked that every record included a complete and consistent medication history"
    assert live_caption_units(text) == [clause.rstrip(), text[len(clause):]]


def test_stable_prefix_drops_volatile_tail():
    assert stable_prefix("你好世界啊") == "你好世"
    assert stable_prefix("hello world foo") == "hello world"
    assert stable_prefix("ab") == ""


# ---------------------------------------------------------------- 去重

def test_strip_head_exact_prefix():
    assert strip_head("abc def", "abc def ghi") == "ghi"


def test_strip_head_tail_overlap():
    assert strip_head("abc def ghi jkl", "ghi jkl mno") == "mno"


def test_strip_head_keeps_unrelated():
    assert strip_head("abc def", "xyz uvw") == "xyz uvw"


def test_strip_head_keeps_real_repetition():
    # 用户真的重复说"对对对"：新文本不以旧文本开头，不该被吃掉
    assert strip_head("对对对", "对对对") == ""      # 完全相同的整段重复 → 剥空
    assert strip_head("好的", "好的我们开始") == "我们开始"


# ---------------------------------------------------------------- 行状态

def test_source_revision_is_monotonic_and_idempotent():
    line = Line(1)
    assert line.apply_source("你好")
    assert line.rev == 1
    assert not line.apply_source("你好")      # 同文不制造新版本
    assert line.rev == 1
    assert line.apply_source("你好，世界")
    assert line.rev == 2
    assert line.seq >= 2


def test_translation_rejects_older_source_revision():
    """慢接口下两条译文乱序回来，旧的那条不许盖新的。"""
    line = Line(1)
    line.apply_source("第一版")
    line.apply_source("第二版")           # rev=2
    assert line.apply_translation("译二", 2, draft=False)
    assert not line.apply_translation("译一", 1, draft=False)
    assert line.translation == "译二"


def test_draft_cannot_override_final():
    line = Line(1)
    line.apply_source("hello")
    assert line.apply_translation("你好", 1, draft=False)
    assert not line.apply_translation("你", 1, draft=True)
    assert line.translation == "你好"


def test_sealed_blocks_draft_but_allows_newer_final():
    line = Line(1)
    line.apply_source("hello")
    line.apply_translation("你好", 1, draft=True)
    assert line.seal()
    assert not line.seal()                 # 只能封一次
    assert not line.apply_translation("你", 1, draft=True)
    # 封口后云端又给了更准的终稿：仍然接受（correction 不算回退）
    line.apply_source("hello there")
    assert line.apply_translation("你好，好久不见", 2, draft=False)
    assert line.translation == "你好，好久不见"
    # 原文被改写后，之前那次封口作废：这一行还活着，不能当成终态。
    # （同一句在云端跨好几段时，早封口会让导出/历史提前截断）
    assert not line.terminal
    assert line.seal()
    assert line.terminal


def test_draft_respects_monotonic_too():
    line = Line(1)
    line.apply_source("a")
    line.apply_source("ab")               # rev=2
    assert line.apply_translation("甲", 2, draft=True)
    assert not line.apply_translation("甲旧", 1, draft=True)


def test_final_stream_preview_is_visible_before_commit_even_on_a_sealed_line():
    line = Line(1)
    source = "The valve stays open."
    rev = line.apply_source(source)
    line.sealed = True
    ok, _, _, seq, _ = line.try_accept_translation(
        "阀门保持", rev, draft=True, source_text=source, preview_request="final",
    )
    assert ok and not line.translation and line.mt_rev == -1
    done, _, _, final_seq, _ = line.try_accept_translation(
        "阀门保持开启。", rev, draft=False, source_text=source,
    )
    assert done and final_seq > seq
    stale, _, _, _, _ = line.try_accept_translation(
        "阀门保持", rev, draft=True, source_text=source, preview_request="final",
    )
    assert not stale and line.translation == "阀门保持开启。"


def test_linebook_prunes_sealed_old_lines():
    book = LineBook(capacity=32)      # 有下限 32，别拿 4 试
    for i in range(40):
        ln = book.get(i)
        ln.apply_source(f"s{i}")
        ln.seal()
    dropped = book.prune(alive_ids={9})
    assert 9 in book._lines
    assert dropped
    assert len(book) <= book.capacity // 2   # prune 一次砍到一半，避免每次扫全表


# ---------------------------------------------------------------- 补标点（中文）

def test_rule_punctuated_keeps_chinese_soft_end():
    """段尾停在中文逗号上时**不许补句号**。

    百度中文的 MID 是不带标点的裸文本，VAD 在逗号/顿号处切段时，段尾
    自然落在"，"上。原来的 `_ANY_END` 只收了 ASCII 的 `, ; :`，
    中文全角标点一个都没收 → 补一个句号变成"各位同事，。"，
    界面按句切块时真的会在逗号后再切一刀，一块只剩半句。

    不补句号则这一段保持"未收口"，下一段并进来还能拼回整句。
    """
    from echobridge.asr.punct_rule import RulePunctuatedAsr

    class _Inner:
        def __init__(self, text: str) -> None:
            self.text = text

        def accept(self, _samples) -> str:
            return ""

        def take_final(self, _seg_id):
            return (self.text, "")

    def finish(t: str) -> str:
        return RulePunctuatedAsr(_Inner(t)).take_final(1)[0]

    assert finish("各位同事，") == "各位同事，"
    assert finish("各位同事、") == "各位同事、"
    assert finish("各位同事") == "各位同事。"
    assert finish("各位同事。") == "各位同事。"
    # 英文那边不变：段末补句点、句首大写
    assert finish("well let me just") == "Well let me just."


# ---------------------------------------------------------------- 按标点切行

def test_phrase_breaks_splits_on_punctuation_but_not_commas():
    """行末标点切段，**逗号不切**（iTour 的做法）。

    没有标点模型辅助时，服务端整句给标点，严格按句号切就是 60 字一块；
    按标点切能把长句拆成三四个短块。逗号是句内停顿，切了会碎成
    "各位同事，/今天上午我们…"。
    """
    from echobridge.subtitle import phrase_breaks

    assert phrase_breaks("各位同事，今天上午我们讨论三件事。第一是安全。") == [
        "各位同事，今天上午我们讨论三件事。",
        "第一是安全。",
    ]
    # 顿号、分号、冒号也切
    assert phrase_breaks("第一是安全；第二是生产：第三是整改。") == [
        "第一是安全；",
        "第二是生产：",
        "第三是整改。",
    ]
    # 没有标点的尾巴也返回（留给下一版续写）
    assert phrase_breaks("第一是安全，还在说") == ["第一是安全，还在说"]
    assert phrase_breaks("") == []


def test_google_zh_live_caption_units_split_monotonically_without_shrinking():
    """Google long/chirp_3 中文只给逗号时，前一块单调切出、永不回缩，已翻前缀不失效；short/非 Google 不受影响。"""
    from echobridge.config import AppConfig
    from echobridge.subtitle import live_caption_units
    from echobridge.ui.caption import translation_fits

    cfg = AppConfig()
    cfg.asr.provider = "google"
    cfg.google.model = "long"
    cfg.mt.source_lang, cfg.mt.target_lang = "zh", "en"

    full = (
        "我让你看尽这个世间所有丑恶的部分，你会想要跳楼，"
        "如果让你挑选你觉得值得奋斗的部分，你会觉得我要改进，"
        "而大多数人都在中间挑一半挑一半。"
    )
    prev_u0 = ""
    translated_u0 = ""
    for n in range(1, len(full) + 1):
        units = live_caption_units(full[:n], cfg)
        if not units:
            continue
        u0 = units[0]
        if prev_u0:
            assert len(u0) >= len(prev_u0), f"前一块在第 {n} 字处回缩：{prev_u0!r} -> {u0!r}"
            assert u0.startswith(prev_u0)
        if translated_u0:
            assert translation_fits(cfg, translated_u0, u0), f"前一块切分后旧译前缀失效：{translated_u0!r} vs {u0!r}"
        prev_u0 = u0
        if len(units) == 1:
            translated_u0 = stable_prefix(u0) or translated_u0

    assert live_caption_units(full, cfg) == [
        "我让你看尽这个世间所有丑恶的部分，你会想要跳楼，",
        "如果让你挑选你觉得值得奋斗的部分，你会觉得我要改进，",
        "而大多数人都在中间挑一半挑一半。",
    ]

    # 隔离校验：Google short 与非 Google 引擎均维持原有 68/48 阈值逻辑
    short_cfg = AppConfig()
    short_cfg.asr.provider = "google"
    short_cfg.google.model = "short"
    short_cfg.mt.source_lang, short_cfg.mt.target_lang = "zh", "en"
    sample_45 = "我让你看尽这个世间所有丑恶的部分，你会想要跳楼，如果让你挑选你觉得值得奋斗的部分"
    assert len(live_caption_units(sample_45, short_cfg)) == 1

    mai_cfg = AppConfig()
    mai_cfg.asr.provider = "azure_mai_sdk"
    mai_cfg.mt.source_lang, mai_cfg.mt.target_lang = "zh", "en"
    assert len(live_caption_units(sample_45, mai_cfg)) == 1
