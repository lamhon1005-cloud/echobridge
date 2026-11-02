"""识别器工厂：一律走 providers 注册表，加新供应商不用改这里。"""

from __future__ import annotations

from .. import capabilities as caps
from ..config import AppConfig
from ..providers import get_asr
from .base import OnlineAsr


def build_asr(cfg: AppConfig, on_error=None) -> OnlineAsr:
    provider = cfg.asr.provider
    if provider == "ensemble":
        from .ensemble import EnsembleAsr

        return EnsembleAsr(cfg, on_error)

    # 最后一道闸：界面已经不可能选到"引擎听不了的语言"，但手改 config.json
    # 或老配置迁移过来时仍可能撞上。以前这种情况会被兜底成中文模型，
    # 出来的是一片乱字、没有任何报错——比启动失败难查得多。
    lang = (cfg.mt.source_lang or "").strip().lower()
    if lang and lang != "auto" and not caps.supports(provider, lang):
        raise RuntimeError(
            f"「{caps.label_of(provider)}」听不了{caps.label(lang)}。\n"
            f"这台引擎可选：{'、'.join(caps.label(c) for c in caps.langs_of(provider))}。\n"
            "请在主面板换语言，或换一台支持该语言的识别引擎。"
        )
    asr = get_asr(provider)(cfg, on_error)
    # 只吐小写裸文本的引擎（百度）在外面包一层：段首大写、段末补句号。
    # 用 policy 判断而不是按 provider 名写死——以后再加同类引擎只改 capabilities。
    if not caps.subtitle_policy(provider).cloud_punct:
        from .punct_rule import RulePunctuatedAsr

        asr = RulePunctuatedAsr(asr)
    return asr
