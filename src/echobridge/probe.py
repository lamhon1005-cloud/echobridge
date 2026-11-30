"""百度链路体检：token → 翻译 → 实时识别。

做成模块而不是一次性脚本，是为了让 `run.bat probe-baidu` 与界面共用同一份逻辑。
"""

from __future__ import annotations

import time

import numpy as np

from .asr.baidu_stream import BaiduRealtimeAsr
from .audio.util import blocks, load_wav
from .config import AppConfig
from .mt.baidu import BaiduTranslator


def hr(title: str) -> None:
    print(f"\n=== {title} ===", flush=True)


def run(wav: str = "samples/speech_zh.mp3", skip_asr: bool = False) -> int:
    cfg = AppConfig.load()
    if not cfg.baidu.ready():
        print("✗ 百度语音账号未配置，请到「设置 → 语音识别」选择「百度实时」填写。")
        return 2

    print(f"AppID {cfg.baidu.app_id}  Key {cfg.baidu.api_key[:4]}***{cfg.baidu.api_key[-4:]}")

    # ---------------- 1. token ----------------
    hr("1/3 取 access_token")
    try:
        from echobridge.baidu_auth import get_token, token_days_left

        t0 = time.perf_counter()
        tok = get_token(cfg.baidu)
        print(f"✓ 通过  {time.perf_counter()-t0:.0f} ms  token={tok[:8]}…  剩余 {token_days_left():.0f} 天")
    except Exception as e:
        print(f"✗ 失败：{type(e).__name__}: {e}")
        print("  常见原因：API Key / Secret Key 填反、应用未开通「语音技术」、账号未实名")
        return 2

    # ---------------- 2. 翻译 ----------------
    hr("2/3 百度翻译（独立账号）")
    if not cfg.fanyi.ready():
        print("－ 跳过：未填翻译 AppID / 密钥")
        print("  百度翻译要单独注册 fanyi-api.baidu.com，与智能云语音账号不通用。")
    else:
        tr = BaiduTranslator(cfg.mt, cfg.fanyi)
        for text in ("今天下午三点开安全例会。", "The rectification rate is below eighty percent."):
            try:
                t0 = time.perf_counter()
                out = tr.translate(text)
                print(f"✓ {time.perf_counter()-t0:.0f} ms  {text}  →  {out}")
            except Exception as e:
                print(f"✗ {type(e).__name__}: {e}")

    # ---------------- 3. 实时识别 ----------------
    if skip_asr:
        return 0

    hr("3/3 百度实时识别（按实时速度灌音）")
    src_path = wav
    wav = load_wav(src_path)
    dur = wav.size / 16000
    print(f"样本 {src_path}  {dur:.1f}s  dev_pid={cfg.asr.dev_pid}")

    hints = {
        "-3004": "应用没有该接口权限：控制台 → 语音技术 → 应用管理 → 编辑该应用，勾选「实时语音识别」并保存；"
                 "再到「概览」领取实时语音识别免费额度。若刚改过，等 1–2 分钟再试。",
        "-3005": "音质或参数问题，换一段干净的 16k 音频再试。",
        "-3001": "鉴权失败：确认 AppID 与 API Key 属于同一个应用（Secret Key 只用于取 token）。",
    }

    def on_err(m: str) -> None:
        print(f"  ! {m}")
        for code, tip in hints.items():
            if code in m:
                print(f"    → {tip}")

    asr = BaiduRealtimeAsr(cfg.asr, cfg.baidu, on_error=on_err)
    t0 = time.perf_counter()
    asr.reset()
    print(f"连接耗时 {(time.perf_counter()-t0)*1000:.0f} ms")

    last = ""
    first_at = 0.0
    finals: list[str] = []
    try:
        for i, b in enumerate(blocks(wav, 320)):  # 20ms 帧
            asr.accept(b)
            now = asr.result()
            if now != last:
                if not first_at and now:
                    first_at = time.perf_counter() - t0
                    print(f"  首字 {first_at*1000:.0f} ms")
                print(f"  ~ {now}")
                last = now
            # 按 20ms 节奏推进
            target = t0 + (i + 1) * 0.02
            while time.perf_counter() < target:
                time.sleep(0.002)
        # 尾部静音 + 收尾
        silence = np.zeros(16000, dtype=np.float32)
        for b in blocks(silence, 320):
            asr.accept(b)
            time.sleep(0.02)
        time.sleep(1.0)
        finals.append(asr.result())
    finally:
        asr.close()

    total = time.perf_counter() - t0
    print(f"\n总耗时 {total:.1f}s（音频 {dur:.1f}s）")
    print(f"最终结果：{finals[0] if finals else '(空)'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
