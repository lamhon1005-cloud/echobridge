"""句界对齐的回归用例 —— 全部来自 01/02 两张实机截图。

02（EchoBridge 改前）长这样：

    Let me just set the record straight. … It's a privilege to be the White House press.
    secretary.
    secretary. Nobody has the right … that's an.
    invitation that is given. And there are hundreds of outlets … don't have the.
    privilege of being part of that pool.

每一行都断在半句上，下一行从 `secretary.` 这种小写残片开头，一个词出现两次。
01（iTour）则是每行一句、首字母大写。

根因不在模型，在本地把「云端在 VAD 停顿处补的句号」当成了真句末。
火山给的是 `result_type=single`，一个 utterance 一条结果，段尾一律带标点——
`…press.` / `…that's an.` / `…don't have the.` 全是假的。
"""

from __future__ import annotations

from echobridge.subtitle import (
    NONE,
    SOFT,
    STRONG,
    RowAssembler,
    open_tail,
    sentence_state,
    starts_new_sentence,
)

# 02 截图里火山的四段原文，一字未改
SEG_PRESS = (
    "Let me just set the record straight. It is a privilege to cover this White House. "
    "It's a privilege to be the White House press."
)
SEG_SECRETARY = (
    "secretary. Nobody has the right to go into the Oval Office and ask the president "
    "of the United States questions, that's an."
)
SEG_INVITATION = (
    "invitation that is given. And there are hundreds of outlets on this campus, "
    "many of you in this room who don't have the."
)
SEG_PRIVILEGE = "privilege of being part of that pool."

WHOLE = (
    "Let me just set the record straight. It is a privilege to cover this White House. "
    "It's a privilege to be the White House press secretary. "
    "Nobody has the right to go into the Oval Office and ask the president of the "
    "United States questions, that's an invitation that is given. "
    "And there are hundreds of outlets on this campus, many of you in this room who "
    "don't have the privilege of being part of that pool."
)


# ---------------------------------------------------------------- 句界判定


def test_cloud_padded_period_is_not_sentence_end():
    """云端在停顿处补的句号：后面一定还有话，不能收口。

    尾词是冠词/介词/连词的（`an` / `the` / `of`）当场就能判出来。
    尾词本身能收句的（`press`）只能靠下一段的小写开头纠正，见下面的装配用例。
    """
    assert sentence_state(SEG_SECRETARY) == SOFT    # …that's an.
    assert sentence_state(SEG_INVITATION) == SOFT   # …don't have the.
    assert sentence_state("…one of the.") == SOFT
    assert sentence_state("…and they will.") == SOFT


def test_real_sentence_end_is_strong():
    assert sentence_state("That's an invitation that is given.") == STRONG
    assert sentence_state("今天我们先看第一季度的数据。") == STRONG
    assert sentence_state("Really?") == STRONG


def test_no_punctuation_is_none():
    assert sentence_state("and getting to ask the president") == NONE
    assert sentence_state("") == NONE


def test_abbreviation_still_not_sentence_end():
    """Mr. / U.S. 不能被当成句末（原有规则，别被新判据带坏）。"""
    assert sentence_state("I met Mr. Smith yesterday") == NONE


def test_open_tail_covers_the_awkward_cases():
    for tail in ("…who don't have the.", "…that's an.", "…part of.", "…and.", "…is."):
        assert open_tail(tail), tail
    for tail in ("…an invitation that is given.", "…thank you.", "…走吧。"):
        assert not open_tail(tail), tail


def test_cjk_open_tail_is_conservative():
    """中文只认「后面一定还有话」的字，`了/是/在` 能正常收句。"""
    assert open_tail("我们今天讨论的重点是安全管理的")   # 的
    assert open_tail("第一项和第二项")                   # 和
    assert not open_tail("他走了。")
    assert not open_tail("就是这样。")


def test_starts_new_sentence_reads_the_capital():
    """英文句首永远大写：小写开头 = 上一句被切在中间。"""
    assert starts_new_sentence("Nobody has the right to go")
    assert starts_new_sentence("\"Nobody has the right to go")
    assert not starts_new_sentence("secretary. Nobody has the right")
    assert not starts_new_sentence("invitation that is given.")
    assert not starts_new_sentence("privilege of being part of that pool.")
    # 中文没有大小写，一律当句首（续接靠 open_tail 判）
    assert starts_new_sentence("没有人有权进入椭圆形办公室")


# ---------------------------------------------------------------- 行装配


def test_screenshot_four_segments_become_one_continuous_line():
    """02 截图的四段必须拼成**一条连续文本**，假句号全部吃掉。"""
    r = RowAssembler()
    out = []
    for i, t in enumerate([SEG_PRESS, SEG_SECRETARY, SEG_INVITATION, SEG_PRIVILEGE], 1):
        out.append(r.commit(i, t))

    assert {row_id for row_id, _, _ in out} == {1}, "四段不许劈成四行"
    assert out[-1][1] == WHOLE
    # 屏幕上不该再出现「句号 + 空格 + 小写词」这种被劈开的痕迹
    assert "press. secretary" not in out[-1][1]
    assert "an. invitation" not in out[-1][1]
    assert "the. privilege" not in out[-1][1]


def test_each_segment_is_not_closed_until_real_end():
    """尾词能判出来的那几段先不收口；最后一段才是真句末。"""
    r = RowAssembler()
    r.commit(1, SEG_PRESS)          # 尾词 press 判不出，先按强句末处理
    assert r.commit(2, SEG_SECRETARY)[2] is False      # …that's an.
    assert r.commit(3, SEG_INVITATION)[2] is False     # …don't have the.
    assert r.commit(4, SEG_PRIVILEGE)[2] is True       # …part of that pool.


def test_new_sentence_still_starts_a_new_row():
    """真句末 + 下一段大写开头 → 换行，别把两句并成一行。"""
    r = RowAssembler()
    assert r.commit(1, "That's an invitation that is given.")[0] == 1
    rid, full, _ = r.commit(2, "Nobody has the right to ask questions.")
    assert rid == 2
    assert full == "Nobody has the right to ask questions."


#: 真实调用节奏：一段里先来好几个 partial（边说边长），最后来一个 final。
#: 只测 commit 是测不出问题的——引擎每一帧都会调 preview。
REAL_STEPS = [
    (
        ["Let me just set the record straight.", "Let me just set the record straight. It is a privilege to cover"],
        SEG_PRESS,
    ),
    (["secretary.", "secretary. Nobody has the right to go into the Oval Office"], SEG_SECRETARY),
    (["invitation that is given.", "invitation that is given. And there are hundreds of outlets"], SEG_INVITATION),
    (["privilege of being part of that pool."], SEG_PRIVILEGE),
]


def test_partial_then_final_does_not_swallow_earlier_segments():
    """partial 把第 2 段并进 row1 之后，commit(2) 不能拿第 2 段整行覆盖。

    这是 03 截图的 bug：一段的 final 把前面几段吞掉，界面上块数忽多忽少、
    旧块留在原地、同一句话出现三四遍。
    """
    r = RowAssembler()
    seen: list[str] = []
    for seg, (partials, final) in enumerate(REAL_STEPS, 1):
        for p in partials:
            rid, full = r.preview(seg, p)
            assert rid == 1, f"seg{seg} 的 partial 跑到 row{rid} 去了"
            seen.append(full)
        rid, full, _ = r.commit(seg, final)
        assert rid == 1, f"seg{seg} 的 final 跑到 row{rid} 去了"
        seen.append(full)

    # 每一版都必须是"只增不减"，且始终以第一句开头
    for cur in seen:
        assert cur.startswith("Let me just set the record straight."), cur[-50:]
    lengths = [len(s) for s in seen]
    assert lengths == sorted(lengths), f"行文本缩回去了：{lengths}"
    assert seen[-1] == WHOLE


def test_partial_alone_never_loses_text():
    """只有 partial、没有 final（识别器慢）时，行也只能变长。"""
    r = RowAssembler()
    r.preview(1, "It's a privilege to be the White House press.")
    r.preview(2, "secretary.")
    rid, full = r.preview(2, "secretary. Nobody has the right")
    assert rid == 1
    # 小写开头的段并进来，上一段那个假句号被吃掉
    assert full.startswith("It's a privilege to be the White House press secretary.")
    assert "Nobody has the right" in full


def test_identical_duplicate_does_not_open_new_row():
    """同一个内容被两个 VAD 段各取一次，不能另起一行。

    这是真机跑出来的（`test video/eng-ch test.mp4`，seg2 → seg3）：
    本地 VAD 在 0.6 秒停顿处又切了一段，而云端那段还没产出新 final，
    第二段拿 `seg.text` 占位，文本和上一行**一模一样**。
    `extends()` 只认"更长"，长度相等就判 False，于是被当成新句子另起一行——
    屏幕上同一段话从头再出现一遍，`row` 号也跟着从 1 跳到 3、再跳到 16。
    """
    r = RowAssembler()
    rid1, full1, _ = r.commit(1, "Let me just set the record straight.")
    rid2, full2, _ = r.commit(2, "Let me just set the record straight.")
    assert rid2 == rid1, "内容相同的重复下发不该换行"
    assert full2 == full1


def test_identical_duplicate_mid_stream_stays_on_row():
    """同一条重复发生在长句中间时也一样。"""
    r = RowAssembler()
    r.commit(1, SEG_PRESS)
    r.commit(2, SEG_SECRETARY)
    _, before, _ = r.commit(3, SEG_INVITATION)
    rid, after, _ = r.commit(4, SEG_INVITATION)   # 云端把同一段又发一遍
    assert rid == 1
    assert after == before


def test_lowercase_continuation_merges_and_drops_fake_period():
    """上一行以假句号结尾、下一段小写开头 → 并回同一行并吃掉那个句号。"""
    r = RowAssembler()
    r.commit(1, "It's a privilege to be the White House press.")
    rid, full, _ = r.commit(2, "secretary. Nobody has the right.")
    assert rid == 1
    assert full == "It's a privilege to be the White House press secretary. Nobody has the right."


def test_row_can_hold_several_sentences_for_the_ui_to_split():
    """一段里有三句完整话时，行就是三句（界面按 1 句/块切开）。"""
    r = RowAssembler()
    rid, full, closed = r.commit(
        1, "It's a privilege to cover this White House. It's a privilege to be here. Thank you."
    )
    assert rid == 1
    assert closed is True
    assert full.count(". ") == 2


def test_ui_splits_that_row_on_sentence_boundaries():
    """界面把这条行切成三块，每块都从句子开头起。"""
    from echobridge.ui.textflow import split_sentences

    sents = split_sentences(
        "It's a privilege to cover this White House. It's a privilege to be here. Thank you."
    )
    assert [s.strip() for s in sents] == [
        "It's a privilege to cover this White House.",
        "It's a privilege to be here.",
        "Thank you.",
    ]
    for s in sents:
        assert starts_new_sentence(s.strip()), s


# 01 截图那 8 句，故意把每段切在**句子中间**（有时连词都切断了），
# 模拟火山的 VAD 在说话人换气处落段：段尾没有标点、或者有也都是假的。
SEGS_01 = [
    "It's a privilege to cover this White House. It's a privilege to be the",
    "White House press secretary. Nobody has the right to go into the Oval Office and ask the",
    "President of the United States questions. That's an invitation that is given.",
    "There are hundreds of outlets on this campus, many of you in this room who don't have "
    "the privilege of being part of that pool every",
    "single day. And getting to ask the President questions.",
    "We reserve the right to decide who gets to go into the Oval Office.",
    "You all have credentials to be here,",
]


def test_01_screenshot_restores_sentences_cut_inside_words():
    """段切在句中（连 "the white House" 都断开）也要还原成完整句。"""
    from echobridge.ui.textflow import split_sentences

    r = RowAssembler()
    rows: dict[int, str] = {}
    for i, t in enumerate(SEGS_01, 1):
        row_id, full, _ = r.commit(i, t)
        rows[row_id] = full

    text = " ".join(rows[k] for k in sorted(rows))
    sents = [s.strip() for s in split_sentences(text)]

    assert sents[:7] == [
        "It's a privilege to cover this White House.",
        "It's a privilege to be the White House press secretary.",
        "Nobody has the right to go into the Oval Office and ask the President of the "
        "United States questions.",
        "That's an invitation that is given.",
        "There are hundreds of outlets on this campus, many of you in this room who don't "
        "have the privilege of being part of that pool every single day.",
        "And getting to ask the President questions.",
        "We reserve the right to decide who gets to go into the Oval Office.",
    ]
    # 最后半句（用户还在说）单独成块，但它不是终态
    assert sents[-1] == "You all have credentials to be here,"
    for s in sents:
        assert starts_new_sentence(s), f"这句不是从句首起的：{s}"
