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

import threading
import time

import numpy as np

from ..config import AppConfig, AzureConfig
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


class AzureTranslateAsr:
    """识别 + 翻译一体。原文走 accept/result，译文走 take_translation。"""

    name = "azure_translate"
    provides_translation = True  # 告诉引擎：译文我自己给，别派 mt 任务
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
        self._partial_mt = ""     # 中间译文：Azure 在 recognizing 事件里已经给了不完整的译文
        self._mt_delivered = ""   # 已经交给定稿的译文。Azure 的中间译文是**跨段累积**的，
                                  # 定稿时要用它剥出"这一句新增的部分"，否则每段都挂着全文译文
        self._last_translation = ""
        self._samples = 0
        self._sr = max(1, int(samplerate))
        self._fed_s = 0.0          # 已推给云端的音频秒数，用来给每句算音频起点
        self._decode_ms = 0.0
        self._closed = False
        # SDK 有个坑：收到一次 final 之后就不再发 recognizing（中间结果）。
        # 不重启会话，第一句之后的每句话都只会在整句读完时「一次性冒出来」。
        # 这里只记时间戳，真正的 stop/start 放到 accept() 里做（见 _maybe_rearm）。
        self._rearm_at = 0.0

        # —— 句子归属：每句一段音频，final 靠 offset 认领 ——
        self._seg_id = 0
        self._seg_start_s: dict[int, float] = {}
        self._finals: dict[int, list[tuple[float, str, str]]] = {}
        self._claimed: set[int] = set()   # 已被引擎取走过的句号
        self._sink = None                 # 迟到 final 的回调：cb(seg_id, 原文, 译文)

        cfg = SpeechTranslationConfig(subscription=az.api_key, region=az.region)
        cfg.speech_recognition_language = LOCALE.get(src, src)
        cfg.add_target_language(self.target_locale)
        # 云端断句阈值必须跟本地 VAD 对齐，否则云端先切一刀、本地后切一刀，
        # 一句话变成两个 final，落句只能拿到前半句（详见 engine._resolve_silence）。
        if segment_silence_ms > 0:
            try:
                cfg.set_property(
                    speechsdk.PropertyId.Speech_SegmentationSilenceTimeoutMs,
                    str(int(segment_silence_ms)),
                )
            except Exception as e:
                self.on_error(f"云端断句阈值设置失败（用默认 500ms）：{e}")

        self._stream = sp_audio.PushAudioInputStream()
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
            self._seg_id = int(seg_id)
            self._seg_start_s[self._seg_id] = self._fed_s
            if len(self._seg_start_s) > 96:
                for k in sorted(self._seg_start_s)[:-48]:
                    self._seg_start_s.pop(k, None)
                    self._finals.pop(k, None)
                    self._claimed.discard(k)

    def bind_final_sink(self, cb) -> None:
        """注册迟到 final 的回调（引擎落句时没等到、后来才到的那些）。"""
        self._sink = cb

    def _seg_for_offset(self, off_s: float) -> int:
        """按音频偏移找句子。offset 是这段语音在本会话音频流里的起点（秒）。"""
        for sid in sorted(self._seg_start_s, reverse=True):
            if off_s + 0.08 >= self._seg_start_s[sid]:
                return sid
        return self._seg_id

    def _pick_translation(self, tr) -> str:
        """从 `result.translations` 里取目标语言的译文。

        **不能只按 `self.target_locale` 取**：Azure 回这个字典的键并不总是
        我们设进去的那个串（实测 `add_target_language("zh-Hans")` 之后，
        `recognized` 里可能给 `zh-CN`，甚至给的是源语言那一条）。
        按 key 取不到就退回"第一个非空值"——我们只加了一个目标语言，
        字典里最多也就一两条，取错了比整句译文空白强。

        这条也是微软官方示例的写法：`for language, translation in result.translations.items()`。
        """
        try:
            tr = dict(tr or {})
        except Exception:
            return ""
        for key in (self.target_locale, self.target):
            if key and tr.get(key):
                return str(tr[key])
        for v in tr.values():
            if v:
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
            AzureTranslateAsr._join([end_piece(t) for _, _, t in ordered if t]),
        )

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
        with self._lock:
            self._partial = text
            if mt:
                self._partial_mt = mt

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
                if not dst:
                    # **recognized 事件里 Azure 基本不带译文**：草稿（recognizing）
                    # 一路都有，定稿却只回原文，主面板就成了"原文一块块长、译文整段空白"。
                    # 定稿这一刻用中间译文补上，但要**剥掉前面已经交付过的部分**：
                    # Azure 的中间译文是跨段累积的（本地切段它不认），
                    # 直接用会让第 1 段挂上最后一句的译文。
                    with self._lock:
                        mt = self._partial_mt.strip()
                        done = self._mt_delivered
                        if done and mt.startswith(done):
                            dst = mt[len(done) :].strip()
                        else:
                            dst = mt
                        if mt:
                            self._mt_delivered = mt
                try:
                    off = float(evt.result.offset) / 1e7
                except Exception:
                    off = -1.0
                if off < 0:
                    with self._lock:
                        seg = self._seg_id
                else:
                    with self._lock:
                        seg = self._seg_for_offset(off)
                with self._lock:
                    if src or dst:
                        bucket = self._finals.setdefault(seg, [])
                        bucket.append((off, src, dst))
                        full_src, full_dst = self._merge(bucket)
                    else:
                        full_src = full_dst = ""
                    self._partial = ""
                    if src or dst:
                        # 定稿了，但会话已经"哑"了：记下来让 accept() 去重启
                        self._rearm_at = time.perf_counter()
                    late = seg in self._claimed
                # 这一句引擎已经发过字幕了 → 迟到的新 final 直接回调去修正
                if late and self._sink and (full_src or full_dst):
                    try:
                        self._sink(seg, full_src, full_dst)
                    except Exception:
                        pass
            elif reason == sdk.ResultReason.NoMatch:
                with self._lock:
                    self._partial = ""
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
        with self._lock:
            self._partial = ""
            self._partial_mt = ""
            self._samples = 0

    def _display_locked(self) -> str:
        """本段到目前为止的完整原文 = 已定稿的几句 + 当前句的临时结果。

        只回 `_partial` 会导致：云端每定稿一句就把 `_partial` 清空，下一句的
        前几个字一来，字幕就从整段缩成这几个字——长段朗读时表现为反复闪现，
        直到整段结束、`take_final` 把桶里所有片段合并，全文才一次性出现。
        """
        bucket = self._finals.get(self._seg_id) or []
        done = self._merge(bucket)[0] if bucket else ""
        if self._partial:
            return join_text([done, self._partial])
        return done.strip()

    def _maybe_rearm(self, delay_s: float = 0.3) -> None:
        """定稿之后重启一次连续识别会话。

        Azure SDK 在收到 final 后就不再发 recognizing：不重启的话，第二句起
        没有任何中间结果，字幕只能等整句读完"一次性冒出来"。

        为什么放在 accept()：这里没有别的线程往音频流里写，stop 能在
        0.2–0.4 秒内排空；如果放在 SDK 回调里，别的线程还在推流，
        stop 会一直等，实测能卡十几秒。卡住的这段时间音频留在采集队列里，
        不会丢，只是 backlog 变大。
        """
        with self._lock:
            at = self._rearm_at
            if not at or time.perf_counter() - at < delay_s:
                return
            self._rearm_at = 0.0
        if self._closed:
            return
        try:
            self._rec.stop_continuous_recognition()
            self._rec.start_continuous_recognition()
        except Exception as e:
            self.on_error(f"重启识别会话失败：{type(e).__name__}: {e}")

    def accept(self, samples: np.ndarray) -> str:
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        self._samples += arr.size
        self._fed_s += arr.size / self._sr
        self._maybe_rearm()
        try:
            self._stream.write(_to_pcm16(arr))
        except Exception as e:
            self.on_error(f"推送音频失败：{type(e).__name__}: {e}")
        with self._lock:
            return self._display_locked()

    def take_final(self, seg_id: int) -> tuple[str, str] | None:
        """非阻塞取走某一句的 final。没有就返回 None。

        不 pop：这一句后续若还来 final（长句被云端切成几段），
        累积结果会通过 sink 回调去修正，不会丢。
        """
        with self._lock:
            self._claimed.add(seg_id)
            items = self._finals.get(seg_id) or []
            partial = self._partial.strip()
            partial_mt = self._partial_mt.strip()
            self._partial = ""
            self._partial_mt = ""
            if items:
                src, dst = self._merge(items)
                # **recognized 事件里 Azure 常常不给 translations**：草稿（recognizing）
                # 一路都有译文，定稿却只回原文。结果是原文一块块往上走、译文整段空白
                # （实测 azure_translate 32 秒：落句 8 条，定稿译文 0 条）。
                # 拿同一时刻的中间译文兜底——它就是这一段到目前为止的译文。
                if not dst:
                    dst = partial_mt
                if dst:
                    self._last_translation = dst
                return src, dst
            # 一句都没定稿就收句了：用最后那片临时结果顶上，别让整句丢掉
            if partial:
                if partial_mt:
                    self._last_translation = partial_mt
                return partial, partial_mt
            return None

    def result(self) -> str:
        """同步取本句原文（非阻塞）。保留给引擎的通用路径与工具脚本。"""
        t0 = time.perf_counter()
        got = self.take_final(self._seg_id)
        self._decode_ms = (time.perf_counter() - t0) * 1000
        if got is not None:
            self._last_translation = got[1]
            return got[0].strip()
        with self._lock:
            out = self._partial
            self._partial = ""
            self._last_translation = self._partial_mt
            self._partial_mt = ""
        return out.strip()

    def take_translation(self) -> str:
        """取走本句译文（引擎每句只取一次）。"""
        with self._lock:
            out = self._last_translation
            self._last_translation = ""
        return out

    def take_partial_translation(self) -> str:
        """取当前这句的中间译文。**只读不清**。

        以前取走就清空 `_partial_mt`。但引擎是**每帧**都来取草稿的，
        取走之后这里就空了；等 `recognized` 想把这句的译文补进定稿时，
        `_partial_mt` 早已被取光——主面板"原文一块块长、译文整段空白"
        就是这么来的（实测 32 秒：草稿 53 条，定稿译文 0 条）。

        草稿是**覆盖**语义，不是消费语义：engine 那边有
        `mt != seg.last_draft_mt` 去重，不清空也不会重复发。
        """
        with self._lock:
            return self._partial_mt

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
    silence = int(getattr(cfg.vad, "cloud_silence_ms", 400) or 0)
    return AzureTranslateAsr(
        cfg.azure,
        source=source,
        target=target,
        on_error=on_error,
        phrases=cfg.azure.phrases,
        samplerate=cfg.audio.samplerate,
        segment_silence_ms=silence,
    )
