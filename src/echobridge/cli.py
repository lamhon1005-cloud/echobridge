"""命令行入口：设备探测 / 环境自检 / 文件回放 / 启动界面。

    python -m echobridge devices
    python -m echobridge doctor
    python -m echobridge transcribe path.wav --realtime
    python -m echobridge run
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from .config import AppConfig, HOME
from .drain import stop_and_wait, timeout_note
from .events import Event


def _p(msg: str) -> None:
    print(msg, flush=True)


def _ensure_streams() -> None:
    """给无控制台启动（pythonw / 打包后的 GUI 版）兜底。

    pythonw.exe 下 sys.stdout / sys.stderr 都是 None，任何一句 print 都会抛
    AttributeError: 'NoneType' object has no attribute 'write'。而这类 print
    多半藏在异常处理里（插件加载失败之类），一旦触发就是"点了没反应"。
    这里统一重定向到 logs/app.log：既不崩，也不丢信息。
    """
    if sys.stdout is not None and sys.stderr is not None:
        return
    stream = None
    try:
        log_dir = HOME / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        stream = open(log_dir / "app.log", "a", encoding="utf-8", buffering=1)
    except Exception:
        import io

        stream = io.StringIO()
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream


def cmd_devices(_args) -> int:
    from .audio.devices import list_devices

    devs = list_devices()
    if not devs:
        _p("未发现任何音频设备。")
        return 1
    for i, d in enumerate(devs):
        _p(f"{i:2d}. {d.label():50s} ch={d.channels} id={d.id[:40]}")
    return 0


def cmd_doctor(_args) -> int:
    cfg = AppConfig.load()
    ok = True
    _p(f"项目根目录: {HOME}")
    _p(f"配置文件  : {HOME / 'config.json'} {'✓' if (HOME / 'config.json').exists() else '✗ 缺失'}")
    _p("")

    # ---- 识别 ----
    _p(f"[识别] provider={cfg.asr.provider}")
    if cfg.asr.provider == "ensemble":
        members = cfg.asr.members or [
            {"provider": "baidu", "role": "both"},
        ]
        desc = "、".join(f"{m.get('provider')}({m.get('role')})" for m in members)
        _p(f"      ✓ 多引擎并行：{desc}")
        if any(m.get("provider", "").startswith("baidu") for m in members) and not cfg.baidu.ready():
            _p("      ✗ 并行成员里有百度引擎，但账号未填")
            ok = False
    elif cfg.asr.provider == "aliyun":
        if cfg.aliyun.ready():
            via = "手填 Token" if cfg.aliyun.token else "AccessKey 自动换 Token"
            _p(f"      ✓ 阿里云 NLS  区域 {cfg.aliyun.area}  AppKey={cfg.aliyun.app_key[:6]}…  {via}")
            if cfg.aliyun.vocabulary_id:
                _p(f"        热词表 {cfg.aliyun.vocabulary_id}")
            else:
                _p("        · 未设热词表（阿里只能引用词表 ID）")
        else:
            _p("      ✗ 阿里云需要 AccessKeyId + AccessKeySecret + AppKey")
            ok = False
    elif cfg.asr.provider == "volc":
        if cfg.volc.api_key:
            _p(f"      ✓ 火山（新版鉴权）Resource-Id={cfg.volc.resource_id}")
        elif cfg.volc.app_id and cfg.volc.access_token:
            _p(f"      ✓ 火山（旧版鉴权）AppID={cfg.volc.app_id[:6]}…  Resource-Id={cfg.volc.resource_id}")
        else:
            _p("      ✗ 火山需要 API Key，或 AppID + Access Token")
            ok = False
    elif cfg.asr.provider == "google":
        if cfg.google.service_account_file:
            _p(f"      ✓ Google 服务账号  {cfg.google.service_account_file}")
            _p(f"        v2 模型={cfg.google.model}  区域={cfg.google.area or 'us'}")
        elif cfg.google.access_token:
            _p(f"      ✓ Google（手填 Token，1 小时过期）  模型={cfg.google.model}")
        else:
            _p("      ✗ Google v2 流式需要服务账号 JSON 或 access token")
            ok = False
        _p("        · speech.googleapis.com 国内通常需代理")
    elif cfg.asr.provider == "azure_translate":
        src = (cfg.azure.language or "zh").strip()
        dst = (cfg.mt.target_lang or "en").strip()
        if not (cfg.azure.api_key and cfg.azure.region):
            _p("      ✗ 识别+翻译一体需要 API Key + 区域")
            ok = False
        elif src == dst:
            _p(f"      ✗ 源语言与目标语言都是 {src}，不会产生翻译")
            _p("        「语言」填源语言，面板目标语言选另一种")
            ok = False
        else:
            _p(f"      ✓ 识别+翻译一体（原版同款）  区域 {cfg.azure.region}  方向 {src} → {dst}")
            _p(f"        热词 {len(cfg.azure.phrases)} 条")
    elif cfg.asr.provider == "azure_speech":
        if cfg.azure.api_key and cfg.azure.region:
            _p(f"      ✓ Azure 语音流式（Speech SDK）  区域 {cfg.azure.region}")
            _p(f"        语言 {cfg.azure.language or '自动检测'}  热词 {len(cfg.azure.phrases)} 条")
        else:
            _p("      ✗ Speech SDK 需要 API Key + 区域（region，不是端点）")
            _p("        区域看门户「Keys and endpoint」页的「位置」，例如 swedencentral")
            ok = False
    elif cfg.asr.provider == "azure_mai":
        if cfg.azure.ready():
            _p(f"      ✓ Azure 端点已填  {cfg.azure.endpoint}  部署名={cfg.azure.deployment}")
        else:
            _p("      ✗ Azure 三项未填全（端点 / API Key / 部署名）")
            ok = False
    elif cfg.asr.provider == "baidu":
        if cfg.baidu.ready():
            _p(
                f"      ✓ 百度实时（流式）  appid={cfg.baidu.app_id}"
                f"  dev_pid={cfg.asr.dev_pid}  语言={cfg.mt.source_lang}"
            )
        else:
            _p("      ✗ 百度语音账号未填：请到「设置 → 语音识别」选择「百度实时」")
            ok = False
    else:
        _p("      · 识别已关闭（只跑管线）")

    # ---- 翻译 ----
    _p(f"[翻译] provider={cfg.mt.provider}")
    if cfg.mt.provider == "llm":
        if cfg.mt.api_key:
            _p(f"      ✓ {cfg.mt.base_url}  model={cfg.mt.model}  key={cfg.mt.api_key[:4]}***")
        else:
            _p("      ✗ 未填 mt.api_key")
            ok = False
    elif cfg.mt.provider == "deepseek":
        if cfg.deepseek.resolved_key():
            _p("      ✓ DeepSeek Flash 文字翻译已配置（非思考模式）")
        else:
            _p("      ✗ 请填写 DeepSeek API Key")
            ok = False
    elif cfg.mt.provider == "llamacpp":
        gguf = cfg.local_mt.files.get(cfg.local_mt.model, "")
        _p(f"      本地翻译（llama.cpp）  model={cfg.local_mt.model}  gguf={gguf or '未配置'}")
    elif cfg.mt.provider == "baidu":
        eff = cfg.fanyi.effective_mode()
        if cfg.fanyi.ready() and (eff == "bearer" or cfg.fanyi.shape_ok()):
            mode = "API Key/Bearer" if eff == "bearer" else "密钥/签名"
            _p(f"      ✓ 百度翻译账号  appid={cfg.fanyi.app_id}  鉴权={mode}")
        elif cfg.fanyi.ready() and eff == "sign" and not cfg.fanyi.shape_ok():
            _p(f"      ⚠ 签名模式下密钥应为 32 位十六进制，当前 {len(cfg.fanyi.secret_key)} 位")
            ok = False
        else:
            _p("      ✗ 百度翻译账号未填（fanyi-api.baidu.com 单独申请，与语音账号不通用）")
            ok = False
    else:
        _p("      · passthrough：只出原文，不翻译")

    # ---- 音频 ----
    try:
        import soundcard as sc

        try:
            spk = sc.default_speaker()
            _p(f"[音频] 默认输出: {spk.name if spk else '无'}")
        except Exception as e:
            _p(f"[音频] 默认输出: 不可用（{e}）")
            _p("      常见原因：显示器音频在息屏/拔线后会消失，系统没有其它播放设备")
        lb = [m for m in sc.all_microphones(include_loopback=True) if getattr(m, "isloopback", False)]
        _p(f"      环回设备 {len(lb)} 个{' ✓' if lb else ' ✗ 系统声音采集不可用'}")
        if not lb:
            _p("      处理：接一副耳机或打开扬声器，再刷新设备列表")
            ok = False
    except Exception as e:
        _p(f"[音频] ✗ {type(e).__name__}: {e}")
        ok = False

    _p("")
    _p("结论: " + ("可以开工" if ok else "有阻塞项，见上面 ✗"))
    return 0 if ok else 2


def cmd_transcribe(args) -> int:
    from .audio.util import blocks, load_wav

    cfg = AppConfig.load()
    if args.no_mt:
        cfg.mt.provider = "passthrough"
    audio = load_wav(args.wav, cfg.audio.samplerate)
    total = audio.size / cfg.audio.samplerate
    _p(f"音频 {args.wav}  {total:.1f}s  {cfg.audio.samplerate}Hz")

    t0 = time.perf_counter()
    seen: list[Event] = []

    # 回调里绝不做 IO：引擎线程一旦被控制台打印拖住，整个管线就会积压，
    # 测出来的延迟全是假的。统一攒到跑完再打印。
    def on_event(ev: Event) -> None:
        seen.append(ev)
        if ev.kind == "error":
            _p(f"  ! {ev.text}")

    from .engine import Engine

    eng = Engine(cfg, on_event)
    t_prep = time.perf_counter()
    eng.prepare()
    _p(f"模型加载 {(time.perf_counter()-t_prep)*1000:.0f} ms")
    eng.start(capture=False)

    n = cfg.audio.block_frames
    sr = cfg.audio.samplerate
    t_start = time.perf_counter()
    fed = 0
    drift_max = 0.0
    for b in blocks(audio, n):
        eng.push(b)
        fed += b.size
        if args.realtime:
            # 锚定绝对时间轴，而不是逐帧累加 sleep，否则误差会一路累积
            target = t_start + fed / sr
            while True:
                now = time.perf_counter()
                remain = target - now
                if remain <= 0:
                    break
                time.sleep(min(0.005, remain))
            drift_max = max(drift_max, time.perf_counter() - target)
    feed_s = time.perf_counter() - t_start
    _p(f"灌入 {feed_s:.2f}s，队列余 {eng._q.qsize()} 帧，最大落后 {drift_max*1000:.0f} ms")
    if args.realtime and drift_max > 0.15:
        _p(f"⚠ 灌音落后 {drift_max*1000:.0f} ms，本次延迟数字偏大，仅供参考")

    # 尾部静音，触发最后一句落句；并等队列排空，否则最后一句会被截断
    import numpy as np

    # 尾部静音必须比断句阈值长，否则云端根本不会自然分段，最后一句只能靠
    # stop() 的 flush 吐出来——测出来的"改写延迟"会凭空多出一大截。
    tail_s = max(1.6, (cfg.vad.min_silence_ms + 700) / 1000)
    eng.push(np.zeros(int(cfg.audio.samplerate * tail_s), dtype="float32"))
    drain_deadline = time.time() + 8
    while time.time() < drain_deadline and eng._q.qsize() > 0:
        time.sleep(0.02)
    # 云端在收到足够静音后还要再花 ~0.5s 处理，留够时间才能量到真实落句
    time.sleep(max(2.0, tail_s))
    # 宿主总预算：从发起停止起算，覆盖 close/排空/收尾。超时不假装成功：
    # 显式打印 drain_timeout，退出码非 0（与 run_provider 一致）。
    drain = stop_and_wait(eng, 12.0)
    if not drain["drain_ok"]:
        _p(timeout_note(drain))
    elapsed = time.perf_counter() - t0

    # ---- 跑完再打印时间轴，避免控制台 IO 拖慢引擎 ----
    for ev in seen:
        ts = ev.t - t0
        if ev.kind == "partial":
            _p(f"  {ts:7.2f}s  ~ #{ev.seg_id} {ev.text}")
        elif ev.kind == "final":
            # 占位是先顶上的一条（真 final 还没回来），会随后被原地改写
            mark = "■草稿" if ev.meta.get("placeholder") else "■"
            _p(f"  {ts:7.2f}s  {mark} #{ev.seg_id} {ev.text}   {ev.meta}")
        elif ev.kind in ("translation", "draft_translation") and ev.text:
            tag = "译" if ev.kind == "translation" else "译·临时"
            _p(f"  {ts:7.2f}s  {tag} #{ev.seg_id} {ev.text}")
        elif ev.kind == "metric":
            _p(f"  {ts:7.2f}s  ⏱ {ev.meta}")

    finals = [e for e in seen if e.kind == "final" and not e.meta.get("placeholder")]
    placeholders = [e for e in seen if e.kind == "final" and e.meta.get("placeholder")]
    if placeholders:
        _p(f"（另有 {len(placeholders)} 条占位字幕已由真 final 改写）")
    _p("")
    _p(f"落句 {len(finals)} 条，耗时 {elapsed:.1f}s（音频 {total:.1f}s）")
    metrics = [e.meta for e in seen if e.kind == "metric"]
    if metrics:
        import statistics as st

        for key in ("首字_ms", "落句_ms", "定稿_ms", "改写_ms", "翻译_ms", "可见_ms"):
            vals = [m[key] for m in metrics if key in m]
            if vals:
                _p(f"  {key:8s} p50={st.median(vals):7.1f}  max={max(vals):7.1f}  n={len(vals)}")
    return 0 if drain["drain_ok"] else 3


def cmd_run(args) -> int:
    cfg = AppConfig.load()
    if args.source:
        cfg.audio.source = args.source
    if args.device:
        cfg.audio.device = args.device
    if args.no_mt:
        cfg.mt.provider = "passthrough"
    from .ui.app import run_app

    return run_app(cfg)


def cmd_probe_engine(args) -> int:
    """用一段音频实跑指定识别引擎，验证凭证与协议是否真的通。

    和 probe-asr 的区别：probe-asr 只做握手（判断权限范围），
    这里真的灌音频、真的收结果——填完凭证用它验收最直接。
    """
    from .audio.util import blocks, load_wav
    from .asr.factory import build_asr

    cfg = AppConfig.load()
    provider = args.provider
    if args.key:
        # 允许临时试别的凭证，不改配置文件
        if provider == "aliyun":
            cfg.aliyun.access_key_id = cfg.aliyun.access_key_id or ""
            cfg.aliyun.token = args.key
        elif provider == "volc":
            cfg.volc.api_key = args.key
        elif provider == "google":
            cfg.google.access_token = args.key
        elif provider.startswith("baidu"):
            cfg.baidu.api_key = args.key
        elif provider == "qwen_translate":
            cfg.dashscope.api_key = args.key
    if args.region:
        cfg.azure.region = args.region
    if args.appkey:
        cfg.aliyun.app_key = args.appkey
    if args.endpoint:
        if provider == "qwen_translate":
            # 这里的端点要完整 URL（含 ?model=），第三方兼容平台就得靠它
            cfg.dashscope.url = args.endpoint
        else:
            cfg.azure.endpoint = args.endpoint
            cfg.azure.api_key = args.key or cfg.azure.api_key

    cfg.asr.provider = provider
    if args.language:
        # 语种能力只认 capabilities 一份：命令行的白名单漏一个语种，
        # 就会拿错模型去识别（百度尤其明显，语言错了只出乱码不报错）。
        from . import capabilities as caps

        if not caps.supports(provider, args.language):
            _p(
                f"✗ {provider} 听不了 {args.language}；"
                f"可选：{'、'.join(caps.langs_of(provider))}"
            )
            return 2
        if provider.startswith("azure"):
            cfg.azure.language = args.language
        elif provider.startswith("google"):
            cfg.google.language = args.language
        elif provider == "volc":
            cfg.volc.language = args.language
        elif provider.startswith("baidu"):
            # 百度不认 language，只看 dev_pid
            cfg.asr.dev_pid = caps.BAIDU_PID.get(args.language, caps.BAIDU_PID["zh"])
        elif provider == "aliyun":
            cfg.aliyun.language = args.language
        elif provider == "qwen_translate":
            # 源语言由服务端自动检测，这里设的只影响本地 VAD 断句节奏；
            # 真正决定输出语种的是下面的 --target。
            cfg.azure.language = args.language
            cfg.mt.source_lang = args.language
    if args.phrases:
        cfg.azure.phrases = [x.strip() for x in args.phrases.replace("，", ",").split(",") if x.strip()]
    if args.target:
        # 自带译文的引擎（Qwen / Azure 一体）靠这个指定输出语种，
        # 以前只能改 config.json，验收时很容易把方向看反。
        cfg.mt.target_lang = args.target
    if args.model:
        cfg.google.model = args.model
    if args.area:
        cfg.google.area = args.area

    wav = load_wav(args.wav)
    _p(f"引擎 {provider}   样本 {args.wav}  {wav.size/16000:.1f}s")

    errs: list[str] = []
    try:
        asr = build_asr(cfg, on_error=errs.append)
    except Exception as e:
        _p(f"✗ 构建失败：{e}")
        return 2
    if hasattr(asr, "warmup"):
        try:
            asr.warmup()
        except Exception:
            pass
    _p("")

    import time

    t0 = time.perf_counter()
    partials: list[tuple[float, str]] = []
    finals: list[str] = []
    n = 320
    idx = 0
    last_txt = ""
    for blk in blocks(wav, n):
        txt = asr.accept(blk)
        # 只在文本有变化时记一条：引擎每帧都会返回"当前假设"，
        # 不去重的话同一句会被记几百次，看不出真实节奏。
        if txt and txt != last_txt:
            partials.append(((time.perf_counter() - t0) * 1000, txt))
            last_txt = txt
        # 按实时节拍灌音，否则测出来的延迟全是假的
        idx += 1
        target = t0 + idx * (n / 16000)
        while time.perf_counter() < target:
            time.sleep(0.002)

    # 收尾：流式引擎（google / baidu / volc）音频灌完时，服务端还在校准尾部，
    # 立刻取只能拿到前一两句；chirp_3 这类慢模型要等更久，所以给 3.5 秒。
    # 分段引擎本来同步返回，多等一下不影响结果，只让验收数字更接近真实。
    time.sleep(3.5)
    try:
        last = asr.result()
        if last:
            finals.append(last)
    except Exception as e:
        errs.append(str(e))
    # 自带译文的引擎（Azure 一体 / Qwen 实时翻译）顺手把译文也打出来，
    # 否则验收时只能看到原文，分不清"翻译没配好"和"根本没译"。
    translation = ""
    if hasattr(asr, "take_translation"):
        try:
            translation = asr.take_translation() or ""
        except Exception:
            pass
    try:
        asr.close()
    except Exception:
        pass

    total = (time.perf_counter() - t0) * 1000
    if partials:
        _p(f"中间结果 {len(partials)} 条，首条 {partials[0][0]:.0f} ms：")
        for ms, txt in partials[:5]:
            _p(f"  {ms:7.0f}ms  ~ {txt[:64]}")
        if len(partials) > 5:
            _p(f"  …（共 {len(partials)} 条）")
    else:
        _p("中间结果：无（该引擎可能不支持 partial）")

    if finals:
        _p("")
        _p(f"定稿 {finals[0][:160]}")
    if translation:
        _p(f"译文 {translation[:160]}")

    if errs:
        _p("")
        for m in errs[:6]:
            _p(f"  ! {m}")

    ok = bool(finals or partials)
    _p("")
    _p(("✓ 通了" if ok else "✗ 没拿到任何文本") + f"（总耗时 {total:.0f} ms）")
    return 0 if ok else 2


def cmd_ping_google(args) -> int:
    """测各区域端点的 gRPC 安全通道握手往返，用来决定 area 该填哪里。

    测的是纯网络，不含模型推理时间。chirp_3 首条要 3 秒以上，那是模型本身
    在算，跟节点远近无关——两个数必须分开看，否则会误以为换个节点就能变快。
    不需要凭证，随便跑。实现与设置页的「测速」按钮共用 netprobe。
    """
    from .netprobe import REGIONS, probe_all, ranked

    _p(f"探测 {len(REGIONS)} 个端点，每个 {args.times} 次握手…")
    _p("")
    rows = probe_all(times=args.times, timeout=args.timeout)
    order = ranked(rows)
    for loc, ms in order:
        # 用 ASCII 画条：Windows 控制台默认 GBK，制表符会变乱码
        bar = "#" * max(1, min(28, int(ms / 20)))
        _p(f"  {loc:20s} {ms:6.0f} ms  {bar}")
    for loc, ms, err in rows:
        if ms is None:
            _p(f"  {loc:20s}     连不上  {err}")

    _p("")
    if order:
        _p(f"网络最快：{order[0][0]}（{order[0][1]:.0f} ms）")
    _p("提醒：这里只是网络往返。模型快慢另算——chirp_3 首条 3 秒以上是推理耗时。")
    return 0


def cmd_probe_translate(args) -> int:
    """识别+翻译一体（原版 iTour 同款）：一句话同时看原文和译文。"""
    from .asr.azure_translate import AzureTranslateAsr
    from .audio.util import load_wav

    cfg = AppConfig.load()
    key = args.key or cfg.azure.api_key
    region = (args.region or cfg.azure.region).strip()
    if not (key and region):
        _p("Speech SDK 需要两项：--key / --region，或在设置页填好")
        _p("region 形如 swedencentral、eastasia（门户「位置」一栏）")
        return 2

    src = (args.source or cfg.azure.language or "zh").strip()
    dst = (args.target or cfg.mt.target_lang or "en").strip()
    cfg2 = AppConfig.from_dict(cfg.to_dict())
    cfg2.azure.api_key = key
    cfg2.azure.region = region
    phrases = cfg.azure.phrases
    if args.phrases:
        phrases = [x.strip() for x in args.phrases.split(",") if x.strip()]

    wav = load_wav(args.wav)
    _p(f"样本 {args.wav}  {wav.size/16000:.1f}s")
    _p(f"区域 {region}   方向 {src} → {dst}")
    _p(f"热词 {phrases or '(无)'}")
    _p("")

    import time

    t0 = time.perf_counter()
    try:
        a = AzureTranslateAsr(
            cfg2.azure, source=src, target=dst, on_error=lambda m: _p(f"  ! {m}"), phrases=phrases
        )
    except Exception as e:
        _p(f"✗ {e}")
        return 2

    seen = 0
    n = 320
    for i in range(0, wav.size, n):
        a.accept(wav[i : i + n])
        with a._lock:
            pairs = [(src_, dst_) for b in a._finals.values() for _, src_, dst_ in b]
        if len(pairs) > seen:
            for s_, d_ in pairs[seen:]:
                _p(f"  {time.perf_counter()-t0:6.2f}s  ■ {s_}")
                if d_:
                    _p(f"           → {d_}")
            seen = len(pairs)
        target = t0 + (i + n) / 16000
        while time.perf_counter() < target:
            time.sleep(0.005)

    # 收尾：等最后一句
    for _ in range(60):
        with a._lock:
            pairs = [(src_, dst_) for b in a._finals.values() for _, src_, dst_ in b]
        if len(pairs) > seen:
            for s_, d_ in pairs[seen:]:
                _p(f"  {time.perf_counter()-t0:6.2f}s  ■ {s_}")
                if d_:
                    _p(f"           → {d_}")
            seen = len(pairs)
            break
        time.sleep(0.05)
    a.close()

    _p("")
    if seen:
        _p(f"✓ 共 {seen} 句，总耗时 {(time.perf_counter()-t0)*1000:.0f} ms（含实时灌音）")
        return 0
    _p("✗ 没有拿到结果，见上面错误提示")
    return 2


def cmd_probe_speech(args) -> int:
    """用 Speech SDK 连续识别跑一段音频，观察流式出字过程。

    这条是原版 iTour 用的路：PushAudioInputStream + SpeechRecognizer + 热词表。
    需要 region（不是 endpoint）。
    """
    from .asr.azure_speech import AzureSpeechAsr
    from .audio.util import load_wav

    cfg = AppConfig.load()
    key = args.key or cfg.azure.api_key
    region = (args.region or cfg.azure.region).strip()
    if not (key and region):
        _p("Speech SDK 需要两项：--key / --region，或在设置页填好")
        _p("region 形如 swedencentral、eastasia（门户「位置」一栏）")
        return 2

    cfg2 = AppConfig.from_dict(cfg.to_dict())
    cfg2.azure.api_key = key
    cfg2.azure.region = region
    cfg2.azure.language = args.language if args.language is not None else cfg.azure.language
    phrases = cfg.azure.phrases
    if args.phrases:
        phrases = [x.strip() for x in args.phrases.split(",") if x.strip()]
    cfg2.azure.phrases = phrases

    wav = load_wav(args.wav)
    _p(f"样本 {args.wav}  {wav.size/16000:.1f}s")
    _p(f"区域 {region}  语言 {cfg2.azure.language or '(自动检测)'}")
    _p(f"热词 {phrases or '(无)'}")
    _p("")

    import time

    t0 = time.perf_counter()
    a = AzureSpeechAsr(cfg2.azure, on_error=lambda m: _p(f"  ! {m}"), phrases=phrases)
    last = ""
    finals: list[str] = []
    n = 320
    for i in range(0, wav.size, n):
        a.accept(wav[i : i + n])
        with a._lock:
            cur = a._partial
            ready = a._finals[:]
        if ready:
            finals.extend(ready)
            with a._lock:
                a._finals = []
        if cur and cur != last:
            _p(f"  {time.perf_counter()-t0:6.2f}s  ~ {cur}")
            last = cur
        # 按实时节拍灌音，才能看出真实延迟
        target = t0 + (i + n) / 16000
        while time.perf_counter() < target:
            time.sleep(0.005)

    # 等 SDK 收尾
    for _ in range(60):
        with a._lock:
            if a._finals:
                finals.extend(a._finals)
                a._finals = []
                break
        time.sleep(0.05)
    a.close()

    text = "".join(finals).strip() if finals else last.strip()
    ms = (time.perf_counter() - t0) * 1000
    _p("")
    if text:
        _p(f"✓ 总耗时 {ms:.0f} ms（含实时灌音 {wav.size/16000:.1f}s）")
        _p(f"  定稿 {text}")
        return 0
    _p("✗ 没有拿到文本，见上面错误提示")
    return 2


def cmd_probe_azure(args) -> int:
    """只做握手与会话配置，不发送音频（不产生时长计费）。"""
    import json
    import time

    import websocket

    cfg = AppConfig.load()
    ep = (args.endpoint or cfg.azure.endpoint).strip()
    key = args.key or cfg.azure.api_key
    dep = args.deployment or cfg.azure.deployment
    lang = args.language if args.language is not None else cfg.azure.language
    if not (ep and key and dep):
        _p("需要三项：--endpoint / --key / --deployment，或在设置页填好")
        return 2

    host = ep.replace("https://", "").replace("wss://", "").rstrip("/")
    url = f"wss://{host}/mai/v1/realtime?intent=transcription"
    _p(f"端点 {url}\n部署名 {dep}  key {key[:4]}***{key[-4:]}  语言 {lang or '(自动)'}")

    try:
        ws = websocket.create_connection(url, header=[f"api-key: {key}"], timeout=10, enable_multithread=True)
    except Exception as e:
        _p(f"✗ 连接失败：{type(e).__name__}: {e}")
        _p("  401/403 → Key 不对或资源类型不是 Foundry；DNS 失败 → 端点域名写错")
        return 2

    def wait_for(name: str, timeout: float = 8.0) -> dict | None:
        end = time.time() + timeout
        while time.time() < end:
            try:
                ws.settimeout(max(0.2, end - time.time()))
                raw = ws.recv()
            except Exception:
                return None
            try:
                ev = json.loads(raw)
            except Exception:
                continue
            if ev.get("type") == name:
                return ev
            if ev.get("type") == "error":
                _p(f"✗ 服务端错误：{ev.get('error') or ev}")
                return None
        return None

    created = wait_for("session.created")
    _p("✓ 连接成功" + ("，已收到 session.created" if created else "，但没等到 session.created"))

    payload = {
        "type": "session.update",
        "event_id": "probe-1",
        "session": {
            "type": "transcription",
            "audio": {"input": {
                "format": {"type": "audio/pcm", "rate": 16000},
                "transcription": ({"model": dep, "language": lang} if lang else {"model": dep}),
                "turn_detection": None,
                "noise_reduction": None,
            }},
        },
    }
    ws.send(json.dumps(payload))
    updated = wait_for("session.updated")
    if updated:
        _p("✓ 会话配置成功（模型、采样率、语言均已接受）")
    else:
        _p("✗ 没等到 session.updated：常见原因是部署名写错，或该模型不在这个区域")
    ws.close()
    return 0 if updated else 2


def cmd_providers(_args) -> int:
    from . import providers

    loaded = providers.discover()
    _p("[识别] " + ", ".join(providers.list_asr()))
    _p("[翻译] " + ", ".join(providers.list_mt()))
    _p("[插件] " + (", ".join(loaded) if loaded else "无（把模块放进 echobridge/plugins/ 即可）"))
    _p("")
    _p("新增一家供应商：实现 build(cfg, on_error) 返回实例，然后 register_asr/mt，")
    _p("或直接把模块放进 echobridge/plugins/。参考 plugins/_template.py。")
    return 0


def cmd_probe(args) -> int:
    from .probe import run

    return run(wav=args.wav, skip_asr=args.skip_asr)


def cmd_probe_asr(args) -> int:
    """只做 WebSocket 握手，逐个 dev_pid 打印服务端第一帧，用来判断权限范围。"""
    import json
    import time
    import uuid

    import websocket

    cfg = AppConfig.load()
    appid = args.appid or cfg.baidu.app_id
    key = args.key or cfg.baidu.api_key
    if not (appid and key):
        _p("需要 appid 与 api key：--appid/--key，或先在设置里填好")
        return 2
    _p(f"appid={appid}  key={key[:4]}***{key[-4:]}  长度={len(key)}")

    pids = [int(x) for x in (args.dev_pids or "15372,1537,17372").split(",")]
    results: list[tuple[int, int | None]] = []
    for pid in pids:
        code: int | None = None
        try:
            ws = websocket.create_connection(
                f"wss://vop.baidu.com/realtime_asr?sn={uuid.uuid4()}", timeout=8, enable_multithread=True
            )
            t0 = time.perf_counter()
            ws.send(json.dumps({"type": "START", "data": {
                "appid": int(appid) if str(appid).isdigit() else appid,
                "appkey": key, "dev_pid": pid,
                "cuid": "echobridge-diag", "format": "pcm", "sample": 16000,
            }}))
            # START 之后必须立刻推音频：服务端 5 秒收不到音频就回 -3101，
            # 那只是"你还没开始说"，并不代表不可用。推 100ms 静音让它给出真实判定。
            ws.send_binary(b"\x00" * 3200)
            obj: dict = {}
            deadline = time.time() + 6
            while time.time() < deadline:
                msg = ws.recv()
                if not msg:
                    break
                try:
                    cand = json.loads(msg)
                except Exception:
                    continue
                if cand.get("type") == "HEARTBEAT":
                    continue
                obj = cand
                break
            ms = (time.perf_counter() - t0) * 1000
            ws.close()
            code = obj.get("err_no")
            note = ""
            if code == -3004:
                note = "  ← 该模型无权限"
            elif code == -3008:
                note = "  ← 鉴权通过，缺 user 参数（说明密钥没问题）"
            elif code == -3101:
                note = "  ← 可用（鉴权通过，服务端只是在等音频）"
            elif code in (0, -3005):
                note = "  ← 可用"
            _p(f"dev_pid={pid:6d}  {ms:5.0f}ms  err_no={code}  {obj.get('err_msg','')}{note}")
        except Exception as e:
            _p(f"dev_pid={pid:6d}  异常 {type(e).__name__}: {e}")
        results.append((pid, code))
        time.sleep(0.3)

    ok = [pid for pid, code in results if code in (0, -3005, -3101)]
    denied = [pid for pid, code in results if code == -3004]
    _p("")
    if ok:
        _p(f"结论：{', '.join(map(str, ok))} 可用，可以开工。")
    elif denied and len(denied) == len(results):
        _p("结论：这个 AppID 没有开通「实时语音识别」接口（服务端回 6: No permission）。")
        _p("      百度智能云 → 语音技术 → 应用列表 → 编辑该应用 → 勾选「实时语音识别」→ 保存。")
        _p("      保存后等几分钟，再跑一次本命令确认。")
        _p("      在开通之前，程序会把它当成不可用并自动降级到别的引擎。")
    else:
        _p("结论：部分模型不可用，见上面逐行结果。")
    return 0


def cmd_config(args) -> int:
    cfg = AppConfig.load()
    if args.show:
        _p(json.dumps(cfg.redacted(), ensure_ascii=False, indent=2))
        return 0
    if args.set:
        for pair in args.set:
            if "=" not in pair:
                _p(f"忽略非法项 {pair}")
                continue
            path, val = pair.split("=", 1)
            sec, _, key = path.partition(".")
            if not key or not hasattr(cfg, sec):
                _p(f"未知配置项 {path}")
                continue
            target = getattr(cfg, sec)
            if not hasattr(target, key):
                _p(f"未知配置项 {path}")
                continue
            cur = getattr(target, key)
            if isinstance(cur, bool):
                val = val.lower() in ("1", "true", "yes", "on")
            elif isinstance(cur, int):
                val = int(val)
            elif isinstance(cur, float):
                val = float(val)
            setattr(target, key, val)
        p = cfg.save()
        _p(f"已写入 {p}")
        return 0
    _p("用法: config --show | config --set audio.source=mic mt.api_key=sk-xxx")
    return 0


def main(argv: list[str] | None = None) -> int:
    _ensure_streams()
    if argv is None:
        argv = sys.argv[1:]
    if not argv:
        argv = ["run"]  # 双击 run.bat 就直接起界面

    ap = argparse.ArgumentParser(prog="echobridge", description="EchoBridge 同传台")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("devices", help="列出音频设备").set_defaults(func=cmd_devices)
    sub.add_parser("doctor", help="环境自检").set_defaults(func=cmd_doctor)

    t = sub.add_parser("transcribe", help="用 wav 跑完整管线（不需要麦克风）")
    t.add_argument("wav")
    t.add_argument("--realtime", action="store_true", help="按真实语速灌入，延迟数字才有意义")
    t.add_argument("--no-mt", action="store_true", help="跳过翻译，只测识别")
    t.set_defaults(func=cmd_transcribe)

    r = sub.add_parser("run", help="启动桌面界面")
    r.add_argument("--source", choices=["loopback", "mic"])
    r.add_argument("--device")
    r.add_argument("--no-mt", action="store_true")
    r.set_defaults(func=cmd_run)

    p = sub.add_parser("probe-baidu", help="百度链路体检（token/翻译/识别）")
    p.add_argument("--wav", default="samples/speech_zh.mp3")
    p.add_argument("--skip-asr", action="store_true")
    p.set_defaults(func=cmd_probe)

    ps = sub.add_parser("probe-speech", help="测 Speech SDK 流式识别（原版 iTour 同款，需 region）")
    ps.add_argument("--wav", default="samples/speech_zh.mp3")
    ps.add_argument("--key")
    ps.add_argument("--region")
    ps.add_argument("--language", default=None)
    ps.add_argument("--phrases")
    ps.set_defaults(func=cmd_probe_speech)

    pe = sub.add_parser("probe-engine", help="用一段音频实跑指定引擎，验收凭证")
    pe.add_argument("--provider", required=True,
                    choices=["aliyun", "volc", "google", "baidu", "qwen_translate",
                             "azure_translate", "azure_speech"],
                    help="要测的识别引擎")
    pe.add_argument("--wav", default="samples/speech_zh.mp3")
    pe.add_argument("--key", help="临时覆盖凭证（不改配置）")
    pe.add_argument("--region", help="Azure 区域")
    pe.add_argument("--endpoint", help="Azure 端点")
    pe.add_argument("--appkey", help="阿里 AppKey")
    pe.add_argument("--language", help="识别语言，如 zh / en")
    pe.add_argument("--target", help="目标语言（自带译文的引擎用），如 en")
    pe.add_argument("--model", help="Google 模型，如 chirp_3 / short / long")
    pe.add_argument("--area", help="Google 区域，如 us / global / eu")
    pe.add_argument("--phrases", help="热词，逗号分隔")
    pe.set_defaults(func=cmd_probe_engine)

    pg = sub.add_parser(
        "ping-google", help="测各 Google 语音区域端点的网络延迟（不需要凭证）"
    )
    pg.add_argument("--times", type=int, default=3, help="每个端点测几次，取中位数")
    pg.add_argument("--timeout", type=float, default=5.0, help="单次连接超时（秒）")
    pg.set_defaults(func=cmd_ping_google)

    pt = sub.add_parser(
        "probe-translate", help="测识别+翻译一体（原版同款 TranslationRecognizer，需 region）"
    )
    pt.add_argument("--wav", default="samples/speech_zh.mp3")
    pt.add_argument("--key")
    pt.add_argument("--region")
    pt.add_argument("--source", help="源语言，如 zh（默认取设置里的语言）")
    pt.add_argument("--target", help="目标语言，如 en（默认取面板的目标语言）")
    pt.add_argument("--phrases")
    pt.set_defaults(func=cmd_probe_translate)

    pz = sub.add_parser("probe-azure", help="测 Azure MAI Streaming 的连接与会话配置")
    pz.add_argument("--endpoint")
    pz.add_argument("--key")
    pz.add_argument("--deployment")
    pz.add_argument("--language", default=None)
    pz.set_defaults(func=cmd_probe_azure)

    pv = sub.add_parser("providers", help="列出已注册的供应商与插件")
    pv.set_defaults(func=cmd_providers)

    pa = sub.add_parser("probe-asr", help="只测实时识别握手，判断权限范围")
    pa.add_argument("--appid")
    pa.add_argument("--key")
    pa.add_argument("--dev-pids", dest="dev_pids")
    pa.set_defaults(func=cmd_probe_asr)

    c = sub.add_parser("config", help="查看/修改配置")
    c.add_argument("--show", action="store_true")
    c.add_argument("--set", nargs="*")
    c.set_defaults(func=cmd_config)

    args = ap.parse_args(argv)
    from . import providers

    providers.discover()  # 加载 plugins 目录里的第三方供应商
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
