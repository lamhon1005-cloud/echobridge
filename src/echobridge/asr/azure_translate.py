"""Azure Speech SDK「翻译识别」适配器：一次调用同时拿到原文和译文。

**这就是原版 iTour 的做法。** 反编译 `TranslateBLL.cs` 可见：

    using Microsoft.CognitiveServices.Speech.Translation;   // ← 关键
    public void UpdateLanguage(string lanFrom, string lanTo)
    public void AddPhraseListGrammar(List<LivePhrase> livePhrases)

对应 SDK 的 `SpeechTranslationConfig` + `TranslationRecognizer`：
识别和翻译在服务端一次完成，客户端只推音频、收两路结果。
和 `azure_speech.py`（只有识别）的区别就在这里。

对本项目的意义：
- 好处：少一次链路往返（原本是"识别出文本 → 再发给翻译接口"），
  且译文和原文在同一事件里到达，天然对齐，不会出现译文串句；
- 代价：译文质量由 Azure 决定，不能换成大模型；语言方向必须**事先指定**，
  不支持"自动检测源语言"（Azure 的翻译接口要求明确 from）。

所以引擎侧做了个开关：识别器声明 `provides_translation = True` 时，
落句直接用它的译文，不再走 mt 线程。其它识别器行为完全不变。

## 落句为什么要异步（2026-10 重构）

原来的 `result()` 是在引擎主循环里**同步干等** 1.6 秒，靠 20ms 轮询看
`_pairs` 有没有东西。两个后果：

1. 落句期间主循环完全停止消费音频，音频队列越堆越多——"说得越久越卡"；
2. 等不到就靠"谁更长用谁"把 partial 顶上去，那是补丁而不是解药。

现在改成事件驱动：`_on_recognized` 一到达就把 final 按 **结果自带的
`offset`** 归到对应句子（实测 offset 精确对应音频位置，误差 <0.1s），
`take_final(seg_id)` 是纯非阻塞取件。引擎落句时先取一次，取不到就用
最后一个 partial 占位、把这一句挂进待补队列，真 final 到了再回调修正。
主循环一秒都不用等。
"""

from __future__ import annotations

import re
import threading
import time
from collections import deque

import numpy as np

from ..audio.vad import _db
from ..config import AppConfig, AzureConfig
from ..subtitle import is_prefix_version, open_tail
from .base import end_piece, join_text

MIN_SECONDS = 0.4

# 语言代码 ↔ Azure locale。翻译接口要求明确的 from，所以不能用 auto。
LOCALE = {
    "zh": "zh-CN",
    "en": "en-US",
    "ja": "ja-JP",
    "ko": "ko-KR",
    "yue": "zh-HK",
    "fr": "fr-FR",
    "de": "de-DE",
    "es": "es-ES",
    "ru": "ru-RU",
}
# 目标语言只要短码即可
TARGET = {
    "zh": "zh-Hans",
    "en": "en",
    "ja": "ja",
    "ko": "ko",
    "fr": "fr",
    "de": "de",
    "es": "es",
    "ru": "ru",
    "yue": "zh-Hant",
}


def _to_pcm16(chunk: np.ndarray) -> bytes:
    pcm = np.clip(np.asarray(chunk, dtype=np.float32).reshape(-1), -1.0, 1.0)
    return (pcm * 32767.0).astype("<i2").tobytes()


_ZH_UNFINISHED_END = re.compile(r"(?:是|与|和|把|被|由|从|给|因为|如果|虽然|但是|不过)[，、；：\s]*$")
_ZH_EN_SILENCE_MS = 480
_ZH_EN_MAX_PHRASE_MS = 20_000
_PAUSE_MAX_PHRASE_MS = 24_000


class _PauseBoundary:
    """跟踪真实停顿，供双语草稿分组和云端收口使用。"""

    def __init__(self, source_language: str = "zh") -> None:
        self._source_language = source_language
        self._peak_db = -120.0
        self._quiet_s = 0.0
        self._background_pause_s = 0.0
        self._background_peak_db = -120.0
        self._requested_at = -1.0
        self._position = 0.0
        self._quiet_spans: deque[tuple[float, float]] = deque(maxlen=12)

    def observe(self, samples: np.ndarray, seconds: float) -> None:
        db = _db(samples)
        # 录音和麦克风的音量差异很大，用近期声音峰值衡量相对停顿。
        self._peak_db = max(db, self._peak_db - 4.0 * seconds)
        # 接近数字静音的填充帧留给 SDK 自然收尾，避免再请求一次产生尾部短包。
        quiet_before = self._quiet_s
        self._position += seconds
        audible = db > -90.0
        self._quiet_s = quiet_before + seconds if audible and db <= self._peak_db - 13.0 else 0.0
        if self._source_language == "zh":
            # 先确认有明显回落，再以停顿前的音量为参照。持续背景声的小幅波动
            # 不会反复清零停顿。短停顿和界面分句仍使用原有的严格信号。
            if not self._background_pause_s:
                self._background_peak_db = self._peak_db
            drop = 10.0 if self._background_pause_s else 13.0
            self._background_pause_s = (self._background_pause_s + seconds
                                        if audible and db <= self._background_peak_db - drop else 0.0)
        if self._quiet_s >= 0.14:
            if quiet_before < 0.14:
                self._quiet_spans.append((self._position - self._quiet_s, self._quiet_s))
            else:
                self._quiet_spans[-1] = (self._quiet_spans[-1][0], self._quiet_s)

    def pause_ms(self, draft_end: float) -> int:
        return max((round(span * 1000) for start, span in self._quiet_spans
                    if abs(draft_end - start) <= 0.16), default=0)

    def ready(self, position: float, start: float, draft_end: float, source: str, target: str) -> bool:
        age = position - start
        # 英文快讲时，短停顿仍要求较新的双语草稿。安静持续得更久，
        # 可以在同一停顿里先提交已收到的音频，让 Azure 原地补全最后几个词。
        draft_limit = 2.0 if self._source_language == "en" and self._quiet_s >= 0.32 else 1.35
        long_phrase_pause = (
            self._source_language == "zh" and age >= 16.0 and self._background_pause_s >= 0.75
            and abs(draft_end - (position - self._background_pause_s)) <= 0.45
        )
        return (
            start >= 0 and (self._quiet_s >= 0.24 or long_phrase_pause)
            and 12.0 <= age < _PAUSE_MAX_PHRASE_MS / 1000 - 0.5
            and start >= self._requested_at - 0.15
            # 草稿落后较多时，它的句尾不一定还是刚才听到的句尾。
            and draft_end > start and 0 <= position - draft_end <= draft_limit
            and bool(source and target)
            and not self._unfinished(source)
        )

    def _unfinished(self, text: str) -> bool:
        if self._source_language == "en":
            return open_tail(text.rstrip(".!?… ") + ".")
        return bool(_ZH_UNFINISHED_END.search(text.rstrip("。！？.!? ")))

    def requested(self, position: float) -> None:
        self._requested_at = position
        self._quiet_s = 0.0
        self._background_pause_s = 0.0


class AzureTranslateAsr:
    """识别 + 翻译一体。原文走 accept/result，译文走 take_translation。"""

    name = "azure_translate"
    provides_translation = True  # 告诉引擎：译文我自己给，别派 mt 任务
    uses_server_turns = True
    preferred_max_segment_s = 20.0

    def __init__(
        self,
        az: AzureConfig,
        source: str = "zh",
        target: str = "en",
        on_error=None,
        phrases=None,
        samplerate: int = 16000,
        segment_silence_ms: int = 0,
    ) -> None:
        try:
            import azure.cognitiveservices.speech as speechsdk
            from azure.cognitiveservices.speech import audio as sp_audio
            from azure.cognitiveservices.speech.translation import (
                SpeechTranslationConfig,
                TranslationRecognizer,
            )
        except ImportError as e:  # pragma: no cover
            raise RuntimeError(
                "缺少 Azure Speech SDK：pip install azure-cognitiveservices-speech"
            ) from e

        self._sdk = speechsdk
        if not az.api_key:
            raise RuntimeError("Azure 语音需要 API Key（门户 Keys and endpoint 页）")
        if not az.region:
            raise RuntimeError(
                "Speech SDK 需要区域（region），如 swedencentral / eastasia。\n"
                "在 Azure 门户资源的「Keys and endpoint」页能看到「位置」。"
            )

        src = (source or "zh").strip().lower()
        dst = (target or "en").strip().lower()
        if src == dst:
            raise RuntimeError(
                f"源语言与目标语言相同（都是 {src}），Azure 翻译接口不会执行翻译。\n"
                "想要纯中文字幕，请改用「Azure 语音（流式，仅识别）」；\n"
                "想要中译英，把面板的目标语言改成「英文」。"
            )

        self.az = az
        self.source = src
        self.target = dst
        # SDK 返回的 translations 键是 locale（zh-Hans / en），不是短码（zh）。
        # 用短码去查永远取不到——这就是英译中一开始"完全没有译文"的原因。
        self.target_locale = TARGET.get(dst, dst)
        self.on_error = on_error or (lambda m: None)
        self._lock = threading.Lock()
        self._partial = ""
        self._partial_mt = ""
        self._partial_off = -1.0
        self._partial_end_s = -1.0
        self._drafts: dict[tuple[int, float], tuple[str, str]] = {}
        self._snapshot = ("", "")
        self._snapshot_pause = 0
        self._snapshot_is_final = False
        self._last_translation = ""
        self._samples = 0
        self._sr = max(1, int(samplerate))
        self._fed_s = 0.0          # 已推给云端的音频秒数，用来给每句算音频起点
        self._decode_ms = 0.0
        self._closed = False

        # —— 句子归属：每句一段音频，final 靠 offset 认领 ——
        self._seg_id = 0
        self._seg_start_s: dict[int, float] = {}
        self._finals: dict[int, list[tuple[float, str, str]]] = {}
        self._ends: dict[int, float] = {}
        self._handoff_s: float | None = None
        self._claimed: set[int] = set()   # 已被引擎取走过的句号
        self._sink = None                 # 迟到 final 的回调：cb(seg_id, 原文, 译文)

        cfg = SpeechTranslationConfig(subscription=az.api_key, region=az.region)
        cfg.speech_recognition_language = LOCALE.get(src, src)
        cfg.add_target_language(self.target_locale)
        self._pause_boundary = _PauseBoundary(src) if {src, dst} == {"zh", "en"} else None
        self._commit_on_pause = False
        if (self._pause_boundary is not None and segment_silence_ms > 0
                and az.region.strip().lower() == "eastasia"
                and hasattr(sp_audio.PushAudioInputStream, "commit")):
            try:
                # 该预览功能需要部署支持。此区域的翻译会话已验证会返回双语和确认令牌。
                cfg.set_service_property(
                    "setfeature", "forcecommit", speechsdk.ServicePropertyChannel.UriQueryParameter,
                )
                self._commit_on_pause = True
            except (AttributeError, RuntimeError, ValueError):
                pass
        # 本地 VAD 负责开口和静音兜底，句段由同一个 SDK 会话判定。
        if segment_silence_ms > 0:
            try:
                cfg.set_property(
                    speechsdk.PropertyId.Speech_SegmentationSilenceTimeoutMs,
                    str(int(segment_silence_ms)),
                )
                if (src == "zh" and dst == "en") or self._commit_on_pause:
                    # 无合适停顿时仍用同一个 SDK 会话兜住最长话段。
                    max_phrase_ms = _PAUSE_MAX_PHRASE_MS if self._commit_on_pause else _ZH_EN_MAX_PHRASE_MS
                    cfg.set_property(speechsdk.PropertyId.Speech_SegmentationStrategy, "Time")
                    cfg.set_property(speechsdk.PropertyId.Speech_SegmentationMaximumTimeMs,
                                     str(max_phrase_ms))
            except Exception as e:
                self.on_error(f"云端断句阈值设置失败（用默认 500ms）：{e}")

        fmt = sp_audio.AudioStreamFormat(samples_per_second=self._sr, bits_per_sample=16, channels=1)
        self._stream = sp_audio.PushAudioInputStream(stream_format=fmt)
        audio_cfg = sp_audio.AudioConfig(stream=self._stream)
        self._rec = TranslationRecognizer(translation_config=cfg, audio_config=audio_cfg)

        if phrases:
            try:
                g = speechsdk.PhraseListGrammar.from_recognizer(self._rec)
                for p in phrases:
                    if str(p).strip():
                        g.addPhrase(str(p).strip())
            except Exception as e:
                self.on_error(f"热词表设置失败（不影响识别）：{e}")

        self._rec.recognizing.connect(self._on_recognizing)
        self._rec.recognized.connect(self._on_recognized)
        self._rec.canceled.connect(self._on_canceled)
        self._rec.start_continuous_recognition()

    # ------------------------------------------------------------ 句子归属
    def set_segment(self, seg_id: int) -> None:
        """引擎开口时调用：之后的音频归这一句。"""
        with self._lock:
            previous = self._seg_id
            self._seg_id = int(seg_id)
            self._seg_start_s[self._seg_id] = self._fed_s if self._handoff_s is None else self._handoff_s
            if self._partial and self._partial_off >= 0 and self._seg_for_offset(self._partial_off) == self._seg_id:
                candidate = self._drafts.pop((previous, self._partial_off), None)
                if candidate is not None:
                    self._drafts[(self._seg_id, self._partial_off)] = candidate
            self._handoff_s = None
            if len(self._seg_start_s) > 96:
                for k in sorted(self._seg_start_s)[:-48]:
                    self._seg_start_s.pop(k, None)
                    self._finals.pop(k, None)
                    self._ends.pop(k, None)
                    self._claimed.discard(k)
            self._drafts = {key: value for key, value in self._drafts.items()
                            if key[0] in self._seg_start_s}

    def bind_final_sink(self, cb) -> None:
        """注册迟到 final 的回调（引擎落句时没等到、后来才到的那些）。"""
        self._sink = cb

    def _seg_for_offset(self, off_s: float) -> int:
        """按音频偏移找句子。offset 是这段语音在本会话音频流里的起点（秒）。"""
        for sid in reversed(self._seg_start_s):
            if off_s + 0.06 >= self._seg_start_s[sid]:
                return sid
        return self._seg_id

    def _pick_translation(self, tr) -> str:
        """从 `result.translations` 里取目标语言的译文。

        **不能只按 `self.target_locale` 取**：Azure 回这个字典的键并不总是
        我们设进去的那个串（实测 `add_target_language("zh-Hans")` 之后，
        `recognized` 里可能给 `zh-CN`，甚至给的是源语言那一条）。
        按 key 取不到时只接受目标语种的地区变体，避免把原文当译文。
        """
        try:
            tr = dict(tr or {})
        except Exception:
            return ""
        for key in (self.target_locale, self.target):
            if key and tr.get(key):
                return str(tr[key])
        base = self.target_locale.lower().split("-")[0]
        for key, v in tr.items():
            if v and str(key).lower().split("-")[0] == base:
                return str(v)
        return ""

    @staticmethod
    def _merge(items: list[tuple[float, str, str]]) -> tuple[str, str]:
        """把同一句内的多个 final 按音频位置拼起来。

        每片末尾补一个句号（`end_piece`，已有标点就不动）。Azure 的
        `recognized` 是"这一句说完了"，但 SDK 不给标点，几片空格拼起来
        就是一段没有句号的文字——界面按句切块时只能整段算一块，
        "多句话合到一起、内容非常多"就是这么来的。
        """
        ordered = sorted(items, key=lambda x: x[0])
        return (
            AzureTranslateAsr._join([end_piece(s) for _, s, _ in ordered if s]),
            AzureTranslateAsr._join([end_piece(t) for _, _, t in ordered])
            if all(t for _, _, t in ordered) else "",
        )

    @staticmethod
    def _offset(result) -> float:
        try:
            return float(result.offset) / 1e7
        except (AttributeError, TypeError, ValueError):
            return -1.0

    # ------------------------------------------------------------------ 事件
    def _on_recognizing(self, evt) -> None:
        try:
            text = evt.result.text or ""
        except Exception:
            return
        # 中间译文：不必等落句，这里就能拿到（这正是「一体」相对「先识别再翻译」的优势）
        mt = ""
        try:
            mt = self._pick_translation(evt.result.translations)
        except Exception:
            mt = ""
        if not text.strip():
            return
        off = self._offset(evt.result)
        with self._lock:
            seg = self._seg_for_offset(off) if off >= 0 else self._seg_id
            if off >= 0 and off < self._partial_off:
                # Azure 会把正在说的这句的起点向前校正。只有仍归当前、尚未定稿的
                # 这一段时才收，上一段迟到的草稿不能把当前稿拉回去。
                if (seg != self._seg_id or self._seg_for_offset(self._partial_off) != seg
                    or off < self._ends.get(seg, 0.0)):
                    return
            if any(pos == off and (pos >= 0 or src == text) for pos, src, _ in self._finals.get(seg, ())):
                return
            if mt:
                self._drafts[(seg, off)] = (text, mt)
            if seg not in self._claimed or self._handoff_s is not None and off >= self._handoff_s:
                self._partial, self._partial_mt, self._partial_off = text, mt, off
                self._partial_end_s = off + float(getattr(evt.result, "duration", 0) or 0) / 1e7

    def _on_recognized(self, evt) -> None:
        sdk = self._sdk
        try:
            reason = evt.result.reason
            if reason in (
                getattr(sdk.ResultReason, "TranslatedSpeech", None),
                getattr(sdk.ResultReason, "RecognizedSpeech", None),
            ):
                src = (evt.result.text or "").strip()
                dst = ""
                try:
                    dst = self._pick_translation(evt.result.translations).strip()
                except Exception:
                    dst = ""
                if not src:
                    return
                off = self._offset(evt.result)
                with self._lock:
                    seg = self._seg_for_offset(off) if off >= 0 else self._seg_id
                    if not dst:
                        for (p_seg, p_off), (p_src, p_dst) in reversed(self._drafts.items()):
                            if (p_seg == seg and abs(p_off - off) <= 0.12
                                and is_prefix_version(p_src, src) and is_prefix_version(src, p_src)):
                                dst = p_dst
                                break
                    bucket = self._finals.setdefault(seg, [])
                    for index, (old_off, old_src, old_dst) in enumerate(bucket):
                        if old_off == off and (off >= 0 or old_src == src):
                            bucket[index] = (off, src, dst or (old_dst if old_src == src else ""))
                            break
                    else:
                        bucket.append((off, src, dst))
                    full_src, full_dst = self._merge(bucket)
                    end = off
                    if off >= 0:
                        end = off + float(getattr(evt.result, "duration", 0) or 0) / 1e7
                        self._ends[seg] = max(self._ends.get(seg, 0.0), end)
                    partial_seg = self._seg_for_offset(self._partial_off) if self._partial_off >= 0 else self._seg_id
                    if partial_seg == seg and (self._partial_off < end or self._partial_off <= off + 0.12):
                        self._partial = self._partial_mt = ""
                    late = seg in self._claimed
                # 这一句引擎已经发过字幕了 → 迟到的新 final 直接回调去修正
                if late and self._sink and (full_src or full_dst):
                    try:
                        self._sink(seg, full_src, full_dst)
                    except Exception:
                        pass
        except Exception as e:
            self.on_error(f"翻译结果处理异常：{e}")

    def _on_canceled(self, evt) -> None:
        sdk = self._sdk
        try:
            if evt.reason == sdk.CancellationReason.Error:
                detail = evt.error_details or ""
                hint = ""
                low = detail.lower()
                if "401" in detail or "unauthorized" in low:
                    hint = "｜Key 或 region 与资源不匹配"
                elif "target" in low and "language" in low:
                    hint = "｜目标语言不被支持，检查目标语言设置"
                elif "1006" in detail or "connection" in low:
                    hint = "｜网络到不了 Speech 服务，检查代理或区域"
                self.on_error(f"Azure 翻译识别中断：{detail}{hint}")
        except Exception:
            pass

    # ------------------------------------------------------------------ 接口
    def reset(self) -> None:
        # SDK 可能已经送来下一句草稿，音频段换号不清除它。
        self._samples = 0

    def _display_locked(self) -> str:
        return self._pair_locked()[0]

    def _pair_locked(self) -> tuple[str, str]:
        bucket = self._finals.get(self._seg_id)
        if bucket:
            return self._merge(bucket)
        if self._partial_off >= 0 and self._seg_for_offset(self._partial_off) != self._seg_id:
            return "", ""
        return self._partial, self._partial_mt

    def take_sentence_flag(self) -> bool:
        with self._lock:
            return self._seg_id not in self._claimed and bool(self._finals.get(self._seg_id))

    def accept(self, samples: np.ndarray) -> str:
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        self._samples += arr.size
        seconds = arr.size / self._sr
        self._fed_s += seconds
        pause = self._pause_boundary
        if pause is not None and seconds:
            pause.observe(arr, seconds)
        try:
            self._stream.write(_to_pcm16(arr))
        except Exception as e:
            self.on_error(f"推送音频失败：{type(e).__name__}: {e}")
        with self._lock:
            commit = (
                pause is not None
                and self._commit_on_pause
                and pause.ready(
                    self._fed_s, self._partial_off, self._partial_end_s, self._partial, self._partial_mt,
                )
                and not self._finals.get(self._seg_id)
                and self._seg_for_offset(self._partial_off) == self._seg_id
            )
            self._snapshot = self._pair_locked()
            self._snapshot_is_final = bool(self._finals.get(self._seg_id)) and self._seg_id not in self._claimed
            self._snapshot_pause = 0
            if (pause is not None and self._snapshot[1] and 0 <= self._partial_off < self._partial_end_s
                    and not self._finals.get(self._seg_id)):
                self._snapshot_pause = pause.pause_ms(self._partial_end_s)
        if commit:
            pause.requested(self._fed_s)
            try:
                # 提交已送入的音频，定稿异步返回。后续音频仍沿用同一条流。
                if not self._stream.commit():
                    self._commit_on_pause = False
            except (AttributeError, RuntimeError, ValueError):
                self._commit_on_pause = False
        return self._snapshot[0]

    def take_final(self, seg_id: int) -> tuple[str, str] | None:
        """取真正的定稿。没到时由引擎用当前草稿占位并等待晚到回包。"""
        with self._lock:
            self._claimed.add(seg_id)
            items = self._finals.get(seg_id)
            if not items:
                return None
            src, dst = self._merge(items)
            end = self._ends.get(seg_id)
            last_start = max(off for off, _, _ in items)
            if end is not None and end > last_start:
                # 上一句真实的音频尾点可靠。下一句最早那版草稿的起点可能偏晚。
                self._handoff_s = end
            elif self._partial_off > last_start + 0.12 and self._partial:
                self._handoff_s = self._partial_off
            self._last_translation = dst
            return src, dst

    def result(self) -> str:
        """诊断工具同步查看原文，未定稿时只返回当前草稿。"""
        t0 = time.perf_counter()
        got = self.take_final(self._seg_id)
        with self._lock:
            out, self._last_translation = got if got is not None else self._pair_locked()
        self._decode_ms = (time.perf_counter() - t0) * 1000
        return out.strip()

    def take_translation(self) -> str:
        with self._lock:
            out = self._last_translation
            self._last_translation = ""
            return out

    def take_partial_translation(self) -> str:
        with self._lock:
            return self._partial_mt

    def take_aligned_partial(self) -> tuple[str, str]:
        """读取最近一次 accept 返回的同一个原译文快照。"""
        with self._lock:
            return self._snapshot

    @property
    def snapshot_is_final(self) -> bool:
        """这帧已拿到 SDK 定稿，引擎可直接走定稿发布。"""
        with self._lock:
            return self._snapshot_is_final

    def take_partial_pause(self) -> int:
        """和最近一次双语快照的音频尾点匹配的停顿毫秒数。"""
        with self._lock:
            return self._snapshot_pause

    @staticmethod
    def _join(parts: list[str]) -> str:
        """中文不加空格，英文要加（实现统一在 asr/base.join_text）。"""
        return join_text(parts)

    @property
    def last_decode_ms(self) -> float:
        return self._decode_ms

    def warmup(self, seconds: float = 0.0) -> float:
        return 0.0

    def close(self) -> None:
        """关闭。SDK 的 stop 在长会话后可能阻塞数秒，绝不能卡在主线程上。"""
        if self._closed:
            return
        self._closed = True
        rec, stream = self._rec, self._stream

        def _shutdown() -> None:
            try:
                rec.stop_continuous_recognition()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

        t = threading.Thread(target=_shutdown, name="azure-stop", daemon=True)
        t.start()
        t.join(timeout=1.5)


def build(cfg: AppConfig, on_error=None) -> AzureTranslateAsr:
    # 源语言取 azure.language，目标语言取面板的 target_lang —— 与原版
    # UpdateLanguage(lanFrom, lanTo) 的两个参数一一对应。
    source = (cfg.azure.language or "zh").strip()
    target = (cfg.mt.target_lang or "en").strip()
    if getattr(cfg, "mode", "interp") == "asr" and target == source:
        # 识别模式不要译文，但翻译接口要求 from≠to（面板在识别模式下会把两者设成一样）。
        # 随便给一个不同的目标语言占位，译文不会被使用。
        target = "zh" if not source.lower().startswith("zh") else "en"
    requested = int(getattr(cfg.vad, "cloud_silence_ms", 400) or 0)
    if source.lower() == "zh" and target.lower() == "en":
        base = _ZH_EN_SILENCE_MS
    else:
        base = 620 if source.lower().startswith(("zh", "yue", "ja", "ko")) else 750
    silence = min(1000, max(base, requested)) if requested else 0
    return AzureTranslateAsr(
        cfg.azure,
        source=source,
        target=target,
        on_error=on_error,
        phrases=cfg.azure.phrases,
        samplerate=cfg.audio.samplerate,
        segment_silence_ms=silence,
    )
