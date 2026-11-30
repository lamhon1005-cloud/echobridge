"""用指定引擎跑一段音频，打印事件时间轴（不读写用户的 config.json）。

    PYTHONPATH=src .venv/Scripts/python.exe tools/run_provider.py aliyun "test video/eng-ch test.wav"
    PYTHONPATH=src .venv/Scripts/python.exe tools/run_provider.py volc   "test video/eng-ch test.wav"

和 `transcribe` 的区别只有一个：引擎在内存里换，**不落盘、不改你的配置**。
用来横向对比各引擎的行结构（同一段音频，看谁把话切碎了）。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import numpy as np

from echobridge.audio.util import blocks, load_wav
from echobridge.config import AppConfig
from echobridge.drain import stop_and_wait, timeout_note
from echobridge.engine import Engine
from echobridge.events import Event


def _opt(name: str, default: str = "") -> str:
    """取 `--name=value` 形式的参数。"""
    pre = f"--{name}="
    for a in sys.argv[1:]:
        if a.startswith(pre):
            return a[len(pre) :]
    return default


def main() -> int:
    if len(sys.argv) < 3:
        print("用法: run_provider.py <provider> <wav> [--no-mt] [--lang=zh] [--mt=baidu] [--mt-model=hy-mt3:7b]")
        return 2
    provider, wav = sys.argv[1], sys.argv[2]
    no_mt = "--no-mt" in sys.argv

    cfg = AppConfig.load()
    cfg.asr.provider = provider
    # 阶段 2 只读探测：--shadow-dedupe=<jsonl> 记录「换用锚点水位本会剥到哪」。
    # 只开旁路，不改任何返回值；关掉等于不存在。
    # 阶段 2 受控剥离：--strip-dedupe 打开（仅 aliyun 生效，见 Engine.__init__）。
    if "--strip-dedupe" in sys.argv:
        from echobridge import dedupe as _dd

        _dd.STRIP = True
        print("受控剥离：开（仅 aliyun）")
    shadow = _opt("shadow-dedupe")
    if shadow:
        from echobridge import bench, dedupe

        bench.ALLOW_TEXT = True
        bench.bind(shadow, tool="run_provider", provider=provider, probe="dedupe_shadow")
        dedupe.SHADOW = True
    # 语言默认跟着配置走；测中英方向要显式给 `--lang=zh`，
    # 因为 `_resolve_silence()` 按语种取断句阈值（中文 500 / 英文 280）。
    lang = _opt("lang")
    if lang:
        cfg.mt.source_lang = lang
        cfg.azure.language = lang
        cfg.mt.target_lang = "en" if lang == "zh" else "zh"
    mt = _opt("mt")
    if mt:
        cfg.mt.provider = mt
    mt_model = _opt("mt-model") or _opt("ollama-model")   # 旧名保留，脚本还能跑
    if mt_model:
        cfg.local_mt.model = mt_model
    if no_mt:
        cfg.mt.provider = "passthrough"
    # 工作模式决定翻译层建不建：`asr` 模式下就算选了翻译引擎也不会出译文。
    cfg.mode = "asr" if cfg.mt.provider == "passthrough" else "interp"

    print(f"引擎 {provider}  语言 {cfg.mt.source_lang}→{cfg.mt.target_lang}  翻译 {cfg.mt.provider}")
    audio = load_wav(wav, cfg.audio.samplerate)
    total = audio.size / cfg.audio.samplerate
    print(f"音频 {total:.1f}s")

    t0 = time.perf_counter()
    seen: list[Event] = []

    def on_event(ev: Event) -> None:
        seen.append(ev)
        if ev.kind == "error":
            print(f"  ! {ev.text}")

    eng = Engine(cfg, on_event)
    eng.prepare()
    eng.start(capture=False)

    sr = cfg.audio.samplerate
    t_start = time.perf_counter()
    fed = 0
    for b in blocks(audio, cfg.audio.block_frames):
        eng.push(b)
        fed += b.size
        target = t_start + fed / sr
        while True:
            remain = target - time.perf_counter()
            if remain <= 0:
                break
            time.sleep(min(0.005, remain))

    tail = max(1.6, (cfg.vad.min_silence_ms + 700) / 1000)
    eng.push(np.zeros(int(sr * tail), dtype="float32"))
    deadline = time.time() + 8
    while time.time() < deadline and eng._q.qsize() > 0:
        time.sleep(0.02)
    time.sleep(max(2.0, tail))
    asr_ref = getattr(eng, "_asr", None)   # stop() 会把它清空
    # 宿主总预算：从发起停止起算，覆盖 close/排空/收尾。
    # 超时不假装成功：打印 drain_timeout（含待译条数），退出码非 0。
    try:
        drain_budget = float(_opt("drain-timeout", "12"))
    except ValueError:
        drain_budget = 12.0
    drain = stop_and_wait(eng, drain_budget)
    # 一行结案账：真机校准要用它记“发起停止 → 结案”的耗时与积压
    print(
        f"\n停机结案 drain_ok={drain['drain_ok']} drain_ms={drain['drain_ms']} "
        f"budget_ms={drain['budget_ms']} queued={drain['queued']} "
        f"queued_finals={drain['queued_finals']} inflight={drain['inflight']}"
    )
    if not drain["drain_ok"]:
        print(f"\n{timeout_note(drain)}")

    for ev in seen:
        ts = ev.t - t0
        if ev.kind == "partial":
            print(f"  {ts:7.2f}s  ~ #{ev.seg_id} {ev.text}")
        elif ev.kind == "final":
            mark = "■草稿" if ev.meta.get("placeholder") else "■"
            print(f"  {ts:7.2f}s  {mark} #{ev.seg_id} {ev.text}   {ev.meta}")
        elif ev.kind in ("translation", "draft_translation") and ev.text:
            tag = "译" if ev.kind == "translation" else "译·临时"
            print(f"  {ts:7.2f}s  {tag} #{ev.seg_id} {ev.text}")

    # 阶段 3 体验基线：把这一轮的事件流（含原文，供 UI 回放）冻结成文件。
    # **只落盘，不改任何行为**；不打开这个开关时连文件都不建。
    events_out = _opt("events-out")
    if events_out:
        import json

        keep = (
            "placeholder", "rev", "closed", "dur_s", "finalize_ms", "seg", "source",
            "seq", "cover_rev", "attach_rev", "cover_text", "stream_preview", "stream_end",
        )
        path = Path(events_out)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="\n") as fh:
            for ev in seen:
                if ev.kind in ("status", "metric", "error"):
                    continue
                fh.write(
                    json.dumps(
                        {
                            "t": round(ev.t - t0, 3),
                            "kind": ev.kind,
                            "seg_id": ev.seg_id,
                            "text": ev.text,
                            "meta": {k: ev.meta[k] for k in keep if k in ev.meta},
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        print(f"\n事件流已写：{path}（{len(seen)} 条）")

    finals = [e for e in seen if e.kind == "final" and not e.meta.get("placeholder")]
    rows = sorted({e.seg_id for e in finals})
    print(f"\n落句 {len(finals)} 条，占用 {len(rows)} 行：{rows}")

    # 服务端自己断句的引擎（Qwen）：把"每个服务端句归到了哪一段"打出来。
    # 归属错了，文本会落进引擎根本不查的段号里——界面上就是"出两个字后没了"。
    real = getattr(asr_ref, "inner", asr_ref)
    items = getattr(real, "_items", None)
    if isinstance(items, dict):
        print("\n=== 服务端句归属 ===")
        print(f"cur_seg={getattr(real, '_cur_seg', '?')}  "
              f"alive={getattr(real, '_alive', '?')}  flushing={getattr(real, '_flushing', '?')}")
        print("seg_marks:", {k: round(v) for k, v in getattr(real, "_seg_marks", {}).items()})
        for k, it in list(items.items())[:14]:
            print(f"  {k[:16]:16s} seg={it.seg} start={it.start_ms:8.0f}ms")
            print(f"      S| {it.src[:56]!r}")
            print(f"      T| {it.dst[:44]!r}")
        print(f"  共 {len(items)} 个服务端句")
    if shadow:
        from echobridge import bench

        bench.close()
        print(f"\n旁路已写：{shadow}")
    return 0 if drain["drain_ok"] else 3


if __name__ == "__main__":
    raise SystemExit(main())
