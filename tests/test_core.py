"""核心逻辑单测：不依赖模型、不依赖声卡，纯合成信号。

跑法：.venv\\Scripts\\python.exe -m pytest -q
"""

from __future__ import annotations

import time

import numpy as np
import pytest

from echobridge.audio.vad import EnergyVad
from echobridge.config import AppConfig, VadConfig
from echobridge.engine import stable_prefix


def tone(ms: int, amp: float, sr: int = 16000) -> np.ndarray:
    n = int(sr * ms / 1000)
    t = np.arange(n) / sr
    return (amp * np.sin(2 * np.pi * 440 * t)).astype(np.float32)


def silence(ms: int, sr: int = 16000) -> np.ndarray:
    return np.zeros(int(sr * ms / 1000), dtype=np.float32)


def run_vad(blocks: list[np.ndarray]) -> list[tuple[float, str]]:
    vad = EnergyVad(VadConfig(), block_ms=20)
    events = []
    now = 0.0
    for b in blocks:
        now += 0.02
        r = vad.process(b, now)
        if r.started:
            events.append((round(r.onset_t, 2), "start"))
        if r.ended:
            events.append((round(r.end_t, 2), "end"))
    return events


def test_vad_finds_two_utterances():
    sig = np.concatenate([silence(1000), tone(1000, 0.12), silence(900), tone(1000, 0.12), silence(900)])
    blocks = [sig[i : i + 320] for i in range(0, sig.size, 320)]
    ev = run_vad(blocks)
    kinds = [k for _, k in ev]
    assert kinds == ["start", "end", "start", "end"], ev
    starts = [t for t, k in ev if k == "start"]
    ends = [t for t, k in ev if k == "end"]
    assert abs(starts[0] - 1.0) < 0.12, starts
    assert abs(ends[0] - 2.0) < 0.12, ends


def test_vad_ignores_quiet_noise():
    sig = np.concatenate([tone(1500, 0.002), silence(500), tone(1500, 0.002)])
    blocks = [sig[i : i + 320] for i in range(0, sig.size, 320)]
    assert run_vad(blocks) == []


@pytest.mark.parametrize(
    "text,expect",
    [
        # 中文：末尾 2 字可能被改写，只取前段
        ("我们今天讨论三个问题", "我们今天讨论三个"),
        ("", ""),
        ("好的", ""),
        # 英文：末尾 1 个词可能被改写
        ("the quick brown fox jumps", "the quick brown fox"),
        ("yes", ""),
    ],
)
def test_stable_prefix(text, expect):
    assert stable_prefix(text) == expect


def test_engine_segments_without_asr():
    """用哑识别器验证：断句、事件顺序、线程协作是否成立。"""
    cfg = AppConfig()
    cfg.asr.provider = "null"
    cfg.mt.provider = "passthrough"

    events = []
    from echobridge.engine import Engine

    eng = Engine(cfg, events.append)
    eng.prepare()
    eng.start(capture=False)

    sig = np.concatenate([silence(600), tone(900, 0.12), silence(900), tone(900, 0.12), silence(900)])
    n = cfg.audio.block_frames
    for i in range(0, sig.size, n):
        eng.push(sig[i : i + n])
    deadline = time.time() + 4
    while time.time() < deadline and len([e for e in events if e.kind == "final"]) < 2:
        time.sleep(0.05)
    eng.stop()

    finals = [e for e in events if e.kind == "final"]
    # 哑识别器不产出文本，落句会被判为无意义而丢弃——这里验证的是"不崩、不卡"
    assert eng.error == ""
    assert all(e.kind in {"partial", "final", "translation", "draft_translation", "status", "error", "metric"} for e in events)
    assert len(events) > 0


class _EchoAsr:
    """会吐字的同步识别器：不联网，用来验证落句链路。"""

    name = "echo"

    def __init__(self) -> None:
        self.heard = 0

    def reset(self) -> None:
        pass

    def set_segment(self, _seg_id: int) -> None:
        pass

    def accept(self, samples: np.ndarray) -> str:
        self.heard += samples.size
        return "这是一句测试文本" if self.heard > 16000 * 0.3 else ""

    def result(self) -> str:
        return "这是一句测试文本" if self.heard > 16000 * 0.3 else ""

    @property
    def last_decode_ms(self) -> float:
        return 0.0


def test_stop_flushes_last_sentence():
    """说完立刻点停止：最后一句也必须落句，不能只剩半条 partial。

    原来 stop() 先 `_stop.set()` 再 join，消费线程立刻退出，
    正在说的那一句永远等不到 final，也就没有译文——用户是看得见的。
    """
    from echobridge.engine import Engine

    cfg = AppConfig()
    cfg.asr.provider = "null"
    cfg.mt.provider = "passthrough"
    events: list = []
    eng = Engine(cfg, events.append)
    eng.prepare()
    eng._asr = _EchoAsr()
    eng._translate = False
    eng.start(capture=False)

    sig = tone(1200, 0.12)
    n = cfg.audio.block_frames
    for i in range(0, sig.size, n):
        eng.push(sig[i : i + n])

    deadline = time.time() + 3
    while time.time() < deadline and not [e for e in events if e.kind == "partial"]:
        time.sleep(0.02)
    eng.stop()

    finals = [e for e in events if e.kind == "final"]
    assert finals, "停止时最后一句没有落句"
    assert finals[-1].text == "这是一句测试文本"


def test_dropped_frames_are_counted():
    """队列满必须记账：静默丢帧会让"少了几句"永远查不出来。"""
    from echobridge.engine import Engine

    cfg = AppConfig()
    cfg.asr.provider = "null"
    eng = Engine(cfg, lambda e: None)
    for _ in range(eng._q.maxsize):
        eng._q.put_nowait(np.zeros(cfg.audio.block_frames, dtype=np.float32))
    eng.push(np.zeros(cfg.audio.block_frames, dtype=np.float32))
    assert eng.dropped_frames == 1


class _AsyncAsr(_EchoAsr):
    """有 take_final 的识别器：落句时先交 None，真定稿晚一点通过 sink 回来。"""

    name = "async"

    def __init__(self) -> None:
        super().__init__()
        self.sink = None
        self.calls = 0

    def bind_final_sink(self, cb) -> None:
        self.sink = cb

    def set_segment(self, _seg_id: int) -> None:
        pass

    def take_final(self, _seg_id: int):
        self.calls += 1
        return None

    def result(self) -> str:
        raise AssertionError("有 take_final 时不该再走同步等待")


def test_engine_publishes_placeholder_then_rewrites_it():
    """主循环不能等定稿：先发占位，定稿到了原地改写同一条字幕。"""
    from echobridge.engine import Engine

    cfg = AppConfig()
    cfg.asr.provider = "null"
    cfg.mt.provider = "passthrough"
    events: list = []
    eng = Engine(cfg, events.append)
    eng.prepare()
    asr = _AsyncAsr()
    eng._asr = asr
    asr.bind_final_sink(eng._on_asr_final)   # prepare() 已经跑过，手动接线
    eng._translate = False
    eng.start(capture=False)

    sig = tone(1200, 0.12)
    n = cfg.audio.block_frames
    for i in range(0, sig.size, n):
        eng.push(sig[i : i + n])

    deadline = time.time() + 3
    while time.time() < deadline and not [e for e in events if e.kind == "final"]:
        time.sleep(0.02)
    first = [e for e in events if e.kind == "final"]
    assert first and first[0].meta.get("placeholder") is True
    assert asr.calls >= 1

    seg = first[0].seg_id
    asr.sink(seg, "完整的一句话。", "")
    deadline = time.time() + 2
    while time.time() < deadline and not [
        e for e in events if e.kind == "final" and e.text == "完整的一句话。"
    ]:
        time.sleep(0.02)
    eng.stop()

    rewrites = [e for e in events if e.kind == "final" and e.text == "完整的一句话。"]
    assert rewrites, "迟到定稿没有改写占位字幕"
    assert rewrites[-1].seg_id == seg
    assert not rewrites[-1].meta.get("placeholder")


def test_frames_carry_seq_and_capture_time():
    """队列里必须是带序号和采集时刻的帧，不是裸数组。

    序号用来判断「晚到的是补发帧还是新帧」，采集时刻用来算真实的采集滞后；
    只传裸数组时这两件事都只能靠猜。
    """
    from echobridge.audio.frame import Frame
    from echobridge.engine import Engine

    cfg = AppConfig()
    cfg.asr.provider = "null"
    eng = Engine(cfg, lambda e: None)
    eng.push(tone(80, 0.12))

    f1 = eng._q.get_nowait()
    f2 = eng._q.get_nowait()
    assert isinstance(f1, Frame) and isinstance(f2, Frame)
    assert (f1.seq, f2.seq) == (1, 2)
    assert f1.t > 0 and f2.t >= f1.t
    assert f1.pcm.size == cfg.audio.block_frames


def test_capture_lag_is_measured():
    """采集 → 消费的滞后要能被量出来（这正是「说得越久越卡」的体温计）。"""
    from echobridge.engine import Engine

    cfg = AppConfig()
    cfg.asr.provider = "null"
    cfg.mt.provider = "passthrough"
    eng = Engine(cfg, lambda e: None)
    eng.prepare()
    eng._asr = _EchoAsr()
    eng._translate = False

    eng.push(tone(40, 0.12))
    time.sleep(0.35)                 # 故意压 350ms 再开消费者
    eng.start(capture=False)
    deadline = time.time() + 2
    while time.time() < deadline and eng._q.qsize() > 0:
        time.sleep(0.01)
    eng.stop()

    assert eng.lag_ms_max >= 250


def test_push_uses_block_clock_for_replay():
    """回放的时间戳按块推进：几毫秒灌完 1 秒音频，也不能把时序压扁。"""
    from echobridge.engine import Engine

    cfg = AppConfig()
    cfg.asr.provider = "null"
    eng = Engine(cfg, lambda e: None)
    eng.push(tone(200, 0.12))

    frames = []
    while not eng._q.empty():
        frames.append(eng._q.get_nowait())
    assert len(frames) >= 5
    step = frames[1].t - frames[0].t
    assert 0.018 <= step <= 0.022          # 20ms 一块
    assert frames[-1].t - frames[0].t >= 0.09


def test_resample_kills_alias_and_keeps_passband():
    """降采样必须先抗混叠：48k 的 10kHz 不能折回 6kHz 冒充语音。"""
    from echobridge.audio.util import resample, resample_linear

    sr = 48000
    t = np.arange(sr) / sr
    tone10k = (0.5 * np.sin(2 * np.pi * 10000 * t)).astype(np.float32)
    tone1k = (0.5 * np.sin(2 * np.pi * 1000 * t)).astype(np.float32)

    alias = float(np.sqrt(np.mean(resample_linear(tone10k, sr, 16000) ** 2)))
    clean = float(np.sqrt(np.mean(resample(tone10k, sr, 16000) ** 2)))
    assert clean < alias * 0.05            # 混叠被压掉 25 dB 以上

    ref = float(np.sqrt(np.mean(resample_linear(tone1k, sr, 16000) ** 2)))
    got = float(np.sqrt(np.mean(resample(tone1k, sr, 16000) ** 2)))
    assert abs(got - ref) / ref < 0.03     # 通带（1kHz）几乎不动


def test_load_audio_accepts_mp3_and_returns_16k_mono():
    """会议录音常见 24k/44.1k 立体声 mp3：要能直接读成 16k 单声道。"""
    from echobridge.audio.util import load_audio

    a = load_audio("samples/speech_zh.mp3", 16000)
    assert a.ndim == 1
    assert 11.0 <= a.size / 16000 <= 13.0
    assert np.isfinite(a).all()
    assert float(np.abs(a).max()) <= 1.0


def _run_noise(seconds: float, loud: bool):
    from echobridge.engine import Engine

    cfg = AppConfig()
    cfg.asr.provider = "null"
    cfg.mt.provider = "passthrough"
    events: list = []
    eng = Engine(cfg, events.append)
    eng.prepare()
    eng._asr = _EchoAsr()
    eng._translate = False
    eng._silent_hint_s = 0.2
    eng.start(capture=False)

    frame = tone(20, 0.12) if loud else np.zeros(cfg.audio.block_frames, dtype=np.float32)
    t0 = time.time()
    while time.time() - t0 < seconds:
        eng.push(frame)
        time.sleep(0.02)
    eng.stop()
    return [e for e in events if e.kind == "status" and e.text == "silent_capture"], cfg


def test_silent_capture_is_reported_once():
    """开了十几秒一句没听到：必须提示"可能选错端点/独占模式"，而且只提示一次。"""
    hints, cfg = _run_noise(1.6, loud=False)
    assert len(hints) == 1
    assert hints[0].meta["source"] == cfg.audio.source


def test_silent_capture_silent_when_audio_present():
    hints, _ = _run_noise(1.6, loud=True)
    assert hints == []


# ------------------------------------------------------------------ 设备选择（换机器不能靠名字全等）
def _dev(name: str, kind: str = "loopback", did: str | None = None):
    from types import SimpleNamespace

    return SimpleNamespace(name=name, id=did or name, isloopback=(kind == "loopback"))


def test_pick_device_matches_default_with_driver_suffix():
    """驱动名带后缀时也要选中：和原版 iTour 一样用双向包含。"""
    from echobridge.audio.devices import pick_device

    devs = [_dev("扬声器 (ToDesk Virtual Audio)"), _dev("扬声器 (Realtek(R) Audio)")]
    got = pick_device(devs, True, None, "扬声器 (Realtek(R) Audio)")
    assert "Realtek" in got.name          # 选中的是 Realtek，不是 ToDesk 虚拟声卡


def test_pick_device_bidirectional_contains():
    from echobridge.audio.devices import pick_device

    devs = [_dev("扬声器 (Realtek(R) Audio) 2- USB")]
    assert pick_device(devs, True, None, "扬声器") is not None
    devs2 = [_dev("Realtek High Definition Audio")]
    assert pick_device(devs2, True, None, "扬声器 (Realtek High Definition Audio)") is not None


def test_pick_device_explicit_beats_default():
    from echobridge.audio.devices import pick_device

    a, b = _dev("A"), _dev("B")
    assert pick_device([a, b], True, "B", "A").name == "B"


def test_pick_device_falls_back_to_first_same_kind():
    from echobridge.audio.devices import pick_device

    assert pick_device([_dev("扬声器 1"), _dev("扬声器 2")], True, None, None).name == "扬声器 1"
    assert pick_device([_dev("麦克风", "mic")], False, None, "不存在的名字").name == "麦克风"


# ------------------------------------------------------------------ ffmpeg 兜底（m4a/mp4 等）
def test_load_audio_uses_ffmpeg_for_containers_libsndfile_cannot_read(monkeypatch, tmp_path):
    import echobridge.audio.util as u

    fake = tmp_path / "会议录音.m4a"
    fake.write_bytes(b"not-really-audio")
    pcm = np.zeros(1600, dtype="<f4").tobytes()

    class _Proc:
        returncode = 0
        stdout = pcm
        stderr = b""

    monkeypatch.setattr(u, "_ffmpeg_exe", lambda: "ffmpeg")
    monkeypatch.setattr(u.subprocess, "run", lambda *a, **k: _Proc())

    out = u.load_audio(fake, 16000)
    assert out.size == 1600 and out.dtype == np.float32


def test_load_audio_without_ffmpeg_says_what_to_do(monkeypatch, tmp_path):
    import echobridge.audio.util as u

    fake = tmp_path / "会议录音.m4a"
    fake.write_bytes(b"not-really-audio")
    monkeypatch.setattr(u, "_ffmpeg_exe", lambda: None)

    with pytest.raises(RuntimeError) as ei:
        u.load_audio(fake, 16000)
    msg = str(ei.value)
    assert "ffmpeg" in msg and ("winget" in msg or "转成" in msg)


def test_load_audio_mp3_never_shells_out(monkeypatch):
    """能直接读的格式不要走外部进程——每次调用都起 ffmpeg 是浪费也是风险。"""
    import echobridge.audio.util as u

    monkeypatch.setattr(
        u.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该调 ffmpeg"))
    )
    out = u.load_audio("samples/speech_zh.mp3", 16000)
    assert out.size > 16000


# ---------------------------------------------------------------- 配置写盘护栏
def test_save_refuses_to_wipe_every_credential(tmp_path):
    """一份出厂默认的 AppConfig() 不许把带密钥的配置覆盖成空账号。

    事故现场：临时脚本用默认配置调了一次 save()，整份 config.json 变成空账号，
    而且没有任何报错——事后只能靠别处的备份找回。
    """
    p = tmp_path / "config.json"
    good = AppConfig()
    good.baidu.app_id, good.baidu.api_key, good.tencent.api_key = "1024", "k" * 20, "t" * 20
    good.save(p)
    before = p.read_text(encoding="utf-8")

    blank = AppConfig()
    with pytest.raises(RuntimeError) as ei:
        blank.save(p)
    assert "凭证" in str(ei.value)
    assert p.read_text(encoding="utf-8") == before, "被拦下时旧文件要原样不动"


def test_save_keeps_one_generation_and_allows_normal_edits(tmp_path):
    p = tmp_path / "config.json"
    cfg = AppConfig()
    cfg.baidu.app_id, cfg.baidu.api_key = "1024", "k" * 20
    cfg.save(p)
    first = p.read_text(encoding="utf-8")

    cfg.ui.overlay_rows = 3
    cfg.save(p)
    assert (tmp_path / "config.json.bak").read_text(encoding="utf-8") == first
    assert AppConfig.load(p).ui.overlay_rows == 3

    # 只清掉一项是正常操作（换账号），不该拦
    cfg.baidu.api_key = ""
    cfg.save(p)
    assert AppConfig.load(p).baidu.app_id == "1024"
