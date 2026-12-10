"""千问 3.1（qwen_cloud_asr）英文安全软切专项回归测试（T5）。"""

from __future__ import annotations

from echobridge.asr.qwen_cloud_asr import QwenCloudAsr, _find_en_cut_candidate
from echobridge.config import AppConfig


def _qwen_en_cfg(src: str = "en", dst: str = "zh", mode: str = "interp") -> AppConfig:
    cfg = AppConfig()
    cfg.mode = mode
    cfg.asr.provider = "qwen_cloud_asr"
    cfg.dashscope.api_key = "offline-test-key"
    cfg.mt.provider = "deepseek"
    cfg.mt.source_lang = src
    cfg.mt.target_lang = dst
    return cfg


def _rx(asr: QwenCloudAsr, sid: int, text: str, *, final: bool = False) -> dict:
    return {
        "header": {"task_id": asr._task_id, "event": "result-generated"},
        "payload": {
            "output": {
                "sentence": {
                    "sentence_id": sid,
                    "text": text,
                    "sentence_end": final,
                }
            }
        },
    }


def test_qwen_en_soft_cut_isolation():
    en = QwenCloudAsr(_qwen_en_cfg("en", "zh"))
    assert en._en_soft_cut is True
    assert en._zh_soft_cut is False
    assert en._cond is None  # AGC 仅作用于中文路径

    zh = QwenCloudAsr(_qwen_en_cfg("zh", "en"))
    assert zh._zh_soft_cut is True
    assert zh._en_soft_cut is False
    assert zh._cond is not None

    asr_only = QwenCloudAsr(_qwen_en_cfg("en", "zh", mode="asr"))
    assert asr_only._en_soft_cut is False

    same_lang = QwenCloudAsr(_qwen_en_cfg("en", "en"))
    assert same_lang._en_soft_cut is False


def test_qwen_en_soft_cut_two_sentences_display_lock_and_realign():
    """英文完整 2 句在等待 20 字符尾缓冲期间锁定显示（零回退），稳定后切出并支持早期改字锚点重对齐。"""
    asr = QwenCloudAsr(_qwen_en_cfg("en", "zh"))
    asr.set_segment(1)

    s1 = "China has been innovating across robotics very quickly."
    s2 = "We have built a strong partnership over twenty years."
    s3_short = "Now let's look"  # 14 chars < 20 char trail buf
    s3_full = "Now let's look at the battery supply chain in detail."

    # 1) 2 句刚成形且尾缓冲不足 20 字符 -> 不切，但进入无回退显示锁（只露出 s1+s2，隐藏 s3_short）
    asr._handle(_rx(asr, 1, f"{s1} {s2} {s3_short}"))
    assert not asr.take_sentence_flag()
    assert asr._current_text() == f"{s1} {s2}"
    assert asr.is_turn_held() is True

    # 2) 尾缓冲 >= 20 字符且前包骨架已稳定 -> 安全软切出 s1+s2，残余精确留给下一行且零回退
    asr._handle(_rx(asr, 1, f"{s1} {s2} {s3_full}"))
    assert asr.take_sentence_flag() is True
    assert asr.take_final(1) == (f"{s1} {s2}", "")
    assert asr._current_text() == s3_full
    assert asr.is_turn_held() is False

    # 3) 服务端随后修订了早期已切出句的标点/措辞 -> 尾部骨架锚点重对齐零丢字、零错位
    s1_edited = "China has been innovating across robotics, very quickly."
    s4 = "This creates massive long-term opportunity."
    asr._handle(_rx(asr, 1, f"{s1_edited} {s2} {s3_full} {s4}", final=True))
    assert asr.take_sentence_flag() is True
    assert asr.take_final(2) == (f"{s3_full} {s4}", "")


def test_qwen_en_cut_candidate_respects_abbreviations_and_quotes():
    # Dr. / U.S. 不能算句界，且未闭合引号不切
    text = 'Dr. Smith said "the U.S. market is changing quickly. We must adapt soon'
    assert _find_en_cut_candidate(text) == (0, 0)
    closed = 'Dr. Smith visited the U.S. office today. He shared two clear forecasts. More details follow.'
    cut_pos, buf = _find_en_cut_candidate(closed)
    assert cut_pos > 0 and buf == 20
    assert closed[:cut_pos].strip() == "Dr. Smith visited the U.S. office today. He shared two clear forecasts."
