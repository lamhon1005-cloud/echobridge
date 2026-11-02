"""本地用量累计。

为什么不是"从官网拉额度"：调研过了，没有一家提供公开的语音额度查询接口——
百度官方文档写明只能在控制台看（概览页 → 服务列表，数据延迟 15 分钟）；
阿里云语音用量只有控制台（需 AliyunNLSReadOnlyAccess），BSS OpenAPI 能查的是
**账户余额**不是语音额度；火山只在控制台「服务详情」里显示资源包余量。

所以这里记自己能算准的那部分：**实际送进识别器的音频时长**。
火山/百度实时/阿里/Azure 都按音频时长计费，这个数字和账单口径一致，
误差只在"云端是否把最后一段静音也算钱"这种细节上。

落盘到 logs/usage.json，按天 + 按引擎各存一份。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from .config import LOG_DIR


def _fmt(seconds: float) -> str:
    s = int(max(0, seconds))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{sec:02d}"
    return f"{m:02d}:{sec:02d}"


class UsageTracker:
    """按引擎累计语音时长。线程安全靠调用方（只在引擎线程里写）。"""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (LOG_DIR / "usage.json")
        self._data: dict[str, dict] = {"days": {}, "total": {}, "quota": {}}
        self._session: dict[str, float] = {}
        self._dirty = False
        self._last_save = 0.0
        self.load()

    # ------------------------------------------------------------------ 存储
    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._data["days"] = raw.get("days") or {}
                self._data["total"] = raw.get("total") or {}
                # 已购额度是用户手填的：官方没有接口能查，只能问一次记下来
                self._data["quota"] = raw.get("quota") or {}
        except Exception:
            pass

    def save(self, force: bool = False) -> None:
        now = time.time()
        # 每 30 秒落一次盘：识别过程中每分钟几十次调用，不能每次都写文件
        if not self._dirty or (not force and now - self._last_save < 30):
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            self._dirty = False
            self._last_save = now
        except Exception:
            pass

    # ------------------------------------------------------------------ 计数
    @staticmethod
    def _today() -> str:
        return time.strftime("%Y-%m-%d")

    def add(self, provider: str, seconds: float) -> None:
        if not provider or seconds <= 0:
            return
        day = self._today()
        days = self._data["days"].setdefault(day, {})
        days[provider] = round(float(days.get(provider, 0.0)) + seconds, 2)
        total = self._data["total"]
        total[provider] = round(float(total.get(provider, 0.0)) + seconds, 2)
        self._session[provider] = round(self._session.get(provider, 0.0) + seconds, 2)
        self._dirty = True

    # ------------------------------------------------------------------ 读取
    def session(self, provider: str) -> float:
        return float(self._session.get(provider, 0.0))

    def today(self, provider: str) -> float:
        return float((self._data["days"].get(self._today()) or {}).get(provider, 0.0))

    def total(self, provider: str) -> float:
        return float(self._data["total"].get(provider, 0.0))

    # ------------------------------------------------------------------ 翻译字符
    def add_chars(self, provider: str, n: int) -> None:
        """翻译按字符数计费（百度翻译就是这么算的），和识别时长分开记。"""
        if not provider or n <= 0:
            return
        day = self._today()
        chars = self._data.setdefault("chars", {"days": {}, "total": {}})
        d = chars["days"].setdefault(day, {})
        d[provider] = int(d.get(provider, 0)) + int(n)
        chars["total"][provider] = int(chars["total"].get(provider, 0)) + int(n)
        self._dirty = True

    def chars_today(self, provider: str) -> int:
        chars = self._data.get("chars") or {}
        return int(((chars.get("days") or {}).get(self._today()) or {}).get(provider, 0))

    def chars_total(self, provider: str) -> int:
        chars = self._data.get("chars") or {}
        return int((chars.get("total") or {}).get(provider, 0))

    # ------------------------------------------------------------------ 额度
    # 额度挂在「目标」上而不是「引擎」上：百度既是识别引擎也是翻译引擎，
    # 两者的额度单位完全不同（小时 vs 字符），必须分开记。
    @staticmethod
    def key(kind: str, provider: str) -> str:
        return f"{kind}:{provider}"

    @staticmethod
    def split_key(key: str) -> tuple[str, str]:
        kind, _, provider = key.partition(":")
        return kind or "asr", provider or key

    def quota_info(self, key: str) -> dict:
        """{total, used_base, unit, expires, note}。

        unit: s（秒/时长）| char（字符）| day（天）
        used_base: 录入额度时官方那边已经用掉的部分——不记这个的话，
                   刚填完 120 小时会显示"剩 120"，而官方是 119.73。
        """
        raw = (self._data.get("quota") or {}).get(key)
        default_unit = "char" if key.startswith("mt:") else "s"
        if isinstance(raw, dict):
            total = raw.get("total")
            if total is None:
                total = raw.get("seconds") or 0  # 更早的格式
            return {
                "total": float(total),
                "used_base": float(raw.get("used_base") or 0),
                "unit": str(raw.get("unit") or default_unit),
                "expires": str(raw.get("expires") or ""),
                "note": str(raw.get("note") or ""),
            }
        if isinstance(raw, (int, float)):
            return {
                "total": float(raw), "used_base": 0.0,
                "unit": default_unit, "expires": "", "note": "",
            }
        return {
            "total": 0.0, "used_base": 0.0,
            "unit": default_unit, "expires": "", "note": "",
        }

    def consumed(self, key: str) -> float:
        """已用量 = 录入时的官方基准 + 本程序自己记的增量。"""
        info = self.quota_info(key)
        kind, provider = self.split_key(key)
        if info["unit"] == "char":
            return info["used_base"] + self.chars_total(provider)
        return info["used_base"] + self.total(provider)

    def set_quota(
        self,
        key: str,
        total: float,
        unit: str = "s",
        expires: str = "",
        used_base: float = 0.0,
        note: str = "",
    ) -> None:
        quota = self._data.setdefault("quota", {})
        # 只有有效期没有时长额度也要留（阿里的"试用期剩 91 天"就是这么回事：
        # 它是自然日倒计时，不是可消耗的时长）
        if total <= 0 and not expires and not note:
            quota.pop(key, None)
        else:
            quota[key] = {
                "total": round(float(total), 2),
                "used_base": round(float(used_base), 2),
                "unit": unit,
                "expires": expires or "",
                "note": note or "",
            }
        self._dirty = True
        self.save(force=True)

    def days_left(self, key: str) -> int:
        """距到期还有几天。没设到期日返回 -1。"""
        exp = self.quota_info(key)["expires"]
        if not exp:
            return -1
        try:
            y, m, d = (int(x) for x in exp.split("-"))
            today = time.localtime()
            import datetime

            end = datetime.date(y, m, d)
            now = datetime.date(today.tm_year, today.tm_mon, today.tm_mday)
            return (end - now).days
        except Exception:
            return -1

    def is_expired(self, key: str) -> bool:
        exp = self.quota_info(key)["expires"]
        return bool(exp) and exp < time.strftime("%Y-%m-%d")

    def remaining(self, key: str) -> float | None:
        """剩余量（单位同 quota_info["unit"]）。没登记返回 None；过期返回 0。"""
        info = self.quota_info(key)
        if info["total"] <= 0:
            return None
        if self.is_expired(key):
            return 0.0
        return max(0.0, info["total"] - self.consumed(key))

    @staticmethod
    def fmt_qty(value: float, unit: str) -> str:
        if unit == "char":
            return f"{int(round(value)):,}"
        if unit == "day":
            return f"{value:.0f} 天"
        return _fmt(value)

    def summary(self, provider: str) -> str:
        """面板上那两行。"""
        if not provider:
            return "本次 00:00 · 今日 00:00"
        # 两行：390px 宽的面板里，塞成一行会被截断
        line1 = f"本次 {_fmt(self.session(provider))} · 今日 {_fmt(self.today(provider))}"
        line2 = f"累计 {_fmt(self.total(provider))}"
        key = self.key("asr", provider)
        info = self.quota_info(key)
        if info["total"] <= 0 and info["expires"]:
            # 只登记了有效期（试用期）：面板上给个倒计时，别让人以为没额度
            line2 += f" · {self.days_left(key)} 天后到期（{info['expires'][5:]}）"
        elif info["total"] > 0:
            if self.is_expired(key):
                line2 += f" · 额度已过期（{info['expires']}）"
            else:
                left = info["total"] - self.consumed(key)
                line2 += (
                    f" · 剩 {self.fmt_qty(left, info['unit'])}"
                    f" / {self.fmt_qty(info['total'], info['unit'])}"
                )
                if info["expires"]:
                    line2 += f"（至 {info['expires'][5:]}）"
                elif info["note"]:
                    line2 += f"（{info['note']}）"
        return f"{line1}\n{line2}"

    def mt_summary(self, provider: str) -> str:
        """翻译那条链路的用量（字符）。"""
        key = self.key("mt", provider)
        used = self.chars_total(provider)
        info = self.quota_info(key)
        text = f"今日 {self.chars_today(provider):,} 字符 · 累计 {used:,} 字符"
        if info["total"] > 0:
            if self.is_expired(key):
                text += f" · 额度已过期（{info['expires']}）"
            else:
                left = info["total"] - self.consumed(key)
                text += f" · 剩 {int(left):,} / {int(info['total']):,} 字符"
                if info["note"]:
                    text += f"（{info['note']}）"
        return text
