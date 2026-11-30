"""字幕流按行分块的测试（纯排版，不涉及识别/翻译）。

这块逻辑的意义：一段话在模型那边是一条（翻译也只翻一次），
但界面上按「每块最多 N 行」摊开，回看时不用在一屏里数句子。
所以这里最要紧的两条契约是：
  1. 任何一块的行数都不超过设定值；
  2. 拆完再拼回去，一个字都不能少、也不能重复。
"""

from __future__ import annotations

from echobridge.ui.textflow import AzureSentenceEvidence, azure_sentence_pairs, split_blocks, wrap_lines


def test_azure_keeps_unaligned_bilingual_sentences_together():
    source = "设备已检查。记录已经签字。"
    target = "The inspection is complete and the report has been signed."
    assert azure_sentence_pairs(source, source, target) == ([source], [source], [target])
    revised = "设备尚未检查。记录已经签字。"
    assert azure_sentence_pairs(revised, source, target) == (["设备尚未检查。", "记录已经签字。"], [], [])


def test_azure_matching_period_counts_can_have_different_sentence_boundaries():
    source = "我还可以再试一次。即便我没有考好。我相信还有机会。你从哪里找到希望？"
    target = "I can try again, even if I did poorly. I believe I still have a chance. Where did you find it? That hope?"
    evidence = AzureSentenceEvidence()
    evidence.note("我还可以再试一次", "I can try again")
    assert azure_sentence_pairs(source, source, target, evidence) == ([source], [source], [target])


def test_azure_splits_only_at_the_earlier_bilingual_prefix():
    source = "我还可以再试一次。即便我没有考好。我相信还有机会。你从哪里找到希望？"
    target = "I can try again, even if I did poorly. I believe I still have a chance. Where did you find that hope?"
    evidence = AzureSentenceEvidence()
    evidence.note("我还可以再试一次。即便我没有考好", "I can try again, even if I did poorly")
    evidence.note("我还可以再试一次。即便我没有考好。我相信还有", "I can try again, even if I did poorly")
    sources, _, targets = azure_sentence_pairs(source, source, target, evidence)
    assert sources == ["我还可以再试一次。即便我没有考好。", "我相信还有机会。你从哪里找到希望？"]
    assert [text.strip() for text in targets] == [
        "I can try again, even if I did poorly.",
        "I believe I still have a chance. Where did you find that hope?",
    ]


def test_azure_uses_a_documented_clause_break_during_the_draft():
    source = "设备检查已经结束；现在开始复核结果"
    target = "We finished checking the equipment now we will verify the results"
    evidence = AzureSentenceEvidence()
    evidence.note("设备检查已经结束", "We finished checking the equipment", speech_pause_ms=180)
    assert azure_sentence_pairs(source, source, target, evidence, allow_new_cuts=False) == (
        [source], [source], [target],
    )
    sources, _, targets = azure_sentence_pairs(source, source, target, evidence)
    assert sources == ["设备检查已经结束；", "现在开始复核结果"]
    assert [text.strip() for text in targets] == [
        "We finished checking the equipment", "now we will verify the results",
    ]
    # 定稿的文字仍然一致时，移除标点也不能把已经展示的两句并回一组。
    final = source.replace("；", "")
    sources, _, targets = azure_sentence_pairs(final, final, target, evidence, allow_new_cuts=False)
    assert sources == ["设备检查已经结束", "现在开始复核结果"]
    assert len(targets) == 2
    brief = AzureSentenceEvidence()
    brief.note("设备检查已经结束", "We finished checking the equipment", speech_pause_ms=180)
    assert azure_sentence_pairs(final, final, target, brief) == ([final], [final], [target])


def test_azure_does_not_infer_an_original_break_from_the_translation_alone():
    source = "对方刚才提的他骗的只是小骗而已我还是不认同"
    target = "What they just mentioned was just a small trick. I still disagree."
    evidence = AzureSentenceEvidence()
    evidence.note("对方刚才提的他骗的只是小", "What they just mentioned was just a small trick")
    assert azure_sentence_pairs(source, source, target, evidence) == ([source], [source], [target])


def test_azure_keeps_an_acoustic_break_when_the_target_prefix_is_rephrased():
    first = "这个片会慢慢变来越来越大"
    second = "到最后你不知道你自己在哪里"
    old_target = "It is already clear the film gradually grows bigger and bigger"
    next_target = "In the end you do not know where you are"
    evidence = AzureSentenceEvidence()
    evidence.note(first, old_target, speech_pause_ms=240)
    source = first + second
    assert azure_sentence_pairs(source, source, old_target + ". " + next_target, evidence)[0] == [first, second]

    new_target = "It is very clear the film gradually grows bigger and bigger, " + next_target.lower()
    sources, _, targets = azure_sentence_pairs(source, source, new_target, evidence, allow_new_cuts=False)
    assert sources == [first, second]
    assert "".join(targets) == new_target
    assert targets[0] == new_target[:new_target.index(",") + 1]

    ambiguous = new_target + ". The film gradually grows bigger and bigger. The end."
    assert azure_sentence_pairs(source, source, ambiguous, evidence) == ([source], [source], [ambiguous])


def test_azure_keeps_an_opening_boundary_when_the_english_prefix_ends_differently():
    first = "我们现在将要进行的呢是最后的结辩环节"
    second = "好的我们首先有请反方进行结辩"
    source = first + second
    prefix = "What we are about to do now is the final closing argument session"
    evidence = AzureSentenceEvidence()
    evidence.note(first, prefix, speech_pause_ms=200)
    assert azure_sentence_pairs(source, source, prefix + ". Alright, let's start with", evidence)[0] == [first, second]

    revised_prefix = prefix.replace("argument", "debate") + "."
    target = revised_prefix + " Alright, please start with us"
    sources, _, targets = azure_sentence_pairs(source, source, target, evidence)
    assert sources == [first, second]
    assert targets == [revised_prefix, " Alright, please start with us"]
    final = first + "。" + second + "。"
    final_target = revised_prefix + " Alright, first, let's invite the negative side to the closing argument."
    sources, _, targets = azure_sentence_pairs(final, final, final_target, evidence, allow_new_cuts=False)
    assert sources == [first + "。", second + "。"]
    assert targets[0] == revised_prefix
    assert "".join(targets) == final_target


def test_azure_keeps_a_short_rewritten_prefix_when_the_next_pair_is_stable():
    first, second = "还是会有差距", "会不会有匮乏匮乏不是没有谎言就可以消失的"
    source = first + second
    prefix = "There will still be gaps"
    following = "Will there be scarcity? Scarcity cannot disappear without lies"
    evidence = AzureSentenceEvidence()
    evidence.note(first, prefix, speech_pause_ms=260)
    assert azure_sentence_pairs(source, source, prefix + ", " + following, evidence)[0] == [first, second]

    final = first + "，" + second + "。"
    target = "Or will there be gaps? " + following + "."
    sources, _, targets = azure_sentence_pairs(final, final, target, evidence, allow_new_cuts=False)
    assert sources == [first + "，", second + "。"]
    assert targets == ["Or will there be gaps?", " " + following + "."]

    ambiguous = target + " " + following + " again?"
    assert azure_sentence_pairs(final, final, ambiguous, evidence, allow_new_cuts=False) == (
        [final], [final], [ambiguous],
    )


def test_azure_keeps_an_added_connector_with_its_confirmed_next_sentence():
    first = "我从来没有在任何一个环节撒过谎"
    second = "我突然打了人之后但是还逃跑的时候也是一样无所遁形"
    source = first + second
    before = "I have never lied at any stage"
    following = "After I suddenly hit someone, even when I ran away, I had nowhere to hide"
    evidence = AzureSentenceEvidence()
    evidence.note(first, before, speech_pause_ms=180)
    assert azure_sentence_pairs(source, source, before + ". " + following, evidence)[0] == [first, second]

    final = first + "，" + second + "。"
    revised = "I've never lied at any stage. Even " + following.lower() + "."
    sources, _, targets = azure_sentence_pairs(final, final, revised, evidence, allow_new_cuts=False)
    assert sources == [first + "，", second + "。"]
    assert targets == ["I've never lied at any stage.", " Even " + following.lower() + "."]


def test_azure_starts_an_english_answer_when_chinese_question_wording_changes():
    question = "What is the name of your anti obesity drug"
    answer = "OK so the name is Zepbound"
    source = question + " " + answer
    target = "你的抗肥胖药叫什么名字？好，名字叫 Zepbound"
    evidence = AzureSentenceEvidence()
    # 同一次停顿附近，早一版英文草稿没有听完整。后续“drug”仍属于问句。
    evidence.note("What is the name of your anti obesity", "你的抗肥胖产品叫什么名字", speech_pause_ms=540)
    assert azure_sentence_pairs(source, source, target, evidence) == ([source], [source], [target])
    evidence.note(question, "你的抗肥胖药物叫什么名字", speech_pause_ms=540)
    sources, _, targets = azure_sentence_pairs(source, source, target, evidence)
    assert [text.strip() for text in sources] == [question, answer]
    assert targets == ["你的抗肥胖药叫什么名字？", "好，名字叫 Zepbound"]

    final_target = "你的抗肥胖药物叫什么名字？好，名字是 Zepbound。"
    sources, _, targets = azure_sentence_pairs(source, source, final_target, evidence, allow_new_cuts=False)
    assert [text.strip() for text in sources] == [question, answer]
    assert "".join(targets) == final_target


def test_azure_keeps_a_relative_clause_with_the_original_english_sentence():
    prefix = "This changed the world to some extent"
    source = prefix + " which is important for the discussion"
    target = "这在某种程度上改变了世界，这对本次讨论很重要"
    evidence = AzureSentenceEvidence()
    evidence.note(prefix, "这在某种程度上改变了世界", speech_pause_ms=460)
    assert azure_sentence_pairs(source, source, target, evidence) == ([source], [source], [target])


def test_azure_punctuation_added_only_in_final_does_not_recut_the_visible_group():
    source = "The speakers introduced the drug. Now they can explain the name."
    target = "发言人介绍了这种药物。现在他们可以解释名称。"
    evidence = AzureSentenceEvidence()
    evidence.note("The speakers introduced the drug", "发言人介绍了这种药物")
    draft_source = source.replace(".", "")
    draft_target = target.replace("。", "")
    assert azure_sentence_pairs(draft_source, draft_source, draft_target, evidence)[0] == [draft_source]
    assert azure_sentence_pairs(source, source, target, evidence, allow_new_cuts=False) == (
        [source], [source], [target],
    )


def _pm(text: str) -> int:
    """等宽假字体：每个字符 10px。"""
    return len(text) * 10


def test_wrap_lines_breaks_cjk_by_width():
    text = "各位同事，今天上午我们讨论三件事。"
    lines = wrap_lines(text, _pm, 100)
    assert lines == [
        "各位同事，今天上午我",   # 10 字
        "们讨论三件事。",
    ]
    assert all(_pm(ln) <= 100 for ln in lines)
    assert "".join(lines) == text


def test_wrap_lines_keeps_latin_words_whole():
    lines = wrap_lines("Hello world foo", _pm, 60)
    assert lines == ["Hello", "world", "foo"]
    assert all(_pm(ln) <= 60 for ln in lines)


def test_wrap_lines_hard_splits_a_word_wider_than_a_line():
    lines = wrap_lines("abcdefghij", _pm, 40)
    assert lines == ["abcd", "efgh", "ij"]


def test_split_blocks_caps_each_block_at_max_lines():
    text = "各位同事，今天上午我们讨论三件事。" * 6     # 108 字
    blocks = split_blocks(text, _pm, 100, 2)            # 每行 10 字 → 每块 20 字
    assert all(b.count("\n") <= 1 for b in blocks)
    assert len(blocks) == 6                              # 5×20 + 8
    assert "".join(b.replace("\n", "") for b in blocks) == text


def test_split_blocks_one_line_setting():
    blocks = split_blocks("一二三四五六七八九十", _pm, 50, 1)
    assert blocks == ["一二三四五", "六七八九十"]


def test_split_blocks_respects_existing_newlines():
    blocks = split_blocks("第一行\n第二行\n第三行", _pm, 1000, 2)
    assert blocks == ["第一行\n第二行", "第三行"]


def test_split_blocks_empty_text():
    assert split_blocks("", _pm, 100, 2) == []
    assert split_blocks("   ", _pm, 100, 2) == [""]


def test_no_line_starts_with_punctuation():
    """行尾正好占满时，句号不能被挤到下一行独自占一行。"""
    from echobridge.ui.textflow import wrap_lines

    text = "一二三四五六七八九十。"
    lines = wrap_lines(text, _pm, 100)
    assert not any(ln[0] in "，。、；：！？" for ln in lines)
    assert "".join(lines) == text

    text = "一二三四五六七八九十，接下来是第二句。"
    lines = wrap_lines(text, _pm, 100)
    assert not any(ln[0] in "，。、；：！？" for ln in lines)
    assert "".join(lines).replace(" ", "") == text


# ------------------------------------------------------------------ 按句分块（主界面字幕流）
from echobridge.ui.textflow import align_blocks, split_by_sentences, split_sentences


def test_split_sentences_keeps_punctuation_and_abbreviations():
    text = "Marketing is about value. Mr. Smith said U.S. policy changed. 就这样。"
    sents = split_sentences(text)
    assert sents[0].strip() == "Marketing is about value."
    assert "Mr. Smith" in sents[1]              # 缩写不当句末
    assert "U.S. policy" in sents[1]
    assert sents[-1].strip() == "就这样。"


def test_blocks_group_three_english_sentences():
    text = (
        "Marketing is about value. This is a very complicated world. "
        "We are not going to get people to remember much about us. "
        "No company. And so we have to be clear."
    )
    blocks = split_by_sentences(text, _pm, 400, max_sentences=3, sentence_lines=6)
    assert len(blocks) == 2
    assert blocks[0].count(".") == 3
    assert "No company." in blocks[1]


def test_blocks_group_two_chinese_sentences():
    text = "第一句。第二句。第三句。第四句。第五句。"
    blocks = split_by_sentences(text, _pm, 400, max_sentences=2, sentence_lines=6)
    assert [b.count("。") for b in blocks] == [2, 2, 1]


def test_unterminated_tail_grows_in_its_own_block():
    """前两句封块后，没说完的第三句只能自己长——它不能被算进上一块。"""
    text = "第一句。第二句。第三"
    blocks = split_by_sentences(text, _pm, 400, max_sentences=2, sentence_lines=6)
    assert blocks[0] == "第一句。第二句。"
    assert blocks[1] == "第三"

    # 第三句说完了：它和后面的第四句一起进下一块，前一块不动
    grown = "第一句。第二句。第三句。第四句"
    assert split_by_sentences(grown, _pm, 400, 2, 6)[:2] == blocks[:1] + ["第三句。第四句"]


def test_long_single_sentence_is_capped_by_lines():
    """没有标点的一长句：仍按单句行数拆，不能变成一整屏的块。"""
    text = "各" * 100                            # 等宽字体下每行 40 字
    blocks = split_by_sentences(text, _pm, 400, max_sentences=2, sentence_lines=2)
    assert len(blocks) >= 2
    assert all(b.count("\n") <= 1 for b in blocks)


def test_mismatched_sentence_counts_distribute_translation():
    """句数对不上：译文按原文块长度分配，不能多出一个"只有译文"的块。

    旧行为是 `src + [""]`、整段译文塞最后一块；用户实测就是
    "译文没一句对一句、最后融合成一大段"。
    """
    src = "One. Two. Three. Four."
    dst = "一。二。三。四。五。六。七。八。"
    s, d = align_blocks(src, dst, _pm, _pm, 400, 2, max_sentences=2)
    assert len(s) == len(d) == 2
    assert s == ["One. Two.", "Three. Four."]
    assert all(piece.strip() for piece in d), "每块都要分到译文"
    assert "".join(d).replace("\n", "") == dst, "译文不能丢字"
    assert d[0].startswith("一。"), "第一块吃前半段"
    assert d[-1].rstrip().endswith("八。"), "最后一块吃后半段"


def test_wrapped_source_chunks_are_not_translation_sentences():
    src = "甲" * 40
    dst = "第一句。第二句。"
    s, d = align_blocks(src, dst, _pm, _pm, 200, 1, max_sentences=1)
    assert s == ["甲" * 20, "甲" * 20]
    assert [x.replace("\n", "") for x in d] == ["第一句。", "第二句。"]


def test_sealed_blocks_stay_stable_while_text_grows():
    """实时流：文本只会往后长，**已经封口的块**不能跟着变（最后一块可以长）。"""
    base = "第一句。第二句。第三句。"
    grown = base + "第四句还没说完"
    a1 = split_by_sentences(base, _pm, 400, 2, 6)
    a2 = split_by_sentences(grown, _pm, 400, 2, 6)
    assert a2[0] == a1[0]                       # 第一块已封口，不动
    assert a2[1].startswith("第三句。")          # 第二句块只是在长
