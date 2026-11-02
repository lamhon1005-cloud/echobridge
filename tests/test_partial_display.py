"""长段朗读时字幕"闪现、到句尾才一起出现"的回归测试。

根因：Azure / Google 会把一段连续讲话在云端切成多个 utterance。每定稿一个，
引擎里的 `_partial` 就被清空；如果 `accept()` 只返回 `_partial`，屏幕上的字
就会从"整段"缩回"下一片的开头几个字"，直到这段结束才由 `result()` 一次性补全。

修法：`accept()` 返回**本段累积文本**（已定稿片段 + 当前临时结果）。
下面用不带网络的裸对象直接驱动各自的显示逻辑，断言"文本只会变长，不会缩回"。
"""

from __future__ import annotations

import threading

from echobridge.asr.base import join_text


# ---------------------------------------------------------------- 拼接规则
def test_join_text_keeps_cjk_tight_and_spaces_latin():
    assert join_text(["各位同事，", "今天上午"]) == "各位同事，今天上午"
    assert join_text(["Good morning.", "Today we"]) == "Good morning. Today we"
    assert join_text(["", "  ", "abc"]) == "abc"
    assert join_text([]) == ""


# ---------------------------------------------------------------- Google
class _Alt:
    def __init__(self, text: str) -> None:
        self.transcript = text


class _Res:
    def __init__(self, text: str, final: bool) -> None:
        self.alternatives = [_Alt(text)]
        self.is_final = final


class _Resp:
    def __init__(self, *results: _Res) -> None:
        self.results = list(results)


def _bare_google():
    import queue

    from echobridge.asr.google_grpc import GoogleGrpcAsr

    g = object.__new__(GoogleGrpcAsr)
    g._lock = threading.Lock()
    g._final = ""
    g._partial = ""
    g._shown = ""
    g._last_partial_t = 0.0
    g._decode_ms = 0.0
    # 非阻塞落句那套状态：段号 / 已认领段 / 迟到增量 / sink
    g._seg = 0
    g._claimed = set()
    g._late = {}
    g._sink = None
    # accept() 要把音频塞进发送队列；这里用真队列但不启动发送线程
    g._q = queue.Queue(maxsize=600)
    g._dropped = 0
    g.on_error = lambda m: None
    return g


def test_google_display_never_shrinks_when_cloud_splits_sentences():
    """一句长话被切成 3 个 final + 若干 partial，屏幕文本必须单调变长。"""
    import numpy as np

    g = _bare_google()
    steps = [
        _Resp(_Res("各位同事", False)),
        _Resp(_Res("各位同事，今天上午我们讨论三件事。", True)),
        _Resp(_Res("第", False)),                       # 第二句刚开口
        _Resp(_Res("第一，第三季度的安全检查结果。", True)),
        _Resp(_Res("第二", False)),
        _Resp(_Res("第二，隐患整改的完成率。", True)),
    ]
    seen = []
    for resp in steps:
        g._consume(resp)
        # 走 accept()：这才是引擎每 20ms 真正调用的接口
        seen.append(g.accept(np.zeros(320, dtype=np.float32)))

    # 关键断言：任何一步都不比上一步短（老的实现会从整段缩成"第"）
    assert all(len(b) >= len(a) for a, b in zip(seen, seen[1:])), seen
    assert seen[0] == "各位同事"
    assert seen[2].startswith("各位同事，今天上午我们讨论三件事。第")
    assert seen[-1].endswith("第二，隐患整改的完成率。")
    # 落句时不能丢掉最后一片还没定稿的 partial
    g._partial = "第三"
    assert g.result().endswith("第三")


def test_google_reset_starts_a_clean_segment():
    """引擎切段时 reset：上一段的结果已经交付过，新段从空开始。"""
    g = _bare_google()
    g._consume(_Resp(_Res("各位同事", False)))
    assert g.accept(np_zero()) == "各位同事"

    g.reset()                      # 引擎在这里切段
    assert g.accept(np_zero()) == ""


def np_zero():
    import numpy as np

    return np.zeros(320, dtype=np.float32)


def test_google_result_keeps_trailing_partial():
    g = _bare_google()
    g._final = "Good morning everyone."
    g._partial = "Today we will"
    assert g.result() == "Good morning everyone. Today we will"
    assert g.result() == "", "取过一次就清空，不会重复投递"


# ---------------------------------------------------------------- Azure 只识别
def _bare_azure_speech():
    from echobridge.asr.azure_speech import AzureSpeechAsr

    a = object.__new__(AzureSpeechAsr)
    a._lock = threading.Lock()
    a._finals = []
    a._partial = ""
    return a


def test_azure_speech_display_accumulates_finals_and_partial():
    a = _bare_azure_speech()
    seen = []
    for partial in ("各位同事", "各位同事，今天上午"):
        a._partial = partial
        seen.append(a._display_locked())
    # 云端定稿这一句
    a._finals.append("各位同事，今天上午我们讨论三件事。")
    a._partial = ""
    seen.append(a._display_locked())
    # 下一句开口：不能把整段顶掉
    a._partial = "第"
    seen.append(a._display_locked())

    assert all(len(b) >= len(a_) for a_, b in zip(seen, seen[1:])), seen
    assert seen[-1] == "各位同事，今天上午我们讨论三件事。第"


# ---------------------------------------------------------------- Azure 一体
def _bare_azure_translate():
    from echobridge.asr.azure_translate import AzureTranslateAsr

    a = object.__new__(AzureTranslateAsr)
    a._lock = threading.Lock()
    a._finals = {}
    a._seg_id = 1
    a._claimed = set()
    a._partial = ""
    a._partial_mt = ""
    return a


def test_azure_translate_display_accumulates_finals_in_segment():
    a = _bare_azure_translate()
    a._finals[1] = [(0.0, "各位同事，今天上午我们讨论三件事。", "Hello everyone.")]
    a._partial = "第二"
    assert a._display_locked() == "各位同事，今天上午我们讨论三件事。第二"


def test_azure_translate_take_final_falls_back_to_partial():
    """一句都没定稿就收句：用当前临时结果顶上，别让整句丢掉。"""
    a = _bare_azure_translate()
    a._partial = "各位同事，今天上午"
    a._partial_mt = "Hello everyone."
    got = a.take_final(1)
    assert got == ("各位同事，今天上午", "Hello everyone.")
    assert a.take_final(1) is None


# ---------------------------------------------------------------- 接缝拼接（2026-11-02）
def test_append_piece_puts_a_space_after_the_period():
    """句号后面接新片要补空格，否则界面认不出句末、整段成为一块。

    Google 的 final 自己不带前导空格，`record.` + `It is` 直接相加就是
    `record.It is`——`textflow._sentences` 的规则是"英文句点后面必须跟空白"，
    这一下就少切一句，屏幕上"最后索性不分了"。
    """
    from echobridge.asr.base import append_piece

    got = append_piece("But let me just set the record.", "It is a privilege.")
    assert got == "But let me just set the record. It is a privilege."


def test_append_piece_keeps_cjk_tight():
    from echobridge.asr.base import append_piece

    assert append_piece("各位同事。", "今天上午") == "各位同事。今天上午"


def test_append_piece_dedupes_real_overlap():
    from echobridge.asr.base import append_piece

    assert append_piece("set the record", "record straight.") == "set the record straight."
    assert append_piece("set the record.", "the record.") == "set the record."


def test_append_piece_does_not_drop_a_short_repeat():
    """短 partial 在前面出现过不算重复。

    `merge_overlap` 的 `tail in head` 判据在这里会误杀：
    "第三" 在 "第三季度" 里出现过，但它是这一句新长出来的两个字。
    """
    from echobridge.asr.base import append_piece

    got = append_piece("第一，第三季度的检查结果。", "第三")
    assert got == "第一，第三季度的检查结果。第三"


# ---------------------------------------------------------------- 百度交付水位（2026-11-02）
def _bare_baidu():
    import threading

    from echobridge.asr.baidu_stream import BaiduRealtimeAsr

    a = object.__new__(BaiduRealtimeAsr)
    a._state_lock = threading.Lock()
    a._all = ""
    a._delivered = ""
    a._head = ""
    a._pending_seg = None
    a._sunk_text = ""
    return a


def test_baidu_second_segment_only_delivers_the_new_part():
    """百度在同一个 utterance 里继续吐全文时，下一块只能拿到增量。

    这就是"同一句话每块都把前面重抄一遍"那条老病：水位（`_delivered`）
    必须随交付推进，否则第二段又从这句话的开头给起。
    """
    a = _bare_baidu()
    a.set_segment(1)
    a._all = "well let me just set the record"
    assert a.take_final(1) == ("well let me just set the record", "")

    a.set_segment(2)
    a._all = "well let me just set the record straight it is a privilege"
    assert a.take_final(2) == ("straight it is a privilege", "")


def test_baidu_punctuation_does_not_shift_the_watermark():
    """FIN 把标点补回来，不能因此把最后一个词当成新内容再发一遍。

    旧实现按"有效字符数"记水位，标点数量一变水位就落在词中间：
    下一块开头会冒出半个词（"ht"），或者整个词被推到下一块。
    按文本剥（忽略标点）就没这回事。
    """
    a = _bare_baidu()
    a.set_segment(1)
    a._all = "We need to talk about it"
    assert a.take_final(1) == ("We need to talk about it", "")
    a._all = "We need to talk about it."       # FIN 带标点回来
    assert a._window() == "", "标点不许当新内容"


def test_google_final_join_keeps_a_space_after_the_period():
    """两片 final 之间必须有空格，否则界面认不出句末、整段成一块。

    旧实现是 `self._final = self._final + text`：`record.` + `It is` 直接粘成
    `record.It is`。`textflow._sentences` 要求英文句点后面跟空白，
    这一下就少切一句——"最后索性不分了、多句话合到一起"。
    """
    g = _bare_google()
    g._consume(_Resp(_Res("set the record.", True)))
    g._consume(_Resp(_Res("It is a privilege.", True)))
    assert g.accept(np_zero()) == "set the record. It is a privilege."


def test_google_late_final_still_rewrites_the_published_row():
    """落句之后到达的 final 必须还能改写那一行。

    原来 Google 走同步 `result()`：交完就清空，最后一片（常晚 300–800ms）
    再也进不了屏幕——"最后一句永远少半截"。
    """
    g = _bare_google()
    got: list[tuple[int, str]] = []
    g.bind_final_sink(lambda seg, src, dst: got.append((seg, src)))
    g.set_segment(1)
    g._consume(_Resp(_Res("But let me just set the record.", True)))
    assert g.take_final(1) == ("But let me just set the record.", "")

    g._consume(_Resp(_Res("It is a privilege.", True)))     # 迟到的一片
    assert got, "迟到 final 没有回调，这一行永远不会更新"
    assert got[-1][0] == 1
    assert got[-1][1] == "But let me just set the record. It is a privilege."
