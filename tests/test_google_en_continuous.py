"""Google Cloud Speech V2 chirp_3 英文连续流回合制与电平调理专项回归测试（T3 + T6）。"""

from __future__ import annotations

import queue
from types import SimpleNamespace

import numpy as np

from echobridge.asr.google_grpc import (
    GoogleGrpcAsr,
    SRV_EN_HOLD_IDLE_S,
    SRV_EN_HOLD_SPEAKING_S,
    _find_long_en_cut_candidate,
    _join_en_final,
    _should_commit_en_final,
    _split_en_burst,
    _split_en_sentences,
)
from echobridge.config import AsrConfig, GoogleConfig
from echobridge.ui import google_options


def _bare_google(*, model: str = "chirp_3", lang: str = "en") -> GoogleGrpcAsr:
    g = GoogleGrpcAsr.__new__(GoogleGrpcAsr)
    g.asr = AsrConfig()
    g.cfg = GoogleConfig(model=model, area="us", language=lang)
    g.on_error = lambda _m: None
    g._recognizer = "projects/p/locations/us/recognizers/_"
    g._threads = []
    g._init_turns()
    return g


def _resp(transcript: str, *, is_final: bool = True, offset_s: float = 1.0):
    end = SimpleNamespace(total_seconds=lambda: offset_s)
    alt = SimpleNamespace(transcript=transcript)
    res = SimpleNamespace(is_final=is_final, alternatives=[alt], result_end_offset=end)
    return SimpleNamespace(results=[res])


def test_chirp3_en_continuous_mode_and_isolation():
    en = _bare_google(model="chirp_3", lang="en")
    assert en._is_en_chirp3() is True
    assert en._is_zh_chirp3() is False
    assert en._is_continuous_chirp3() is True
    assert en.uses_server_turns is True
    assert en.keep_server_turn_open is True
    assert en.independent_segments is False

    zh = _bare_google(model="chirp_3", lang="zh")
    assert zh._is_zh_chirp3() is True
    assert zh._is_en_chirp3() is False
    assert zh.uses_server_turns is True

    ja = _bare_google(model="chirp_3", lang="ja")
    assert ja._is_continuous_chirp3() is False
    assert ja.independent_segments is True

    long_en = _bare_google(model="long", lang="en")
    assert long_en._is_continuous_chirp3() is False
    assert long_en._is_en_long() is True
    assert long_en.uses_server_turns is True
    assert long_en.independent_segments is False

    long_zh = _bare_google(model="long", lang="zh")
    assert long_zh._is_continuous_stream() is False
    assert long_zh.independent_segments is True

    short_en = _bare_google(model="short", lang="en")
    assert short_en._is_continuous_stream() is False
    assert short_en.independent_segments is True


def test_en_sentence_split_and_commit_rules():
    # 缩写与真悬空尾词不得误切，但口语合法句尾词 that./on./by. 必须识别为真句界
    assert _split_en_sentences("Dr. Smith visited the U.S. office yesterday.") == [
        "Dr. Smith visited the U.S. office yesterday."
    ]
    assert _should_commit_en_final("Now they're a significant part of the") is False
    assert _should_commit_en_final("Now they're a significant part of the.") is False
    assert _should_commit_en_final("The innovation that's happening in.") is False
    assert _should_commit_en_final("Are we just? Not patient enough.") is False  # 假问号不拆为 2 句
    assert _split_en_sentences("Are we just? Not patient enough.") == ["Are we just? Not patient enough."]
    # 单短句暂留，等待拼满 2 句（与 caption_unit_sentences("en") == 2 对齐）
    assert _should_commit_en_final("Innovation in China is remarkable.") is False
    # 达到 2 句完整英文立即收口
    assert _should_commit_en_final(
        "Innovation in China is remarkable. Robotics is scaling very quickly."
    ) is True
    # 单长句 >=85 字符且强句末收口
    long_one = (
        "When you look across the entire robotics and electric vehicle battery supply chain in China, "
        "velocity is high."
    )
    assert len(long_one) >= 85
    assert _should_commit_en_final(long_one) is True
    # 说话结束立即收口
    assert _should_commit_en_final("Short ending.", speech_ended=True) is True


def test_en_burst_split_fixes_chirp3_that_on_and_oversized_two_sentence_rows():
    # 真实 v2_google_chirp3_en_zh r=5 (316c / 4 句，含 that. 和 on. 合法句尾)：须拆成 [2句, 2句]
    r5 = (
        "The robotics, EV battery, even the drug pipeline, China used to not be part of that. "
        "Now they're a significant part of the drug pipeline. "
        "So look, I think there's tremendous investment opportunity and innovation going on. "
        "I think people are a little bit bearish because the China consumer is not spending."
    )
    parts = _split_en_burst(r5)
    assert len(parts) == 2
    assert parts[0].endswith("drug pipeline.")
    assert parts[1].startswith("So look,") and parts[1].endswith("not spending.")

    # 真实 v2_google_chirp3_en_zh r=6 (251c / 2 超长句)：须拆成 2 行单句
    r6 = (
        "US 70% of the market is the consumer spending, the consumer keeps spending. "
        "And I think that's why people are more bearish, but I think, you know, you go to Shenzhen, "
        "which right here in Hong Kong, people are incredibly bullish in Hong Kong."
    )
    parts6 = _split_en_burst(r6)
    assert len(parts6) == 2

    # 真实 med_google_chirp3_en_zh：不把 arteries. decreasing 假句号误切，且跨 is_final 补齐漏句号
    joined = _join_en_final(
        "These build-ups narrow your arteries. decreasing blood flow to your heart",
        "This can cause chest pain, shortness of breath, or even a heart attack.",
    )
    assert joined == (
        "These build-ups narrow your arteries. decreasing blood flow to your heart. "
        "This can cause chest pain, shortness of breath, or even a heart attack."
    )
    assert len(_split_en_sentences(joined)) == 2


def test_google_long_en_continuous_soft_cut_blocks_fake_punct_and_preserves_order():
    """Google long 英文单流软切：30 字符尾缓冲 + 双包标点稳定 + 无回退锁，拦截临时假句号并零丢词。"""
    g = _bare_google(model="long", lang="en")
    g.set_segment(1)

    s1 = "Can I ask about China? This time last year many people said it was a good opportunity."
    s2 = "It remains a good opportunity and it's structurally bullish."
    s3_short = "The market doesn't"  # 18c < 30c trail buf
    s3_full = "The market doesn't seem to be responding right now at all."

    # 1) 尾缓冲不足 30 字符 -> 不切，进入无回退显示锁（隐藏 s3_short）
    g._consume_continuous(_resp(f"{s1} {s2} {s3_short}", is_final=False, offset_s=8.0))
    assert not g.take_sentence_flag()
    assert g._srv_current_text_locked() == s1
    assert g.is_turn_held() is True

    # 2) 首包带足 30 字符但尚未双包稳定 -> 先等稳定
    g._consume_continuous(_resp(f"{s1} {s2} {s3_full}", is_final=False, offset_s=10.0))
    # 第一包里 s1 已经完整带句末标点且骨架稳定，s1 (85c / 2句) 立即安全切出！
    assert g.take_sentence_flag() is True
    assert g.take_final(1) == (s1, "")

    # 3) 拦截 long 临时假句号 "celebrate 40 years. In Hong Kong."：不得在孤立短介词片段 "In Hong Kong." 处抢切
    fake_chunk = "We'll celebrate 40 years. In Hong Kong. We've had a JV in China for over twenty years now."
    cut_pos, _ = _find_long_en_cut_candidate(fake_chunk)
    assert fake_chunk[:cut_pos].strip() != "We'll celebrate 40 years. In Hong Kong."

    # 4) 最终 is_final 到来（修正早期标点）-> 骨架重对齐，只交付尚未切出的尾部，零重复零丢词
    final_full = f"{s1.replace('?', '.')} {s2} {s3_full}"
    g._consume_continuous(_resp(final_full, is_final=True, offset_s=15.0))
    assert g.take_sentence_flag() is True
    assert g.take_final(2) == (f"{s2} {s3_full}", "")


def test_en_burst_split_groups_by_two_sentences():
    text = "First sentence is here. Second sentence is here. Third sentence is here. Fourth sentence is here."
    assert _split_en_burst(text) == [
        "First sentence is here. Second sentence is here.",
        "Third sentence is here. Fourth sentence is here.",
    ]
    three = "First sentence is here. Second sentence is here. Third sentence is here."
    assert _split_en_burst(three) == [
        "First sentence is here. Second sentence is here.",
        "Third sentence is here.",
    ]
    two = "First sentence is here. Second sentence is here."
    assert _split_en_burst(two) == [two]


def test_chirp3_en_continuous_preserves_ascii_punct_and_avoids_mid_phrase_split():
    g = _bare_google(model="chirp_3", lang="en")
    g.set_segment(1)
    # 1) 英文逗号、问号绝不被 _normalize_zh_punct 改为全角中文标点（即使夹杂中文专名）
    g._consume_continuous(_resp("In 中国, how do you view robotics?", is_final=True, offset_s=2.0))
    assert g._srv_confirmed == "In 中国, how do you view robotics?"
    assert not g.take_sentence_flag()  # 仅 1 句且未超长，等待第 2 句

    # 2) 第 2 句到达：立即凑满 2 句收口
    g._consume_continuous(_resp("It is advancing rapidly.", is_final=True, offset_s=4.0))
    assert g.take_sentence_flag() is True
    assert g.take_final(1) == ("In 中国, how do you view robotics? It is advancing rapidly.", "")

    # 3) 8s 活跃兜底时：前句已闭合 + 尾部半句，仅收口前句，半句留待下一片补齐不劈短语
    import time as _time

    now = _time.perf_counter()
    g._srv_confirmed = "First complete thought here. Now they are part of the"
    g._srv_partial = ""
    g._srv_speech_ended = False
    g._srv_last_final_t = now - 9.0
    g._srv_last_voice_t = now  # 仍在讲话
    assert g.take_sentence_flag() is True
    assert g.take_final(2) == ("First complete thought here.", "")
    assert g._srv_confirmed == "Now they are part of the"

    # 4) 静音 1.4s 兜底收口
    g._srv_confirmed = "Final short remark."
    g._srv_last_voice_t = now - 2.0
    g._srv_last_final_t = now - 2.0
    assert SRV_EN_HOLD_IDLE_S == 1.4
    assert SRV_EN_HOLD_SPEAKING_S == 8.0
    assert g.take_sentence_flag() is True
    assert g.take_final(3) == ("Final short remark.", "")


def test_chirp3_en_continuous_requests_apply_speech_conditioner():
    g = _bare_google(model="chirp_3", lang="en")
    sent_pcm: list[bytes] = []

    class FakeS2:
        @staticmethod
        def StreamingRecognizeRequest(**kwargs):
            if "audio" in kwargs:
                sent_pcm.append(kwargs["audio"])
            return kwargs

    g._s2 = FakeS2
    g._streaming_config = lambda: "cfg"
    q: queue.Queue = queue.Queue()
    # -24 dBFS 低音量正弦波，经 _SpeechConditioner 后应显著抬升幅度
    t = np.arange(1600, dtype=np.float32) / 16000.0
    low_wave = (0.06 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)
    for _ in range(10):
        g._slots.acquire()
        q.put(low_wave)
    q.put(None)

    list(g._srv_requests(q, deadline=1e12))
    assert sent_pcm
    audio_i16 = np.frombuffer(b"".join(sent_pcm), dtype="<i2").astype(np.float32) / 32767.0
    in_rms = float(np.sqrt(np.mean(low_wave * low_wave)))
    out_rms = float(np.sqrt(np.mean(audio_i16 * audio_i16)))
    assert out_rms > in_rms * 2.5


def test_google_options_long_global_mentions_chirp3_for_english():
    ok, note = google_options.check("long", "global", "en")
    assert ok is True
    assert "chirp_3@us" in note
