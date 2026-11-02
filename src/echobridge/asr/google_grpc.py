"""Google Cloud Speech-to-Text **v2** gRPC 流式适配器。

为什么直接上 v2：
  - v1 的 WebSocket 端点（wss://.../Speech.StreamingRecognize）2026-10-30 实测已被
    Google 关闭——有效服务账号 token、v1/v1beta1、全球/区域端点全部返回 400。
  - v2 是当前唯一的正式流式通道，也只有 v2 提供 chirp_3 这类新模型。

实测差别（同一段中文会议音频，12.2s）：
    v2 + chirp_3        → "第二，隐患整改的完成率"   首条 partial 4.1s，partial 2 条
    v2 + long           → "第二，引患整改的完成率"   首条 partial 0.8s，partial 57 条
    v1 + latest_long    → "第二，引患整改的完成率"   （v1 已不可用）
  准确率和实时性在这里是硬取舍。默认取 chirp_3：会议字幕宁可慢几秒，也别把
  "隐患"写成"引患"；要更快就把 model 改 long。

v2 与 v1 的结构差异（记在这里省得翻文档）：
  - 请求必须带 recognizer 资源路径：projects/{project}/locations/{loc}/recognizers/_
    下划线 = 匿名默认识别器，不需要预先创建资源。
  - 语言是复数 language_codes。
  - 解码要显式给 explicit_decoding_config，或交给 auto_decoding_config 自动探测。
  - 首帧带 recognizer + streaming_config，后续帧只带 audio（不是 audio_content）。
  - v2 是区域化服务：chirp_3 只在 us / eu 可用，global 只认 long。

区域端点：location 不是 global 时走 {location}-speech.googleapis.com。
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time

import numpy as np

from ..config import AsrConfig, GoogleConfig
from .base import append_piece

# 语种映射。普通话必须写 cmn-Hans-CN——zh-CN 在 Google 上不是合法语言代码。
LOCALE = {
    "zh": "cmn-Hans-CN",
    "yue": "yue-Hant-HK",
    "en": "en-US",
    "ja": "ja-JP",
    "ko": "ko-KR",
    "fr": "fr-FR",
    "de": "de-DE",
    "es": "es-ES",
    "ru": "ru-RU",
}

# 单条 gRPC 流上限约 305s，提前重建，别等服务端硬断
STREAM_ROTATE_S = 280.0
SILENCE_POLL_S = 0.3


class GoogleGrpcAsr:
    name = "google"
    # 水位线是"按字符数"的，而云端会改写假设：句中硬切偶尔会漏一个字，
    # 所以主面板的「分段」秒数只对百度开放，这里保持按云端定稿切。
    # 服务端自己按语义断句；chirp_3 本来就不靠本地强切
    preferred_max_segment_s = 30.0

    def __init__(self, asr: AsrConfig, cfg: GoogleConfig, on_error=None) -> None:
        if not (cfg.service_account_file or cfg.access_token):
            raise RuntimeError(
                "Google v2 流式需要凭证：服务账号 JSON 路径，或一个 access token。\n"
                "服务账号：GCP → IAM 与管理 → 服务账号 → 密钥 → 添加密钥（JSON）。"
            )
        try:
            from google.cloud import speech_v2
        except ImportError as e:  # pragma: no cover
            raise RuntimeError(
                "缺少依赖：pip install google-cloud-speech\n"
                f"（{type(e).__name__}: {e}）"
            ) from e

        self.asr = asr
        self.cfg = cfg
        self.on_error = on_error or (lambda m: None)
        self._s2 = speech_v2
        self._project = self._resolve_project()
        self._location = (cfg.area or "us").strip()
        self._recognizer = (
            f"projects/{self._project}/locations/{self._location}/recognizers/_"
        )
        self._client = self._make_client()

        # 600 帧 ≈ 12 秒缓冲。实测 short@global 偶尔消费慢于实时，
        # 队列太小会丢音频（丢帧=丢内容），宁可多留点余量。
        self._q: queue.Queue = queue.Queue(maxsize=600)
        self._dropped = 0
        self._lock = threading.Lock()
        self._partial = ""
        self._final = ""
        # 已经上屏的 partial。Google 的假设会被模型反复改写，改短时字幕就缩回去，
        # 观感是"一直在闪"。这里记最长的版本，只允许向前不倒退。
        self._shown = ""
        # 非阻塞落句：`take_final` 交出的那一刻把这一段的文本记进 `_late`，
        # 之后云端再补的 final 一律按增量接在它后面，走 sink 原地改写。
        # 没有这套，落句之后到达的 final 会被 `reset()` 清掉——
        # 表现就是"最后一句永远不出"（原来走同步 `result()`，正是这个毛病）。
        self._seg = 0
        self._claimed: set[int] = set()
        self._late: dict[int, str] = {}
        self._sink = None
        self._alive = True
        self._decode_ms = 0.0
        self._last_partial_t = 0.0
        self._thread = threading.Thread(target=self._run, name="g-v2", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------------ 装配
    def _resolve_project(self) -> str:
        """项目 ID 决定 recognizer 路径，三个来源依次尝试。"""
        if (self.cfg.project or "").strip():
            return self.cfg.project.strip()
        path = (self.cfg.service_account_file or "").strip()
        if path and os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as f:
                    pid = json.load(f).get("project_id")
                if pid:
                    return str(pid)
            except Exception:
                pass
        raise RuntimeError(
            "拼不出 recognizer 路径，缺项目 ID。\n"
            "服务账号 JSON 里没有 project_id 时，请在设置里填「Google 项目 ID」。"
        )

    def _make_client(self):
        s2 = self._s2
        opts = None
        if self._location and self._location != "global":
            from google.api_core.client_options import ClientOptions

            opts = ClientOptions(api_endpoint=f"{self._location}-speech.googleapis.com")

        creds = None
        if self.cfg.service_account_file:
            from google.auth import load_credentials_from_file

            creds, _ = load_credentials_from_file(
                self.cfg.service_account_file.strip(),
                scopes=["https://www.googleapis.com/auth/cloud-platform"],
            )
        if creds is None:
            from google.oauth2.credentials import Credentials

            creds = Credentials(self.cfg.access_token.strip())
        return s2.SpeechClient(credentials=creds, client_options=opts)

    def _streaming_config(self):
        s2 = self._s2
        lang = (self.cfg.language or "zh").strip()
        conf = s2.RecognitionConfig(
            explicit_decoding_config=s2.ExplicitDecodingConfig(
                encoding=s2.ExplicitDecodingConfig.AudioEncoding.LINEAR16,
                sample_rate_hertz=16000,
                audio_channel_count=1,
            ),
            language_codes=[LOCALE.get(lang, lang)],
            model=self.cfg.model or "chirp_3",
            features=s2.RecognitionFeatures(enable_automatic_punctuation=True),
        )
        s2 = self._s2
        features = s2.StreamingRecognitionFeatures(interim_results=True)
        # 灵敏度选 SHORT：字能早几秒上屏。STANDARD 要等 utterance 说完，
        # 实测 32 秒的音频结果要到 34 秒才回来，直播场景不能接受。
        #
        # 但 SHORT 会把长句疯狂拆段：32.5 秒实测 **63 条 final**，内容是同一句的
        # 逐版改写（`But let me just set.` → `set the record.` → `set the record straight.`），
        # 每片还被 enable_automatic_punctuation 补一个句号。
        # 这些"句号"不是句子边界，所以 `capabilities.GOOGLE_CHUNK` 把 `punct_end`
        # 关掉了——引擎不按它落句，句界交给本地 VAD / max_segment_s。
        # 两件事必须一起用：只调灵敏度会碎，只关 punct_end 会拖。
        try:
            features.endpointing_sensitivity = (
                s2.StreamingRecognitionFeatures.EndpointingSensitivity
                .ENDPOINTING_SENSITIVITY_SHORT
            )
        except AttributeError:  # 老版本 SDK 没这个枚举，退回默认
            pass
        return s2.StreamingRecognitionConfig(config=conf, streaming_features=features)

    def _requests(self, deadline: float):
        """首帧带配置，之后只喂音频；到点结束生成器让外层重建流。"""
        s2 = self._s2
        yield s2.StreamingRecognizeRequest(
            recognizer=self._recognizer,
            streaming_config=self._streaming_config(),
        )
        while self._alive and time.perf_counter() < deadline:
            try:
                chunk = self._q.get(timeout=SILENCE_POLL_S)
            except queue.Empty:
                continue  # 静音不算错误，保持流开着
            if chunk is None:
                return
            # 攒几帧一起发：逐帧 send 在高频调用下会形成背压，队列越堆越满。
            # 合并到 ~100ms 一包，gRPC 往返次数降到 1/5，实测不再丢帧。
            pieces = [chunk]
            while len(pieces) < 5:
                try:
                    more = self._q.get_nowait()
                except queue.Empty:
                    break
                if more is None:
                    break
                pieces.append(more)
            arr = np.clip(np.concatenate(pieces).astype(np.float32).reshape(-1), -1.0, 1.0)
            if arr.size == 0:
                continue
            yield s2.StreamingRecognizeRequest(
                audio=(arr * 32767.0).astype("<i2").tobytes()
            )

    # ------------------------------------------------------------------ 线程
    def _run(self) -> None:
        while self._alive:
            deadline = time.perf_counter() + STREAM_ROTATE_S
            try:
                for resp in self._client.streaming_recognize(requests=self._requests(deadline)):
                    self._consume(resp)
            except Exception as e:
                if not self._alive:
                    return
                msg = str(e)
                hint = ""
                if "400" in msg and "model" in msg and "does not exist" in msg:
                    hint = (
                        f"｜模型 {self.cfg.model} 在 {self._location} 不可用："
                        "chirp_3 用 us/eu，global 只能填 long"
                    )
                elif "401" in msg or "403" in msg:
                    hint = "｜权限不足：确认服务账号有 Cloud Speech Client 角色"
                elif "timed out" in msg.lower() or "unavailable" in msg.lower():
                    hint = "｜连不上 Google，国内需代理"
                self.on_error(f"Google v2 流式中断：{type(e).__name__}: {msg[:160]}{hint}")
                time.sleep(0.5)  # 坏网络下别疯狂重连

    def _consume(self, resp) -> None:
        """消费一个 response。

        **一个 response 里常常带两条 result**：一条 `stability≈0.9` 的
        累积全文（"But let me just set the record"），一条 `stability≈0.01`
        的新增片段（" straight."）。原来逐条覆盖 `_shown`，
        覆盖到最后剩下的就是最短那截——屏幕上出现 "white house. It's"
        这种从中间开始的句子，前面全丢了。

        所以：**同一个 response 里取最长的那条**（它就是这一帧最完整的假设）。
        final 也一样处理，避免把累积全文和片段一起追加进去。
        """
        results = list(resp.results)
        if not results:
            return

        def _text(r) -> str:
            try:
                return str(r.alternatives[0].transcript or "") if r.alternatives else ""
            except Exception:
                return ""

        finals = [r for r in results if r.is_final]
        if finals:
            text = max((_text(r) for r in finals), key=len)
            note: tuple[int, str] | None = None
            with self._lock:
                if text:
                    seg = self._seg
                    if seg in self._claimed:
                        # 这一段已经交出去了：只能当增量接在交付文本后面，
                        # 由 sink 去原地改写那一行。
                        merged = append_piece(self._late.get(seg, ""), text)
                        self._late[seg] = merged
                        note = (seg, merged)
                    else:
                        # **不能直接相加**：Google 的 final 自己不带前导空格，
                        # `record.` + `It is` 会粘成 `record.It is`。
                        # 英文句点后面没有空白，界面按句切块时就认不出句末，
                        # 一整段（好几句话）会并成一个块——这就是"最后索性不分了"。
                        self._final = append_piece(self._final, text)
                self._partial = ""
                self._shown = ""
            if note is not None and self._sink is not None:
                try:
                    self._sink(note[0], note[1], "")
                except Exception:
                    pass
            return

        text = max((_text(r) for r in results), key=len)
        with self._lock:
            # 只有「缩回去」才拦：新假设是旧假设的前缀，说明模型正在拆词重来
            if not (self._shown and len(text) < len(self._shown) and self._shown.startswith(text)):
                self._shown = text
            self._partial = self._shown
            now = time.perf_counter()
            if self._last_partial_t:
                self._decode_ms = (now - self._last_partial_t) * 1000
            self._last_partial_t = now

    # ------------------------------------------------------------------ 接口
    def bind_final_sink(self, cb) -> None:
        self._sink = cb

    def set_segment(self, seg_id: int) -> None:
        """引擎开新句：之后的 final 归属这一段。"""
        with self._lock:
            self._seg = int(seg_id)
            self._final = ""
            self._partial = ""
            self._shown = ""
            # `_late` 只在迟到改写时会用到，留最近 16 段足够；不回收会一直长
            if len(self._late) > 16:
                for k in sorted(self._late)[:-16]:
                    self._late.pop(k, None)

    def take_final(self, seg_id: int) -> tuple[str, str] | None:
        """非阻塞落句：交出现在能看到的全文，之后的 final 走 sink 原地改写。

        原来没有这个方法，引擎走同步 `result()`：它交完就清空，
        而 Google 的最后一片常常还在路上——那一片永远进不了屏幕。
        """
        with self._lock:
            text = self._display_locked().strip()
            self._final = ""
            self._partial = ""
            self._shown = ""
            self._claimed.add(seg_id)
            if not text:
                return None
            self._late[seg_id] = text
        return (text, "")

    def reset(self) -> None:
        with self._lock:
            self._final = ""
            self._partial = ""
            self._shown = ""
        self._last_partial_t = 0.0

    def _display_locked(self) -> str:
        """本段到目前为止的完整文本 = 已交付的 + 已定稿片段 + 当前句的临时结果。

        只回 `_partial` 会出一个很难看的现象：云端每定稿一个 utterance，
        `_partial` 就被清空，字幕从「各位同事，今天上午我们讨论三件事」直接
        缩回下一片的「第」——屏幕上的字反复被替换、闪现，直到整段读完才一次性补全。
        长文本朗读时这个现象最明显，因为一段里会切出十几个 utterance。

        接缝一律走 `append_piece`：Google 的片段之间没有空格也没有句界，
        直接用 `+` 拼，屏幕上既会粘词（`record.It`），界面也切不出句。
        """
        body = append_piece(self._final, self._partial)
        late = self._late.get(self._seg, "")
        if late:
            return append_piece(late, body)
        return body.strip()

    def accept(self, samples: np.ndarray) -> str:
        arr = np.asarray(samples, dtype=np.float32).reshape(-1)
        try:
            self._q.put_nowait(arr)
        except queue.Full:
            self._dropped += 1
            # 每帧都报会把字幕区刷满，只在开头和每 200 帧说一次
            if self._dropped == 1 or self._dropped % 200 == 0:
                self.on_error(f"Google v2 发送缓冲已满，累计丢弃 {self._dropped} 帧音频")
        with self._lock:
            return self._display_locked()

    def result(self) -> str:
        with self._lock:
            out = self._display_locked()
            self._final = ""
            self._partial = ""
            # `_shown` 必须一起清：它是"已上屏的最长假设"，
            # 留着的话下一段的第一个 partial 会被判成"缩回去了"而整条丢掉。
            self._shown = ""
        return out.strip()

    @property
    def last_decode_ms(self) -> float:
        return self._decode_ms

    def warmup(self, seconds: float = 0.0) -> float:
        return 0.0

    def close(self) -> None:
        self._alive = False
        try:
            self._q.put_nowait(None)
        except Exception:
            pass
        try:
            # v2 的 SpeechClient 同样没有 close()，通道在 transport 上
            self._client.transport.close()
        except Exception:
            pass


def build(cfg, on_error=None) -> GoogleGrpcAsr:
    return GoogleGrpcAsr(cfg.asr, cfg.google, on_error)
