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
    ("chirp_3", "Chirp 3 · 中英高精度，流式分段出字"),
    ("long", "Long · 连续讲话，中间结果较多"),
    ("short", "Short · 短句与指令，普通话快讲易漏词"),
    ("chirp_2", "Chirp 2 · 区域模型，可选美国中部"),
    ("telephony", "Telephony · 电话音质（8kHz）专用"),
]

LOCATIONS: list[tuple[str, str]] = [
    ("us", "us · 美国（chirp_3 实测可用）"),
    ("us-central1", "us-central1 · 美国中部（Chirp 2）"),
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
    ("chirp_3", "us"): (True, "中文可用，首条约 2–3.5 秒，每 1.5–2 秒分段出字"),
    ("chirp_3", "eu"): (True, "中文可用，比 us 再慢约 1 秒"),
    ("long", "global"): (True, "中英可用，约 1 秒；中文易同音错字，英文快讲易跨段劈词及否定错听，高精度英文建议切至 chirp_3@us"),
    ("short", "global"): (True, "中文可用，适合短句与指令"),
    ("short", "us"): (True, "中文可用，适合短句与指令"),
    ("chirp_2", "global"): (False, "400：global 没有 chirp_2 这个模型"),
    ("chirp_2", "us"): (False, "400：us 没有 chirp_2 这个模型"),
    # 这条很关键：别让「测速第一名 global」被误当成 chirp_3 能用
    ("chirp_3", "global"): (False, "400：global 没有 chirp_3，chirp 系列只在 us / eu"),
    ("chirp_3", "us-central1"): (False, "400：us-central1 没有 chirp_3，chirp 系列只在 us / eu"),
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

# 各模型的默认兼容区域：切换模型而当前区域不兼容时，自动切到这里。
RECOMMENDED_LOCATION: dict[str, str] = {
    "chirp_3": "us",
    "chirp_2": "us-central1",
    "long": "global",
    "short": "global",
    "telephony": "global",
}


def label_of(value: str, table: list[tuple[str, str]]) -> str:
    for v, text in table:
        if v == value:
            return text
    return value


def check(model: str, location: str, language: str = "zh") -> tuple[bool | None, str]:
    """返回 (是否可用, 文案)。None = 没实测过，不做判断。"""
    if model == "short" and location == "global" and language == "zh":
        return True, "适合短句。普通话快讲若出现识别缺口，会额外送识别复核，计入 Google 用量。连续同传可选 Long"
    if model == "telephony" and location == "global":
        if language == "zh":
            return False, "当前项目实测 global 电话模型不支持普通话"
        if language == "en":
            return True, "英文电话模型可用"
    if model == "chirp_2" and location == "us-central1" and language in ("en", "zh"):
        return True, "当前项目实测支持中英文流式识别"
    hit = MATRIX.get((model, location))
    if hit is None:
        return None, "这个组合没实测过，可以试，报错会显示具体原因"
    ok, note = hit
    return ok, note


def compatible_location(model: str, current: str, language: str = "zh") -> str:
    """切换模型时返回兼容区域：当前区域已确认可用则保持不变，否则切到推荐区域。"""
    if current and check(model, current, language)[0] is True:
        return current
    return RECOMMENDED_LOCATION.get(model, current or DEFAULT_LOCATION)


def suggest(model: str, location: str) -> str:
    """组合不通时给一句能直接照做的建议。"""
    if model == "telephony":
        return "普通话可选 Long 或 Short，区域选 global"
    if model == "chirp_2":
        return "Chirp 2 可选择 us-central1（美国中部）"
    if model == "chirp_3":
        return "chirp 系列只在 us / eu 有，把区域改成 us 试试"
    return "long / short 只在 global 有中文，把区域改成 global 试试"
