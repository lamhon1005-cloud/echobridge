"""Google v2 的模型与区域选项，以及实测可用性提示。

官方没有静态的支持矩阵——各区域支持哪些模型要靠 Locations API 动态查，
而且「支持」还跟语种挂钩（例如 long 在东京支持英文但不支持中文）。
所以这里把 2026-10-30 在真实项目上逐组合跑出来的结论固化下来，只用于
界面提示：选错了不拦你，但先告诉你大概率不通，省得跑一次才知道。

结论都基于中文（cmn-Hans-CN）；英文场景下亚太区域可能另有可用组合。
"""

from __future__ import annotations

# (值, 界面文案)
MODELS: list[tuple[str, str]] = [
    ("chirp_3", "Chirp 3 · 最准（隐患），但首条 3.5–8 秒，几乎无中间结果"),
    ("long", "Long · 快（约 1 秒）+ 中间结果多，但把「隐患」听成「引患」"),
    ("short", "Short · 短语音命令模型，说一句就结束，长音频会丢内容"),
    ("chirp_2", "Chirp 2 · 官方有，中文实测不可用"),
    ("telephony", "Telephony · 电话音质（8kHz）专用"),
]

LOCATIONS: list[tuple[str, str]] = [
    ("us", "us · 美国（chirp_3 实测可用）"),
    ("global", "global · 全球端点（long / short 可用）"),
    ("eu", "eu · 欧洲（chirp_3 可用，比 us 慢约 1 秒）"),
    ("asia-northeast1", "asia-northeast1 · 东京"),
    ("asia-southeast1", "asia-southeast1 · 新加坡"),
    ("asia-south1", "asia-south1 · 孟买"),
    ("asia-southeast2", "asia-southeast2 · 雅加达"),
    ("australia-southeast1", "australia-southeast1 · 悉尼"),
    # 下面三个域名能解析、首页也返回 404，但**没有部署 Speech v2**：
    # 实际调用一律 404（不是权限问题）。列出来是为了别再一个个试。
    ("asia-east1", "asia-east1 · 台湾（无 Speech 服务）"),
    ("asia-northeast3", "asia-northeast3 · 首尔（无 Speech 服务）"),
    ("asia-northeast2", "asia-northeast2 · 大阪（无 Speech 服务）"),
]

# (model, location) -> (是否可用, 说明)。None 表示没实测过。
# 2026-10-30 实测，语言固定 cmn-Hans-CN：
#   中文在亚太区域**全不可用**——chirp_3 报 403（未对项目开放），
#   long / short 报 400 语言不支持（东京、新加坡、孟买、雅加达都试过）。
#   所以中文只有两条路：chirp_3@us 或 chirp_3@eu，long/short@global。
_APAC = ("asia-northeast1", "asia-south1", "asia-southeast1", "asia-southeast2", "australia-southeast1")

MATRIX: dict[tuple[str, str], tuple[bool, str]] = {
    ("chirp_3", "us"): (True, "中文可用，首条 3.5–8 秒，几乎无中间结果"),
    ("chirp_3", "eu"): (True, "中文可用，比 us 再慢约 1 秒"),
    ("long", "global"): (True, "中文可用，约 1 秒；但「隐患」会变「引患」"),
    ("short", "global"): (True, "中文可用，约 0.7 秒；但它是短语音模型，超过一句就丢内容"),
    ("short", "us"): (True, "中文可用，约 1.3 秒；但它是短语音模型，超过一句就丢内容"),
    ("chirp_2", "global"): (False, "400：global 没有 chirp_2 这个模型"),
    ("chirp_2", "us"): (False, "400：us 没有 chirp_2 这个模型"),
    # 这条很关键：别让「测速第一名 global」被误当成 chirp_3 能用
    ("chirp_3", "global"): (False, "400：global 没有 chirp_3，chirp 系列只在 us / eu"),
    ("chirp_2", "eu"): (False, "400：eu 也没有 chirp_2"),
    # 这三个区域连 Speech v2 服务都没部署，任何模型都 404
    ("chirp_3", "asia-east1"): (False, "404：台湾没有部署 Speech v2，不是权限问题"),
    ("long", "asia-east1"): (False, "404：台湾没有部署 Speech v2"),
    ("short", "asia-east1"): (False, "404：台湾没有部署 Speech v2"),
    ("chirp_3", "asia-northeast3"): (False, "404：首尔没有部署 Speech v2"),
    ("long", "asia-northeast3"): (False, "404：首尔没有部署 Speech v2"),
    ("short", "asia-northeast3"): (False, "404：首尔没有部署 Speech v2"),
    ("chirp_3", "asia-northeast2"): (False, "404：大阪没有部署 Speech v2"),
    ("long", "asia-northeast2"): (False, "404：大阪没有部署 Speech v2"),
    ("short", "asia-northeast2"): (False, "404：大阪没有部署 Speech v2"),
}

# 亚太区域对中文一律不可用，统一个说法，别让用户一个个试
for _loc in _APAC:
    MATRIX.setdefault(("long", _loc), (False, "400：该区域 long 不支持中文"))
    MATRIX.setdefault(("short", _loc), (False, "400：该区域 short 不支持中文"))
    MATRIX.setdefault(("chirp_3", _loc), (False, "403：该区域未对本项目开放 chirp_3"))

DEFAULT_MODEL = "chirp_3"
DEFAULT_LOCATION = "us"


def label_of(value: str, table: list[tuple[str, str]]) -> str:
    for v, text in table:
        if v == value:
            return text
    return value


def check(model: str, location: str) -> tuple[bool | None, str]:
    """返回 (是否可用, 文案)。None = 没实测过，不做判断。"""
    hit = MATRIX.get((model, location))
    if hit is None:
        return None, "这个组合没实测过，可以试，报错会显示具体原因"
    ok, note = hit
    return ok, note


def suggest(model: str, location: str) -> str:
    """组合不通时给一句能直接照做的建议。"""
    if model.startswith("chirp"):
        return "chirp 系列只在 us / eu 有，把区域改成 us 试试"
    return "long / short 只在 global 有中文，把区域改成 global 试试"
