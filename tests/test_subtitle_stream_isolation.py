"""字幕流 / 译文字幕流：前缀版本受理与"变长不清屏"。

这三条都是把 11-04 基线（A 介入前）的行为钉回来，同时保持**逐引擎隔离**：

1. 累积型识别器（火山 / 阿里 / Qwen）的行会一路变长，翻译回来时原文通常
   已经长了一两版。旧译文翻的是当前正文的**前缀**，必须受理；否则整条译文流
   被"必须一字不差"的核对饿死（实测 32 秒 38 条定稿只剩 1 条译文）。
2. 硬切封口的引擎（百度 / Azure / Google）保持严格核对，行为一字不变，
   由 `SubtitlePolicy.mt_accept_prefix` 单独控制。
3. 界面侧：原文只是变长（续写）时保留已有译文，等新版覆盖；
   只有原文被改写才清掉，避免"新原文 + 旧译文"错配。
"""

from __future__ import annotations

from echobridge.capabilities import subtitle_policy
from echobridge.subtitle import Line, is_prefix_version
from echobridge.ui.event_order import RowOrderGuard


# ---------------------------------------------------------------- 前缀判据
def test_prefix_version_detects_growth_ignoring_punctuation() -> None:
    assert is_prefix_version("Let me just set the record", "Let me just set the record straight.")
    # 云端在停顿处补句号、下一包又吃掉
    assert is_prefix_version("and getting.", "and getting to the White House.")
    # 中文只改标点也算同一句
    assert is_prefix_version("阀门保持开启。", "阀门保持开启，仅当警报解除。")


def test_prefix_version_rejects_rewritten_beginning() -> None:
    # 句首补了条件从句：这不是"变长"，是另一句话
    assert not is_prefix_version("阀门保持开启。", "仅当警报解除，阀门保持开启。")
    assert not is_prefix_version("the valve stays open", "only the alarm keeps it open")


# ---------------------------------------------------------------- 行受理
def _line_with_two_versions() -> Line:
    line = Line(1)
    line.apply_source("Let me just set the record.", placeholder=False)
    line.apply_source("Let me just set the record straight it is.", placeholder=False)
    return line


def test_cumulative_engine_accepts_translation_of_prefix_version() -> None:
    line = _line_with_two_versions()
    ok, reason, rev, _seq, _attach = line.try_accept_translation(
        "让我把话说清楚。",
        1,
        draft=False,
        source_text="Let me just set the record.",
        accept_prefix=True,
    )
    assert ok, reason
    assert rev == 1
    assert line.translation == "让我把话说清楚。"


def test_hard_cut_engine_keeps_strict_check() -> None:
    line = _line_with_two_versions()
    ok, reason, _rev, _seq, _attach = line.try_accept_translation(
        "让我把话说清楚。",
        1,
        draft=False,
        source_text="Let me just set the record.",
        accept_prefix=False,
    )
    assert not ok
    assert reason == "stale_source"


def test_prefix_acceptance_does_not_let_a_rewrite_through() -> None:
    line = Line(2)
    line.apply_source("阀门保持开启。", placeholder=False)
    line.apply_source("仅当警报解除，阀门保持开启。", placeholder=False)
    ok, reason, _rev, _seq, _attach = line.try_accept_translation(
        "The valve stays open.",
        1,
        draft=False,
        source_text="阀门保持开启。",
        accept_prefix=True,
    )
    assert not ok
    assert reason == "stale_source"


# ---------------------------------------------------------------- 引擎隔离
def test_only_cumulative_engines_accept_prefix_versions() -> None:
    """改一个引擎的翻译受理策略，不能顺带改别的引擎。"""
    cumulative = {"volc", "aliyun", "qwen_translate"}
    strict = {"baidu", "azure", "azure_translate", "google"}
    for name in cumulative:
        assert subtitle_policy(name).mt_accept_prefix, name
    for name in strict:
        assert not subtitle_policy(name).mt_accept_prefix, name


# ---------------------------------------------------------------- 界面不清屏
def test_guard_keeps_translation_when_source_only_grows() -> None:
    g = RowOrderGuard()
    g.note_source(1, {"rev": 1})
    g.note_translation(1, {"seq": 3, "src_rev": 1})
    # 续写：旧译文仍然是新正文前缀的译文，不清
    assert not g.note_source(
        1, {"rev": 2}, prev_text="The valve stays", new_text="The valve stays open."
    )


def test_guard_drops_translation_when_source_is_rewritten() -> None:
    g = RowOrderGuard()
    g.note_source(1, {"rev": 1})
    g.note_translation(1, {"seq": 3, "src_rev": 1})
    # 改写：旧译文已经对应不上，清掉等新版
    assert g.note_source(
        1,
        {"rev": 2},
        prev_text="阀门保持开启。",
        new_text="仅当警报解除，阀门保持开启。",
    )


def test_guard_keeps_unversioned_draft_while_growing() -> None:
    """识别器自带草稿没有 rev/seq：变长时也不要一有定稿就清。"""
    g = RowOrderGuard()
    g.note_translation(1, {})  # 只有 dst_present，没有版本
    assert not g.note_source(
        1, {"rev": 1}, prev_text="阀门", new_text="阀门保持开启。"
    )


# ---------------------------------------------------------------- 累计水位
def test_cumulative_text_does_not_glue_a_failed_strip() -> None:
    """前缀对不上时以本包全文为水位，不能 prefix+整段。"""
    from echobridge.subtitle import cumulative_text

    # 剥离成功：真增量接在前面
    assert cumulative_text("我们不讨论三。", "事第一是安全。", "我们不讨论三。事第一是安全。") == "我们不讨论三。事第一是安全。"
    # 剥离失败（inc 就是整段）：不能把 prefix 再粘一遍
    assert cumulative_text("前面完全不同的一段。", "新的整段。", "新的整段。") == "新的整段。"


def test_cumulative_text_is_idempotent_for_repeated_blocks() -> None:
    """同一段回包重复两次，水位不能再长（否则下一段会把全文重发）。"""
    from echobridge.subtitle import cumulative_text

    first = "没有谎言，恐怕就会没有犯罪。"
    assert cumulative_text(first, first, first) == first


# ---------------------------------------------------------------- 边说边译
def test_draft_is_accepted_after_a_final_translation_when_row_grew() -> None:
    """一行落过终译之后，原文又长了 → 新草稿要能上屏（边说边译不能停）。"""
    line = Line(3)
    line.apply_source("The valve stays open.", placeholder=False)      # rev 1
    assert line.apply_translation("阀门保持开启。", 1, draft=False)
    assert not line.draft

    line.apply_source("The valve stays open only if the alarm clears.", placeholder=False)  # rev 2
    ok, reason, _rev, _seq, _attach = line.try_accept_translation(
        "阀门保持开启，仅当警报解除。", 2, draft=True
    )
    assert ok, reason
    assert line.draft, "新草稿应处于草稿态（灰字）"


def test_draft_still_blocked_when_source_did_not_grow() -> None:
    """原文没变时，草稿不许把已经定下来的终译改回灰字。"""
    line = Line(4)
    line.apply_source("The valve stays open.", placeholder=False)
    assert line.apply_translation("阀门保持开启。", 1, draft=False)
    ok, reason, _rev, _seq, _attach = line.try_accept_translation(
        "阀门保持开启（旧草稿）", 1, draft=True
    )
    assert not ok
    assert reason == "after_final_draft"


def test_prefix_translation_reports_cover_and_attach_rev() -> None:
    """前缀版本的受理要同时给出"覆盖到哪版"和"挂在哪版"。"""
    line = Line(9)
    line.apply_source("The valve stays", placeholder=False)          # rev 1
    line.apply_source("The valve stays open.", placeholder=False)    # rev 2
    ok, reason, cover, _seq, attach = line.try_accept_translation(
        "阀门保持开启。",
        1,
        draft=False,
        source_text="The valve stays",
        accept_prefix=True,
    )
    assert ok, reason
    assert cover == 1, "覆盖版本必须是送译那一版"
    assert attach == 2, "挂载版本必须是受理时的当前正文版本"


def test_ui_accepts_prefix_translation_by_attach_rev() -> None:
    """引擎受理的前缀译文，界面不能因为 src_rev 旧就拒收。"""
    g = RowOrderGuard()
    g.note_source(1, {"rev": 2})
    # 旧写法（只看 src_rev）会判过期；带上 attach_rev 后必须放行
    assert not g.stale_translation(1, {"src_rev": 1, "attach_rev": 2, "cover_rev": 1})


def test_ui_still_rejects_really_stale_translation() -> None:
    g = RowOrderGuard()
    g.note_source(1, {"rev": 4})
    assert g.stale_translation(1, {"src_rev": 1, "attach_rev": 2, "cover_rev": 1})


def test_ui_tracks_cover_rev_not_attach_for_newer_drafts() -> None:
    """新草稿是否"更新"要看覆盖到哪版，不能看 attach（永远等于当前版）。"""
    g = RowOrderGuard()
    g.note_source(1, {"rev": 3})
    g.note_translation(1, {"seq": 5, "cover_rev": 1, "attach_rev": 3})
    assert g.newer_than_shown(1, {"cover_rev": 2, "attach_rev": 3})
    assert not g.newer_than_shown(1, {"cover_rev": 1, "attach_rev": 3})


def test_ui_revalidates_prefix_when_source_grew_before_delivery() -> None:
    """译文送达前原文又长了一版：界面用同一套前缀判据复验，不能一律丢。"""
    g = RowOrderGuard()
    g.note_source(1, {"rev": 2}, prev_text="", new_text="The valve stays open.")
    g.note_source(
        1, {"rev": 3},
        prev_text="The valve stays open.",
        new_text="The valve stays open. Only if the alarm clears.",
    )
    # 译文覆盖 rev2、受理时也是 rev2，但界面已到 rev3
    assert not g.stale_translation(
        1, {"src_rev": 2, "cover_rev": 2, "attach_rev": 2}
    ), "rev2 仍是 rev3 的前缀，译文应继续有效"


def test_ui_rejects_prefix_translation_after_rewrite() -> None:
    g = RowOrderGuard()
    g.note_source(1, {"rev": 2}, prev_text="", new_text="The valve stays open.")
    g.note_source(
        1, {"rev": 3},
        prev_text="The valve stays open.",
        new_text="Only if the alarm clears, the valve stays open.",
    )
    assert g.stale_translation(
        1, {"src_rev": 2, "cover_rev": 2, "attach_rev": 2}
    ), "原文被改写后，旧译文必须失效"


def test_prefix_version_protects_chinese_digits_and_apostrophes() -> None:
    # 中文没有空格：不能拿"字符是不是字母数字"判词边界，否则所有中文前缀都被判死
    assert is_prefix_version("我们讨论第一项", "我们讨论第一项是安全")
    assert is_prefix_version("会议", "会议的")
    # 数字被补齐：2 → 2,000 / 1 → 1.5 / 3 → 3.14 都不是"同一句的前半截"
    assert not is_prefix_version("2", "2,000")
    assert not is_prefix_version("1", "1.5")
    assert not is_prefix_version("3", "3.14")
    assert not is_prefix_version("2026", "2026.11.13")
    # 撇号改变词义：well → we'll / were → we're
    assert not is_prefix_version("well", "we'll go")
    assert not is_prefix_version("were", "we're going")
    # 正常的英文续写仍然受理
    assert is_prefix_version(
        "Let me just set the record", "Let me just set the record straight."
    )


def test_prefix_rejects_time_and_hyphen_growth() -> None:
    # 时间/日期：1:30 → 1:30:45 不是"同一句的前半截"
    assert not is_prefix_version("1:30", "1:30:45")
    assert not is_prefix_version("1/2", "1/2/3")
    # 连字符构词：well → well-known 是另一个词
    assert not is_prefix_version("well", "well-known")
    assert not is_prefix_version("we", "we'll")
    # 完整复合词继续增长仍然可以
    assert is_prefix_version("well-known", "well-known fact")


def test_guard_clears_translation_on_apostrophe_rewrite() -> None:
    """清屏判据要和受理侧同一套：well → we'll 是改写，不是变长。"""
    g = RowOrderGuard()
    g.note_source(1, {"rev": 1}, prev_text="", new_text="well")
    g.note_translation(1, {"seq": 2, "src_rev": 1})
    assert g.note_source(
        1, {"rev": 2}, prev_text="well", new_text="we'll go"
    ), "撇号改写必须清掉旧译文"


def test_guard_reset_clears_all_ledgers_in_place() -> None:
    """清屏重置必须原地 clear：面板还持有这些 dict 的别名。"""
    g = RowOrderGuard()
    g.note_source(1, {"rev": 1}, prev_text="", new_text="hello")
    g.note_translation(1, {"seq": 2, "src_rev": 1})
    src_rev = g.src_rev
    g.reset()
    assert g.src_rev is src_rev, "不能换对象"
    assert not g.src_rev and not g.src_texts and not g.dst_seq
    assert not g.dst_present and not g.src_confirmed
