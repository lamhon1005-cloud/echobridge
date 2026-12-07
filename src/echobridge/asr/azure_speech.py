"""Azure Speech SDK 连续识别适配器：真正的流式，边讲边出字。

这是**原版 iTour 用的那条路**（反编译可见 `using Microsoft.CognitiveServices.Speech.Audio`
与 `AddPhraseListGrammar(List<LivePhrase>)`），对应 SDK 的：

    PushAudioInputStream  → 推 PCM
    SpeechRecognizer      → 连续识别
    PhraseListGrammar     → 热词表
    recognizing / recognized 事件 → 中间结果 / 定稿

只出原文，译文走 mt 层；要「识别+翻译一次完成」用 `azure_translate.py`。
（原来的 REST 分段版 `azure_fast` / `mai_batch` 已从工程移除：同传不需要分段。）
"""

from __future__ import annotations

import threading
import time
from collections import deque

import numpy as np

from ..config import MAI_SDK_REGIONS, AppConfig, AzureConfig
from .base import end_piece, join_text, merge_overlap
from .link import owner_of

MIN_SECONDS = 0.4


def _to_pcm16(chunk: np.ndarray) -> bytes:
    pcm = np.clip(np.asarray(chunk, dtype=np.float32).reshape(-1), -1.0, 1.0)
    return (pcm * 32767.0).astype("<i2").tobytes()


class AzureSpeechAsr:
    """把 SDK 的异步事件流，包装成本项目的同步 accept()/result() 接口。"""

    name = "azure_speech"
    preferred_max_segment_s = 20.0  # 流式不需要强制切句，SDK 自己会断

    def __init__(self, az: AzureConfig, on_error=None, phrases=None, *, model: str = "") -> None:
        try:
            import azure.cognitiveservices.speech as speechsdk
            from azure.cognitiveservices.speech import audio as sp_audio
        except ImportError as e:  # pragma: no cover
            raise RuntimeError(
                "缺少 Azure Speech SDK：pip install azure-cognitiveservices-speech"
            ) from e

        self._sdk = speechsdk
        if not az.api_key:
            raise RuntimeError("Azure 语音需要 API Key（Azure 门户该资源的 Keys and endpoint 页）")
        if not az.region:
            raise RuntimeError(
                "Speech SDK 需要区域（region），例如 swedencentral / eastasia。\n"
                "在 Azure 门户资源的「Keys and endpoint」页能看到「位置/区域」。\n"
                "只想填端点的话，改用「Azure 语音（分段，无需区域）」那个引擎。"
            )

        self.az = az
        self._model = model
        self.on_error = on_error or (lambda m: None)
        self._lock = threading.Lock()
        self._partial = ""
        self._finals: list[str] = []
        self._samples = 0
        self._decode_ms = 0.0
        self._closed = False
        # 同 azure_translate：final 之后 SDK 不再发 recognizing，要在 accept() 里重启会话
        self._rearm_at = 0.0
        # 非阻塞落句 + 按偏移归属：SDK 的 result.offset 是 100ns 刻度，
        # 我们每送一帧累加 _sent_ms，两头一对就能算出这句话属于哪一段。
        self._seg = 0
        self._sent_ms = 0.0
        self._offset_base = 0.0
        self._last_offset_ms = -1.0
        self._seg_marks: dict[int, float] = {}
        self._closed_segs: set[int] = set()
        self._late: dict[int, str] = {}
        self._sink = None

        cfg = speechsdk.SpeechConfig(subscription=az.api_key, region=az.region)
        if model:
            if not hasattr(type(cfg), "model"):
                raise RuntimeError("MAI 流式识别需要 Azure Speech SDK 1.52.0 或更新版本")
            cfg.model = model
        lang = (az.language or "").strip()
        self._auto_lang = not lang
        if lang:
            cfg.speech_recognition_language = self._to_locale(lang)
        # 字幕要原文，不要 SDK 帮忙加的口语修饰
        # Detailed 才带标点。用 Simple 时 result.text 是纯文本、标点全丢，
        # 实测同一段话出来是"各位同事今天上午我们讨论三件事"——字幕没法看。
        if not model:
            cfg.output_format = speechsdk.OutputFormat.Detailed
            cfg.request_word_level_timestamps = False
            for pid, val in (
                ("SpeechServiceResponse_RequestPunctuation", "true"),
                ("SpeechServiceResponse_RequestWordLevelTimestamps", "false"),
            ):
                if hasattr(speechsdk.PropertyId, pid):
                    cfg.set_property(getattr(speechsdk.PropertyId, pid), val)

        self._stream = sp_audio.PushAudioInputStream()
        audio_cfg = sp_audio.AudioConfig(stream=self._stream)

        kwargs = {"speech_config": cfg, "audio_config": audio_cfg}
        if self._auto_lang:
            # 不指定语言时开自动检测，否则 SDK 默认 en-US，中文会全错
            try:
                auto = speechsdk.AutoDetectSourceLanguageConfig(
                    languages=["zh-CN", "en-US", "ja-JP", "ko-KR"]
                )
                kwargs["auto_detect_source_language_config"] = auto
            except Exception:
                cfg.speech_recognition_language = "zh-CN"
                self._auto_lang = False

        self._rec = speechsdk.SpeechRecognizer(**kwargs)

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

    # ------------------------------------------------------------------ 事件
    @staticmethod
    def _to_locale(lang: str) -> str:
        # 与 capabilities.ASR_CAPS["azure_speech"].langs 对齐；
        # 少一个这里，界面上能选、SDK 却收到 "fr" 这种非法 locale 会直接报错。
        m = {
            "zh": "zh-CN", "en": "en-US", "yue": "zh-HK", "ja": "ja-JP", "ko": "ko-KR",
            "fr": "fr-FR", "de": "de-DE", "es": "es-ES", "ru": "ru-RU",
        }
        return m.get(lang.strip().lower(), lang)

    def _abs_offset(self, result) -> float:
        """把 SDK 偏移换算成「本会话第几毫秒的音频」。

        stop/start 重启后偏移会从头开始，所以偏移一旦大幅倒退就把基点挪到当前
        已送音频处——否则第二句会被判成第一句。
        """
        try:
            raw = float(getattr(result, "offset", 0) or 0) / 10000.0
        except Exception:
            raw = 0.0
        if self._last_offset_ms >= 0 and raw + 1000 < self._last_offset_ms:
            self._offset_base = max(0.0, self._sent_ms - raw)
        self._last_offset_ms = raw
        return raw + self._offset_base

    def _on_recognizing(self, evt) -> None:
        try:
            text = evt.result.text or ""
        except Exception:
            return
        with self._lock:
            self._partial = text
        self._decode_ms = 0.0

    def _on_recognized(self, evt) -> None:
        sdk = self._sdk
        note: tuple[int, str] | None = None
        try:
            if evt.result.reason == sdk.ResultReason.RecognizedSpeech:
                text = (evt.result.text or "").strip()
                with self._lock:
                    if text:
                        # 定稿后会话就哑了，交给 accept() 重启
                        # MAI 已实测同一会话连续返回多个句子，不套用旧模型重启逻辑。
                        if not getattr(self, "_model", ""):
                            self._rearm_at = time.perf_counter()
                        owner = self._seg
                        if self._seg_marks:
                            owner = owner_of(dict(self._seg_marks), self._abs_offset(evt.result))
                        if owner == self._seg and owner not in self._closed_segs:
                            self._finals.append(text)
                        else:
                            # 上一句的尾巴：累计到它自己名下，回调改写，不留给下一句
                            merged = merge_overlap(self._late.get(owner, ""), text)
                            self._late[owner] = merged
                            note = (owner, merged)
                    self._partial = ""
            elif evt.result.reason == sdk.ResultReason.NoMatch:
                # 静音或无有效语音：正常现象，不算错误
                with self._lock:
                    self._partial = ""
        except Exception as e:
            self.on_error(f"识别结果处理异常：{e}")
        if note is not None and self._sink is not None:
            try:
                self._sink(note[0], note[1], "")
            except Exception:
                pass

    def _on_canceled(self, evt) -> None:
        cancellation = evt.cancellation_details
        if cancellation.reason != self._sdk.CancellationReason.Error:
            return
        detail = cancellation.error_details or ""
        if self.az.api_key:
            detail = detail.replace(self.az.api_key, "***")
        hint = ""
        if "401" in detail or "Unauthorized" in detail:
            hint = "｜Key 或 region 与该资源不匹配"
        elif "1006" in detail or "Connection" in detail:
            hint = "｜网络无法到达 Speech 服务，检查代理或区域"
        if self._model:
            self.on_error(f"Azure MAI SDK 识别中断：{cancellation.code}{hint}")
        else:
            self.on_error(f"Azure 识别中断：{detail}{hint}")

    # ------------------------------------------------------------------ 接口
    def bind_final_sink(self, cb) -> None:
        self._sink = cb

    def set_segment(self, seg_id: int) -> None:
        with self._lock:
            self._seg = seg_id
            self._seg_marks[seg_id] = self._sent_ms
            self._closed_segs.discard(seg_id)
            if len(self._seg_marks) > 12:
                for k in sorted(self._seg_marks)[:-8]:
                    self._seg_marks.pop(k, None)
                    self._late.pop(k, None)

    def take_final(self, seg_id: int) -> tuple[str, str] | None:
        """非阻塞落句：立刻交出现在能看到的文本，真定稿到了走 sink 改写。

        原来 result() 要空等 1.6 秒等 final；等待期间音频主循环完全停摆，
        而且那一版结尾写的是未定义的 `out`，每次落句都抛 NameError——
        这个引擎实际上从来没有成功落过句。
        """
        with self._lock:
            text = self._display_locked().strip()
            self._finals = []
            self._partial = ""
            self._closed_segs.add(seg_id)    # 这一段已交出去：之后的定稿只能走回调
            if not text:
                return None
            self._late[seg_id] = text   # 迟到定稿以此为基准累加
        return (text, "")

    def reset(self) -> None:
        with self._lock:
            self._partial = ""
            self._finals = []
            self._samples = 0

    def _display_locked(self) -> str:
        """本段到目前为止的完整文本 = 已定稿的几句 + 当前句的临时结果。

        只回 `_partial` 时，云端每定稿一句就把它清空，屏幕上的字会缩回下一句的
        开头几个字（长段朗读时表现为反复"闪现"），直到整段结束才一次性补全。

        **每片定稿末尾补一个句号**：SDK 的 `recognized` 是"这一句说完了"，
        但它不给标点（`SpeechServiceResponse_RequestPunctuation` 设了不生效）。
        几片用空格拼起来就是一段没有句号的长文，界面切不出句——
        好几句话被塞进同一个块，这就是"Azure 整体输出的内容非常多"。
        """
        done = join_text([end_piece(t) for t in self._finals])
        if self._partial:
            return join_text([done, self._partial])
        return done

    def _maybe_rearm(self, delay_s: float = 0.3) -> None:
        """定稿之后重启一次连续识别会话（必须在本线程、没有并发写入时做）。"""
        with self._lock:
            at = self._rearm_at
            if not at or time.perf_counter() - at < delay_s:
                return
            self._rearm_at = 0.0
        self._rearm()

    def accept(self, samples: np.ndarray) -> str:
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        self._samples += arr.size
        self._sent_ms += arr.size / 16.0     # 16 kHz 单声道：每毫秒 16 个样本
        self._maybe_rearm()
        try:
            self._stream.write(_to_pcm16(arr))
        except Exception as e:
            self.on_error(f"推送音频失败：{type(e).__name__}: {e}")
        with self._lock:
            return self._display_locked()

    def result(self) -> str:
        """返回自上次 reset 以来的累积文本。

        和 azure_translate 同样的坑：英文长句的 final 到得晚，
        只等 0.8 秒会拿不到句尾。若 partial 比已落定的 final 更长，就用 partial。
        """
        t0 = time.perf_counter()
        deadline = t0 + 1.6
        while time.perf_counter() < deadline:
            with self._lock:
                if self._finals and not self._partial:
                    break
            time.sleep(0.02)

        with self._lock:
            finals = self._finals[:]
            self._finals = []
            partial = self._partial
            self._partial = ""

        if finals:
            # 末尾那片还没定稿的 partial 也要接上，否则一句长话会丢掉最后半句
            text = join_text(finals + ([partial] if partial else []))
        else:
            text = partial
        self._decode_ms = (time.perf_counter() - t0) * 1000
        # 重启不再放这里：定稿可能发生在句子中间（云端比本地 VAD 更早判停），
        # 由 accept() 里的 _maybe_rearm() 就近处理，句尾这里只负责收文本。
        return text.strip()

    @staticmethod
    def _all_cjk(parts: list[str]) -> bool:
        """中文句子之间不加空格，英文单词之间要加。"""
        sample = "".join(parts)[:20]
        if not sample:
            return True
        cjk = sum(1 for ch in sample if "\u4e00" <= ch <= "\u9fff")
        return cjk >= len(sample) * 0.5

    @property
    def last_decode_ms(self) -> float:
        return self._decode_ms

    def warmup(self, seconds: float = 0.0) -> float:
        return 0.0

    def _rearm(self) -> None:
        """一句话结束后重启连续识别会话。

        实测坑：SDK 在收到第一次 final 之后就不再发 recognizing 事件了。
        连续中文音频第二句起事件数为 0，字幕整段哑掉（不是网络问题，会话还在，
        只是不出中间结果）。stop/start 一次立刻恢复。
        放在 result() 末尾做：此时必然是句间静音，重启不会丢掉语音。
        """
        if self._closed:
            return
        try:
            self._rec.stop_continuous_recognition()
            self._rec.start_continuous_recognition()
        except Exception as e:
            self.on_error(f"重启识别会话失败：{type(e).__name__}: {e}")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._rec.stop_continuous_recognition()
        except Exception:
            pass
        try:
            self._stream.close()
        except Exception:
            pass


def build(cfg: AppConfig, on_error=None) -> AzureSpeechAsr:
    return AzureSpeechAsr(cfg.azure, on_error, phrases=cfg.azure.phrases)


MAI_SDK_MODEL = "mai-transcribe-2-streaming"


class AzureMaiSdkAsr(AzureSpeechAsr):
    name = "azure_mai_sdk"
    uses_server_turns = True
    keep_server_turn_open = True
    server_turn_grace_s = 3.0

    def __init__(self, az: AzureConfig, on_error=None) -> None:
        self._turns: deque[tuple[float, float, str]] = deque()
        self._turn_history: dict[int, dict[float, str]] = {}
        self._draft_start_ms = -1.0
        self._draft_result_id = ""
        self._retired_draft_ids: deque[str] = deque(maxlen=64)
        self._handoff_ms: float | None = None
        super().__init__(az, on_error, model=MAI_SDK_MODEL)

    def set_segment(self, seg_id: int) -> None:
        with self._lock:
            self._seg = seg_id
            self._seg_marks[seg_id] = self._sent_ms if self._handoff_ms is None else self._handoff_ms
            self._handoff_ms = None
            if len(self._seg_marks) > 12:
                oldest = next(iter(self._seg_marks))
                del self._seg_marks[oldest]
                self._closed_segs.discard(oldest)
                self._turn_history.pop(oldest, None)

    def reset(self) -> None:
        # 下一句的草稿可能已经到了，本地换段时保留 SDK 的结果。
        self._samples = 0

    def _late_owner_locked(self, start_ms: float) -> int | None:
        owner = owner_of(self._seg_marks, start_ms)
        if owner == self._seg and self._handoff_ms is not None and start_ms >= self._handoff_ms:
            return None
        return owner if owner in self._closed_segs else None

    def _on_recognizing(self, evt) -> None:
        result = evt.result
        text = (result.text or "").strip()
        start_ms = result.offset / 10000.0
        result_id = getattr(result, "result_id", "")
        with self._lock:
            if result_id and result_id in self._retired_draft_ids:
                return
            if not start_ms and not result.duration:
                # MAI 的 recognizing 可以全段都没有时间戳。按结果 ID 保持草稿归属，
                # 首次出现时记录音频位置，避免 offset=0 把后续草稿都归到第一段。
                start_ms = (self._draft_start_ms if self._partial and self._draft_result_id == result_id
                            else self._sent_ms)
            if text and self._late_owner_locked(start_ms) is None:
                self._draft_result_id = result_id
                self._draft_start_ms, self._partial = start_ms, text

    def _on_recognized(self, evt) -> None:
        result = evt.result
        if result.reason != self._sdk.ResultReason.RecognizedSpeech:
            return
        text = (result.text or "").strip()
        if not text:
            return
        start_ms = result.offset / 10000.0
        end_ms = start_ms + result.duration / 10000.0
        result_id = getattr(result, "result_id", "")
        with self._lock:
            late_owner = self._late_owner_locked(start_ms)
            if result_id:
                self._retired_draft_ids.append(result_id)
            same_draft = (self._draft_result_id == result_id if result_id and self._draft_result_id
                          else self._draft_start_ms <= start_ms or self._draft_start_ms < end_ms)
            if same_draft:
                self._partial = ""
            if late_owner is None:
                self._turns.append((start_ms, end_ms, text))
                return
            confirmed = self._turn_history.setdefault(late_owner, {})
            confirmed[start_ms] = text
            full = join_text([confirmed[offset] for offset in sorted(confirmed)])
        if self._sink is not None:
            self._sink(late_owner, full, "")

    def _display_locked(self) -> str:
        if self._turns:
            return self._turns[0][2]
        if self._late_owner_locked(self._draft_start_ms) is not None:
            return ""
        return self._partial

    def take_sentence_flag(self) -> bool:
        with self._lock:
            return bool(self._turns)

    def take_final(self, seg_id: int) -> tuple[str, str] | None:
        with self._lock:
            self._closed_segs.add(seg_id)
            if not self._turns:
                if self._partial and self._draft_result_id:
                    self._retired_draft_ids.append(self._draft_result_id)
                return None
            start_ms, end_ms, text = self._turns.popleft()
            self._turn_history[seg_id] = {start_ms: text}
            self._handoff_ms = end_ms if end_ms > start_ms else self._sent_ms
            return text, ""

    def result(self) -> str:
        with self._lock:
            return join_text([turn[2] for turn in self._turns] + [self._partial])


def build_mai_sdk(cfg: AppConfig, on_error=None) -> AzureMaiSdkAsr:
    region = cfg.azure_mai.sdk_region.strip().lower()
    if region not in MAI_SDK_REGIONS:
        raise ValueError("请填写受支持的 Azure MAI SDK 区域：" + " / ".join(MAI_SDK_REGIONS))
    az = AzureConfig(
        api_key=cfg.azure_mai.api_key.strip(),
        region=region,
        language=cfg.azure.language or cfg.mt.source_lang or "zh",
    )
    return AzureMaiSdkAsr(az, on_error)
