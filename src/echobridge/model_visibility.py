"""模型在「设置」与「主页模型列表」之间的显示关系。

设置页每个模型名前有圆形开关、模型页里有「主页显示名称」、列表可拖动排序：
  - 勾选状态保存在 `cfg.model_visibility.hidden`（只记被取消勾选的键，默认全显示）
  - 自定义名称保存在 `cfg.model_visibility.names`（留空/无记录使用官方短名）
  - 排序保存在 `cfg.model_visibility.order`（按分组存拖动后的模型键顺序）
键格式统一在这里定义，避免设置页、主面板各拼一套字符串。
"""

from __future__ import annotations

from typing import Any

from . import capabilities as caps

ASR_PREFIX = "asr:"
MT_PREFIX = "mt:"
ORDER_GROUPS: tuple[str, ...] = ("asr_cloud", "asr_local", "mt_local", "mt_cloud")


def asr_key(provider: str) -> str:
    """识别模型的键，provider 与 ASR_CAPS 的 key 一致。"""
    return f"{ASR_PREFIX}{provider}"


def mt_key(choice: str) -> str:
    """翻译模型的键；choice 与主页翻译下拉的 itemData 一致（如 local/hy-mt3:7b）。"""
    return f"{MT_PREFIX}{choice}"


def hidden_keys(cfg: Any) -> set[str]:
    """当前配置里被隐藏的模型键。"""
    section = getattr(cfg, "model_visibility", None)
    hidden = getattr(section, "hidden", None)
    return {str(key) for key in hidden} if hidden else set()


def is_visible(cfg: Any, key: str) -> bool:
    return key not in hidden_keys(cfg)


def _names(cfg: Any) -> dict[str, str]:
    section = getattr(cfg, "model_visibility", None)
    names = getattr(section, "names", None)
    return names if isinstance(names, dict) else {}


def custom_name(cfg: Any, key: str) -> str:
    """模型的自定义主页名称；没设置或为空白时返回空串。"""
    value = _names(cfg).get(key, "")
    return value.strip() if isinstance(value, str) else ""


def default_label(cfg: Any, key: str) -> str:
    """模型的官方默认下拉文字（只保留原本名称，不带推荐/免费等前缀）。"""
    if key.startswith(ASR_PREFIX):
        cap = caps.cap_of(key.removeprefix(ASR_PREFIX))
        return cap.short if cap else key.removeprefix(ASR_PREFIX)
    if key.startswith(MT_PREFIX):
        choice = key.removeprefix(MT_PREFIX)
        try:
            return caps.mt_choice(choice, cfg).short
        except KeyError:
            return choice
    return key


def display_label(cfg: Any, key: str) -> str:
    """主页模型列表里实际显示的名称：自定义优先，否则用官方默认。"""
    return custom_name(cfg, key) or default_label(cfg, key)


def _order_map(cfg: Any) -> dict[str, list[str]]:
    section = getattr(cfg, "model_visibility", None)
    order = getattr(section, "order", None)
    return order if isinstance(order, dict) else {}


def ordered_model_keys(cfg: Any, group: str, keys: list[str]) -> list[str]:
    """按用户拖动保存的顺序排列模型键；未记录/新增的模型保持原默认顺序排后面。"""
    keys = list(keys)
    saved = _order_map(cfg).get(group)
    if not isinstance(saved, list) or not saved:
        return keys
    rank: dict[str, int] = {}
    for index, key in enumerate(saved):
        if isinstance(key, str) and key not in rank:
            rank[key] = index
    fallback = len(rank)
    return [key for _, key in sorted(
        enumerate(keys), key=lambda pair: (rank.get(pair[1], fallback + pair[0])),
    )]
