"""音频设备枚举与选择（Windows WASAPI）。

要点：系统声音走 WASAPI 环回（loopback），等价于把"扬声器正在放的东西"当麦克风录。
这是会议/视频同传的主路径，也是原版 iTourTranslator 的核心采集方式。
"""

from __future__ import annotations

from dataclasses import dataclass

import soundcard as sc

from ..config import AudioConfig


@dataclass
class DeviceInfo:
    id: str
    name: str
    kind: str          # loopback | mic
    channels: int
    is_default: bool = False
    is_loopback: bool = True

    def label(self) -> str:
        tag = "系统声音" if self.kind == "loopback" else "麦克风"
        star = " ★" if self.is_default else ""
        return f"[{tag}] {self.name}{star}"


def _safe(fn, default):
    try:
        return fn()
    except Exception:
        return default


def list_devices() -> list[DeviceInfo]:
    """列出可用设备，环回在前（同传主用途）。"""
    out: list[DeviceInfo] = []
    default_spk = _safe(sc.default_speaker, None)
    default_mic = _safe(sc.default_microphone, None)

    for mic in _safe(lambda: sc.all_microphones(include_loopback=True), []) or []:
        is_lb = bool(getattr(mic, "isloopback", False))
        name = getattr(mic, "name", str(mic))
        out.append(
            DeviceInfo(
                id=str(getattr(mic, "id", name)),
                name=name,
                kind="loopback" if is_lb else "mic",
                channels=int(getattr(mic, "channels", 1) or 1),
                is_default=bool(
                    (is_lb and default_spk is not None and name == getattr(default_spk, "name", None))
                    or (not is_lb and default_mic is not None and name == getattr(default_mic, "name", None))
                ),
                is_loopback=is_lb,
            )
        )
    out.sort(key=lambda d: (d.kind != "loopback", not d.is_default, d.name))
    return out


def list_devices_threaded(timeout: float = 3.0) -> list[DeviceInfo]:
    """在独立线程里枚举设备。

    防御性设计：Qt 主线程的 COM 单元是 STA，而 soundcard 走 MTA，同线程里
    CoInitializeEx 可能失败；放到独立线程能避开这类邪门问题，超时也能兜住。
    """
    import threading

    box: dict[str, object] = {}

    def work() -> None:
        try:
            box["v"] = list_devices()
        except Exception as e:  # pragma: no cover - 设备异常直接透出
            box["e"] = e

    t = threading.Thread(target=work, name="enum-devices", daemon=True)
    t.start()
    t.join(timeout)
    if "e" in box:
        raise box["e"]  # type: ignore[misc]
    return box.get("v", [])  # type: ignore[return-value]


def _name_match(a: str, b: str) -> bool:
    """双向包含匹配：驱动名常带后缀/前缀（"扬声器" vs "扬声器 (Realtek(R) Audio)"）。

    原版 iTour 在麦克风与系统声音两条路径上也是这么比的（WinMM 显示名与设备名
    互相包含），只做全等匹配会在换了机器/驱动后突然选不中。
    """
    x, y = (a or "").strip().lower(), (b or "").strip().lower()
    if not x or not y:
        return False
    return x == y or x in y or y in x


def pick_device(devs, want_loopback: bool, wanted: str | None = None,
                default_name: str | None = None):
    """从设备列表里挑一个。纯函数，方便脱机测。

    顺序：用户显式指定 → 与默认设备同名 → 与默认设备名互相包含 → 同类第一个。
    """
    if wanted:
        for d in devs:
            if wanted in (getattr(d, "id", None), getattr(d, "name", None)):
                return d
        for d in devs:
            if wanted.lower() in str(getattr(d, "name", "")).lower():
                return d

    if want_loopback:
        cands = [d for d in devs if getattr(d, "isloopback", False)]
        if default_name:
            for d in cands:
                if getattr(d, "name", "") == default_name:
                    return d
            for d in cands:
                if _name_match(default_name, getattr(d, "name", "")):
                    return d
        return cands[0] if cands else None

    if default_name:
        mics = [d for d in devs if not getattr(d, "isloopback", False)]
        for d in mics:
            if getattr(d, "name", "") == default_name:
                return d
        for d in mics:
            if _name_match(default_name, getattr(d, "name", "")):
                return d
    for d in devs:
        if not getattr(d, "isloopback", False):
            return d
    return None


def resolve_device(cfg: AudioConfig):
    """按配置取一个 soundcard 麦克风对象。找不到就回退到默认设备。"""
    want_loopback = cfg.source == "loopback"
    devs = _safe(lambda: sc.all_microphones(include_loopback=True), []) or []

    default_name = None
    try:
        default = sc.default_speaker() if want_loopback else sc.default_microphone()
        default_name = getattr(default, "name", None)
    except Exception:
        default_name = None

    dev = pick_device(devs, want_loopback, cfg.device, default_name)
    if dev is not None:
        return dev
    if want_loopback:
        raise RuntimeError("没有可用的环回设备：请确认系统正在使用扬声器，且未被独占")
    raise RuntimeError("没有可用的麦克风设备")

