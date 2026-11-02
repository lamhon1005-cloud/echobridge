"""行装配的回归用例 —— 全部来自实机截图里出现过的错法。

核心场景：火山/阿里这类识别器在**同一个 utterance** 里反复给全文，
而它在停顿处插的句号，下一包会被吃掉（`... and getting.` → `... and getting to.`）。
按字面比前缀永远对不上，于是每切一段就多一行、每行都带前面全文。
"""

from __future__ import annotations

from echobridge.subtitle import RowAssembler, strip_head


def test_strip_head_tolerates_rewritten_period():
    """云端回写的句号不该让前缀剥离失效。"""
    head = "Part of that pool every single day and getting."
    text = "Part of that pool every single day and getting to."
    assert strip_head(head, text) == "to."


def test_strip_head_tolerates_cjk_punctuation():
    head = "今天我们先看第一季度的数据。"
    text = "今天我们先看第一季度的数据，比预期高。"
    assert strip_head(head, text) == "比预期高。"


def test_cumulative_text_after_period_stays_on_same_row():
    """一句英文被停顿切成七段，屏幕上必须还是一行。"""
    r = RowAssembler()
    pieces = [
        "Part of that pool every single day.",
        "Part of that pool every single day and getting.",
        "Part of that pool every single day and getting to.",
        "Part of that pool every single day and getting to ask the.",
        "Part of that pool every single day and getting to ask the president questions, we.",
        "Part of that pool every single day and getting to ask the president questions, we reserve.",
        "Part of that pool every single day and getting to ask the president questions, we reserve the right.",
    ]
    seen = []
    for i, t in enumerate(pieces, start=1):
        seen.append(r.commit(i, t))

    assert {row_id for row_id, _, _ in seen} == {1}
    assert seen[-1][1] == pieces[-1]


def test_hard_close_rolls_without_repeating_prefix():
    """超长一句必须换行，但新行只能有增量。

    `max_chars` 现在只是防内存的兜底（正常句子碰不到），这里压到下限 80
    来验证"真触顶"时的换行行为：新行只能有增量，不能把前半句重抄一遍。
    """
    r = RowAssembler(max_chars=80)
    text = ""
    rows = []
    for i in range(1, 25):
        text += " word%d" % i
        rows.append(r.commit(i, text))

    hit = next(i for i, (_, _, closed) in enumerate(rows) if closed)
    assert hit >= 8                      # 前面九段都不该收口
    assert rows[hit - 1][0] == 1          # 触顶前都在同一行
    assert rows[hit + 1][0] != 1          # 换行
    assert rows[hit + 1][1] == "word%d" % (hit + 2)   # 只留增量
    assert not rows[hit + 1][1].startswith("word1 ")
    # 后续仍在同一行继续长
    assert rows[-1][0] == rows[hit + 1][0]


def test_new_sentence_starts_new_row():
    """增量型识别器：每段就是一句，不能拼成一行。"""
    r = RowAssembler()
    assert r.commit(1, "今天我们先看。")[:2] == (1, "今天我们先看。")
    assert r.commit(2, "第一季度的数据。")[:2] == (2, "第一季度的数据。")
    assert r.commit(3, "比预期高。")[:2] == (3, "比预期高。")


def test_late_shorter_final_is_ignored():
    """迟到的旧 final（比这一行已有的还短）不许把行改回去。"""
    r = RowAssembler()
    r.commit(1, "This is a full sentence.")
    rid, full, _ = r.commit(2, "This is a full sentence and more.")
    # 上一段的迟到定稿带着旧文本回来
    rid2, full2, _ = r.commit(1, "This is a full sentence.")
    assert rid2 == rid
    assert full2 == "This is a full sentence and more."
