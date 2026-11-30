"""百度翻译开放平台（fanyi-api.baidu.com）。

这家现在有**两套鉴权**，密钥格式完全不同，混用一定报 54001：

  1. 旧版 sign 鉴权：密钥是 32 位十六进制，签名 = md5(appid + q + salt + 密钥)
     POST /api/trans/vip/translate
  2. 新版 API Key 鉴权：在「管理控制台 → API Key 管理」创建，通常是 25 位左右、
     含大小写与下划线，用 Authorization: Bearer <API_KEY> 直接鉴权
     POST /ait/api/aiTextTranslate（默认走大模型翻译）

本模块按密钥形状自动选路，也可以用 fanyi.mode = sign|bearer 强制。
新版接口默认 model_type=llm，对口语与半句直译更友好，同传场景优先用它。
"""

from __future__ import annotations

import hashlib
import random

import httpx

from ..config import FanyiConfig, MtConfig
from .base import TranslationError
from .glossary import TermHint

SIGN_URL = "https://fanyi-api.baidu.com/api/trans/vip/translate"
BEARER_URL = "https://fanyi-api.baidu.com/ait/api/aiTextTranslate"

LANG_MAP = {
    "auto": "auto", "zh": "zh", "en": "en", "ja": "jp", "ko": "kor",
    "fr": "fra", "de": "de", "es": "spa", "ru": "ru",
}

HINTS = {
    "54001": "签名不匹配——若你用的是新版 API Key，请把 fanyi.mode 设为 bearer；"
             "若是 32 位密钥，请检查拼接顺序 appid+q+salt+密钥 且 q 未做 URL encode",
    "52003": "该 APPID 未开通对应服务，或未完成开发者认证",
    "54003": "调用频率受限，完成认证后升级为高级版可提高额度",
    "54004": "账户余额不足",
    "54005": "长文本请求过快，稍后再试",
    "58001": "译文语言方向不支持（个人版支持 28 个常见语种）",
    "58002": "服务当前已关闭，去管理控制台开启",
    "90107": "开发者认证未通过或未生效",
}


class BaiduTranslator:
    name = "baidu"
    supports_context = False
    #: 现行接口没有术语参数；只能选出来给 P4-05 后置检查，不能注入。
    glossary_mode = "check_only"

    def __init__(self, cfg: MtConfig, fanyi: FanyiConfig) -> None:
        if not fanyi.ready():
            raise TranslationError(
                "百度翻译需要单独账号：去 fanyi-api.baidu.com 注册后，"
                "把「翻译 AppID / 翻译密钥（或 API Key）」填进设置页"
            )
        if fanyi.secret_key.strip() == fanyi.app_id.strip():
            raise TranslationError(
                "翻译密钥和 AppID 填成了同一个值：请到 fanyi-api.baidu.com → 管理控制台 "
                "复制「密钥」或「API Key」（不是 APPID）"
            )
        self.cfg = cfg
        self.fanyi = fanyi
        self.mode = fanyi.effective_mode()
        self._last_call = 0.0
        # httpx 默认 keepalive_expiry=5s：讲话一停顿，连接就被丢弃，下一句要重新
        # 握手，实测每句白付 1.5–2s。同传里这个代价不可接受，显式拉长。
        self._client = httpx.Client(
            timeout=cfg.timeout_s,
            limits=httpx.Limits(max_keepalive_connections=8, keepalive_expiry=180.0),
        )

    @staticmethod
    def _pick_mode(mode: str, key: str) -> str:
        if mode in ("sign", "bearer"):
            return mode
        k = key.strip().lower()
        looks_hex32 = len(k) == 32 and all(ch in "0123456789abcdef" for ch in k)
        return "sign" if looks_hex32 else "bearer"

    # ------------------------------------------------------------------ 预热
    def warmup(self) -> float:
        """建立 TLS 与连接池。

        不做这一步，第一句翻译要付 2 秒左右的建连成本——同传里这 2 秒恰好落在
        最需要及时的第一次发言上，观感上像是"卡住了"。
        """
        import time

        t0 = time.perf_counter()
        try:
            self._client.get("https://fanyi-api.baidu.com/", timeout=5.0)
        except Exception:
            pass
        return (time.perf_counter() - t0) * 1000

    # ------------------------------------------------------------------ 对外
    def translate(
        self,
        text: str,
        context=None,
        *,
        terms: list[TermHint] | None = None,
    ) -> str:
        text = text.strip()
        if not text:
            return ""
        # 服务端约 60s 会回收空闲连接；停顿久了先用轻量 GET 把连接建回来，
        # 比起让第一个 POST 自己重连（约 2s）要快一半以上。
        import time

        if time.perf_counter() - self._last_call > 45:
            self.warmup()
        out = self._translate_bearer(text) if self.mode == "bearer" else self._translate_sign(text)
        self._last_call = time.perf_counter()
        return out

    # ------------------------------------------------------------------ 新版 API Key
    def _translate_bearer(self, text: str) -> str:
        payload = {
            "appid": self.fanyi.app_id,
            "q": text,
            "from": LANG_MAP.get(self.cfg.source_lang, "auto"),
            "to": LANG_MAP.get(self.cfg.target_lang, "zh"),
            "model_type": self.fanyi.model or "nmt",
        }
        try:
            r = self._client.post(
                BEARER_URL,
                headers={
                    "Authorization": f"Bearer {self.fanyi.secret_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            obj = r.json()
        except Exception as e:
            raise TranslationError(f"百度翻译请求失败：{type(e).__name__}: {e}") from e
        return self._parse(obj)

    # ------------------------------------------------------------------ 旧版 sign
    def _sign(self, q: str, salt: str) -> str:
        raw = f"{self.fanyi.app_id}{q}{salt}{self.fanyi.secret_key}"
        return hashlib.md5(raw.encode("utf-8")).hexdigest()

    def _translate_sign(self, text: str) -> str:
        salt = str(random.randint(32768, 65536))
        data = {
            "q": text,
            "from": LANG_MAP.get(self.cfg.source_lang, "auto"),
            "to": LANG_MAP.get(self.cfg.target_lang, "zh"),
            "appid": self.fanyi.app_id,
            "salt": salt,
            "sign": self._sign(text, salt),
        }
        try:
            r = self._client.post(SIGN_URL, data=data)
            obj = r.json()
        except Exception as e:
            raise TranslationError(f"百度翻译请求失败：{type(e).__name__}: {e}") from e
        return self._parse(obj)

    # ------------------------------------------------------------------ 解析
    @staticmethod
    def _parse(obj: dict) -> str:
        code = obj.get("error_code") or obj.get("err_no")
        if code and str(code) not in ("0", "52000"):
            code = str(code)
            hint = HINTS.get(code, "")
            raise TranslationError(
                f"百度翻译错误 {code}: {obj.get('error_msg') or obj.get('err_msg') or ''}"
                + (f"（{hint}）" if hint else "")
            )
        # 兼容几种返回形状：trans_result / data.trans_result / translation
        body = obj.get("data") if isinstance(obj.get("data"), dict) else obj
        parts = body.get("trans_result") or body.get("result") or []
        if not parts and body.get("translation"):
            return str(body["translation"]).strip()
        if isinstance(parts, list):
            out = []
            for p in parts:
                if isinstance(p, dict):
                    out.append(p.get("dst") or p.get("translation") or "")
                elif isinstance(p, str):
                    out.append(p)
            return "\n".join(x for x in out if x).strip()
        return ""


def build(cfg, on_error=None) -> BaiduTranslator:
    return BaiduTranslator(cfg.mt, cfg.fanyi)
