"""供应商注册表：识别 / 翻译两条线共用一套插拔机制。

为什么要有它：原版挂了 7 个识别供应商，靠的就是统一接口 + 统一注册。我们原来把
供应商写死在工厂的 if/elif 里，加一家要改工厂、改设置页、改文档三处，容易漏。

现在：新增一家 = 写一个类 + 调一次 register（或在 plugins 目录放一个文件），
工厂、引擎、界面、字幕链路全部不用动。

用法一（代码注册，推荐随包分发）：

    from echobridge.providers import register_asr
    register_asr("aliyun", "my_pkg.asr_aliyun", "AliyunAsr")

用法二（免注册，放文件即生效）：
    把模块丢进 echobridge/plugins/ 目录，启动时自动 import。
    模块里调用 register_asr(...) 即可；没有调用的会被忽略。
"""

from __future__ import annotations

import importlib
import pkgutil
from collections.abc import Callable
from typing import Any

# name -> (module, attr)
_ASR: dict[str, tuple[str, str]] = {}
_MT: dict[str, tuple[str, str]] = {}


def _register(table: dict[str, tuple[str, str]], kind: str):
    def deco(name: str, module: str, attr: str) -> None:
        if name in table:
            raise ValueError(f"{kind} 供应商已存在：{name}")
        table[name] = (module, attr)

    return deco


def register_asr(name: str, module: str, attr: str) -> None:
    _register(_ASR, "ASR")(name, module, attr)


def register_mt(name: str, module: str, attr: str) -> None:
    _register(_MT, "MT")(name, module, attr)


def _load(name: str, table: dict[str, tuple[str, str]], kind: str) -> Callable[..., Any]:
    if name not in table:
        raise ValueError(f"未知 {kind} 供应商：{name}（已注册：{', '.join(sorted(table))}）")
    module, attr = table[name]
    mod = importlib.import_module(module)
    return getattr(mod, attr)


def get_asr(name: str) -> Callable[..., Any]:
    return _load(name, _ASR, "ASR")


def get_mt(name: str) -> Callable[..., Any]:
    return _load(name, _MT, "MT")


def list_asr() -> list[str]:
    return sorted(_ASR)


def list_mt() -> list[str]:
    return sorted(_MT)


def discover(package: str = "echobridge.plugins") -> list[str]:
    """导入 plugins 目录下所有模块，让它们自己完成注册。返回加载到的模块名。"""
    loaded: list[str] = []
    try:
        pkg = importlib.import_module(package)
    except ModuleNotFoundError:
        return loaded
    for info in pkgutil.iter_modules(pkg.__path__):
        if info.name.startswith("_"):
            continue  # _template 之类不自动加载
        try:
            importlib.import_module(f"{package}.{info.name}")
            loaded.append(info.name)
        except Exception as e:  # 单个插件坏了不影响主程序
            print(f"[providers] 插件 {info.name} 加载失败：{type(e).__name__}: {e}")
    return loaded


# ---------------------------------------------------------------- 内置供应商
def _bootstrap() -> None:
    register_asr("baidu", "echobridge.asr.baidu_stream", "build")
    register_asr("qwen3_asr", "echobridge.asr.local", "build")
    register_asr("rumble2_flash", "echobridge.asr.local", "build")
    register_asr("null", "echobridge.asr.base", "build")
    # Speech SDK 连续识别（原版 iTour 用的那条路），需要 region
    register_asr("azure_speech", "echobridge.asr.azure_speech", "build")
    register_asr("azure_mai_sdk", "echobridge.asr.azure_speech", "build_mai_sdk")
    # 识别+翻译一体（原版 iTour 的做法）
    register_asr("azure_translate", "echobridge.asr.azure_translate", "build")
    # 阿里云百炼 Qwen3.8-LiveTranslate：一条 WS 同时出原文和译文，断句在服务端
    register_asr("qwen_translate", "echobridge.asr.qwen_livetranslate", "build")
    register_asr("qwen_cloud_asr", "echobridge.asr.qwen_cloud_asr", "build")
    # 阿里云 NLS 实时语音识别（JSON 帧 + Token 鉴权）
    register_asr("aliyun", "echobridge.asr.aliyun_nls", "build")
    # 火山引擎（豆包）v3 双向流式（二进制帧）
    register_asr("volc", "echobridge.asr.volc_asr", "build")
    # Google Cloud Speech-to-Text（gRPC 流式）。原来走 v1 WebSocket，
    # 那个端点 2026-10 实测已被 Google 关闭（任何凭据都 400），换成官方 SDK。
    register_asr("google", "echobridge.asr.google_grpc", "build")
    # Gemini Transcribe Live 1（Gemini Live API 双向 WebSocket 流式转写）
    register_asr("gemini_transcribe", "echobridge.asr.gemini_transcribe", "build")

    register_mt("passthrough", "echobridge.mt.base", "build")
    register_mt("llm", "echobridge.mt.llm", "build")
    # 腾讯云 TokenHub 的 HY-MT3 专用翻译模型（OpenAI 兼容，复用 llm 的实现）
    register_mt("tencent_mt", "echobridge.mt.tencent", "build")
    register_mt("deepseek", "echobridge.mt.deepseek", "build")
    # 阿里云百炼极速顺句翻译（qwen-mt-flash 首译 + qwen-flash 前缀续写）
    register_mt("dashscope_mt", "echobridge.mt.dashscope_mt", "build")
    # 本地 Hy-MT3：llama.cpp 的 OpenAI 兼容端点（GGUF 由本进程拉起）
    register_mt("llamacpp", "echobridge.mt.llama", "build")
    register_mt("baidu", "echobridge.mt.baidu", "build")


_bootstrap()
