"""测「纯识别」速度：只跑 ASR，不接翻译、不接 TTS。

为什么要单独测：
  之前的 bench_pipeline 把识别、翻译、调度混在一起，落句慢到底是模型慢
  还是翻译排队慢，看不出来。这里把 MT 彻底摘掉，只量三个数：

  1. 首字延迟 —— 开口到屏幕上出现第一个字。同传体感的第一指标。
  2. 落句延迟 —— 音频结束到这一句定稿。决定译文什么时候敢往外发。
  3. 推送耗时 —— accept() 单帧阻塞多久。云端引擎这里必须接近 0，
     否则音频线程会被网络拖住，采集卡顿。

口径说明：
  - 默认按实时节奏灌音频（20ms 一帧，一帧一帧 sleep），模拟真实麦克风。
    想测吞吐就用 --fast，一次性灌满看 RTF。
  - 首字/落句都额外给出「相对发声」，即扣掉音频开头那段静音，
    这样不同样例之间可以横比。
  - 落句用白盒轮询（看 _finals/_text/_fixed 是否已定稿且无 partial），
    避免被 result() 内部 1.6s 的死等污染。
"""

from __future__ import annotations

import argparse
import statistics
import time

import numpy as np

from echobridge.audio.util import load_wav
from echobridge.config import AppConfig
from echobridge.providers import get_asr, list_asr

LABEL = {
    "azure_speech": "Azure 语音（SDK 流式）",
    "azure_translate": "Azure 翻译识别（只取原文）",
    "aliyun": "阿里 NLS 实时",
    "volc": "火山流式 2.0",
    "sherpa_online": "本地 sherpa-onnx",
    "baidu": "百度实时",
    "google": "Google STT",
}


def speech_bounds(x: np.ndarray, sr: int = 16000, hop: int = 160) -> tuple[float, float]:
    """用能量门限找出真正的发声区间，用来扣掉开头/结尾静音。"""
    n = x.size // hop
    if n < 5:
        return 0.0, x.size / sr
    frames = x[: n * hop].reshape(-1, hop).astype(np.float32)
    rms = np.sqrt((frames**2).mean(axis=1) + 1e-12)
    thr = max(float(np.percentile(rms, 10)) * 3.0, 0.004)
    on = 0
    for i in range(n - 3):
        if bool((rms[i : i + 3] > thr).all()):
            on = i
            break
    off = n - 1
    for i in range(n - 1, 3, -1):
        if bool((rms[i - 3 : i] > thr).all()):
            off = i
            break
    return on * hop / sr, (off + 1) * hop / sr


def words(s: str) -> list[str]:
    out = []
    for w in s.lower().replace("’", "'").split():
        w = w.strip(".,!?;:\"'()[]{}…，。！？；：、「」『』")
        if w:
            out.append(w)
    return out


def coverage(ref: str, hyp: str) -> float:
    """按词做 LCS 覆盖率；ref 为空时返回 -1（不评）。"""
    r, h = words(ref), words(hyp)
    if not r:
        return -1.0
    prev = [0] * (len(h) + 1)
    for i in range(1, len(r) + 1):
        cur = [0] * (len(h) + 1)
        for j in range(1, len(h) + 1):
            cur[j] = prev[j - 1] + 1 if r[i - 1] == h[j - 1] else max(prev[j], cur[j - 1])
        prev = cur
    return prev[-1] / len(r)


def final_len(asr) -> int:
    """已定稿文本的字数。各家的容器类型不同，这里统一取长度。"""
    for fin in ("_finals", "_pairs", "_text", "_fixed"):
        if not hasattr(asr, fin):
            continue
        v = getattr(asr, fin)
        try:
            if isinstance(v, dict):
                return sum(len(str(x)) for x in v.values())
            if isinstance(v, str):
                return len(v)
            if isinstance(v, (list, tuple)):
                n = 0
                for item in v:
                    if isinstance(item, (list, tuple)):
                        n += len(str(item[0])) if item else 0
                    else:
                        n += len(str(item))
                return n
        except Exception:
            pass
    return 0


def run_round(
    asr,
    wav: np.ndarray,
    block_ms: int,
    pace: bool,
    settle_s: float,
    tail_ms: int,
    speech_end_s: float,
) -> dict:
    """跑一遍整段音频。

    末尾补一段静音（tail_ms）：阿里/火山靠服务端静音断句，不补静音永远
    等不到定稿，测出来的「落句」全是超时。补静音后才等价于真实场景里
    说话人停下来的那一刻。
    """
    asr.reset()
    tail = np.zeros(int(16000 * tail_ms / 1000), dtype=np.float32)
    audio = np.concatenate([wav, tail])
    dur = audio.size / 16000

    n = int(16000 * block_ms / 1000)
    total = (audio.size + n - 1) // n
    last_speech_block = int(speech_end_s * 1000 / block_ms)

    t0 = time.perf_counter()
    first = 0.0
    last_txt = ""
    changes = 0
    costs: list[float] = []
    over = 0
    snap_len = 0
    snap_taken = False

    def done() -> bool:
        return final_len(asr) > snap_len and not getattr(asr, "_partial", "")

    t_settle = None
    for i in range(total):
        if pace:
            dt = t0 + (i + 1) * block_ms / 1000 - time.perf_counter()
            if dt > 0:
                time.sleep(dt)
        c0 = time.perf_counter()
        txt = asr.accept(audio[i * n : (i + 1) * n])
        cost = (time.perf_counter() - c0) * 1000
        costs.append(cost)
        if cost > block_ms:
            over += 1
        if txt and not first:
            first = time.perf_counter() - t0
        if txt and txt != last_txt:
            changes += 1
            last_txt = txt
        if not snap_taken and i >= last_speech_block:
            # 说话结束那一刻已定稿的字数；之后必须再增长，才算这句落定
            snap_len = final_len(asr)
            snap_taken = True
        if snap_taken and t_settle is None and done():
            # 记下首次定稿的时刻，但音频继续喂完。
            # 提前 break 会在流里留下没解码完的尾帧，下一轮开头会把上一句
            # 最后半个词再吐一遍（实测 sherpa 会冒出 "MONTH"）。
            t_settle = time.perf_counter() - (t0 + speech_end_s)

    push_s = time.perf_counter() - t0
    t_speech_end = t0 + speech_end_s

    if t_settle is None:
        # 推送阶段没等到，继续在静音里等（最长 settle_s 秒）
        dl = time.perf_counter() + settle_s
        while time.perf_counter() < dl:
            if done():
                t_settle = time.perf_counter() - t_speech_end
                break
            time.sleep(0.01)
    hit = t_settle is None
    if hit:
        t_settle = settle_s

    r0 = time.perf_counter()
    text = (asr.result() or "").strip()
    result_ms = (time.perf_counter() - r0) * 1000

    costs_sorted = sorted(costs)
    p95 = costs_sorted[max(0, int(len(costs_sorted) * 0.95) - 1)]
    return {
        "first": first,
        "settle": t_settle,
        "result_ms": result_ms,
        "p50": statistics.median(costs),
        "p95": p95,
        "max": max(costs),
        "over": over,
        "push_s": push_s,
        "text": text,
        "changes": changes,
        "dead": changes == 0,   # 全程没出过一个中间结果 = 会话哑了，数据不可信
        "hit": hit,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("audio", nargs="?", default="samples/speech_en.mp3")
    ap.add_argument("--providers", default="azure_speech,azure_translate,aliyun,volc,sherpa_online")
    ap.add_argument("--lang", default="en", help="en / zh")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--block-ms", type=int, default=20)
    ap.add_argument("--fast", action="store_true", help="不按实时节奏，尽快灌满")
    ap.add_argument("--settle-s", type=float, default=6.0)
    ap.add_argument("--tail-ms", type=int, default=1500, help="末尾补多少静音（服务端断句用）")
    ap.add_argument("--ref", default="", help="参考答案文本，用于算词覆盖率")
    args = ap.parse_args()

    cfg = AppConfig.load()
    lang = args.lang.strip().lower()
    cfg.mt.source_lang = "en" if lang.startswith("en") else "zh"
    cfg.azure.language = lang
    cfg.aliyun.language = lang
    cfg.volc.language = "en-US" if lang.startswith("en") else "zh-CN"
    cfg.google.language = lang

    wav = load_wav(args.audio)
    dur = wav.size / 16000
    on, off = speech_bounds(wav)
    print(f"音频   : {args.audio}  {dur:.2f}s  发声 {on:.2f}s–{off:.2f}s（有效 {off-on:.2f}s）")
    print(f"语言   : {lang}    节奏: {'满速' if args.fast else f'实时（{args.block_ms}ms/帧）'}    轮次: {args.rounds}")
    print(f"已注册 : {', '.join(list_asr())}")
    print()

    names = [p.strip() for p in args.providers.split(",") if p.strip()]
    rows: list[tuple[str, dict, dict]] = []

    for name in names:
        label = LABEL.get(name, name)
        try:
            asr = get_asr(name)(cfg, lambda m, n=name: print(f"  [{n}] {m}"))
        except Exception as e:
            print(f"[{label}] 构造失败：{type(e).__name__}: {e}")
            continue

        if hasattr(asr, "warmup"):
            try:
                asr.warmup()
            except Exception:
                pass

        rounds: list[dict] = []
        for k in range(args.rounds):
            try:
                r = run_round(
                    asr, wav, args.block_ms, not args.fast, args.settle_s, args.tail_ms, off
                )
            except Exception as e:
                print(f"[{label}] 第 {k+1} 轮失败：{type(e).__name__}: {e}")
                break
            rounds.append(r)
            tag = "冷" if k == 0 else "稳"
            miss = " 未落定" if r["hit"] else ""
            if r["dead"]:
                miss += " ⚠会话未出字"
            print(
                f"[{label}] {tag} 轮 首字 {r['first']*1000:6.0f}ms"
                f" | 落句 {r['settle']*1000:6.0f}ms{miss}"
                f" | 推送 p95 {r['p95']:5.1f}ms 超时帧 {r['over']}"
                f" | 变化 {r['changes']} 次"
                f" | {r['text'][:70]}"
            )
        try:
            asr.close()
        except Exception:
            pass

        if not rounds:
            continue
        cold = rounds[0]
        steady = rounds[1:] or rounds
        live = [r for r in steady if not r["dead"]] or steady
        rows.append((label, cold, {
            "first": statistics.median([r["first"] for r in live]),
            "settle": statistics.median([r["settle"] for r in live]),
            "p95": statistics.median([r["p95"] for r in live]),
            "over": max(r["over"] for r in live),
            "hit": any(r["hit"] or r["dead"] for r in live),
            "text": live[-1]["text"],
            "result_ms": statistics.median([r["result_ms"] for r in live]),
        }))
        print()

    if not rows:
        return 1

    print("=" * 96)
    print(f"{'引擎':<28}{'首字(冷)':>10}{'首字(稳)':>10}{'相对发声':>10}{'落句':>10}{'推送p95':>9}{'超时帧':>7}{'覆盖':>7}")
    print("-" * 96)
    for label, cold, st in rows:
        cov = coverage(args.ref, st["text"])
        cov_s = "  —" if cov < 0 else f"{cov*100:5.0f}%"
        settle_s = f"{st['settle']*1000:.0f}ms"
        if st["hit"]:
            settle_s = "未落定"
        print(
            f"{label:<28}"
            f"{cold['first']*1000:>9.0f}ms"
            f"{st['first']*1000:>9.0f}ms"
            f"{(st['first']-on)*1000:>9.0f}ms"
            f"{settle_s:>10}"
            f"{st['p95']:>8.1f}ms"
            f"{st['over']:>7}"
            f"{cov_s:>7}"
        )
    print("=" * 96)
    print("首字(冷) = 首次连接那次，含 TLS/鉴权；首字(稳) = 同连接后续的常态。")
    print(f"落句 = 停止说话到定稿（末尾补了 {args.tail_ms}ms 静音，给服务端断句用）。")
    print("超时帧 = accept() 单帧超过音频帧长的次数；云端应恒为 0，否则音频线程会被拖住。")

    print("\n稳态文本：")
    for label, _, st in rows:
        print(f"  [{label}] {st['text']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
