"""音频小工具：读音频文件、重采样、按帧切分。测试与文件回放共用。

重采样有两档：
  - `resample()`：**先抗混叠低通，再插值**。离线读文件、任何降采样都走这条。
  - `resample_linear()`：纯线性插值，只用于已低通过的信号或同采样率。

为什么不能直接用线性插值降采样：48 kHz 里的 10 kHz 成分，插值到 16 kHz 后会落在
6 kHz 上——听着多了一个音，识别模型看到的是被污染的频谱。这不是理论风险：
我们的 mp3 样本是 24 kHz，降采样时 8 kHz 以上全部会折回语音频段。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import numpy as np

# 常见但 libsndfile 解不了的容器：走 ffmpeg 抽音轨。
# 这几个后缀不是"支持列表"，而是"失败时值得再试一次"的提示。
_FFMPEG_EXTS = {".m4a", ".aac", ".mp4", ".m4v", ".mkv", ".mov", ".wma", ".webm", ".3gp"}


def _ffmpeg_exe() -> str | None:
    """找 ffmpeg：环境变量 → PATH → 随程序分发 → 常见安装位置。"""
    env = (os.environ.get("ECHOBRIDGE_FFMPEG") or "").strip()
    if env and Path(env).exists():
        return env
    found = shutil.which("ffmpeg")
    if found:
        return found
    here = Path(__file__).resolve()
    candidates = [
        here.parents[3] / "ffmpeg.exe",          # 放在项目根目录
        here.parents[3] / "tools" / "ffmpeg.exe",
        Path("C:/ffmpeg/bin/ffmpeg.exe"),
    ]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates += [
            Path(local) / "Microsoft" / "WinGet" / "Links" / "ffmpeg.exe",
            Path(local) / "Programs" / "ffmpeg" / "bin" / "ffmpeg.exe",
        ]
    for p in candidates:
        if p.exists():
            return str(p)
    return None


def _decode_with_ffmpeg(path: str | Path, target_sr: int) -> np.ndarray:
    """用 ffmpeg 解成 16k 单声道 float32 PCM。

    不落临时文件：直接 pipe 原始 PCM，避免大文件多写一遍盘。
    注意内存：一小时的音频约 230 MB（16k × f32），文件模式可接受，实时链路不走这里。
    """
    exe = _ffmpeg_exe()
    if not exe:
        raise RuntimeError(
            f"这个格式需要 ffmpeg 才能解码：{Path(path).suffix or path}\n"
            "两条路任选：\n"
            "  1) 装 ffmpeg 并放进 PATH（winget install Gyan.FFmpeg）；\n"
            "  2) 先转成 wav/mp3，例如 ffmpeg -i 输入.m4a -ar 16000 -ac 1 输出.wav"
        )
    cmd = [
        exe, "-v", "error", "-nostdin", "-i", str(path),
        "-f", "f32le", "-acodec", "pcm_f32le", "-ac", "1", "-ar", str(int(target_sr)),
        "-",
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)   # GUI 里别弹黑框
    proc = subprocess.run(cmd, capture_output=True, creationflags=flags)
    if proc.returncode != 0:
        detail = (proc.stderr or b"").decode("utf-8", "ignore").strip()[:300]
        raise RuntimeError(f"ffmpeg 解码失败（返回 {proc.returncode}）：{detail}")
    if not proc.stdout:
        raise RuntimeError("ffmpeg 没有输出音频：检查文件里是否只有视频轨或已损坏")
    return np.frombuffer(proc.stdout, dtype="<f4").astype(np.float32)


def load_audio(path: str | Path, target_sr: int = 16000) -> np.ndarray:
    """读音频文件 → 单声道 float32 @ target_sr。

    先让 libsndfile 读（wav / flac / ogg / mp3 / aiff）；读不了再试 ffmpeg
    （m4a / aac / mp4 / mkv / wma）。两条都不行就把两条的错误都报出来，
    而不是只说“不支持”。
    """
    path = Path(path)
    try:
        import soundfile as sf

        data, sr = sf.read(str(path), dtype="float32", always_2d=True)
        mono = data.mean(axis=1)
        if sr != target_sr:
            mono = resample(mono, sr, target_sr)
        return np.clip(mono, -1.0, 1.0).astype(np.float32)
    except Exception as sf_err:
        if path.suffix.lower() not in _FFMPEG_EXTS and _ffmpeg_exe() is None:
            raise
        try:
            return np.clip(_decode_with_ffmpeg(path, target_sr), -1.0, 1.0)
        except Exception as ff_err:
            raise RuntimeError(
                f"读不了这个音频文件：{path.name}\n"
                f"  libsndfile：{type(sf_err).__name__}: {sf_err}\n"
                f"  ffmpeg：{ff_err}"
            ) from ff_err


# 旧名字保留：CLI 与测试里已经这么叫了
load_wav = load_audio


def _lowpass(x: np.ndarray, sr: int, cutoff_hz: float, taps: int = 191) -> np.ndarray:
    """窗函数 sinc 低通。taps 取奇数，截止频率要低于目标奈奎斯特。"""
    taps = max(15, int(taps) | 1)
    fc = max(1e-6, min(0.49, cutoff_hz / sr))
    n = np.arange(taps, dtype=np.float64) - (taps - 1) / 2.0
    h = 2.0 * fc * np.sinc(2.0 * fc * n) * np.hamming(taps)
    h /= h.sum()
    y = np.convolve(x.astype(np.float64), h, mode="same")
    # 补偿群延迟：'same' 让输出滞后 (taps-1)/2 个输入样本
    d = (taps - 1) // 2
    if 0 < d < y.size:
        y = np.concatenate([y[d:], np.zeros(d, dtype=np.float64)])
    return y.astype(np.float32)


def resample(x: np.ndarray, sr_in: int, sr_out: int) -> np.ndarray:
    """带抗混叠的重采样。降采样先低通到 0.9×目标奈奎斯特，再线性插值。"""
    if sr_in == sr_out or x.size == 0:
        return np.asarray(x, dtype=np.float32)
    y = np.asarray(x, dtype=np.float32)
    if sr_out < sr_in:
        y = _lowpass(y, sr_in, 0.9 * sr_out / 2.0)
    return resample_linear(y, sr_in, sr_out)


def resample_linear(x: np.ndarray, sr_in: int, sr_out: int) -> np.ndarray:
    """线性插值重采样（无抗混叠）。只用于已低通过的信号或同采样率。"""
    if sr_in == sr_out or x.size == 0:
        return np.asarray(x, dtype=np.float32)
    n_out = int(round(x.size * sr_out / sr_in))
    xp = np.arange(x.size, dtype=np.float64)
    xq = np.linspace(0, x.size - 1, n_out, dtype=np.float64)
    return np.interp(xq, xp, x).astype(np.float32)


def blocks(x: np.ndarray, n: int):
    for i in range(0, x.size, n):
        yield x[i : i + n]
