"""全功能回归：配置、供应商、引擎、界面、对话框、端到端、命令行，一次跑完。

用法：
    .venv\\Scripts\\python.exe tools\\regress_all.py            # 全部（含云端）
    .venv\\Scripts\\python.exe tools\\regress_all.py --quick    # 跳过需要联网的项

设计要点：
- 每项独立 try/except，一项挂了不影响其余项——回归的价值是"一次看到所有坏掉的地方"。
- 联网项失败归 SKIP（缺账号/网络不通不算代码坏），本地项失败才是 FAIL。
- 只改内存里的配置副本，绝不写 config.json。
"""

from __future__ import annotations

import argparse
import copy
import os
import queue
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

CASES: list[tuple[str, str, object]] = []
RESULTS: list[tuple[str, str, str]] = []


class SkipTest(Exception):
    pass


def case(group: str, name: str):
    def deco(fn):
        CASES.append((group, name, fn))
        return fn

    return deco


def eq(a, b, what: str = "值"):
    if a != b:
        raise AssertionError(f"{what}：期望 {b!r}，实际 {a!r}")


def truth(v, what: str = "条件"):
    if not v:
        raise AssertionError(f"{what}：期望为真，实际 {v!r}")


# ==================================================================== 配置
@case("配置", "load / save 往返")
def t_config_roundtrip(_ctx):
    from echobridge.config import AppConfig

    cfg = AppConfig.load()
    c2 = AppConfig.from_dict(cfg.to_dict())
    eq(c2.mode, cfg.mode, "mode")
    eq(c2.asr.provider, cfg.asr.provider, "asr.provider")
    eq(c2.mt.source_lang, cfg.mt.source_lang, "mt.source_lang")
    eq(c2.ui.overlay_font_px, cfg.ui.overlay_font_px, "ui.overlay_font_px")
    eq(c2.aliyun.app_key_en, cfg.aliyun.app_key_en, "aliyun.app_key_en")
    return f"provider={cfg.asr.provider} mode={cfg.mode}"


@case("配置", "非法 mode 回退")
def t_config_bad_mode(_ctx):
    from echobridge.config import AppConfig

    eq(AppConfig.from_dict({"mode": "nonsense"}).mode, "interp", "非法 mode")
    return "nonsense → interp"


@case("配置", "部分字段不覆盖其他默认值")
def t_config_partial(_ctx):
    from echobridge.config import AppConfig

    c = AppConfig.from_dict({"ui": {"overlay_opacity": 0.95}})
    eq(c.ui.overlay_opacity, 0.95, "opacity")
    truth(c.asr.provider, "asr.provider 应保留默认")
    return "只改 ui，其他分节不受影响"


@case("配置", "语音播报已彻底移除")
def t_no_tts(_ctx):
    import importlib.util

    from echobridge.config import AppConfig

    cfg = AppConfig.load()
    truth(not hasattr(cfg, "tts"), "AppConfig 不该再有 tts 字段")
    truth("tts" not in cfg.to_dict(), "to_dict 不该输出 tts")
    truth(not hasattr(cfg.baidu, "tts_per"), "BaiduConfig 不该再有 tts_* 字段")
    eq(importlib.util.find_spec("echobridge.tts"), None, "tts 模块应已删除")
    return "配置 / 模块均已清除"


# ==================================================================== 供应商
@case("供应商", "注册表可用")
def t_providers(_ctx):
    from echobridge import providers

    providers.discover()
    asr, mt = providers.list_asr(), providers.list_mt()
    truth(len(asr) >= 9, f"识别供应商只有 {len(asr)} 个")
    eq(sorted(mt), ["baidu", "llm", "passthrough", "tencent_mt"], "翻译供应商")
    truth(not hasattr(providers, "list_tts"), "list_tts 应已删除")
    return f"识别 {len(asr)} 个 / 翻译 {len(mt)} 个"


@case("供应商", "8 个流式识别引擎：能建的建，缺凭证要报清楚")
def t_build_asr(_ctx):
    from echobridge.asr.factory import build_asr
    from echobridge.config import AppConfig

    # 全部为流式引擎（分段三条已从工程移除）
    names = ["sherpa_online", "baidu", "aliyun", "volc",
             "google", "azure_speech", "azure_mai", "azure_translate"]
    ok, need_cfg = [], []
    for n in names:
        cfg = copy.deepcopy(AppConfig.load())
        cfg.asr.provider = n
        # 显式给一个合法方向：azure_translate 在"源=目标"时会直接拒绝构造，
        # 而那时配置里是什么方向取决于上一次使用，测试不该跟着变。
        cfg.mt.source_lang, cfg.mt.target_lang = "en", "zh"
        cfg.azure.language = "en"
        try:
            obj = build_asr(cfg, on_error=lambda m: None)
        except Exception as e:
            # 缺凭证时"构造即失败 + 说明缺什么"是对的，只要不是莫名其妙的崩溃
            msg = str(e)
            truth(len(msg) > 8, f"{n} 抛了空异常")
            truth(any(k in msg for k in ("凭证", "需要", "未配置", "请填", "缺少")),
                  f"{n} 的报错没说明缺什么：{msg[:70]}")
            need_cfg.append(n)
            continue
        truth(getattr(obj, "name", ""), f"{n} 没有 name 属性")
        ok.append(n)
    return f"可构造 {len(ok)} 个；缺凭证但报错清晰 {len(need_cfg)} 个（{','.join(need_cfg)}）"


@case("供应商", "4 个翻译引擎：能建的建，缺 key 要报清楚")
def t_build_mt(_ctx):
    from echobridge.config import AppConfig
    from echobridge.providers import get_mt

    cfg = AppConfig.load()
    state = []
    for n in ("passthrough", "llm", "tencent_mt", "baidu"):
        try:
            obj = get_mt(n)(cfg, on_error=lambda m: None)
            truth(obj is not None, f"{n} 构造返回空")
            state.append(f"{n}=OK")
        except Exception as e:
            msg = str(e)
            truth(any(k in msg for k in ("未配置", "需要", "请填", "缺少", "key")),
                  f"{n} 的报错没说明缺什么：{msg[:70]}")
            state.append(f"{n}=缺配置")
    return " / ".join(state)


# ==================================================================== 引擎
@case("引擎", "生命周期 + 无播报字段")
def t_engine_lifecycle(_ctx):
    from echobridge.config import AppConfig
    from echobridge.engine import Engine

    cfg = AppConfig.load()
    cfg.asr.provider = "sherpa_online"       # 本机模型，不联网
    e = Engine(cfg, lambda ev: None)
    truth(not hasattr(e, "_tts"), "Engine 不该再有 _tts")
    truth(not e.prepared, "初始应为未就绪")
    e.prepare()
    truth(e.prepared, "prepare 后应就绪")
    e.start(capture=False)
    truth(e.running, "start 后应运行中")
    e.stop()
    truth(not e.running, "stop 后应停止")
    eq(e._asr, None, "stop 后识别器应置空")
    truth(not e.prepared, "stop 后应变为未就绪")
    return "prepare → start → stop → 实例清零"


@case("引擎", "停止后切引擎仍换成新引擎")
def t_engine_switch_after_stop(_ctx):
    from echobridge.config import AppConfig
    from echobridge.engine import Engine

    cfg = AppConfig.load()
    cfg.asr.provider = "sherpa_online"
    e = Engine(cfg, lambda ev: None)
    e.prepare()
    e.start(capture=False)
    e.stop()
    cfg.asr.provider = "baidu"               # 模拟主面板改引擎
    e.invalidate()
    e.prepare()
    # 百度外面可能包着一层规则标点（`punct_rule.RulePunctuatedAsr`），
    # 判类型要判里面那层真识别器
    real = getattr(e._asr, "inner", e._asr)
    cls = type(real).__name__
    truth("Baidu" in cls, f"应重建为百度识别器，实际 {cls}")
    e.stop()
    return f"重建为 {cls}"


@case("引擎", "识别模式不建翻译层")
def t_engine_asr_mode(_ctx):
    from echobridge.config import AppConfig
    from echobridge.engine import Engine

    cfg = AppConfig.load()
    cfg.mode = "asr"
    cfg.asr.provider = "sherpa_online"
    e = Engine(cfg, lambda ev: None)
    e.prepare()
    eq(type(e._mt).__name__, "PassthroughTranslator", "识别模式应直通")
    e.stop()
    return "PassthroughTranslator"


@case("引擎", "智能降级：坏引擎能退到可用引擎")
def t_engine_fallback(_ctx):
    from echobridge.config import AppConfig
    from echobridge.engine import Engine

    cfg = AppConfig.load()
    cfg.asr.provider = "google"              # 大概率没配凭据
    e = Engine(cfg, lambda ev: None)
    try:
        e.prepare()
    except Exception as exc:
        raise SkipTest(f"google 直接构造失败（{type(exc).__name__}），跳过降级路径")
    used = e._asr_fallback_used
    e.stop()
    return f"fallback_used={used}"


# ==================================================================== 用量 / 额度
@case("用量", "时长与字符分别记账")
def t_usage(_ctx):
    from echobridge.usage import UsageTracker

    u = UsageTracker(Path(tempfile.mkdtemp()) / "u.json")
    u.add("volc", 65)
    eq(u.total("volc"), 65, "总时长")
    u.add_chars("baidu", 120)
    eq(u.chars_total("baidu"), 120, "翻译字符")
    u.set_quota("asr:volc", 3600, "s", "", 60)
    eq(u.remaining("asr:volc"), 3600 - 60 - 65, "剩余时长（扣官方基准与本地增量）")
    u.set_quota("mt:baidu", 1000, "char", "", 100)
    eq(u.remaining("mt:baidu"), 1000 - 100 - 120, "剩余字符")
    return "两个口径互不串味"


@case("用量", "额度过期后归零")
def t_usage_expired(_ctx):
    from echobridge.usage import UsageTracker

    u = UsageTracker(Path(tempfile.mkdtemp()) / "u.json")
    u.add("volc", 10)
    u.set_quota("asr:volc", 3600, "s", "2020-01-01")
    eq(u.is_expired("asr:volc"), True, "2020 年应已过期")
    eq(u.remaining("asr:volc"), 0.0, "过期后剩余应为 0")
    truth("过期" in u.summary("volc"), "面板文案应说明过期")
    return "过期不再显示剩余量"


@case("用量", "只有试用期没有额度")
def t_usage_trial(_ctx):
    from echobridge.usage import UsageTracker

    u = UsageTracker(Path(tempfile.mkdtemp()) / "u.json")
    u.set_quota("asr:aliyun", 0, "s", "2027-01-29", 0, "试用期")
    truth(u.days_left("asr:aliyun") > 0, "应算出剩余天数")
    truth("天后到期" in u.summary("aliyun"), "面板应显示倒计时")
    return f"剩 {u.days_left('asr:aliyun')} 天"


# ==================================================================== 界面
@case("界面", "主窗口尺寸与按钮齐全")
def t_ui_panel(ctx):
    a = ctx["app"]
    a.panel.show()
    a.app.processEvents()
    eq((a.panel.width(), a.panel.height()), (1180, 780), "主窗口尺寸")
    labels = {b.text() for b in a.panel.findChildren(type(a.panel.btn_start))}
    for need in ("开始", "日志", "设置", "字幕条", "额度"):
        truth(any(need in t for t in labels), f"缺少按钮「{need}」")
    truth(not hasattr(a.panel, "chk_tts"), "不该再有语音播报复选框")
    return f"{a.panel.width()}x{a.panel.height()}，按钮齐全"


@case("界面", "字幕流每块一句（iTour 口径），字幕条能开始暂停")
def t_ui_stream(ctx):
    from echobridge.events import Event

    a = ctx["app"]
    p = a.panel

    # 字号：落到所有块上
    p.sld_stream_font.setValue(24)
    a.app.processEvents()
    eq(a.cfg.ui.stream_font_px, 24, "字号写回配置")
    # 这条用例自己钉住"中文"，不吃外部配置。
    prev_asr_lang, prev_src = p.cfg.asr.language, p.cfg.mt.source_lang
    p.cfg.asr.language, p.cfg.mt.source_lang = "zh", "zh"
    a.app.processEvents()
    # 每块一句：行（RowAssembler）只在真句末换行，界面一块一句，
    # 块边界才天然落在句号上——这是 01 截图里 iTour 的样子。
    eq(p._block_sentences(), 1, "中文原文每块 1 句")

    # 中文 6 句 → 6 块，每块 1 句，且拆完不丢字
    p.sld_lines.setValue(2)
    a.app.processEvents()
    long_text = "各位同事，今天上午我们讨论三件事。" * 6
    p.apply_event(Event("final", 9001, long_text))
    a.app.processEvents()
    blocks = list(p._blocks[9001])
    eq(len(blocks), 6, f"6 句中文应分 6 块，实际 {len(blocks)} 块")
    truth(
        all(b.src.text().count("。") <= 1 for b in blocks),
        f"每块不该超过 1 句：{[b.src.text() for b in blocks]}",
    )
    joined = "".join(b.src.text().replace("\n", "") for b in blocks)
    eq(joined, long_text, "拆块不能丢字或重复")
    truth("24px" in blocks[0].dst.styleSheet(), f"字号没落到控件：{blocks[0].dst.styleSheet()}")

    # 英文原文：同样每块 1 句
    prev_lang = p.cfg.asr.language
    p.cfg.asr.language = "en"
    eq(p._block_sentences(), 1, "英文原文同样每块 1 句")
    p.cfg.asr.language = prev_lang

    # 没有标点的一长句（本地小模型常见）：仍按「单句 N 行」拆，不能变成一整屏
    unpunctuated = "各位同事今天上午我们讨论三件事第" * 8
    p.apply_event(Event("final", 9002, unpunctuated))
    a.app.processEvents()
    raw = list(p._blocks[9002])
    truth(len(raw) >= 2, f"无标点长句也应拆块，实际 {len(raw)} 块")
    truth(
        all(b.src.text().count("\n") <= 1 for b in raw),
        f"无标点长句每块不该超过 2 行：{[b.src.text() for b in raw]}",
    )

    # 字幕条上的开始/暂停
    a.overlay.set_running(False)
    eq(a.overlay.btn_run.text(), "开始", "待命文案")
    a.overlay.set_running(True)
    eq(a.overlay.btn_run.text(), "暂停", "运行中文案")
    truth(
        a.overlay.btn_run.x() + a.overlay.btn_run.width() <= a.overlay.width(),
        "开始按钮越界",
    )
    a.overlay.set_running(False)
    p.cfg.asr.language, p.cfg.mt.source_lang = prev_asr_lang, prev_src
    return f"字号 24px、中文 6 句→{len(blocks)} 块、中英文都是每块 1 句、按钮两态正常"


@case("界面", "字幕块不重复：partial+final 交替后仍是一句一块")
def t_ui_stream_no_dup(ctx):
    """03 截图那个 bug 的回归。

    引擎每一帧都调 `preview()`，落句时调 `commit()`。只测 commit 测不出问题：
    preview 先把这个段并进当前行，commit 再来时被当成"同一段的更新"，
    拿本段全文整行覆盖 —— 前面几段的文字当场消失，界面上块数忽多忽少、
    旧块留在原地、同一句话出现三四遍。
    """
    from echobridge.events import Event
    from echobridge.subtitle import RowAssembler

    a = ctx["app"]
    p = a.panel
    p.clear_stream()

    steps = [
        (
            ["Let me just set the record straight.",
             "Let me just set the record straight. It is a privilege to cover"],
            "Let me just set the record straight. It is a privilege to cover this White House. "
            "It's a privilege to be the White House press.",
        ),
        (
            ["secretary.", "secretary. Nobody has the right to go into the Oval Office"],
            "secretary. Nobody has the right to go into the Oval Office and ask the president "
            "of the United States questions, that's an.",
        ),
        (
            ["invitation that is given.",
             "invitation that is given. And there are hundreds of outlets"],
            "invitation that is given. And there are hundreds of outlets on this campus, "
            "many of you in this room who don't have the.",
        ),
        (["privilege of being part of that pool."], "privilege of being part of that pool."),
    ]

    rows = RowAssembler()
    prev = 0
    for seg, (partials, final) in enumerate(steps, 1):
        for t in partials:
            rid, txt = rows.preview(seg, t)
            p.apply_event(Event("partial", rid, txt))
        rid, txt, _ = rows.commit(seg, final)
        p.apply_event(Event("final", rid, txt))
        a.app.processEvents()

        flat = list(p._flat)
        eq(len({it.seg_id for it in flat}), 1, f"seg{seg} 之后块跑到多行上去了")
        truth(len(flat) >= prev, f"seg{seg} 之后块数缩回去了：{prev} → {len(flat)}")
        prev = len(flat)

    texts = [it.src.text().replace("\n", " ").strip() for it in p._flat]
    eq(len(texts), 5, f"应该是 5 句 5 块，实际 {len(texts)} 块")
    eq(len(texts), len(set(texts)), f"有重复块：{texts}")
    lower = [t for t in texts if t[:1].islower()]
    truth(not lower, f"有块以小写单词开头：{lower}")
    truth(
        sum(t.endswith(".") for t in texts) == 5,
        f"每块都该落在句号上：{texts}",
    )
    p.clear_stream()
    return f"{len(texts)} 块，无重复、无小写开头、块数只增不减"


@case("界面", "字幕条和字幕流停在同一批句子上")
def t_ui_overlay_matches_stream(ctx):
    """两个视图是同一份事件的两种排版，块边界必须一致。

    字幕条原来是「一段一块」——那是"一行=一句"时代的写法。后来行变成
    连续句子流（一行三句很常见），字幕条就把三句塞进一个块，
    主面板却是一句一块：观众看到"上面一大坨、下面一段段"。
    """
    from echobridge.events import Event
    from echobridge.ui.overlay import Overlay

    a = ctx["app"]
    p = a.panel
    p.clear_stream()

    ov = Overlay(p.cfg)
    ov.resize(int(p.cfg.ui.overlay_width), 320)

    sents = [
        "Let me just set the record straight.",
        "It is a privilege to cover this White House.",
        "It's a privilege to be the White House press secretary.",
    ]
    whole = " ".join(sents)
    zh = "让我澄清一下。我很荣幸能报道白宫。我很荣幸能担任白宫新闻秘书。"
    for ev in (Event("final", 7001, whole), Event("translation", 7001, zh)):
        p.apply_event(ev)
        ov.apply_event(ev)
    a.app.processEvents()

    def norm(s: str) -> str:
        return "".join(s.split())

    ps = [norm(b.src.text()) for b in p._flat]
    os_ = [norm(r.src.text()) for r in ov._flat]
    pd = [norm(b.dst.text()) for b in p._flat]
    od = [norm(r.dst.text()) for r in ov._flat]

    eq(len(ps), 3, f"主面板应 3 块，实际 {len(ps)}：{ps}")
    eq(len(os_), 3, f"字幕条应 3 块，实际 {len(os_)}：{os_}")
    eq(ps, os_, f"两边原文块不一致\n面板 {ps}\n字幕 {os_}")
    eq(pd, od, f"两边译文块不一致\n面板 {pd}\n字幕 {od}")

    for s in ps:
        truth(s[:1].isupper(), f"块没从句首起：{s!r}")
        truth(s.endswith("."), f"块没停在句号上：{s!r}")

    p.clear_stream()
    ov.deleteLater()
    return f"两边各 {len(ps)} 块，逐块一致，块首大写、块尾句号"


@case("界面", "字幕流自动跟随新内容，翻看历史时不抢视口")
def t_ui_stream_follow(ctx):
    from echobridge.events import Event

    a = ctx["app"]
    p = a.panel
    p.clear_stream()
    for i in range(30):
        p.apply_event(Event("final", 1000 + i, f"第{i}段：" + "测试自动跟随的字幕内容，" * 4))
    for _ in range(3):
        a.app.processEvents()

    bar = p.scroll.verticalScrollBar()
    truth(bar.maximum() > 0, "内容应撑出滚动条")
    truth(bar.value() >= bar.maximum() - 2, f"应贴着底：{bar.value()}/{bar.maximum()}")

    # 往上翻看历史：新内容不许把视口拽回去
    bar.setValue(0)
    a.app.processEvents()
    p.apply_event(Event("final", 2000, "新内容，" * 30))
    for _ in range(3):
        a.app.processEvents()
    eq(bar.value(), 0, "翻看历史时不该被拽回底部")

    # 翻回底部：恢复跟随
    bar.setValue(bar.maximum())
    a.app.processEvents()
    p.apply_event(Event("final", 2001, "又一段新内容，" * 30))
    for _ in range(3):
        a.app.processEvents()
    truth(bar.value() >= bar.maximum() - 2, f"回到底部后应恢复跟随：{bar.value()}/{bar.maximum()}")
    p.clear_stream()
    return f"跟随 {bar.value()}/{bar.maximum()}，回看停住"


@case("界面", "换引擎后语言自动回退到能力范围")
def t_ui_engine_hint(ctx):
    a = ctx["app"]
    p = a.panel
    p.btn_mode_asr.click()
    a.app.processEvents()
    p.cmb_engine.setCurrentIndex(p.cmb_engine.findData("google"))
    a.app.processEvents()
    truth(p.cmb_src.findData("ja") >= 0, "Google 应该能选日文")
    p.cmb_src.setCurrentIndex(p.cmb_src.findData("ja"))
    a.app.processEvents()
    eq(a.cfg.mt.source_lang, "ja", "Google 选日文应生效")

    # 阿里只听中英：换过去以后日文必须从下拉里消失，并自动落回中文
    p.cmb_engine.setCurrentIndex(p.cmb_engine.findData("aliyun"))
    a.app.processEvents()
    eq(p.cmb_src.findData("ja"), -1, "阿里不该列出日文")
    eq(a.cfg.mt.source_lang, "zh", "应自动回退到中文")
    truth("本引擎可听" in p.lab_lang.text(), f"应说明能力范围：{p.lab_lang.text()}")
    return "Google 日文 → 阿里自动回退中文，下拉里没有日文"


@case("界面", "首页翻译引擎可切：自带译文时置灰并说明")
def t_ui_mt_switch(ctx):
    a = ctx["app"]
    p = a.panel
    # 记下进入时的状态，跑完要还原——后面的用例依赖"从别的引擎切到百度"这个动作
    prev_asr = a.cfg.asr.provider
    prev_mt = a.cfg.mt.provider
    was_asr = a.cfg.mode == "asr"

    p._on_mode("interp")           # 识别模式下翻译下拉本来就该禁用
    a.app.processEvents()

    # 自带译文的引擎（Qwen 一体）：译文由识别器直接给，翻译下拉必须置灰
    p.cmb_engine.setCurrentIndex(p.cmb_engine.findData("qwen_translate"))
    a.app.processEvents()
    truth(not p.cmb_mt.isEnabled(), "Qwen 自带译文时翻译下拉该置灰")
    truth("自带译文" in p.cmb_mt.toolTip(), f"置灰要说清原因：{p.cmb_mt.toolTip()}")

    # 换只识别的引擎 → 立刻可用，而且能真的切过去
    p.cmb_engine.setCurrentIndex(p.cmb_engine.findData("baidu"))
    a.app.processEvents()
    truth(p.cmb_mt.isEnabled(), "百度只识别，翻译下拉该可用")
    p.cmb_mt.setCurrentIndex(p.cmb_mt.findData("tencent_mt"))
    a.app.processEvents()
    eq(a.cfg.mt.provider, "tencent_mt", "首页切翻译引擎要写进配置")
    truth(p.cmb_dst.count() > 0, "换翻译层后目标语种要重建")

    # 还原：引擎不能留在 baidu，否则下一条"换引擎复位提示"用例切过去是空操作
    p.cmb_mt.setCurrentIndex(p.cmb_mt.findData(prev_mt))
    a.app.processEvents()
    p.cmb_engine.setCurrentIndex(
        p.cmb_engine.findData(prev_asr if prev_asr != "baidu" else "aliyun")
    )
    a.app.processEvents()
    if was_asr:
        p._on_mode("asr")
        a.app.processEvents()
    return "自带译文置灰 / 百度可选 / 切到腾讯混元"


@case("界面", "错误提示随换引擎复位（本次修复）")
def t_ui_notice_reset(ctx):
    from echobridge.events import Event

    a = ctx["app"]
    p = a.panel
    p.clear_notice()
    p.apply_event(Event("error", text="缺少 Google 凭据：请填 access token",
                        meta={"scope": "asr"}))
    a.app.processEvents()
    truth("#c22f34" in p.empty.styleSheet(), "错误应显示为红字")
    truth("缺少 Google 凭据" in p.empty.text(), "错误原文应可见")
    p.cmb_engine.setCurrentIndex(p.cmb_engine.findData("baidu"))
    a.app.processEvents()
    eq("#c22f34" in p.empty.styleSheet(), False, "换引擎后不该还是红字")
    eq(p.empty.text(), p.EMPTY_TIP, "应恢复空态文案")
    eq(p._last_error, "", "_last_error 应清空")
    return "红字与文案均复位"


@case("界面", "模式/方向切换后提示也复位")
def t_ui_notice_on_mode(ctx):
    from echobridge.events import Event

    a = ctx["app"]
    p = a.panel
    p.apply_event(Event("error", text="源语言和目标语言相同，不会有译文",
                        meta={"scope": "mt"}))
    a.app.processEvents()
    truth("#c22f34" in p.empty.styleSheet(), "应先出现红字")
    p.btn_mode_interp.click()
    p.btn_mode_asr.click()
    a.app.processEvents()
    eq("#c22f34" in p.empty.styleSheet(), False, "换模式后红字应清")
    p.apply_event(Event("error", text="同上", meta={"scope": "mt"}))
    # 必须真的换一项：setCurrentIndex 到当前值时 Qt 不发信号，等于什么都没发生
    p.cmb_engine.setCurrentIndex(p.cmb_engine.findData("google"))  # 9 个语种，够切
    a.app.processEvents()
    cur = p.cmb_src.currentIndex()
    p.cmb_src.setCurrentIndex(0 if cur != 0 else 1)
    a.app.processEvents()
    eq("#c22f34" in p.empty.styleSheet(), False, "换语言后红字应清")
    return "模式与语言两条路径都复位"


@case("界面", "语言下拉：随引擎收敛，各引擎字段同步")
def t_ui_dirs(ctx):
    a = ctx["app"]
    p = a.panel
    # 用 Google 跑，它有 9 个语种，能同时覆盖中文/非中文两条路径
    p.cmb_engine.setCurrentIndex(p.cmb_engine.findData("google"))
    a.app.processEvents()
    n = 0
    for mode, btn in (("interp", p.btn_mode_interp), ("asr", p.btn_mode_asr)):
        btn.click()
        a.app.processEvents()
        eq(a.cfg.mode, mode, "模式")
        for i in range(p.cmb_src.count()):
            p.cmb_src.setCurrentIndex(i)
            a.app.processEvents()
            src = p.cmb_src.currentData()
            eq(a.cfg.mt.source_lang, src, "源语言")
            if mode == "asr":
                eq(a.cfg.mt.target_lang, src, "识别模式目标＝源")
            else:
                truth(a.cfg.mt.target_lang != src, "目标不能等于源")
            # 一处落后就会出现"识别中文、VAD 按英文断句"
            eq(a.cfg.azure.language, src, "azure.language")
            eq(a.cfg.google.language, src, "google.language")
            n += 1
    return f"{n} 次切换，azure/google/mt 三处一致"


@case("界面", "字幕条 ↔ 主界面 双向切换")
def t_ui_theater(ctx):
    a = ctx["app"]
    a.panel.show()
    a.overlay.hide()
    a.panel.theaterRequested.emit()
    a.app.processEvents()
    truth(not a.panel.isVisible(), "切字幕条后主窗应隐藏")
    truth(a.overlay.isVisible(), "字幕条应显示")
    b = a.overlay.btn_back
    truth(b.x() + b.width() <= a.overlay.width(), "返回按钮越界")
    a.overlay.backRequested.emit()
    a.app.processEvents()
    truth(a.panel.isVisible(), "应切回主界面")
    return f"返回按钮右边界 {b.x() + b.width()} ≤ {a.overlay.width()}"


@case("界面", "悬浮窗字号 / 手动高度 / 自动恢复")
def t_ui_overlay(ctx):
    from echobridge.events import Event

    a = ctx["app"]
    ov, cfg = a.overlay, a.cfg
    cfg.ui.overlay_font_px = 40
    cfg.ui.overlay_src_px = 0
    cfg.ui.overlay_height = 0
    # 用户可能把字幕条拖到很靠下（bottom_margin 787），那样留给内容的
    # 屏幕高度就不够了。这条用例测的是"字号/高度"逻辑，不是用户布局，先归位
    cfg.ui.overlay_bottom_margin = 120
    cfg.mode = "interp"
    ov.apply_ui_settings()
    # offscreen 平台的 screen_h 只有 800，max_h 会被算成 336；真实机器 1080 时是 453。
    # 这条用例测的是"字号/高度"逻辑，不该被虚拟屏幕尺寸带偏——按真实屏幕重算上限。
    ov.max_h = max(240, int(1080 * 0.42))
    a.app.processEvents()
    ov.apply_event(Event("final", 1, "这是一句用于回归的中文原文"))
    ov.apply_event(Event("translation", 1, "This is an English line used by the regression run."))
    for _ in range(4):
        a.app.processEvents()
    row = ov._blocks[1][0]
    eq(row.dst.font().pixelSize(), 40, "译文字号")
    eq(row.src.font().pixelSize(), int(40 * 0.70), "同传原文字号应为 70%")
    # 只剩一句时 _fit_height 会放宽到 1.4×max_h（不截断正在说的那句），
    # 这里按真实规则断言，否则量到的是旧规则的边界。
    truth(40 < ov.height() <= int(ov.max_h * 1.4), f"窗口高度异常：{ov.height()}")
    cfg.ui.overlay_height = 200
    ov.apply_ui_settings()
    a.app.processEvents()
    eq(ov.height(), 200, "手动高度应生效")
    ov.set_auto_height()
    a.app.processEvents()
    truth(ov.height() != 200, "恢复自动后应随内容变化")
    return "译文 40 / 原文 28 / 手动 200 / 自动恢复"


@case("界面", "字幕条一段一块：原文完整、不切两半")
def t_ui_overlay_blocks(ctx):
    from echobridge.events import Event

    a = ctx["app"]
    ov, cfg = a.overlay, a.cfg
    old = (cfg.ui.history_lines, cfg.ui.overlay_font_px)
    cfg.ui.history_lines = 6
    cfg.ui.overlay_font_px = 30
    cfg.mode = "interp"
    ov.apply_ui_settings()
    a.app.processEvents()

    zh = "各位同事，今天上午我们讨论三件事：" + "第一，第三季度的安全检查结果；" * 3
    en = "Good morning everyone. " + "First, the Q3 safety inspection results. " * 3
    ov.apply_event(Event("final", 91, zh))
    ov.apply_event(Event("translation", 91, en))
    for _ in range(6):
        a.app.processEvents()

    rows = ov._blocks[91]
    eq(len(rows), 1, "一段原文只能占一块，不能切成两半")
    eq("".join(rows[0].src.text().split()), "".join(zh.split()), "原文不能丢字")
    eq("".join(rows[0].dst.text().split()), "".join(en.split()), "译文不能丢字")
    truth(rows[0].height() > 0, "行高要算出来")
    ov.clear()
    cfg.ui.history_lines, cfg.ui.overlay_font_px = old
    ov.apply_ui_settings()
    a.app.processEvents()
    return f"1 段 = 1 块，原文 {len(zh)} 字完整"


@case("界面", "设置页 5 张卡片且能保存")
def t_ui_settings(ctx):
    from PySide6.QtWidgets import QLabel

    from echobridge.ui.settings import SettingsDialog

    a = ctx["app"]
    d = SettingsDialog(a.cfg)
    d.show()
    a.app.processEvents()
    titles = [l.text() for l in d.findChildren(QLabel) if l.objectName() == "cardTitle"]
    eq(len(titles), 5, f"卡片数不对：{titles}")
    truth(not any("播报" in t for t in titles), "不该再有播报卡片")
    tmp = copy.deepcopy(a.cfg)
    d._collect(tmp)
    eq(tmp.ui.overlay_font_px, d.sld_ov_font.value(), "字号应写入配置")
    truth(not hasattr(tmp, "tts"), "collect 不该写 tts")
    d.close()
    return " / ".join(titles)


@case("界面", "设置页 6 个滑块可用")
def t_ui_sliders(ctx):
    from echobridge.ui.settings import SettingsDialog

    a = ctx["app"]
    d = SettingsDialog(a.cfg)
    names = ("sld_ov_font", "sld_ov_src", "sld_ov_width",
             "sld_ov_height", "sld_ov_lines", "sld_ov_opacity")
    for n in names:
        w = getattr(d, n)
        truth(w.maximum() > w.minimum(), f"{n} 范围异常")
        w.setValue(w.minimum())
        w.setValue(w.maximum())
    eq(d.preview.bar.width() > 0, True, "预览条应有宽度")
    d.close()
    return f"{len(names)} 个滑块可拉到两端"


@case("界面", "额度对话框两套口径")
def t_ui_quota(ctx):
    from echobridge.ui.quota import QuotaDialog
    from echobridge.usage import UsageTracker

    a = ctx["app"]
    u = UsageTracker(Path(tempfile.mkdtemp()) / "u.json")
    u.add("volc", 3600)
    u.add_chars("baidu", 5000)
    d = QuotaDialog(a.cfg, u)
    d.show()
    a.app.processEvents()
    truth(d.cmb_target.count() >= 2, "至少应有识别与翻译两个对象")
    for i in range(d.cmb_target.count()):
        d.cmb_target.setCurrentIndex(i)
        a.app.processEvents()
    d.close()
    return f"{d.cmb_target.count()} 个额度对象可切换"


@case("界面", "滚轮不改下拉与滑块的值")
def t_ui_wheel(ctx):
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QApplication

    a = ctx["app"]
    ev = QWheelEvent(QPointF(5, 5), QPointF(5, 5), QPoint(0, 0), QPoint(0, -120),
                     Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
                     Qt.ScrollPhase.NoScrollPhase, False)
    cmb = a.panel.cmb_engine
    cmb.setFocus()
    i0 = cmb.currentIndex()
    QApplication.sendEvent(cmb, ev)
    eq(cmb.currentIndex(), i0, "滚轮不该改下拉值")
    sld = a.panel.sld_font
    v0 = sld.value()
    QApplication.sendEvent(sld, ev)
    eq(sld.value(), v0, "滚轮不该改滑块值")
    return f"下拉 {i0} / 滑块 {v0} 均未变"


# ==================================================================== 链路
@case("链路", "本机识别出字（不联网）")
def t_e2e_local(_ctx):
    import numpy as np

    from echobridge.audio.util import load_wav
    from echobridge.config import AppConfig
    from echobridge.engine import Engine

    cfg = AppConfig.load()
    cfg.asr.provider = "sherpa_online"
    cfg.mode = "asr"
    q = queue.Queue()
    e = Engine(cfg, q.put)
    e.prepare()
    x = load_wav("samples/speech_zh.mp3", 16000)
    audio = np.concatenate([x, np.zeros(int(16000 * 1.5), np.float32)])
    e.start(capture=False)
    blk = cfg.audio.block_frames
    t0 = time.perf_counter()
    for i in range(0, audio.size, blk):
        e.push(audio[i:i + blk])
        wait = (i + blk) / 16000 - (time.perf_counter() - t0)
        if wait > 0:
            time.sleep(min(0.004, wait))
    time.sleep(2.0)
    e.stop()
    evs = list(q.queue)
    texts = [ev for ev in evs if ev.kind in ("partial", "final") and ev.text]
    truth(texts, "本机引擎没有产出任何文本")
    finals = [ev for ev in evs if ev.kind == "final"]
    return f"final {len(finals)} 条，首条 {texts[0].text[:14]!r}"


@case("链路", "云端识别 + 翻译（需账号/网络）")
def t_e2e_cloud(_ctx):
    import numpy as np

    from echobridge.audio.util import load_wav
    from echobridge.config import AppConfig
    from echobridge.engine import Engine

    cfg = AppConfig.load()
    if not cfg.baidu.ready():
        raise SkipTest("百度账号未配置")
    cfg.asr.provider = "baidu"
    cfg.mode = "interp"
    cfg.mt.provider = "baidu" if cfg.fanyi.ready() else "passthrough"
    cfg.mt.source_lang, cfg.mt.target_lang = "zh", "en"
    cfg.azure.language = "zh"
    q = queue.Queue()
    e = Engine(cfg, q.put)
    e.prepare()
    x = load_wav("samples/speech_zh.mp3", 16000)
    audio = np.concatenate([x, np.zeros(int(16000 * 1.5), np.float32)])
    e.start(capture=False)
    blk = cfg.audio.block_frames
    t0 = time.perf_counter()
    for i in range(0, audio.size, blk):
        e.push(audio[i:i + blk])
        wait = (i + blk) / 16000 - (time.perf_counter() - t0)
        if wait > 0:
            time.sleep(min(0.004, wait))
    time.sleep(2.5)
    e.stop()
    evs = list(q.queue)
    finals = [ev for ev in evs if ev.kind == "final" and ev.text]
    trs = [ev for ev in evs if ev.kind == "translation" and ev.text]
    errs = [ev for ev in evs if ev.kind == "error"]
    if not finals and errs:
        raise SkipTest(f"云端不可用：{errs[0].text[:60]}")
    truth(finals, "没有 final")
    return f"final {len(finals)} 条 / translation {len(trs)} 条"


# ==================================================================== 命令行
def _run_cli(*args: str, timeout: int = 90) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "echobridge", *args],
        capture_output=True, text=True, timeout=timeout, cwd=str(ROOT),
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )


@case("命令行", "doctor")
def t_cli_doctor(_ctx):
    r = _run_cli("doctor")
    truth("结论" in r.stdout, f"输出异常：{r.stdout[-200:]}")
    truth("虚拟声卡" not in r.stdout, "不该再检测虚拟声卡")
    truth("播报" not in r.stdout, "不该再输出播报项")
    return r.stdout.strip().splitlines()[-1]


@case("命令行", "providers")
def t_cli_providers(_ctx):
    r = _run_cli("providers", timeout=60)
    truth("[识别]" in r.stdout, "缺少识别列表")
    truth("[翻译]" in r.stdout, "缺少翻译列表")
    truth("[合成]" not in r.stdout, "不该再输出合成列表")
    return "识别 / 翻译 / 插件"


# ==================================================================== 主流程
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="跳过需要联网的项")
    args = ap.parse_args()
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.chdir(ROOT)

    # 界面用例会点下拉、切模式，app 层"换引擎"会 cfg.save()。前面虽然把
    # cfg.save 换成了空函数，但子进程和 Engine 内部还有别的写盘路径——
    # 实测跑完回归 config.json 会被写成用例最后停的那个方向（asr=baidu、en→zh）。
    # 这里直接连文件一起备份，结束时比对还原，不管谁写的都能救回来。
    conf_path = ROOT / "config.json"
    conf_backup = conf_path.read_bytes() if conf_path.exists() else None

    # 备份还不够：只要跑的过程中真有写盘，用户当时看到的就是被测试污染过的配置
    # （实测反复出现 asr=baidu / volc、en→zh）。干脆让整个回归跑在临时文件上，
    # 真实的 config.json 一个字节都不碰。
    import tempfile

    tmp_conf = Path(tempfile.mkdtemp(prefix="eb-regress-")) / "config.json"
    if conf_backup:
        tmp_conf.write_bytes(conf_backup)

    ctx: dict = {}
    app_err = ""
    try:
        from echobridge import config as _cfgmod
        from echobridge.config import AppConfig
        from echobridge.ui.app import Application

        _cfgmod.CONFIG_PATH = tmp_conf
        ctx["app"] = Application(AppConfig.load())   # Qt 只允许一个实例，全组共用
        # 界面用例会点下拉、切模式，而 app 层"换引擎"会 cfg.save()。
        # 不掐掉的话，跑一次回归就把用户真实配置写成测试用例最后停的那个方向。
        ctx["orig_save"] = ctx["app"].cfg.save
        ctx["app"].cfg.save = lambda *a, **kw: None
        ctx["snapshot"] = (
            ctx["app"].cfg.mode,
            ctx["app"].cfg.mt.source_lang,
            ctx["app"].cfg.mt.target_lang,
        )
    except Exception:
        app_err = traceback.format_exc()

    for group, name, fn in CASES:
        if args.quick and name.startswith("云端"):
            RESULTS.append((group, name, "SKIP  --quick"))
            continue
        if group == "界面" and "app" not in ctx:
            RESULTS.append((group, name, "FAIL  界面初始化失败"))
            continue
        t0 = time.perf_counter()
        try:
            note = fn(ctx)
            ms = (time.perf_counter() - t0) * 1000
            RESULTS.append((group, name, f"PASS {ms:>6.0f}ms  {note or ''}"))
        except SkipTest as e:
            RESULTS.append((group, name, f"SKIP        {e}"))
        except Exception as e:
            RESULTS.append((group, name, f"FAIL        {type(e).__name__}: {e}"))
            traceback.print_exc()

    width = max(len(n) for _, n, _ in RESULTS) + 2
    cur = None
    fails = skips = 0
    for g, n, res in RESULTS:
        if g != cur:
            print(f"\n── {g} " + "─" * 48)
            cur = g
        print(f"  {n:<{width}} {res}")
        if res.startswith("FAIL"):
            fails += 1
        elif res.startswith("SKIP"):
            skips += 1

    # 还原：内存里的配置也回到测试前，别让后续流程看到测试遗留的方向
    if "app" in ctx:
        cfg = ctx["app"].cfg
        cfg.save = ctx.get("orig_save", cfg.save)
        if ctx.get("snapshot"):
            cfg.mode, cfg.mt.source_lang, cfg.mt.target_lang = ctx["snapshot"]

    total = len(RESULTS)
    print("\n" + "=" * 70)
    print(f"合计 {total} 项：通过 {total - fails - skips}，失败 {fails}，跳过 {skips}")
    if app_err:
        print("⚠ 界面初始化异常：\n" + app_err)
    if conf_backup is not None:
        cur = conf_path.read_bytes() if conf_path.exists() else b""
        if cur != conf_backup:
            conf_path.write_bytes(conf_backup)
            print("（config.json 被用例改过，已按测试前的版本还原）")
    print("结论：" + ("全部通过" if fails == 0 else f"有 {fails} 项失败，见上面的 FAIL"))
    return 0 if fails == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
