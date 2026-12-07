"""每个识别引擎的字幕策略 —— 快照测试。

**这是"改一个引擎不影响另一个"的保险绳。**

三个引擎出字幕的方式本来就不同：火山和阿里在云端就断好句、带标点、句首大写；
百度只吐一串全小写裸文本。以前这些差异散在 `subtitle.py` 的文本判据里
（"全小写才并回一行"），加一个引擎就得把另外两个重新验一遍。

现在差异全收在 `capabilities.SubtitlePolicy`，这个文件负责钉死三件事：
1. 每个引擎拿到哪套参数（改动会在这里红）；
2. `cased=True` 和 `cased=False` 的行装配行为差异；
3. 默认值必须等于火山/阿里的现状——它们一个字都不许动。
"""

from __future__ import annotations

import pytest

from echobridge import capabilities as caps
from echobridge.subtitle import RowAssembler

#: 火山一段真实文本（`test video/eng-ch test.wav`，v4 引擎）
VOLC_STEPS = [
    "Let me just set the record straight.",
    "Let me just set the record straight. It is a privilege.",
    "Let me just set the record straight. It is a privilege to cover this White House.",
    "Let me just set the record straight. It is a privilege to cover this White House. "
    "It's a privilege to be the White House press secretary.",
]

#: 百度同一段（全小写、无标点、每 6 秒一刀）
BAIDU_STEPS = [
    "well let me just set the record straight it is a privilege to cover this white house",
    "press secretary nobody has the right to go into the oval office and ask the president",
    "questions that invitation that is given and there are hundreds of outlets on this campus",
]


def test_cloud_engines_use_their_own_policy_objects():
    """火山和阿里**必须各自一个对象**，只是现在数值恰好相同。

    原来两家共用一个 `CLOUD_SENTENCE` 实例：想给阿里调"一行几句"，
    改完火山的行为也跟着变，只能两个引擎一起重新验一遍。
    数值仍然要相等——那是它们眼下的现状，谁改了就会在这里红。
    """
    volc = caps.subtitle_policy("volc")
    ali = caps.subtitle_policy("aliyun")
    assert volc is caps.VOLC_SENTENCE
    assert ali is caps.ALIYUN_SENTENCE
    assert volc is not ali, "两家共用同一个策略对象，改一个就改到另一个"
    # 眼下两家数值一样，但对象各自独立：谁要调（例如阿里的"一行几句"），
    # 只改自己那份，另一个不受影响。
    assert volc == ali, "数值现在一样，但对象各自独立"

    # 未知引擎走兜底，不是任何一家的对象（兜底被改坏也伤不到它们）
    assert caps.subtitle_policy("没这个引擎") is caps.CLOUD_SENTENCE
    assert caps.CLOUD_SENTENCE is not volc

    # 默认值一个都不许动：火山/阿里是已经跑得好的那条线
    assert volc.cased is True
    assert volc.cloud_punct is True
    assert volc.min_silence_ms == 0      # 0 = 用全局，别偷偷改
    assert volc.max_segment_s == 0.0
    assert volc.max_chars == 800
    assert volc.max_s == 120.0
    assert volc.punct_end is True, "火山的标点仍然开着，只是句界优先认 definite"
    assert volc.cut_is_boundary is False
    assert volc.reveal_cps == 0.0


def test_baidu_policy_is_local_sentence():
    """百度走本地断句那套：无标点、全小写、切得勤。"""
    pol = caps.subtitle_policy("baidu")
    assert pol == caps.LOCAL_SENTENCE
    assert pol.cloud_punct is False
    assert pol.cased is False
    assert pol.min_silence_ms == 280
    # 中文不能跟着 280 走：词内没有可检测停顿，280 落在句子中间是常态。
    # 实测 500 才停在句末（四段四句、一个字不丢）。
    assert pol.min_silence_ms_cjk == 500
    assert pol.max_segment_s == 6.0
    assert pol.max_chars == 400
    assert pol.max_s == 30.0


def test_cjk_silence_wins_over_latin_value():
    """中文取 `min_silence_ms_cjk`，英文仍取 `min_silence_ms`。

    这条是"中英两套断句节奏"的保险绳：把中文也按 280 切，落句时最后
    一两个字还在云端路上，每段断在词中间（"我们讨论三。"/"事第一是…"）。
    """
    from echobridge.config import AppConfig
    from echobridge.engine import Engine

    cfg = AppConfig()
    cfg.asr.provider = "baidu"
    eng = Engine(cfg, lambda _ev: None)

    cfg.azure.language = "zh"
    eng._resolve_silence()
    assert cfg.vad.min_silence_ms == 500

    cfg.azure.language = "en"
    eng._resolve_silence()
    assert cfg.vad.min_silence_ms == 280, "英文的快语速节奏不许被中文值带跑"

    # 切回中文要能降回来，不能棘轮上去
    cfg.azure.language = "zh"
    eng._resolve_silence()
    assert cfg.vad.min_silence_ms == 500


def test_cjk_row_closes_on_chinese_period():
    """中文 `。` 就是句末，不看前面那个字。

    `_OPEN_CJK` 里有"的"，所以"这是需要得到邀请的。"会被 `open_tail` 判成
    没说完、和下一句并成一行。界面按句切块没错，但译文是整行翻的：
    中文三句一行、英文译文两句，按句对齐失败后整排错位。
    """
    r = RowAssembler(cased=False, cjk=True)
    rid, full, closed = r.commit(1, "这是需要得到邀请的。")
    assert rid == 1
    assert closed is True, "中文句号必须收口，不能因为尾字是'的'就继续接"

    rid2, _, closed2 = r.commit(2, "第二是隐患排查治理的进度。")
    assert rid2 == 2, "上一句已收口，新一句要另起一行"
    assert closed2 is True

    # 英文那套假句末判据不能被这段逻辑带偏
    r2 = RowAssembler(cased=False, cjk=False)
    _, _, soft = r2.commit(1, "that's an.")
    assert soft is False, "英文停在冠词上仍是假句末（火山/阿里的行为不变）"


def test_qwen_policy_is_server_sentence():
    """Qwen 由服务端 `server_vad` 断句，本地必须几乎不切段。

    本地切段的后果是致命的：服务端 item 全归在最早的段里，
    本地一切段，`_display(新段)` 就是空——界面上"出两个字之后没有字幕了"。
    """
    pol = caps.subtitle_policy("qwen_translate")
    assert pol == caps.SERVER_SENTENCE
    assert pol.min_silence_ms == 1200, "本地静音阈值必须远大于语种默认值"
    assert pol.max_segment_s == 30.0
    # 和火山/阿里那套必须是**不同对象**：共用一个实例，改 Qwen 就改了另外两个
    assert pol is not caps.CLOUD_SENTENCE


def test_policies_are_independent_objects():
    """三套策略互不共享状态：改一个不许动到另一个。"""
    assert caps.CLOUD_SENTENCE != caps.LOCAL_SENTENCE
    assert caps.CLOUD_SENTENCE != caps.SERVER_SENTENCE
    assert caps.LOCAL_SENTENCE != caps.SERVER_SENTENCE


def test_unknown_provider_falls_back_to_cloud():
    assert caps.subtitle_policy("没这个引擎") == caps.CLOUD_SENTENCE


def test_cased_default_matches_volc_behaviour():
    """`cased=True` 是火山/阿里的现状：小写开头的段并回上一行。

    这条断言等于把"改百度之前的行为"钉住——百度改动碰到默认值，这里就红。
    """
    r = RowAssembler()
    assert r.cased is True
    r.commit(1, "It's a privilege to be the White House press.")
    rid, full, _ = r.commit(2, "secretary. Nobody has the right.")
    assert rid == 1, "小写开头该并回同一行"
    assert full == "It's a privilege to be the White House press secretary. Nobody has the right."


def test_cased_off_keeps_rows_apart_for_unpunctuated_text():
    """`cased=False` 是百度：全小写文本**不能**用大小写判句。

    同样是"小写开头"，火山要并回、百度必须分行——否则百度三十秒的话会并成一行。
    这一条同时锁住了两个引擎的差异点。
    """
    r = RowAssembler(cased=False)
    assert r.cased is False

    rid1, first, _ = r.commit(1, "well let me just set the record straight.")
    assert rid1 == 1
    assert first.endswith(".")

    # 下一段也是小写开头，但它是新的一句（段末句号已经补上了）
    rid2, second, _ = r.commit(2, "press secretary nobody has the right.")
    assert rid2 == 2, "全小写引擎里，小写开头不代表句子被切断"
    assert second == "press secretary nobody has the right."


def test_rows_only_grow_within_a_row():
    """两种策略下，同一行的文本都只能变长（缩回去就是屏幕上在抖）。"""
    for cased in (True, False):
        r = RowAssembler(cased=cased)
        seen: list[str] = []
        for i, t in enumerate(VOLC_STEPS if cased else BAIDU_STEPS, 1):
            _, full, _ = r.commit(i, t)
            seen.append(full)
        lengths = [len(s) for s in seen]
        assert lengths == sorted(lengths), f"cased={cased} 时行文本缩回去了：{lengths}"


@pytest.mark.parametrize("provider", ["volc", "aliyun", "baidu"])
def test_policy_fields_are_sane(provider: str):
    """所有策略都得是能跑的值，别写出负数或 0 秒切段。"""
    pol = caps.subtitle_policy(provider)
    assert pol.max_chars >= 80
    assert pol.max_s >= 10.0
    assert pol.min_silence_ms >= 0
    assert pol.max_segment_s >= 0.0


def test_qwen_display_falls_back_to_latest_item():
    """本地段号跑在服务端前面时，`_display` 必须退到最近有内容的段。

    这是"出两个字之后没有字幕"的直接修复：本地切到 seg 3，服务端 item 还在
    seg 1，`_join_seg(3)` 是空的，`accept()` 跟着返回空字符串，界面就冻住了。
    """
    from echobridge.asr.qwen_livetranslate import QwenTranslateAsr, _Item
    from echobridge.config import DashScopeConfig

    # 同上：构造只校验参数，不建连；用假 Key 免得单测依赖本机账号
    asr = QwenTranslateAsr(DashScopeConfig(api_key="sk-test"))      # 构造不建连，warmup 才建
    it = _Item("item_1", 1, 340.0)
    it.src = "Well, let me just set the record straight."
    asr._items["item_1"] = it
    asr._cur_seg = 3

    assert asr._display(3) == "Well, let me just set the record straight."
    assert asr._display(1) == "Well, let me just set the record straight."
    with asr._lock:
        assert asr._effective_seg(3) == 1


def test_qwen_take_final_claims_the_segment_that_holds_text():
    """落句认领的必须是**有内容的那个段**，否则迟到改写全被丢掉。

    `_emit_late` 里判断 `it.seg in _claimed`；认领了 seg 3 而内容在 seg 1，
    服务端后面每来一条更完整的文本都会被判定"这一句没上过屏"而丢弃——
    表现就是落句只有第一条，之后再也不刷新。
    """
    from echobridge.asr.qwen_livetranslate import QwenTranslateAsr, _Item
    from echobridge.config import DashScopeConfig

    asr = QwenTranslateAsr(DashScopeConfig(api_key="sk-test"))
    it = _Item("item_1", 1, 340.0)
    it.src = "Well, let me just set the record straight."
    it.dst = "好吧，让我把事实澄清一下。"
    asr._items["item_1"] = it

    got = asr.take_final(3)                        # 引擎要的是 seg 3
    assert got is not None
    assert got[0].startswith("Well")
    assert 1 in asr._claimed, "有内容的段必须被认领"
    assert 3 in asr._claimed, "传进来的段也要记，迟到改写按哪条都通"


# ---------------------------------------------------------------- 译文对齐
def test_chinese_full_stop_always_splits():
    """中文 `…的。` 就是完整句，必须切。

    以前 `_sentences` 对中文也套英文的"尾词黑名单"（`_OPEN_CJK` 里有"的"），
    `那是需要得到邀请的。` 被判成没说完、和下一句并成一句。
    译文因此少一句，`align_blocks` 按句对齐时后面整排错一格：
    第 5 块吃掉两句译文、第 8 块空白。这是 Qwen/阿里都会踩的坑。
    """
    from echobridge.ui.textflow import split_sentences

    got = split_sentences("那是需要得到邀请的。在这个园区里，有数百个媒体机构。")
    assert got == ["那是需要得到邀请的。", "在这个园区里，有数百个媒体机构。"]

    got = split_sentences("这是一个问题。我们需要回答它。")
    assert len(got) == 2


def test_english_fake_period_still_held():
    """英文假句末仍然不切：`…don't have the.` 是半句。

    这条不能因为上面那条放宽——英文块停在 `the` 上、下一块从 `an` 开头，
    是之前修了很久的毛病。
    """
    from echobridge.ui.textflow import split_sentences

    got = split_sentences("many of you in this room who don't have the. And there are more.")
    assert got[0].endswith("the. And there are more."), f"英文半句被切开了：{got}"


def test_azure_translate_uses_sdk_turns_and_speech_keeps_local_boundaries():
    pol = caps.subtitle_policy("azure_speech")
    assert pol is caps.AZURE_SENTENCE
    assert not pol.cloud_punct and not pol.cased
    assert pol.min_silence_ms == 300 and pol.max_segment_s == 4.5
    integrated = caps.subtitle_policy("azure_translate")
    assert integrated is caps.AZURE_TRANSLATE_SENTENCE
    assert integrated.cloud_punct and not integrated.phrase_mode and not integrated.punct_end


def test_azure_does_not_touch_the_other_three():
    """改 Azure 不许动到火山/阿里/百度/Qwen。"""
    assert caps.subtitle_policy("volc") is caps.VOLC_SENTENCE
    assert caps.subtitle_policy("aliyun") is caps.ALIYUN_SENTENCE
    assert caps.subtitle_policy("baidu") is caps.LOCAL_SENTENCE
    assert caps.subtitle_policy("qwen_translate") is caps.SERVER_SENTENCE
    assert caps.AZURE_SENTENCE != caps.LOCAL_SENTENCE
    assert caps.AZURE_SENTENCE != caps.VOLC_SENTENCE


def test_overlong_closed_sentence_gets_split():
    """超长的"完整句"必须按行拆。

    正常一句 2–4 行；Azure/百度会把"到最后才补一个句号"的整段
    （实测 510 字符、20 行）报成一句。以前"完整句是原子单位"这条会把它
    整块留在屏幕上，撑满一整屏。
    """
    from echobridge.ui.textflow import _split_sentence_blocks

    long = " ".join(["word"] * 300) + "."
    measure = lambda s: len(s) * 10
    blocks = _split_sentence_blocks(long, measure, 600, 1, 2)
    assert len(blocks) > 1, "超长句没有拆开"
    for text, _n in blocks:
        assert text.count("\n") <= 2, "拆出来的块超过行数上限"


# ---------------------------------------------------------------- Azure 译文
def _azure_translate(source="en", target="zh"):
    from echobridge.asr.azure_translate import AzureTranslateAsr
    from echobridge.config import AzureConfig

    # 不读本机 config.json：单测不该依赖"这台机器上恰好填了密钥"，
    # 换台机器或清空账号就会红一片。这里只验句界与译文归属，构造用假凭证。
    az = AzureConfig(
        endpoint="https://eastasia.api.cognitive.microsoft.com",
        api_key="test-key", region="eastasia", language=source,
    )
    return AzureTranslateAsr(az, source=source, target=target, on_error=lambda m: None)


def test_azure_partial_translation_is_not_consumed():
    """`take_partial_translation` 必须**只读不清**。

    以前取走就清空。但引擎是每帧都来取草稿的，取走之后 `_partial_mt` 就空了；
    等 `recognized`（定稿）想用它补译文时已经取不到——
    实测 32 秒：草稿 53 条、定稿译文 **0 条**，主面板译文整段空白。

    草稿是覆盖语义，engine 侧有 `mt != seg.last_draft_mt` 去重，不清不会重复发。
    """
    asr = _azure_translate()
    asr._partial_mt = "让我澄清一下"
    assert asr.take_partial_translation() == "让我澄清一下"
    assert asr.take_partial_translation() == "让我澄清一下", "取走就清空 → 定稿译文永远空白"


def test_azure_pick_translation_tolerates_key_mismatch():
    """`translations` 的键不一定是我们要的那个 locale，取第一个非空值兜底。

    `add_target_language("zh-Hans")` 之后，Azure 回的键可能是 `zh-CN`、
    也可能多给一条源语言。只按固定 key `.get()` 就会整句译文空白。
    官方示例也是遍历 `translations.items()`，不是按 key 取。
    """
    asr = _azure_translate(target="zh")
    assert asr._pick_translation({"zh-Hans": "你好"}) == "你好"     # 键对得上
    assert asr._pick_translation({"zh-CN": "你好"}) == "你好"       # 键对不上，取第一个
    assert asr._pick_translation({"en": ""}) == ""                  # 空值不误取
    assert asr._pick_translation({"en-US": "source text"}) == ""
    assert asr._pick_translation(None) == ""
    assert asr._pick_translation({}) == ""


# ---------------------------------------------------------------- Google
def test_google_policy_disables_punct_end():
    """Google 的 `is_final` 是音频片段级，不是句子级，不能按它的句号落句。

    chirp_3 每片 final 都被 `enable_automatic_punctuation` 补一个句号
    （`But let me just set.` / `set the record.` / `set the record straight.`），
    照它落句 = 32.5 秒切出 63 段、11 行碎字幕。

    6 秒后中英文都可等待自然停顿，在有限时间内结束本地音频段。
    """
    pol = caps.subtitle_policy("google")
    assert pol == caps.GOOGLE_CHUNK
    assert pol.punct_end is False
    assert pol.min_silence_ms == 800
    assert pol.min_silence_ms_cjk == 620
    assert pol.pause_window_s == 14.0
    assert pol.pause_window_s_cjk == 4.0
    assert pol.max_segment_s == 6.0
    assert pol.cut_is_boundary is True
    assert pol.cut_grace_ms == 250
    assert pol.tail_grace_ms >= 900


def test_google_cjk_pause_window_is_isolated_to_google():
    """中文停顿窗口收窄只挂在 GOOGLE_CHUNK 上，其余引擎全部保持 0。"""
    assert caps.subtitle_policy("google").pause_window_s_cjk == 4.0
    for key in (
        "volc", "aliyun", "baidu", "azure_speech", "azure_translate",
        "azure_mai_sdk", "qwen_cloud_asr", "qwen_translate", "rumble2_flash", "qwen3_asr",
    ):
        pol = caps.subtitle_policy(key)
        assert pol.pause_window_s == 0.0, key
        assert pol.pause_window_s_cjk == 0.0, key


def test_google_cjk_segments_on_short_breath_pause_and_hard_caps_at_12s():
    """Google 中文快语速按 180ms 气口及时分段，不被句末「的」拦住，无停顿最多 12 秒硬切；英文仍保持原节奏。"""
    import numpy as np
    from types import SimpleNamespace
    from echobridge.audio.vad import VadResult
    from echobridge.config import AppConfig
    from echobridge.engine import Engine, Frame, _Segment

    def make_eng(lang: str):
        cfg = AppConfig()
        cfg.asr.provider = "google"
        cfg.google.language = lang
        cfg.mt.source_lang = lang
        cfg.mt.target_lang = "en" if lang == "zh" else "zh"
        eng = Engine(cfg, lambda _ev: None)
        eng._pol = caps.GOOGLE_CHUNK
        eng.max_segment_s = caps.GOOGLE_CHUNK.max_segment_s
        eng._rows = RowAssembler(cjk=(lang == "zh"))
        eng._asr = SimpleNamespace(accept=lambda _b: "", independent_segments=True)
        eng._vad = SimpleNamespace(
            in_speech=True,
            process=lambda _pcm, _t: VadResult(speech=True, db=-45.0),
            reset=lambda: None,
        )
        return eng

    # 1) 中文 8.5s、末尾是「的」、出现 180ms 气口 → 立即切段（不再拖到 24 秒）
    eng_zh = make_eng("zh")
    eng_zh._seg = _Segment(id=1, t_onset=0.0, t_last_audio=8.48, text="你们的世界编辑的结果都是你挑选的")
    eng_zh._seg.peak_db = -20.0
    eng_zh._seg.pause_peak_db = -20.0
    eng_zh._seg.soft_pause_ms = 160
    finalized = []
    eng_zh._finalize = lambda end_t, keep_vad=False, cut=False: finalized.append((end_t, keep_vad, cut))
    eng_zh._process(Frame(1, 8.5, np.zeros(320, dtype=np.float32)), 8.5, 0.0)
    assert len(finalized) == 1 and finalized[0][2] is True

    # 2) 中文全程无停顿 → 12.0s 硬切（6 + 4 + 2），而不是 24.0s
    eng_zh2 = make_eng("zh")
    eng_zh2._vad.process = lambda _pcm, _t: VadResult(speech=True, db=-20.0)
    eng_zh2._seg = _Segment(id=1, t_onset=0.0, t_last_audio=12.0, text="一长段完全不停顿的中文连续发言")
    eng_zh2._ready_to_cut = lambda _now: True
    rolled = []
    eng_zh2._roll = lambda now, cut=False: rolled.append((now, cut))
    eng_zh2._process(Frame(1, 12.0, np.zeros(320, dtype=np.float32)), 12.0, 0.0)
    assert len(rolled) == 1 and rolled[0][1] is True

    # 3) 英文 8.5s、出现 260ms 气口 → 不切（英文保持 600ms 门槛不变）
    eng_en = make_eng("en")
    eng_en._seg = _Segment(id=1, t_onset=0.0, t_last_audio=8.48, text="We finished the inspection")
    eng_en._seg.peak_db = -20.0
    eng_en._seg.pause_peak_db = -20.0
    eng_en._seg.soft_pause_ms = 240
    en_fin = []
    eng_en._finalize = lambda end_t, keep_vad=False, cut=False: en_fin.append(end_t)
    eng_en._process(Frame(1, 8.5, np.zeros(320, dtype=np.float32)), 8.5, 0.0)
    assert en_fin == []


def test_punct_end_is_off_only_where_the_period_is_not_a_sentence_end():
    """`punct_end` 关掉的两个引擎，各自的理由不一样，别混。

    * Google：`is_final` 是音频片段级，每片都被补一个句号；
    * 火山：`enable_punc` 连**增量结果**都补句号（"It is a privilege." 后面还有话），
      句界改用它的 `definite` 分句（`take_sentence_flag`）。
    其余引擎的 final 就是"一句说完了"，必须保留标点收口。
    """
    for key in ("volc", "aliyun", "baidu", "qwen_translate", "azure_speech"):
        assert caps.subtitle_policy(key).punct_end is True, key
    assert caps.subtitle_policy("google").punct_end is False, "片段级 final，每片都补句号"
    assert caps.CLOUD_SENTENCE.punct_end is True


# ---------------------------------------------------------------- 2026-11-02：硬切、收尾、逐字
#
# 下面三条是「技术性隔离」的**契约测试**：每个开关只对用得着它的引擎开，
# 改动某个引擎时，另外几个必须原样不动。谁把开关复制到别人身上，这里立刻红。
def test_cut_is_boundary_only_for_engines_without_cloud_punctuation():
    """本地硬切算句界：只给百度 / Azure / Google。

    它们没有云端标点，6 秒这一刀就是唯一的句界；不封行就会一路并到 400 字
    （Azure 实测四刀并成一块）。火山/阿里/Qwen 有云端断句，这一刀只是
    "太长了先交一版"，绝不能封行——否则一句话会被劈成两行。
    """
    for key in ("baidu", "azure_speech", "google"):
        assert caps.subtitle_policy(key).cut_is_boundary is True, key
    for key in ("volc", "aliyun", "qwen_translate", "azure_translate"):
        assert caps.subtitle_policy(key).cut_is_boundary is False, key


def test_cut_grace_is_bounded():
    """硬切宽限必须是小值：它是"等识别器追上"，不是"多攒一点再切"。"""
    for key in ("baidu", "azure_speech", "google"):
        pol = caps.subtitle_policy(key)
        assert 0 < pol.cut_grace_ms <= 500, key
    assert caps.subtitle_policy("volc").cut_grace_ms == 0


def test_reveal_only_for_whole_sentence_engines():
    """逐字上屏只给「整句下发」的 Qwen，其它引擎一个字都不许改。"""
    assert caps.subtitle_policy("qwen_translate").reveal_cps > 0
    for key in ("volc", "aliyun", "baidu", "azure_speech", "azure_translate", "google"):
        assert caps.subtitle_policy(key).reveal_cps == 0.0, key


def test_tail_grace_covers_every_streaming_engine():
    """停止收尾要补静音，所有流式引擎都要有；未知引擎不给（保守）。"""
    for key in ("volc", "aliyun", "baidu", "azure_speech", "azure_translate", "google", "qwen_translate"):
        assert caps.subtitle_policy(key).tail_grace_ms >= 800, key
    assert caps.SubtitlePolicy().tail_grace_ms == 0


def test_hard_cut_closes_the_row_even_on_an_open_tail():
    """硬切必须当场封行，哪怕结尾是个不能收句的词（`the`）。

    这就是 Azure 那个"多句话合到一起"的根因：6 秒切一刀，切点落在 `the` 上，
    `sentence_state` 判 SOFT 不收口 → 下一段接着往这一行长 → 四刀并成一块。
    """
    r = RowAssembler(cased=False)
    rid1, full1, closed1 = r.commit(1, "we need to talk about the", cut=True)
    assert closed1 is True, "硬切没封行"
    assert full1.endswith("the")

    rid2, full2, _ = r.commit(2, "budget for next year.")
    assert rid2 != rid1, "硬切之后必须另起一行"
    assert full2 == "budget for next year.", full2


def test_soft_vad_end_still_merges_when_not_cut():
    """没到时长、只是停顿（VAD 结束）时不许封行——那还是同一句话。"""
    r = RowAssembler(cased=False)
    r.commit(1, "we need to talk about the")
    rid, full, _ = r.commit(2, "budget for next year.")
    assert rid == 1
    assert full == "we need to talk about the budget for next year."


def test_reveal_releases_a_whole_sentence_progressively():
    """Qwen 整句到齐时按字数缓释：第一次只放一个字，之后逐步追平。"""
    from echobridge.config import AppConfig
    from echobridge.engine import Engine, _Segment

    eng = Engine(AppConfig(), lambda ev: None)
    eng._pol = caps.SERVER_SENTENCE
    seg = _Segment(id=1, t_onset=0.0, t_last_audio=0.0)
    text = "这是一整句服务端一次给全的原文，屏幕上应该一个字一个字长出来。"

    first = eng._reveal(seg, text, 1.00)
    second = eng._reveal(seg, text, 1.12)
    assert 0 < len(first) < len(text), first
    assert len(second) > len(first)
    out = second
    for i in range(80):
        out = eng._reveal(seg, text, 1.30 + i * 0.05)
    assert out == text, "缓释必须能追平，不能永远落后"


def test_reveal_is_a_noop_for_word_by_word_engines():
    """`reveal_cps=0` 的引擎原样返回，不受缓释影响。"""
    from echobridge.config import AppConfig
    from echobridge.engine import Engine, _Segment

    eng = Engine(AppConfig(), lambda ev: None)
    eng._pol = caps.LOCAL_SENTENCE
    seg = _Segment(id=1, t_onset=0.0, t_last_audio=0.0)
    text = "well let me just set the record straight"
    assert eng._reveal(seg, text, 1.0) == text


def test_cut_grace_waits_for_the_last_word_then_cuts():
    """硬切宽限：到点了先别切，等识别器把最后一个词追上来。

    中间结果比音频晚 150–400ms，卡在 6 秒上立刻切，最后那个词还在云端路上，
    下一段拿到它就只能挂到下一块开头——"每一块都少最后一个词"。
    """
    from echobridge.config import AppConfig
    from echobridge.engine import Engine, _Segment

    eng = Engine(AppConfig(), lambda ev: None)
    eng._pol = caps.LOCAL_SENTENCE
    eng._seg = _Segment(id=1, t_onset=0.0, t_last_audio=0.0, text="alpha")

    assert eng._ready_to_cut(6.00) is False, "第一次到点只记水位，不许切"
    eng._seg.text = "alpha bravo"          # 识别器追上来了（最后一个词入账）
    assert eng._ready_to_cut(6.05) is True, "文本变长就该立刻切"


def test_cut_grace_gives_up_after_the_deadline():
    """云端卡住时不能永远不切：宽限到期照切不误。"""
    from echobridge.config import AppConfig
    from echobridge.engine import Engine, _Segment

    eng = Engine(AppConfig(), lambda ev: None)
    eng._pol = caps.LOCAL_SENTENCE
    eng._seg = _Segment(id=1, t_onset=0.0, t_last_audio=0.0, text="alpha")
    assert eng._ready_to_cut(6.00) is False
    assert eng._ready_to_cut(6.39) is False
    assert eng._ready_to_cut(6.41) is True, "宽限 400ms 到期必须放行"


def test_no_grace_means_cut_immediately():
    """`cut_grace_ms=0` 的引擎（火山/阿里/Qwen）行为一点不变。"""
    from echobridge.config import AppConfig
    from echobridge.engine import Engine, _Segment

    eng = Engine(AppConfig(), lambda ev: None)
    eng._pol = caps.CLOUD_SENTENCE
    eng._seg = _Segment(id=1, t_onset=0.0, t_last_audio=0.0, text="alpha")
    assert eng._ready_to_cut(6.0) is True


def test_late_final_does_not_undo_a_hard_cut():
    """硬切之后来一条更长的定稿，也不许把这一行退回"可续写"。

    硬切时 `take_final` 可能只拿到占位文本，真 final 一两秒后才通过 sink 改写；
    那次改写会再走一遍 `commit`，`_close_state` 一看结尾不是句号就判"没收口"——
    一退回去，下一段就会并进这一行，六秒一刀白切。
    """
    r = RowAssembler(cased=False)
    r.commit(1, "we need to talk about the", cut=True)
    r.commit(1, "we need to talk about the plan")     # 迟到定稿
    rid, full, _ = r.commit(2, "for next year.")
    assert rid == 2, "硬切被迟到定稿撤销了"
    assert full == "for next year."

def test_awaiting_google_stream_survives_until_the_actual_request_finishes():
    from types import SimpleNamespace
    from echobridge.config import AppConfig
    from echobridge.engine import Engine

    eng = Engine(AppConfig(), lambda ev: None)
    active = {4}
    eng._asr = SimpleNamespace(pending_final_ids=active.copy)
    eng._awaiting[4] = (SimpleNamespace(id=4), 1.0, 1.0)
    eng._sweep_awaiting(13.0)
    assert 4 in eng._awaiting and 4 not in eng._settled_awaiting
    active.clear()
    eng._sweep_awaiting(13.1)
    assert 4 not in eng._awaiting


# ---------------------------------------------------------------- 2026-11-27：本地整段识别
def test_rumble_local_engine_caps_the_segment():
    """本地 Rumble 是**整段**解码：段长直接等于出字延迟，必须比全局兜底收得更紧。

    12 秒在成片素材上就是主路径——那条医学视频的句间停顿只有约 −55 dB，压在
    VAD 的 `floor_db` 上，最长连续静音 380ms，一个句尾都判不出来，25/26 段全靠
    12 秒硬切。2026-11-28 在 i3-12100 上与本地 HY-MT3 同跑复测（各 75 秒素材）：
    英文 7.5 秒档落句 948ms、6.0 秒档 787ms；中文 12 秒档 1650ms、6.0 秒档 1043ms。

    **中文现在跟着一起收**（曾经的结论是"不许收"，那时还没有 `cut_at_pause`）：
    到点先等一个 200ms 短停顿再切，实测 6 秒档的断点落在"就是说。"、"不是。"
    这种短语边界上，没有劈开词。所以两档都是 6.0。
    """
    pol = caps.subtitle_policy("rumble2_flash")
    assert pol is caps.RUMBLE_SENTENCE
    assert pol.max_segment_s == 6.0
    assert pol.max_segment_s_cjk == 6.0
    # 中英这一刀都必须"等软停顿"再切：中文落在词中间会出"全。/覆盖的"，
    # 英文落在词中间会让下一段从 "onary artery" 起头、模型接成 "Cardio-artery"。
    assert pol.cut_at_pause is True
    assert pol.cut_at_pause_latin is True
    # 模型自带标点与句首大写：和云端断句那条线一致，别顺手改成 LOCAL_SENTENCE
    assert pol.cloud_punct is True
    assert pol.cased is True
    assert pol.punct_end is True
    # 7.5 秒这一刀常落在半句上，后面还有话：硬切不算句界（封行就把一句劈成两块）
    assert pol.cut_is_boundary is False
    # 另一台本地引擎有自己的一份（同一套数值，但对象独立，便于按模型单独调）
    other = caps.subtitle_policy("qwen3_asr")
    assert other is caps.QWEN_ASR_SENTENCE
    assert other is not pol
    assert (other.max_segment_s, other.max_segment_s_cjk) == (7.5, float("inf"))


class _DummyAsr:
    """替掉真识别器：只验段上限怎么算，不加载模型、不建连接。"""

    independent_segments = True

    def warmup(self) -> None:
        pass

    def bind_final_sink(self, cb) -> None:
        self.sink = cb

    def pending_final_ids(self):
        return set()


@pytest.mark.parametrize("lang,expect", [("en", 6.0), ("zh", 6.0), ("ja", 6.0)])
def test_rumble_cap_applies_to_every_language(monkeypatch, lang, expect):
    """同一个引擎、同一份配置，语种不同也统一收 6 秒（中文靠 `cut_at_pause` 保词界）。"""
    import echobridge.engine as eng_mod
    from echobridge.config import AppConfig
    from echobridge.engine import Engine

    monkeypatch.setattr(eng_mod, "build_asr", lambda *a, **k: _DummyAsr())
    cfg = AppConfig()
    cfg.asr.provider = "rumble2_flash"
    cfg.mode = "asr"
    cfg.mt.source_lang = lang
    cfg.mt.target_lang = "zh" if lang == "en" else "en"
    assert cfg.vad.max_segment_s == 12.0
    assert cfg.vad.max_segment_s != expect  # 全局兜底仍是 12 秒，收的是策略那一层
    eng = Engine(cfg, lambda _ev: None)
    eng.prepare()
    assert eng.max_segment_s == expect


