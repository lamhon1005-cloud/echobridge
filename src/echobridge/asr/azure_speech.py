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
from .link import PendingAudio, owner_of

MIN_SECONDS = 0.4

#: MAI 偏移倒退超过该毫秒数时，判定 SDK 底层发生重连导致 offset 归零。
MAI_OFFSET_RESET_DROP_MS = 5000.0
#: MAI 持续推送有效语音但无任何文本进展/定稿超过该秒数，判定服务端静默停流。
MAI_STALL_WATCHDOG_S = 10.0
#: 连续静音达到该毫秒数后清零有声停滞计数（说话已停，不算卡流）。
MAI_STALL_SILENCE_RESET_MS = 2500.0
#: 有效语音帧 RMS 门限（约 -46 dBFS），避免静音/保活帧触发停流看门狗。
MAI_VOICE_RMS_FLOOR = 0.005
#: 两次自动重建会话之间的最短冷却时间（秒）。
MAI_RECONNECT_COOLDOWN_S = 8.0
#: 后台重建期间保留的音频缓冲上限（3 秒 @ 16kHz 16-bit 单声道）。
MAI_RECONNECT_BUFFER_BYTES = 32000 * 3

#: MAI 中文定稿的兜底句末标点（`mai_finish`）。
#:
#: MAI 英文 `recognized` 标点完备；中文表现因语境而异——停顿清晰时多数自带标点，
#: 口语连说时整段定稿可能无标点。仅在真正 `recognized` 定稿末尾无标点时补 `。`，
#: 让下游 `sentence_state()` 看见句界并正常封口；绝不对未定稿草稿中途切分补标点。


#: 极保守短碎片阈值：仅当中文 `recognized` 定稿 `<=10` 字且末尾无句末标点时才暂挂，
#: 避免把明显没说完的短残片（如 `"所以我们说"` / `"朋友他"`）拆成孤立行；
#: 自带句末标点的完整短句（如 `"谎言是犯罪的手段。"` / `"朋友他。"`）直接放行。
MAI_FRAGMENT_MAX_CHARS = 10

#: 短碎片最多挂这么久（秒）。到了就当一条完整句段交出去，不无限等下一条。
MAI_FRAGMENT_HOLD_S = 1.2


def _is_cjk_text(text: str) -> bool:
    """这段文本是不是中文（含中英混排）。MAI 英文句段一律不合并、不补标点。"""
    return any("\u4e00" <= ch <= "\u9fff" for ch in (text or ""))


def mai_finish(text: str) -> str:
    """给 MAI 的一条中文定稿补句末标点；英文、已有标点的原样返回。

    不转调 `end_piece`：中英混排或数字结尾（如「目标定在3800」「这个词叫做the」）
    末字是 ASCII，`end_piece` 会补英文句点 `.`，后续句界判据会按英文假句点处理
    （`open_tail` 判未完）。已确认含中文时固定补中文 `。`，并穿透收尾引号检查。
    """
    t = (text or "").rstrip()
    if not t:
        return t
    # 英文/拉丁文本：MAI 自己给标点，一个字都不动。
    if not any("\u4e00" <= ch <= "\u9fff" for ch in t):
        return t
    tail = t.rstrip("\"'”’」』）)]】》")
    if not tail:
        return t
    # 已有句末标点，或段尾停在逗号/顿号/分号/冒号上：原样保留，不补出 "，。" / "。。"
    if tail[-1] in "。！？!?….，、；：,;:":
        return t
    return t + "。"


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
        self._phrases = [str(p).strip() for p in (phrases or ()) if str(p).strip()]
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
        self._auto_lang = not (az.language or "").strip()

        self._stream, self._rec = self._open_recognizer()

    def _open_recognizer(self, *, gen: int | None = None):
        """构造 PushAudioInputStream + SpeechRecognizer 并启动连续识别。"""
        speechsdk = self._sdk
        sp_audio = speechsdk.audio
        az = self.az
        model = self._model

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

        stream = sp_audio.PushAudioInputStream()
        audio_cfg = sp_audio.AudioConfig(stream=stream)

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

        rec = speechsdk.SpeechRecognizer(**kwargs)

        if self._phrases:
            try:
                g = speechsdk.PhraseListGrammar.from_recognizer(rec)
                for p in self._phrases:
                    g.addPhrase(p)
            except Exception as e:
                self.on_error(f"热词表设置失败（不影响识别）：{e}")

        self._bind_recognizer_events(rec, gen=gen)
        rec.start_continuous_recognition()
        return stream, rec

    def _bind_recognizer_events(self, rec, *, gen: int | None = None) -> None:
        rec.recognizing.connect(self._on_recognizing)
        rec.recognized.connect(self._on_recognized)
        rec.canceled.connect(self._on_canceled)
        if hasattr(rec, "session_stopped"):
            rec.session_stopped.connect(self._on_session_stopped)

    def _on_session_stopped(self, evt) -> None:
        pass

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
        self._draft_synthetic = False
        self._retired_draft_ids: deque[str] = deque(maxlen=64)
        self._handoff_ms: float | None = None
        #: 挂起中的极短无标点中文碎片（起始/结束/原文）与挂起时刻。
        self._held: tuple[float, float, str] | None = None
        self._held_at = 0.0
        # 偏移连续性与断流/静默停流自愈（在 super().__init__ 前初始化，兼容测试 mock）。
        self._closed = False
        self._samples = 0
        self._seg = 0
        self._offset_base = 0.0
        self._last_offset_ms = -1.0
        self._session_gen = 0
        self._reconnecting = False
        self._need_reconnect = False
        self._last_reconnect_t: float | None = None
        self._stalled_speech_ms = 0.0
        self._silent_run_ms = 0.0
        self._last_sdk_text = ""
        self._last_confirmed_end_ms: float | None = None
        self._recovery_trigger_ms = 0.0
        self._recovery_dropped_ms = 0.0
        self._await_recovery_text = False
        self._pending_reconnect = PendingAudio(max_bytes=MAI_RECONNECT_BUFFER_BYTES)
        super().__init__(az, on_error, model=MAI_SDK_MODEL)

    def _bind_recognizer_events(self, rec, *, gen: int | None = None) -> None:
        session_gen = self._session_gen if gen is None else gen

        def _guard(fn):
            def _wrapped(evt):
                if session_gen != self._session_gen:
                    return
                fn(evt)
            return _wrapped

        rec.recognizing.connect(_guard(self._on_recognizing))
        rec.recognized.connect(_guard(self._on_recognized))
        rec.canceled.connect(_guard(self._on_canceled))
        if hasattr(rec, "session_stopped"):
            rec.session_stopped.connect(_guard(self._on_session_stopped))

    def _abs_mai_offset_locked(
        self, raw_ms: float, dur_ms: float = 0.0, *, advance_last: bool = True
    ) -> float:
        """把 MAI 的 SDK 偏移换算为本场连续毫秒。

        Azure Speech SDK 底层自动重连后 `result.offset` 会归零重新计数；不补偿就会
        比当前 `_seg_marks` 小几十秒，导致后续所有定稿被 `_late_owner_locked` 判给
        早已关闭并移出 `_awaiting` 的历史旧段而静默丢失。
        """
        if self._last_offset_ms >= 0 and raw_ms + MAI_OFFSET_RESET_DROP_MS < self._last_offset_ms:
            cur_mark = self._seg_marks.get(self._seg, 0.0)
            # `recognized` 到达时 `_sent_ms` 在句尾附近，减去句长后反推新流起点，
            # 并夹住不低于当前段起点，避免把刚重连的新句再判回旧段。
            est_base = max(0.0, self._sent_ms - raw_ms - dur_ms)
            min_base = max(0.0, cur_mark - raw_ms)
            new_base = max(self._offset_base, est_base, min_base)
            print(
                f"[azure_mai_sdk] 检测到 SDK 偏移归零（{self._last_offset_ms:.0f}→{raw_ms:.0f}ms），"
                f"基点对齐 {self._offset_base:.0f}→{new_base:.0f}ms",
                flush=True,
            )
            self._offset_base = new_base
        if advance_last:
            self._last_offset_ms = raw_ms
        return raw_ms + self._offset_base

    def set_segment(self, seg_id: int) -> None:
        with self._lock:
            self._seg = seg_id
            mark = self._sent_ms if self._handoff_ms is None else self._handoff_ms
            self._seg_marks[seg_id] = mark
            self._handoff_ms = None
            # 无时间戳的活跃下一句草稿若先于上一段 take_final 到达，它的合成起点可能
            # 略早于交接点；前移对齐到新段起点，避免整句后续草稿被 _late_owner_locked 反锁。
            if (
                self._partial
                and self._draft_synthetic
                and not (self._draft_result_id and self._draft_result_id in self._retired_draft_ids)
                and self._draft_start_ms < mark
            ):
                self._draft_start_ms = mark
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
        raw_start_ms = float(getattr(result, "offset", 0) or 0) / 10000.0
        dur_ms = float(getattr(result, "duration", 0) or 0) / 10000.0
        result_id = getattr(result, "result_id", "")
        with self._lock:
            if text:
                self._note_recovered_text("partial", raw_start_ms, dur_ms)
            if text and text != self._last_sdk_text:
                self._last_sdk_text = text
                self._stalled_speech_ms = 0.0
            if result_id and result_id in self._retired_draft_ids:
                return
            if raw_start_ms <= 0.0:
                # MAI 的 recognizing 可以全段都没有 offset（即使 duration 非零）。按结果 ID
                # 保持草稿归属，且不让未退休草稿的合成起点落到当前活跃段起点之前。
                synthetic = True
                start_ms = (
                    self._draft_start_ms
                    if self._partial and self._draft_result_id == result_id
                    else self._sent_ms
                )
                cur_mark = self._seg_marks.get(self._seg)
                if cur_mark is not None and self._seg not in self._closed_segs and start_ms < cur_mark:
                    start_ms = cur_mark
            else:
                synthetic = False
                start_ms = self._abs_mai_offset_locked(raw_start_ms, dur_ms, advance_last=False)
            if text and self._late_owner_locked(start_ms) is None:
                self._draft_result_id = result_id
                self._draft_start_ms = start_ms
                self._draft_synthetic = synthetic
                self._partial = text

    def _on_recognized(self, evt) -> None:
        result = evt.result
        if result.reason != self._sdk.ResultReason.RecognizedSpeech:
            return
        text = (result.text or "").strip()
        if not text:
            return
        raw_start_ms = float(getattr(result, "offset", 0) or 0) / 10000.0
        dur_ms = float(getattr(result, "duration", 0) or 0) / 10000.0
        result_id = getattr(result, "result_id", "")
        with self._lock:
            self._stalled_speech_ms = 0.0
            self._last_sdk_text = ""
            start_ms = self._abs_mai_offset_locked(raw_start_ms, dur_ms, advance_last=True)
            end_ms = start_ms + dur_ms
            if dur_ms > 0:
                self._last_confirmed_end_ms = max(self._last_confirmed_end_ms or 0.0, end_ms)
            self._note_recovered_text("final", raw_start_ms, dur_ms)
            late_owner = self._late_owner_locked(start_ms)
            if result_id:
                self._retired_draft_ids.append(result_id)
            same_draft = (self._draft_result_id == result_id if result_id and self._draft_result_id
                          else self._draft_start_ms <= start_ms or self._draft_start_ms < end_ms)
            if same_draft:
                self._partial = ""
                self._draft_synthetic = False
            if late_owner is None:
                self._absorb_turn_locked(start_ms, end_ms, text)
                return
            confirmed = self._turn_history.setdefault(late_owner, {})
            confirmed[start_ms] = text
            full = join_text([confirmed[offset] for offset in sorted(confirmed)])
        if self._sink is not None:
            self._sink(late_owner, mai_finish(full), "")

    def _on_canceled(self, evt) -> None:
        super()._on_canceled(evt)
        cancellation = getattr(evt, "cancellation_details", None)
        if cancellation is None:
            return
        detail = f"{getattr(cancellation, 'code', '')} {getattr(cancellation, 'error_details', '')}"
        # 鉴权/区域/模型名错误是配置硬错误，不能无意义反复重连；瞬态断连/超时则触发自动重建。
        hard_error = any(
            k in detail
            for k in ("401", "Unauthorized", "AuthenticationFailure", "Forbidden", "Unknown speech.context.model.name")
        )
        with self._lock:
            if not self._closed and not hard_error:
                self._need_reconnect = True

    def _on_session_stopped(self, evt) -> None:
        with self._lock:
            if self._closed or self._reconnecting:
                return
            self._need_reconnect = True
        print("[azure_mai_sdk] 收到 session_stopped，准备后台重建会话", flush=True)

    def _start_reconnect(self, reason: str) -> None:
        threading.Thread(
            target=self._reconnect_worker, args=(reason,), name="mai-reconnect", daemon=True
        ).start()

    def _note_recovered_text(self, kind: str, offset: float, duration: float) -> None:
        if self._await_recovery_text:
            self._await_recovery_text = False
            print(f"[{time.strftime('%H:%M:%S')}] [azure_mai_sdk] recovered={kind} "
                  f"raw_offset_ms={offset:.0f} duration_ms={duration:.0f} "
                  f"audio_sent_ms={self._sent_ms:.0f}", flush=True)

    def _reconnect_worker(self, reason: str) -> None:
        detail = (f" trigger_audio_ms={self._recovery_trigger_ms:.0f} "
                  f"last_confirmed_end_ms={self._last_confirmed_end_ms}")
        print(
            f"[{time.strftime('%H:%M:%S')}] [azure_mai_sdk] 检测到{reason}，正在后台重建识别会话...{detail}",
            flush=True,
        )
        with self._lock:
            if self._closed:
                self._reconnecting = False
                return
            old_rec = getattr(self, "_rec", None)
            old_stream = getattr(self, "_stream", None)
            self._rec = None
            self._stream = None
            self._session_gen += 1
            gen = self._session_gen
            self._await_recovery_text = True

        for obj, method in ((old_rec, "stop_continuous_recognition"), (old_stream, "close")):
            if obj is not None:
                try:
                    getattr(obj, method)()
                except Exception:
                    pass

        if self._closed:
            with self._lock:
                self._reconnecting = False
            return

        new_stream = new_rec = None
        try:
            new_stream, new_rec = self._open_recognizer(gen=gen)
            # 先按 FIFO 补发重建期间已缓存的音频，再在锁内补齐尾巴并切换活跃流，避免帧乱序。
            buffered = self._pending_reconnect.take()
            total_bytes = 0
            for chunk in buffered:
                new_stream.write(chunk)
                total_bytes += len(chunk)

            with self._lock:
                if self._closed:
                    self._reconnecting = False
                    aborted = True
                else:
                    aborted = False
                    tail = self._pending_reconnect.take()
                    for chunk in tail:
                        new_stream.write(chunk)
                        total_bytes += len(chunk)
                    buf_ms = total_bytes / 32.0
                    coverage_end = self._sent_ms
                    dropped = self._pending_reconnect.dropped_ms - self._recovery_dropped_ms
                    self._stream = new_stream
                    self._rec = new_rec
                    self._offset_base = max(0.0, self._sent_ms - buf_ms)
                    self._last_offset_ms = -1.0
                    self._stalled_speech_ms = 0.0
                    self._silent_run_ms = 0.0
                    self._last_sdk_text = ""
                    self._reconnecting = False
            if aborted:
                for obj, method in ((new_rec, "stop_continuous_recognition"), (new_stream, "close")):
                    try:
                        getattr(obj, method)()
                    except Exception:
                        pass
                return
            print(
                f"[{time.strftime('%H:%M:%S')}] [azure_mai_sdk] 会话重建完成（补发 {total_bytes / 32.0:.0f}ms 音频，"
                f"基点 {self._offset_base:.0f}ms） coverage_end_ms={coverage_end:.0f} buffer_dropped_ms={dropped:.0f}",
                flush=True,
            )
        except Exception as e:
            for obj, method in ((new_rec, "stop_continuous_recognition"), (new_stream, "close")):
                if obj is not None:
                    try:
                        getattr(obj, method)()
                    except Exception:
                        pass
            with self._lock:
                self._reconnecting = False
                if not self._closed:
                    self._need_reconnect = True
            self.on_error(f"Azure MAI SDK 自动重连失败：{type(e).__name__}: {e}")

    def accept(self, samples: np.ndarray) -> str:
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        dur_ms = arr.size / 16.0
        rms = float(np.sqrt(np.mean(np.square(arr, dtype=np.float64)))) if arr.size else 0.0
        pcm = _to_pcm16(arr)
        now = time.perf_counter()
        spawn_reason = ""
        with self._lock:
            self._samples += arr.size
            self._sent_ms += dur_ms
            if rms >= MAI_VOICE_RMS_FLOOR:
                self._silent_run_ms = 0.0
                self._stalled_speech_ms += dur_ms
            else:
                self._silent_run_ms += dur_ms
                if self._silent_run_ms >= MAI_STALL_SILENCE_RESET_MS:
                    self._stalled_speech_ms = 0.0

            if not self._closed and not self._reconnecting:
                reason = ""
                if self._need_reconnect:
                    reason = "会话中断"
                elif self._stalled_speech_ms >= MAI_STALL_WATCHDOG_S * 1000.0:
                    reason = f"连续有声 {self._stalled_speech_ms / 1000.0:.1f}s 无识别输出"
                if reason and (
                    self._last_reconnect_t is None
                    or now - self._last_reconnect_t >= MAI_RECONNECT_COOLDOWN_S
                ):
                    self._reconnecting = True
                    self._need_reconnect = False
                    self._last_reconnect_t = now
                    self._stalled_speech_ms = 0.0
                    self._recovery_trigger_ms = self._sent_ms
                    self._recovery_dropped_ms = self._pending_reconnect.dropped_ms
                    spawn_reason = reason

            if self._reconnecting:
                self._pending_reconnect.push(pcm)
                stream = None
            else:
                stream = getattr(self, "_stream", None)

        if spawn_reason:
            self._start_reconnect(spawn_reason)
        if stream is not None:
            try:
                stream.write(pcm)
            except Exception as e:
                self.on_error(f"推送音频失败：{type(e).__name__}: {e}")
                with self._lock:
                    if not self._closed:
                        self._need_reconnect = True
        with self._lock:
            return self._display_locked()

    # ------------------------------------------------------------ 极保守短碎片合并
    @staticmethod
    def _is_fragment(text: str) -> bool:
        """这条 SDK 句段是不是「极短且无句末标点的未完残片」。

        仅挂起 `<= MAI_FRAGMENT_MAX_CHARS`（10 字）且末尾不含句末标点的中文残片
        （如 `"所以我们说"`、`"朋友他"`）；自带句末标点的完整短句（如 `"谎言是犯罪的手段。"`、
        `"朋友他。"`）和更长的原生话轮一律直接放行，不破坏模型自身标点与分段。
        """
        t = (text or "").strip()
        if not t or len(t) > MAI_FRAGMENT_MAX_CHARS:
            return False
        tail = t.rstrip("\"'”’」』）)]】》")
        if not tail:
            return False
        return tail[-1] not in "。！？!?…"

    def _absorb_turn_locked(self, start_ms: float, end_ms: float, text: str) -> None:
        """收下一条 SDK 句段：仅极短无标点中文残片暂挂合并，其余原生话轮直接交付。"""
        # 已超时的旧碎片先放行，避免相隔很久后的下一句被硬粘到一起。
        self._flush_held_locked()
        if not _is_cjk_text(text):
            if self._held is not None:
                self._turns.append(self._held)
                self._held = None
            self._turns.append((start_ms, end_ms, text))
            return
        held_since = self._held_at if self._held is not None else 0.0
        if self._held is not None:
            h_start, h_end, h_text = self._held
            text = join_text([h_text, text])
            start_ms, end_ms = h_start, max(h_end, end_ms)
            self._held = None
        if self._is_fragment(text):
            self._held = (start_ms, end_ms, text)
            # 连续短碎片合并时保留首次挂起时刻，保证总等待不超过 MAI_FRAGMENT_HOLD_S。
            self._held_at = held_since or time.perf_counter()
            return
        self._turns.append((start_ms, end_ms, text))

    def _flush_held_locked(self, *, force: bool = False) -> bool:
        """挂起的短碎片到点（或被强制）就当一条完整句段交出去。"""
        if self._held is None:
            return False
        if not force and time.perf_counter() - self._held_at < MAI_FRAGMENT_HOLD_S:
            return False
        self._turns.append(self._held)
        self._held = None
        return True

    def _display_locked(self) -> str:
        if self._turns:
            return self._turns[0][2]
        # `_late_owner_locked` 只过滤属于旧段的残余草稿，绝不屏蔽已挂起的当前碎片。
        partial = "" if self._late_owner_locked(self._draft_start_ms) is not None else self._partial
        # 挂起中的碎片是**已定稿**的文本：屏幕上必须继续显示它，
        # 否则等下一条句段的这 1.2 秒里，这半句会凭空消失。
        if self._held is not None:
            return join_text([self._held[2], partial])
        return partial

    def take_sentence_flag(self) -> bool:
        with self._lock:
            self._flush_held_locked()
            return bool(self._turns)

    def take_final(self, seg_id: int) -> tuple[str, str] | None:
        with self._lock:
            self._closed_segs.add(seg_id)
            # 仅在没有待取完整句段时才强制放行挂起碎片，避免取上一句时误刷下一句的新碎片。
            if not self._turns:
                self._flush_held_locked(force=True)
            if not self._turns:
                if self._partial and self._draft_result_id:
                    self._retired_draft_ids.append(self._draft_result_id)
                return None
            start_ms, end_ms, text = self._turns.popleft()
            self._turn_history[seg_id] = {start_ms: text}
            self._handoff_ms = end_ms if end_ms > start_ms else self._sent_ms
            return mai_finish(text), ""

    def result(self) -> str:
        with self._lock:
            self._flush_held_locked(force=True)
            return join_text([turn[2] for turn in self._turns] + [self._partial])

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._held = None
            self._need_reconnect = False
            self._session_gen += 1
            rec = getattr(self, "_rec", None)
            stream = getattr(self, "_stream", None)
            self._rec = None
            self._stream = None
        for obj, method in ((rec, "stop_continuous_recognition"), (stream, "close")):
            if obj is not None:
                try:
                    getattr(obj, method)()
                except Exception:
                    pass


def build_mai_sdk(cfg: AppConfig, on_error=None) -> AzureMaiSdkAsr:
    region = cfg.azure_mai.sdk_region.strip().lower()
    if region not in MAI_SDK_REGIONS:
        raise ValueError("请填写受支持的 Azure MAI SDK 区域：" + " / ".join(MAI_SDK_REGIONS))
    lang = (cfg.azure.language or cfg.mt.source_lang or "zh").strip()
    az = AzureConfig(
        api_key=cfg.azure_mai.api_key.strip(),
        region=region,
        language=lang,
    )
    return AzureMaiSdkAsr(az, on_error)
