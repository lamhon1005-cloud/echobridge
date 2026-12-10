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

import math
import re
import threading
import time
from collections import deque
from collections.abc import Sequence
from difflib import SequenceMatcher

import numpy as np

from ..config import MAI_SDK_REGIONS, AppConfig, AzureConfig
from ..subtitle import strip_head
from .zh_boundary import word_boundaries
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

#: MAI 中文定稿的句末标点。**服务端不给**，本地补。
#:
#: 实测（`test video/quality_samples/zh-fin-120s.wav` 与 `speech_zh.wav`，
#: 2026-12-07）：中文 `recognized` 的全文**一个标点都没有**，而同一段音频的
#: 英文 `recognized` 标点齐全。中间结果（`recognizing`）里偶尔带标点，
#: 定稿反而全丢——所以不能靠"等它自己给"。
#:
#: 服务端开关逐个试过，**全部无效**：`OutputFormat.Detailed`、
#: `RequestPunctuationBoundary`、`RequestSentenceBoundary`、
#: `Speech_SegmentationStrategy=Semantic/Time`、`enable_dictation()`、
#: `PostProcessingOption`、词级时间戳、2.5 模型名（服务端报
#: `Unknown speech.context.model.name`）。换 region 也没用（其它三个区
#: 401，凭证只对 eastus2 有效）。
#:
#: 后果：中文一行 141 字没有句号，`sentence_state()` 恒为 `NONE`——
#: 字幕永不封口、译文按句对齐凑不齐句数，翻译层拿到的也是一整段没有句界的
#: 中文。补一个句末标点就能让整条链路重新看见句界（见 `mai_finish`）。


#: 多短的 SDK 句段算「没说完的碎片」。实测同一段 75 秒中文里，MAI 切出的
#: 句段长度是 4 / 12 / 17 / 40 / 71 / 90 / 141 字——前三个是半句
#: （"所以我刚才我们也讲就是说"），后面才是完整句子。20 字正好卡在两者之间。
MAI_FRAGMENT_MAX_CHARS = 20

#: 短碎片最多挂这么久（秒）。到了就当一条完整句段交出去，不无限等下一条。
#: 实测相邻句段的间隔在 0.4–1.5 秒之间，1.2 秒能覆盖绝大多数合并机会，
#: 又不至于让一句话的落句/译文明显变慢。
MAI_FRAGMENT_HOLD_S = 1.2

#: MAI 中译英阅读优先：字数/句数动态聚合与长连说软切参数。
MAI_ZH_GROUP_TARGET_CHARS = 36
MAI_ZH_GROUP_MAX_CHARS = 58
MAI_ZH_GROUP_MAX_SENTENCES = 5
MAI_ZH_GROUP_IDLE_S = 1.6
MAI_ZH_GROUP_MAX_HOLD_S = 5.5
MAI_SOFT_CUT_MIN_CHARS = 28
MAI_SOFT_CUT_TARGET_CHARS = 44
MAI_SOFT_CUT_HARD_CHARS = 60
MAI_SOFT_CUT_TAIL_GUARD = 6
MAI_BREATH_PAUSE_MS = 160.0

_MAI_ZH_SENT_END = re.compile(r"[。！？!?…]+[\"'”’」』）)\]】》]*")
_MAI_ZH_CLAUSE_START = re.compile(
    r"(?:你只要|我只要|是因为|我们之所以|他们之所以|大家之所以|我当然|我认为|我觉得|我相信|可是呢|但是呢|"
    r"可是|但是|不过|然而|所以|因此|于是|因为|之所以|如果|假如|要是|只要|哪怕|即便|"
    r"虽然|尽管|而且|并且|另外|此外|同时|其实|当然|也就是说|换句话说|再来|那么|那可是|"
    r"一方面|另一方面|首先|其次|最后)"
)
_MAI_DANGLING_BEFORE_COMMA = re.compile(
    r"(?:但是|可是|不过|然而|所以|因此|于是|因为|如果|假如|要是|虽然|尽管|而且|并且|另外|其实|当然|比如|例如|也就是说|换句话说)$"
)
_MAI_OPEN_END = re.compile(
    r"(?:就是说|也就是说|但是|可是|不过|因为|所以|如果|虽然|而且|并且|或者|以及|关于|对于|根据|按照|在.+之后)$"
)


def _is_cjk_text(text: str) -> bool:
    """这段文本是不是中文（含中英混排）。MAI 英文句段一律不合并、不补标点。"""
    return any("\u4e00" <= ch <= "\u9fff" for ch in (text or ""))


def _is_content_char(ch: str) -> bool:
    return ("\u4e00" <= ch <= "\u9fff") or ch.isalnum()


def _count_zh_sentences(text: str) -> int:
    t = (text or "").strip()
    if not t:
        return 0
    count = sum(1 for _ in _MAI_ZH_SENT_END.finditer(t))
    tail = _MAI_ZH_SENT_END.split(t)[-1].strip()
    if tail:
        count += 1
    return max(1, count)


def _should_punct_before_merge(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    tail = t.rstrip("\"'”’」』）)]】》")
    if not tail or tail[-1] in "。！？!?….，、；：,;:":
        return False
    if len(t) <= 12 or _MAI_OPEN_END.search(tail):
        return False
    return True


_MAI_OPEN_WORD = re.compile(r"[是在把被和与的了]$")
_MAI_PARALLEL = re.compile(r"仍然|依然|仍旧|既要|又要|既会|也会")


def _safe_weak_cut(text: str, pos: int) -> bool:
    # 语气词只降低弱切点的权重；SDK 的真句号始终优先。
    head, tail = text[:pos], text[pos:]
    if _MAI_OPEN_WORD.search(head) or _MAI_OPEN_END.search(head):
        return False
    if head.endswith("老") and tail.startswith("婆"):
        return False
    return not (head[-1:].isascii() and head[-1:].isalnum()
                and tail[:1].isascii() and tail[:1].isalnum())


def _pick_mai_zh_soft_cut(
    text: str,
    *,
    min_chars: int = MAI_SOFT_CUT_MIN_CHARS,
    soft_chars: int = MAI_SOFT_CUT_TARGET_CHARS,
    hard_chars: int = MAI_SOFT_CUT_HARD_CHARS,
    tail_guard: int = MAI_SOFT_CUT_TAIL_GUARD,
    pause_marks: Sequence[int] = (),
) -> int:
    """为 MAI 未落定稿的中文超长草稿挑一个稳定切点（0 表示暂不切）。"""
    if not _is_cjk_text(text) or len(text) < soft_chars or len(text) <= min_chars + tail_guard:
        return 0
    limit = min(len(text) - tail_guard, hard_chars)
    if limit < 22:
        return 0

    # 1. 句末标点优先：前面已有完整句且总长度达到软阈值。
    sent_ends = [m.end() for m in _MAI_ZH_SENT_END.finditer(text[:limit]) if m.end() >= 22]
    if sent_ends:
        return sent_ends[-1]

    valid_pauses = [p for p in pause_marks if min_chars <= p <= limit]
    # 排比开头可以稍早于字数目标；保住「你只要……仍然……仍然……」整体。
    comma_ends = []
    parallel = False
    for m in re.finditer(r"[，；,;]", text[:limit]):
        head = text[:m.start()]
        tail = text[m.end():]
        if _MAI_PARALLEL.match(tail) and _MAI_PARALLEL.search(head):
            parallel = True
            continue
        if m.end() >= min_chars and not _MAI_DANGLING_BEFORE_COMMA.search(head):
            comma_ends.append(m.end())
    if len(text) >= soft_chars + 4 and comma_ends and not parallel:
        return comma_ends[-1]

    if parallel or len(text) >= soft_chars + 6 or valid_pauses:
        lower = 12 if parallel else min_chars
        candidates = [m.start() for m in _MAI_ZH_CLAUSE_START.finditer(text)
                      if lower <= m.start() <= limit and _safe_weak_cut(text, m.start())]
        if candidates:
            near = [p for p in candidates if any(abs(p - mark) <= 6 for mark in valid_pauses)]
            return min(near or candidates, key=lambda p: abs(p - soft_chars))
    if len(text) >= soft_chars + 4 and comma_ends:
        return comma_ends[-1]

    hard = len(text) >= hard_chars + tail_guard
    if hard or (len(text) >= hard_chars - 6 and valid_pauses):
        # 裸气口和硬兜底前多留几个字，避免下一次停顿只剩一个短尾。
        limit = min(limit, len(text) - max(tail_guard, 10))
        target = valid_pauses[-1] if valid_pauses else limit
        # 气口来自异步 partial 的字符数，只能为附近的真实词界提供权重。
        boundaries = word_boundaries(text)
        candidates = [p for p in range(min_chars, limit + 1) if _safe_weak_cut(text, p)
                      and (boundaries is None or p in boundaries)]
        if candidates:
            return min(candidates, key=lambda p: (abs(p - target), -p))
        if hard:
            # 病理输入（如超长标识符）仍必须有界；优先使用可用词界。
            return limit
    return 0


def _strip_soft_prefix(committed: str, full: str) -> str:
    """从同一话轮后续草稿/定稿中剥掉已软提交的前缀，容忍少量同音字改写。"""
    def _clean_tail(s: str) -> str:
        return s.lstrip(" \t\r\n，,。；;、")

    committed = (committed or "").strip()
    full = (full or "").strip()
    if not committed:
        return full
    if not full:
        return ""
    if full.startswith(committed):
        return _clean_tail(full[len(committed):])
    stripped = strip_head(committed, full)
    if stripped != full:
        return _clean_tail(stripped)

    c_chars = [ch for ch in committed if _is_content_char(ch)]
    f_items = [(i, ch) for i, ch in enumerate(full) if _is_content_char(ch)]
    if not c_chars or not f_items:
        return full
    c_str = "".join(c_chars)
    f_str = "".join(ch for _, ch in f_items)

    if len(c_chars) >= 4:
        lo = max(0, len(c_chars) - 16)
        hi = min(len(f_items), len(c_chars) + 16)
        for k in (min(6, len(c_chars)), 4):
            if len(c_chars) < k:
                continue
            anchor = c_str[-k:]
            pos_in_f = f_str.find(anchor, lo, hi)
            if pos_in_f >= 0:
                end_idx = pos_in_f + k
                if SequenceMatcher(None, c_str, f_str[:end_idx], autojunk=False).ratio() >= 0.70:
                    cut_pos = f_items[end_idx - 1][0] + 1
                    return _clean_tail(full[cut_pos:])

        win = f_str[: min(len(f_str), len(c_chars) + 14)]
        matcher = SequenceMatcher(None, c_str, win, autojunk=False)
        blocks = [b for b in matcher.get_matching_blocks() if b.size > 0]
        if blocks:
            last = blocks[-1]
            est_end = min(len(f_items), last.b + last.size + max(0, len(c_chars) - (last.a + last.size)))
            if est_end > 0 and SequenceMatcher(None, c_str, f_str[:est_end], autojunk=False).ratio() >= 0.72:
                cut_pos = f_items[est_end - 1][0] + 1
                return _clean_tail(full[cut_pos:])

    if len(f_items) <= len(c_chars) + 2 and SequenceMatcher(None, c_str, f_str, autojunk=False).ratio() >= 0.72:
        return ""
    return full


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

    def __init__(self, az: AzureConfig, on_error=None, *, zh_reading_group: bool = False) -> None:
        self._turns: deque[tuple[float, float, str]] = deque()
        self._turn_history: dict[int, dict[float, str]] = {}
        self._draft_start_ms = -1.0
        self._draft_result_id = ""
        self._draft_synthetic = False
        self._retired_draft_ids: deque[str] = deque(maxlen=64)
        self._handoff_ms: float | None = None
        #: 挂起中的短碎片（起始/结束/原文）与挂起时刻。
        self._held: tuple[float, float, str] | None = None
        self._held_at = 0.0
        self._zh_reading_group = bool(zh_reading_group)
        self._held_sentences = 0
        self._held_last_t = 0.0
        self._last_partial_t = 0.0
        #: 同一话轮长连说软切的前缀与交接偏移，防止后续草稿/定稿重复或误判给已关闭旧段。
        self._soft_cut_rid = ""
        self._soft_cut_prefix = ""
        self._soft_cut_handoff_ms = 0.0
        # 下一话轮的 partial 可能先于旧话轮的 recognized。按 SDK ID 保存仍待剥离的前缀。
        self._pending_soft_prefixes: dict[str, tuple[str, float]] = {}
        self._soft_native_boundary: tuple[float, float] | None = None
        self._peak_db = -60.0
        self._pause_peak_db = -60.0
        self._breath_pause_ms = 0.0
        self._pause_marks: list[int] = []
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

    def _after_soft_boundary(self, start_ms: float) -> float:
        boundary = self._soft_native_boundary
        if boundary and boundary[0] <= start_ms < boundary[1]:
            return boundary[1]
        return start_ms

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
            if result_id and result_id in self._pending_soft_prefixes:
                # 这个话轮已有后继草稿；只等它的定稿，不再用过期草稿抢占显示行。
                return
            if result_id and self._soft_cut_rid and result_id != self._soft_cut_rid:
                self._pending_soft_prefixes[self._soft_cut_rid] = (
                    self._soft_cut_prefix, self._soft_cut_handoff_ms)
                if len(self._pending_soft_prefixes) > 12:
                    self._pending_soft_prefixes.pop(next(iter(self._pending_soft_prefixes)))
                self._soft_cut_rid = ""
                self._soft_cut_prefix = ""
                self._soft_cut_handoff_ms = 0.0
                self._pause_marks.clear()
            visible_text = text
            matched_soft = bool(self._soft_cut_prefix) and (
                (result_id and result_id == self._soft_cut_rid) or not self._soft_cut_rid
            )
            if matched_soft and visible_text:
                visible_text = _strip_soft_prefix(self._soft_cut_prefix, visible_text)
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
                start_ms = self._after_soft_boundary(start_ms)
                if matched_soft:
                    start_ms = max(start_ms, self._soft_cut_handoff_ms)
            if visible_text and self._late_owner_locked(start_ms) is None:
                self._draft_result_id = result_id
                self._draft_start_ms = start_ms
                self._draft_synthetic = synthetic
                self._partial = visible_text
                self._last_partial_t = time.perf_counter()
                if self._zh_reading_group and _is_cjk_text(visible_text):
                    self._maybe_soft_cut_locked()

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
            matched_soft = bool(self._soft_cut_prefix) and (
                (result_id and result_id == self._soft_cut_rid) or not self._soft_cut_rid
            )
            saved = self._pending_soft_prefixes.pop(result_id, None)
            if matched_soft:
                saved = (self._soft_cut_prefix, self._soft_cut_handoff_ms)
                self._soft_cut_rid = ""
                self._soft_cut_prefix = ""
                self._soft_cut_handoff_ms = 0.0
            if saved:
                prefix, handoff = saved
                text = _strip_soft_prefix(prefix, text)
                # 软切时的已送音频可以领先于 SDK 的真实句尾。这个区间内的
                # 下一句话在时间上已经排在该句之后，不能再按旧 mark 写回前行。
                if dur_ms > 0 and end_ms < handoff:
                    self._soft_native_boundary = (end_ms, handoff)
                start_ms = max(start_ms, handoff)
            elif raw_start_ms > 0:
                start_ms = self._after_soft_boundary(start_ms)
            end_ms = max(start_ms, end_ms)
            self._pause_marks.clear()
            late_owner = self._late_owner_locked(start_ms)
            if result_id:
                self._retired_draft_ids.append(result_id)
            same_draft = (self._draft_result_id == result_id if result_id and self._draft_result_id
                          else self._draft_start_ms <= start_ms or self._draft_start_ms < end_ms)
            if same_draft:
                self._partial = ""
                self._draft_synthetic = False
            if not text:
                return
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
                  f"last_confirmed_end_ms={self._last_confirmed_end_ms}") if self._zh_reading_group else ""
        stamp = f"[{time.strftime('%H:%M:%S')}] " if self._zh_reading_group else ""
        print(f"{stamp}[azure_mai_sdk] 检测到{reason}，正在后台重建识别会话...{detail}", flush=True)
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
            self._await_recovery_text = self._zh_reading_group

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
                    self._pending_soft_prefixes.clear()
                    self._soft_native_boundary = None
                    self._soft_cut_rid = ""
                    self._soft_cut_prefix = ""
                    self._soft_cut_handoff_ms = 0.0
                    self._pause_marks.clear()
                    self._breath_pause_ms = 0.0
                    self._reconnecting = False
            if aborted:
                for obj, method in ((new_rec, "stop_continuous_recognition"), (new_stream, "close")):
                    try:
                        getattr(obj, method)()
                    except Exception:
                        pass
                return
            coverage = (f" coverage_end_ms={coverage_end:.0f} buffer_dropped_ms={dropped:.0f}"
                        if self._zh_reading_group else "")
            print(
                (f"[{time.strftime('%H:%M:%S')}] " if self._zh_reading_group else "")
                + f"[azure_mai_sdk] 会话重建完成（补发 {total_bytes / 32.0:.0f}ms 音频，"
                f"基点 {self._offset_base:.0f}ms）{coverage}",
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
        db = 20.0 * math.log10(max(rms, 1e-7))
        pcm = _to_pcm16(arr)
        now = time.perf_counter()
        spawn_reason = ""
        with self._lock:
            self._samples += arr.size
            self._sent_ms += dur_ms
            self._peak_db = max(db, self._peak_db - 0.004 * dur_ms)
            if not self._breath_pause_ms:
                self._pause_peak_db = self._peak_db
            drop = 9.0 if self._breath_pause_ms else 12.0
            if self._pause_peak_db - db >= drop:
                self._breath_pause_ms += dur_ms
                if self._zh_reading_group and self._breath_pause_ms >= MAI_BREATH_PAUSE_MS and self._partial:
                    combined = self._combined_draft_locked()
                    if _is_cjk_text(combined):
                        mark = len(combined)
                        if mark >= MAI_SOFT_CUT_MIN_CHARS and (not self._pause_marks or self._pause_marks[-1] != mark):
                            self._pause_marks.append(mark)
                            if len(self._pause_marks) > 8:
                                del self._pause_marks[0]
                        self._maybe_soft_cut_locked()
            else:
                self._breath_pause_ms = 0.0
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

    def _combined_draft_locked(self) -> str:
        partial = "" if self._late_owner_locked(self._draft_start_ms) is not None else self._partial
        if self._held is not None:
            return join_text([self._held[2], partial])
        return partial

    def _maybe_soft_cut_locked(self) -> bool:
        """长连说未落定稿时，按句末/逗号/话语起点/本地气口软切已稳定前缀。"""
        if not self._partial or self._late_owner_locked(self._draft_start_ms) is not None:
            return False
        did_cut = False
        for _ in range(4):
            prefix_base = self._held[2] if self._held is not None else ""
            combined = join_text([prefix_base, self._partial]) if prefix_base else self._partial
            if not _is_cjk_text(combined):
                break
            cut = _pick_mai_zh_soft_cut(combined, pause_marks=self._pause_marks)
            if cut <= 0:
                break
            if prefix_base:
                sep_len = len(combined) - len(prefix_base) - len(self._partial)
                if cut <= len(prefix_base):
                    self._turns.append(self._held)
                    self._held = None
                    self._held_sentences = 0
                    shift = len(prefix_base) + sep_len
                    self._pause_marks = [m - shift for m in self._pause_marks if m > shift]
                    did_cut = True
                    continue
                consumed_len = max(0, cut - len(prefix_base) - sep_len)
                start_ms = self._held[0]
                self._held = None
                self._held_sentences = 0
            else:
                consumed_len = cut
                start_ms = self._draft_start_ms if self._draft_start_ms >= 0 else self._sent_ms
            commit_text = combined[:cut].strip()
            consumed_partial = self._partial[:consumed_len]
            if commit_text:
                self._turns.append((start_ms, self._sent_ms, commit_text))
            if consumed_partial:
                self._soft_cut_prefix = (
                    join_text([self._soft_cut_prefix, consumed_partial])
                    if self._soft_cut_prefix
                    else consumed_partial
                )
                self._soft_cut_rid = self._draft_result_id
                self._soft_cut_handoff_ms = self._sent_ms
            raw_rem = self._partial[consumed_len:]
            rem = raw_rem.lstrip(" \t\r\n，,。；;、")
            shift = cut + (len(raw_rem) - len(rem))
            self._partial = rem
            self._draft_start_ms = self._sent_ms
            self._pause_marks = [m - shift for m in self._pause_marks if m > shift]
            did_cut = True
        return did_cut

    # ------------------------------------------------------------ 短碎片合并 / 阅读优先聚合
    @staticmethod
    def _is_fragment(text: str) -> bool:
        """这条 SDK 句段是不是「明显没说完的短碎片」。

        只看两件事，都很保守：
        1. **够短**（`MAI_FRAGMENT_MAX_CHARS` 以内）。实测 MAI 把中文切成
           4 / 12 / 17 字的半句（"所以我刚才我们也讲就是说"、
           "我们在这个点我相信看这种市场评论的"），而正常一句是 40–141 字。
        2. **末尾不是句末标点**。MAI 中文定稿本来就不给标点，所以这一条几乎
           恒真；留着是为了不误伤 `朋友他。` 这种服务端自己给了句号的短句。
        """
        t = (text or "").strip()
        if not t or len(t) > MAI_FRAGMENT_MAX_CHARS:
            return False
        return t[-1] not in "。！？!?…"

    def _absorb_turn_locked(self, start_ms: float, end_ms: float, text: str) -> None:
        """收下一条 SDK 句段：短碎片先挂起，等下一条来了并成一条再交。

        **只挂中文短碎片**（英文 MAI 自带标点、句界可靠，一个字都不动）。
        阅读优先模式（`_zh_reading_group=True`）按字数与句数双预算聚合：
        短句可攒 3–5 句、中句 2–3 句、长句 1–2 句封段。
        """
        # 已超时的旧碎片先放行，避免相隔很久后的下一句被硬粘到一起。
        self._flush_held_locked()
        if not _is_cjk_text(text):
            if self._held is not None:
                self._turns.append(self._held)
                self._held = None
                self._held_sentences = 0
            self._turns.append((start_ms, end_ms, text))
            return
        if self._zh_reading_group:
            now = time.perf_counter()
            text_sents = _count_zh_sentences(text)
            held_since = 0.0
            if self._held is not None:
                h_start, h_end, h_text = self._held
                if len(h_text) + len(text) > MAI_ZH_GROUP_MAX_CHARS and len(h_text) >= 18:
                    self._turns.append(self._held)
                    self._held = None
                    self._held_sentences = 0
                else:
                    h_sep = mai_finish(h_text) if _should_punct_before_merge(h_text) else h_text
                    text = join_text([h_sep, text])
                    start_ms, end_ms = h_start, max(h_end, end_ms)
                    text_sents = self._held_sentences + text_sents
                    held_since = self._held_at
                    self._held = None
                    self._held_sentences = 0
            if len(text) >= MAI_ZH_GROUP_TARGET_CHARS or text_sents >= MAI_ZH_GROUP_MAX_SENTENCES:
                self._turns.append((start_ms, end_ms, text))
                self._held_sentences = 0
                return
            self._held = (start_ms, end_ms, text)
            self._held_sentences = text_sents
            self._held_at = held_since or now
            self._held_last_t = now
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
        if not force:
            now = time.perf_counter()
            if self._zh_reading_group:
                # 下一句正在说（存在活跃草稿）时不中途抽走 _held，避免原文跳行。
                if self._partial:
                    return False
                idle = now - max(self._held_last_t, self._last_partial_t)
                if idle < MAI_ZH_GROUP_IDLE_S and now - self._held_at < MAI_ZH_GROUP_MAX_HOLD_S:
                    return False
            elif now - self._held_at < MAI_FRAGMENT_HOLD_S:
                return False
        self._turns.append(self._held)
        self._held = None
        self._held_sentences = 0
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
            self._held_sentences = 0
            self._soft_cut_rid = ""
            self._soft_cut_prefix = ""
            self._soft_cut_handoff_ms = 0.0
            self._pause_marks.clear()
            self._breath_pause_ms = 0.0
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
    zh_reading_group = (
        cfg.mode == "interp"
        and lang == "zh"
        and (cfg.mt.target_lang or "").strip() not in ("", "zh")
    )
    return AzureMaiSdkAsr(az, on_error, zh_reading_group=zh_reading_group)
