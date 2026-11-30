"""字幕动效的共用参数——只服务绘制，不参与任何数据判定。

`ui.motion`：
* `off`  —— 硬切换，行为与加动效之前完全一致（出问题时可一键回退）；
* `soft` —— 幕帘：旧内容向上退出，新内容从下方进入。

动效**永远不阻塞数据**：事件照常立即应用，动画只是事后的一段绘制；
积压、停止、撤行时直接跳到终态。
"""

from __future__ import annotations

from ..config import AppConfig

#: 幕帘时长（毫秒）。iFlytek 实测约 500ms 滚一行，我们稍快一点，
#: 避免高语速下动画排队；超过这个时长用户会觉得"字幕慢半拍"。
MOTION_MS = 240


def enabled(cfg: AppConfig) -> bool:
    return str(getattr(cfg.ui, "motion", "soft")).lower() != "off"
