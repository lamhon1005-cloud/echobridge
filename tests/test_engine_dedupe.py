"""强制切段去重 + 翻译队列优先级。

这两个都是真机上才暴露的问题（2026-10-31 用户拿英文视频测试时报的）：

1. **重复字幕**：云端一个 utterance 往往比 `max_segment_s` 长。本地强制切段后，
   云端不会跟着断句，它之后给的 final 是**整段 utterance 的全文**——新段就从
   这句话的开头重来一遍。日志里 seg 18/21/23/24 全以
   "It is a privilege to cover this White House" 开头，就是这个原因。

2. **后面几句没译文**：`_mtq` 只有 12 格，草稿按 0.45 秒的节奏往里塞，
   翻译接口慢时（百度 0.5–2 秒/次）立刻塞满；原来的 `if not full` 让定稿
   直接丢弃——丢了就永远没有译文。
"""

from __future__ import annotations

import queue
import types

import pytest

from echobridge.config import AppConfig, InterimConfig
from echobridge.engine import Engine


def _engine(**interim) -> Engine:
    cfg = AppConfig()
    cfg.interim = InterimConfig(**interim) if interim else InterimConfig()
    cfg.interim.sane()
    # 本文件验的是草稿节流/去重本身，与「出厂默认用哪家翻译」无关。
    # 钉成非本地引擎：llamacpp 有「草稿给定稿让路」的分支，会改掉队列内容。
    cfg.mt.provider = "baidu"
    eng = Engine(cfg, lambda e: None)
    eng._provisional_on = True
    eng._mtq = queue.Queue(maxsize=12)
    # _enqueue_mt 见到 passthrough/None 会直接返回，这里给个假翻译器
    eng._mt = types.SimpleNamespace(name="baidu")
    # 本文件只验队列结构与去重，不跑真正的 start()/feeder 线程：
    # 入队后立刻手动转交一步，让定稿落到 `_mtq`（`_mtq` 满时停在 `_feeder_held`）。
    real_enqueue = eng._enqueue_mt

    def enqueue(*args, **kwargs):
        real_enqueue(*args, **kwargs)
        eng._feeder_step()

    eng._enqueue_mt = enqueue
    return eng


def _seg(**kw):
    base = dict(
        id=1, t_onset=0.0, t_last_audio=0.0, text="", last_emit_t=0.0,
        last_prov_t=0.0, last_prov_len=0, last_draft_mt="",
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


# ------------------------------------------------------------------ 切段去重
def test_strip_head_removes_whole_previous_text():
    assert Engine._strip_head("abc def", "abc def ghi") == "ghi"


def test_strip_head_removes_tail_overlap():
    """云端只保留了前一段的尾巴时，按最长重叠剥。"""
    assert Engine._strip_head("abc def ghi jkl", "ghi jkl mno") == "mno"


def test_strip_head_keeps_unrelated_text():
    """前后两段真没关系时一个字都不能动。"""
    assert Engine._strip_head("abc def", "xyz uvw") == "xyz uvw"


def test_strip_repeat_only_once_per_segment():
    """取过就失效：同段后续再来 final 不会再剥一遍。"""
    eng = _engine()
    eng._strip_from[7] = "前半句。"
    assert eng._strip_repeat(7, "前半句。后半句。") == "后半句。"
    assert eng._strip_repeat(7, "前半句。后半句。") == "前半句。后半句。"


def test_strip_repeat_ignored_without_forced_roll():
    """正常换句不剥——用户真的重复说同一句话时要照原样显示。"""
    eng = _engine()
    assert eng._strip_repeat(1, "对对对") == "对对对"


# ------------------------------------------------------------------ 队列优先级
def test_final_is_never_dropped_when_queue_is_full():
    eng = _engine()
    for i in range(12):
        eng._mtq.put_nowait((i + 1, f"草稿{i}", True, 0.0, 1))
    assert eng._mtq.full()

    eng._enqueue_mt(99, "这句的定稿")

    # B 版：定稿进 inbox（此处 `_mtq` 满，转交停在 held），已接纳的草稿一条不挤
    assert eng._mtq.qsize() == 12, "不该挤掉已入队的草稿"
    assert eng._feeder_held is not None and eng._feeder_held[0] == 99
    assert len(eng._mt_inbox) == 0


def test_final_is_not_dropped_when_queue_is_all_finals():
    """队列里全是定稿时，新定稿也进 inbox，不挤掉任何已接纳定稿。"""
    eng = _engine()
    for i in range(12):
        eng._mtq.put_nowait((i + 1, f"定稿{i}", False, 0.0))

    eng._enqueue_mt(99, "最新定稿")

    assert eng._mtq.qsize() == 12, "已接纳的定稿不能被挤掉"
    assert eng._feeder_held is not None and eng._feeder_held[0] == 99


def test_draft_overwrites_same_segment():
    """同段草稿是覆盖，不是追加——慢接口下否则会把队列塞满。"""
    eng = _engine()
    seg = _seg(id=3, text="第一句话已经说完了", t_onset=0.0)
    eng._maybe_provisional(seg, now=1.0)
    assert eng._mtq.qsize() == 1
    seg.text = "第一句话已经说完了后面还有"
    eng._maybe_provisional(seg, now=1.6)
    assert eng._mtq.qsize() == 1
    assert "后面" in eng._mtq.queue[0][1]


def test_drafts_of_different_rows_coexist():
    """不同**行**的草稿互不影响；同一行内后一段的草稿覆盖前一段。

    行是"一句"，段是 VAD 单位：一句里的第 2 段不该另起一条草稿，
    否则屏幕上会先冒出只翻了后半截的译文，把前半句盖掉。
    """
    eng = _engine()
    # 第一段带句号 → 落句后这一行收口。落句本身会把定稿入队（一段一译）
    seg1 = _seg(id=1, text="第一段内容已经够长。", t_onset=0.0)
    eng._maybe_provisional(seg1, now=1.0)
    eng._publish_final(seg1, seg1.text, 1.0, 1.0)

    # 新的一段：新的一行，草稿与前一条并存（草稿1 + 定稿1 + 草稿2）
    eng._maybe_provisional(_seg(id=2, text="第二段内容也已经够长", t_onset=0.0), now=1.0)
    assert eng._mtq.qsize() == 3

    # 同一行的第三段：草稿覆盖同一个行的那条，不再新增
    eng._maybe_provisional(_seg(id=3, text="第三段还在同一句里", t_onset=0.0), now=1.0)
    assert eng._mtq.qsize() == 3


# ------------------------------------------------------------------ 静音保活
def test_keepalive_sends_silence_when_idle():
    """没开口时也要给云端送静音，否则 Google 30 秒后直接 409 断流。

    日志实测 2026-10-31 23:18:33：
    `Aborted: 409 Stream timed out after receiving no more client requests`。
    断流到重建的几秒里 accept() 返回空，partial 全被吞掉——就是
    "说话期间一个字不出、停止后才全部冒出来"。
    """
    eng = _engine()
    calls = []
    eng._asr = types.SimpleNamespace(accept=lambda b: calls.append(len(b)) or "")
    eng._last_keepalive = 0.0

    eng._keepalive()
    assert len(calls) == 1, "第一次应该送一段静音"
    assert calls[0] == 8000, "0.5 秒 @16k"

    eng._keepalive()
    assert len(calls) == 1, "15 秒内不重复送，否则静音会把账单撑起来"


# ------------------------------------------------------------------ 标点切段
def test_ends_with_sentence():
    """快语速下 VAD 等不到静音，只能靠标点判断"这句说完了"。"""
    from echobridge.engine import ends_with_sentence

    assert ends_with_sentence("Hello world.")
    assert ends_with_sentence("你好。")
    assert ends_with_sentence('He said "yes."')   # 尾引号要能穿透
    assert ends_with_sentence("Really?!")
    assert not ends_with_sentence("Hello,")       # 逗号不算收口
    assert not ends_with_sentence("Hello world")
    assert not ends_with_sentence("")


def test_cut_at_sentence_keeps_only_first_sentence():
    """只交付到最后一个标点：云端常把后面几句也一起吐出来。"""
    from echobridge.engine import _cut_at_sentence

    assert _cut_at_sentence("A. B. C") == "A. B."
    assert _cut_at_sentence("没有标点的一段话") == "没有标点的一段话"


def test_punct_end_ignores_previous_segment_text():
    """新段的文本仍然带着上一段全文，不能一上来就判"收口"。"""
    eng = _engine()
    seg = _seg(id=2, text="Previous sentence. New words")
    eng._seg = seg
    eng._strip_from[2] = "Previous sentence."
    assert not eng._punct_end(), "新增部分没有标点，不该切"

    seg.text = "Previous sentence. New sentence."
    assert eng._punct_end(), "新增部分以句号结尾，该切"


def test_punct_end_requires_min_length():
    """一句话刚开口就切会把词劈成两半。"""
    eng = _engine()
    eng._seg = _seg(id=1, text="OK.")
    assert not eng._punct_end()


# ------------------------------------------------------------------ 版本与封口

def _collect():
    seen: list = []
    return seen, seen.append


def test_final_carries_monotonic_revision_and_skips_identical():
    eng = _engine()
    seen, sink = _collect()
    eng._on_event = sink
    seg = _seg(id=7)
    eng._publish_final(seg, "第一版", 1.0, 2.0)
    eng._publish_final(seg, "第一版", 1.0, 2.1)      # 同文 → 不发
    eng._publish_final(seg, "第一版，补一句", 1.0, 2.2)
    finals = [e for e in seen if e.kind == "final"]
    assert len(finals) == 2
    assert finals[0].meta["rev"] == 1
    assert finals[1].meta["rev"] == 2


def test_translation_from_older_revision_is_dropped():
    eng = _engine()
    seen, sink = _collect()
    eng._on_event = sink
    seg = _seg(id=8)
    eng._publish_final(seg, "第一版", 1.0, 2.0)
    eng._publish_final(seg, "第二版", 1.0, 2.1)
    assert eng._publish_translation(8, "译二", 2)
    assert not eng._publish_translation(8, "译一", 1)   # 旧版本，丢掉
    assert eng._book.find(8).translation == "译二"


def test_fragment_final_retranslates_extended_source():
    """云端把一句切成几片：后几片只是把原文续长，译文必须跟着重翻。"""
    eng = _engine()
    eng._translate = True
    seg = _seg(id=9)
    eng._publish_final(seg, "前半句", 1.0, 2.0)
    with eng._fin_lock:
        eng._awaiting[9] = (seg, 1.0, 2.0)
    eng._on_asr_final(9, "前半句，后半句", "")
    assert not eng._mtq.empty()
    item = eng._mtq.get_nowait()
    assert item[0] == 9 and item[1] == "前半句，后半句" and item[2] is False


def test_seal_is_idempotent_and_emits_once():
    eng = _engine()
    seen, sink = _collect()
    eng._on_event = sink
    seg = _seg(id=10)
    eng._publish_final(seg, "一句话。", 1.0, 2.0)
    eng._seal(10)
    eng._seal(10)
    seals = [e for e in seen if e.kind == "sealed"]
    assert len(seals) == 1
    assert seals[0].meta["rev"] == 1
    # 封口后迟到的草稿不得再改译文
    assert not eng._publish_translation(10, "草稿", 1, draft=True)


def test_segments_merge_into_one_row_until_sentence_end():
    """一行 = 一句：中间停顿切出来的段不另起一行，直到出现句末标点。

    这正是用户说的"疯狂分行、没有覆盖"要治的地方：行号是段落第一段的 id，
    后续段落都往同一行上追加，界面按同一个 key 原地改写。
    """
    eng = _engine()
    eng._translate = False
    seen, sink = _collect()
    eng._on_event = sink
    rows = []
    for i, t in [(1, "今天我们先看"), (2, "第一季度的数据"), (3, "比预期高。"), (4, "下一句")]:
        seg = _seg(id=i, text=t)
        rows.append(eng._publish_final(seg, t, 1.0, 1.0))

    finals = [e for e in seen if e.kind == "final"]
    assert [e.seg_id for e in finals] == [1, 1, 1, 4]
    assert finals[2].text == "今天我们先看第一季度的数据比预期高。"
    assert finals[2].meta["closed"] is True
    assert finals[3].meta["closed"] is False


def test_newer_final_replaces_pending_translation_of_same_row():
    """同一行被切成几段时，队列里只该留最新那条译文任务。

    以前每段都排一条定稿翻译，一句话自己把 12 格队列塞满，
    最新那句反而最后才轮到——译文可见延迟就是这么堆出来的。
    """
    eng = _engine()
    eng._mt = type("T", (), {"name": "baidu", "translate": lambda self, t, c: t})()
    eng._enqueue_mt(1, "Part of that pool")
    eng._enqueue_mt(1, "Part of that pool every single day.")
    assert eng._mtq.qsize() == 1
    item = eng._mtq.get_nowait()
    assert item[1] == "Part of that pool every single day."

    # 不同行 / 不是续写关系的，不能误删
    eng._enqueue_mt(1, "Part of that pool every single day.")
    eng._enqueue_mt(2, "另一句")
    assert eng._mtq.qsize() == 2


class _CumulativeAsr:
    """火山/阿里式：同一个 utterance 里每包都给**全文**，跨段不清。"""

    name = "cumulative"
    provides_translation = False

    def __init__(self):
        self.text = ""

    def set_segment(self, seg_id):
        pass

    def reset(self):
        pass

    def accept(self, block):
        return self.text

    def take_final(self, seg_id):
        return (self.text, "") if self.text else None

    def bind_final_sink(self, cb):
        pass


class _AlwaysSpeakingVad:
    """一直说话、从不判句尾：逼引擎只能靠标点切段。"""

    def __init__(self):
        self.in_speech = False
        self.n = 0

    def process(self, pcm, t):
        self.n += 1
        r = type("R", (), {})()
        r.db, r.started, r.ended = -20.0, self.n == 1, False
        r.onset_t = r.end_t = t
        if r.started:
            self.in_speech = True
        return r

    def reset(self):
        pass


def test_cumulative_asr_does_not_split_a_sentence_into_many_rows():
    """截图里的错法：同一句被切成 7 行，每行都带前面全文。

    云端的句号会在下一包被吃掉（`... getting.` → `... getting to.`），
    按字面比前缀永远对不上，于是每段都当新内容重发。这里从头到尾走
    引擎的落句路径，不直接调行装配器。
    """
    import numpy as np
    from echobridge.audio.frame import Frame
    from echobridge.engine import Engine

    cfg = AppConfig()
    cfg.mt.provider = "passthrough"
    cfg.interim.enabled = False
    seen: list = []
    eng = Engine(cfg, seen.append)
    asr = _CumulativeAsr()
    eng._vad, eng._asr, eng._seg = _AlwaysSpeakingVad(), asr, None

    pieces = [
        "Part of that pool every single day.",
        "Part of that pool every single day and getting.",
        "Part of that pool every single day and getting to.",
        "Part of that pool every single day and getting to ask the.",
        "Part of that pool every single day and getting to ask the president questions, we.",
        "Part of that pool every single day and getting to ask the president questions, we reserve.",
        "Part of that pool every single day and getting to ask the president questions, we reserve the right.",
    ]
    for i, piece in enumerate(pieces):
        asr.text = piece
        eng._process(
            Frame(seq=i, t=0.3 * (i + 1), pcm=np.zeros(320, dtype=np.float32)),
            wall=0.3 * (i + 1),
            backlog_ms=0.0,
        )

    finals = [e for e in seen if e.kind == "final"]
    assert finals
    assert len({e.seg_id for e in finals}) == 1, [e.text for e in finals]
    assert finals[-1].text == pieces[-1]


# ------------------------------------------------ 阶段 2：云端改写已交付前缀
#
# 2026-11-03 实测（aliyun + zh-fin-120s.wav）：落句 21 条、占 20 行，其中 4 行
# 把前 4 行原样重发了一遍。根因是 `_diff_text` 的水位是**字面/骨架前缀**比对：
# 云端把已交付的「监察机会」改成「建仓的机会」，一个字之差就让
# `_shared_prefix` 返回 0，整段 157 字被当成新内容重新落句（应剥 112 字）。
#
# 这两条是**红测试**：现在失败，修好之后要去掉 xfail 标记。
# 任务卡：docs/quality/STAGE2_ISSUE_01_落句重复.md

_ZH_DELIVERED = (
    "啊，我们都知道就是说A股它有每年都有很多交易的机会。"
    "啊，所以呢我们说呃这个呃A股3800左右呢，我们会呃看到一个比较好的监察机会。"
    "那这个这个主要还是讲的是交易交易型的机会吧。"
    "呃呃主要这个时候就说这个整个情绪非常低迷，对吧？"
)
_ZH_REVISED = _ZH_DELIVERED.replace("比较好的监察机会", "比较好的建仓的机会")
_ZH_TAIL = "那我们之前有了一波从4300到3800的这么一个回调，大概500点左右。对，500点左右。"


@pytest.mark.xfail(strict=True, reason="阶段 2 待批：改写过的前缀会让水位失效（见任务卡 01）")
def test_diff_text_tolerates_one_char_revision():
    """云端改一个字，增量就该是「新增那截」，不是整段。"""
    eng = _engine()
    eng._delivered = _ZH_DELIVERED
    assert eng._diff_text(_ZH_REVISED + _ZH_TAIL) == _ZH_TAIL


@pytest.mark.xfail(strict=True, reason="阶段 2 待批：改写过的前缀会让水位失效（见任务卡 01）")
def test_revised_prefix_is_not_republished_as_new_rows():
    """用户可见的那一面：同一批句子不该在下一批里再出现一次。"""
    cfg = AppConfig()
    cfg.mt.source_lang = "zh"
    cfg.mt.provider = "passthrough"
    seen: list = []
    eng = Engine(cfg, seen.append)
    eng._rows = eng._new_rows()
    assert eng._rows.cjk
    seg = types.SimpleNamespace(id=1, t_onset=0.0, t_last_audio=0.0, text="")

    eng._publish_final_phrases(seg, _ZH_DELIVERED, 1.0, 1.0, False)
    assert len([e for e in seen if e.kind == "final"]) == 4
    seen.clear()

    eng._publish_final_phrases(seg, _ZH_REVISED + _ZH_TAIL, 2.0, 2.0, False)
    texts = [e.text for e in seen if e.kind == "final"]
    assert len(texts) == 2, texts
    assert texts[0] == "那我们之前有了一波从4300到3800的这么一个回调，大概500点左右。"
