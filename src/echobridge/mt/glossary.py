"""翻译术语表（独立 MT 专用）。

**这不是识别热词。** 两者目的不同、作用点不同、失败方式也不同：

  - ASR 热词（`azure.phrases` / `aliyun.vocabulary_id` / `volc.boosting_table_name` /
    `google.phrases` / `dashscope.phrases`）改的是**识别结果**：让模型更可能听出这个词，
    但也可能把别的词听成它；
  - 本模块的术语表只约束**翻译输出**：原文已经识别对了，要求译文使用指定译法。
    它不参与识别、不写任何 ASR 配置、不影响 VAD 与句界。

所以这里**不读写 `config.json`**，也不接受"一张隐式表同时喂两边"的做法。
P4-03 只做模型与本地文件导入导出；接进请求体是 P4-04 的事，默认关闭。

文件格式（JSON / CSV 二选一，内容等价）：

    JSON: {"version": 1, "terms": [ {...}, ... ]}
    CSV : source,target,src_lang,dst_lang,domain,mandatory,aliases,note
          aliases 用 `|` 分隔；CSV 以 UTF-8 BOM 写出，Excel 直接打开不乱码。

方向：`src_lang` / `dst_lang` 为 `auto` 表示不限定；两者相同且非 auto 视为无效。
领域：`general` 对任何领域生效；指定领域时只匹配 `general` + 该领域。
"""

from __future__ import annotations

import csv
import io
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

LANGS = {"auto", "zh", "en", "ja", "ko", "fr", "de", "es", "ru", "yue"}
MAX_TERMS = 2000
MAX_FIELD = 120
CSV_FIELDS = (
    "source",
    "target",
    "src_lang",
    "dst_lang",
    "domain",
    "mandatory",
    "aliases",
    "note",
)
_TERM_KEYS = set(CSV_FIELDS)
_TRUE = {"1", "true", "yes", "y", "是", "强制"}
_FALSE = {"0", "false", "no", "n", "否", ""}


class GlossaryError(ValueError):
    """术语表不合法，或文件无法解析。"""


@dataclass(frozen=True)
class Conflict:
    """同一命中面在同一有效方向/领域下给出了不同译法。"""

    surface: str
    targets: tuple[str, ...]
    terms: tuple["Term", ...]

    def __str__(self) -> str:
        who = " / ".join(f"{t.source}→{t.target}" for t in self.terms)
        return f"{self.surface}: {who}"


class GlossaryConflictError(GlossaryError):
    """命中冲突：停止生成注入结果，先让人修表。"""

    def __init__(self, conflicts: Iterable[Conflict]) -> None:
        self.conflicts = tuple(conflicts)
        detail = "；".join(str(c) for c in self.conflicts)
        super().__init__(f"术语命中冲突（不会生成注入结果）：{detail}")


@dataclass(frozen=True)
class TermHint:
    """发给请求层的一条术语：保留强制/偏好与实际命中面。

    `source` 是表里的原词，用于追溯；`matched` 是**本次文本实际出现**的写法
    （原词或别名）。别名命中时，prompt 必须写 `HN-17 → 鹭计划（原词：Project Heron）`，
    只写原词会让模型不知道 `HN-17` 对应哪条约束。
    """

    source: str
    target: str
    mandatory: bool
    #: 本次文本里**实际出现**的原文写法（原词或别名），决定 prompt 左列
    matched: tuple[str, ...] = ()
    #: 可接受的译法（评分/命中率用，不进 prompt）。冻结集标注里的 `accept`
    #: 是**目标语的不同写法**，不是原文别名——混进 `matched` 会让 prompt 出现
    #: "B 轮融资 / B轮 → B轮融资" 这种把译法当原词的怪行。
    accept: tuple[str, ...] = ()

    def prompt_line(self) -> str:
        surfaces = self.matched or (self.source,)
        label = " / ".join(surfaces)
        if self.source not in surfaces:
            return f"{label} → {self.target}（原词：{self.source}）"
        return f"{label} → {self.target}"

    def as_dict(self) -> dict:
        """可落盘的稳定形态：评测日志与请求指纹都按它算，字段顺序无关。"""
        return {
            "source": self.source,
            "target": self.target,
            "mandatory": bool(self.mandatory),
            "matched": list(self.matched),
            "accept": list(self.accept),
        }

    def wire_dict(self) -> dict:
        """**进 prompt 的**那一部分：指纹与 `*_sent` 只认它。

        `accept` 是评分口径（可接受译法），不进请求体，所以也不算"发出去的
        输入"——把评分字段算进指纹，改评分口径就会被误判成"输入变了"。
        """
        return {
            "source": self.source,
            "target": self.target,
            "mandatory": bool(self.mandatory),
            "matched": list(self.matched),
        }

    def ref_dict(self) -> dict:
        """评分别名（`accept`）单独存档，与 `*_sent` 分开。"""
        return {"source": self.source, "accept": list(self.accept)}

    @classmethod
    def coerce(cls, item) -> "TermHint":
        """把三种来源统一成 TermHint：已构造的、冻结集标注 dict、旧的二元组。

        冻结集的术语标注是 `{source,target,accept,mandatory}`，旧请求层只认
        `(原词, 译法)` 二元组；中间少这一层转换时，评测一开术语就在
        `_as_hint` 里抛 `TranslationError`——**请求还没发出去**，
        日志却已经把 `terms_sent` 记成 2 项（A 的反例）。
        """
        if isinstance(item, cls):
            return item
        if isinstance(item, dict):
            source = str(item.get("source") or item.get("src") or "").strip()
            target = str(item.get("target") or item.get("dst") or "").strip()
            if not source or not target:
                raise ValueError(f"术语标注缺 source/target：{item!r}")
            accept = item.get("accept") or []
            if isinstance(accept, str):
                accept = [accept]
            accepts = tuple(str(a).strip() for a in accept if str(a).strip())
            return cls(
                source, target, bool(item.get("mandatory")), (source,), accepts
            )
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            return cls(str(item[0]), str(item[1]), False, (str(item[0]),))
        raise ValueError(f"无法识别的术语项：{item!r}")


@dataclass(frozen=True)
class Selection:
    """一次注入选择的结果；`truncated` 必须如实上报，不能宣称全部注入。"""

    terms: tuple["Term", ...]
    hints: tuple[TermHint, ...]
    total: int
    truncated: int
    truncated_mandatory: int

    @property
    def pairs(self) -> list[tuple[str, str]]:
        return [(t.source, t.target) for t in self.terms]


@dataclass(frozen=True)
class InjectionPlan:
    """翻译请求前的术语计划；只描述"准备发什么"，不碰任何 provider。"""

    hints: tuple[TermHint, ...]
    selected: int
    truncated: int
    truncated_mandatory: int
    reason: str
    conflict: str = ""

    @property
    def terms(self) -> tuple[tuple[str, str], ...]:
        """兼容旧调用：只给 (原词, 译法)，不含强制标记与命中面。"""
        return tuple((h.source, h.target) for h in self.hints)

    @property
    def sent(self) -> int:
        return len(self.hints)


def plan_injection(
    glossary: Glossary | None,
    text: str,
    *,
    src_lang: str = "auto",
    dst_lang: str = "auto",
    domain: str | None = None,
    limit: int = 8,
    provider_mode: str = "prompt",
) -> InjectionPlan:
    """把"选术语"与"发请求"分开，方便单测和审计。

    `provider_mode`:
      - `prompt` / `native`：术语会进请求；
      - `check_only`：只选不传，留给 P4-05 校验；
      - `none` / 其他：不选不传（passthrough、识别模式）。
    """
    if glossary is None:
        return InjectionPlan((), 0, 0, 0, "disabled")
    if provider_mode not in ("prompt", "native", "check_only"):
        return InjectionPlan((), 0, 0, 0, "provider_unsupported")
    try:
        selection = glossary.select(
            text,
            src_lang=src_lang,
            dst_lang=dst_lang,
            domain=domain,
            limit=limit,
        )
    except GlossaryConflictError as exc:
        return InjectionPlan((), 0, 0, 0, "conflict", str(exc))
    if provider_mode == "check_only":
        return InjectionPlan(
            (),
            selection.total,
            selection.truncated,
            selection.truncated_mandatory,
            "provider_check_only",
        )
    hints = tuple(selection.hints)
    return InjectionPlan(
        hints,
        selection.total,
        selection.truncated,
        selection.truncated_mandatory,
        "ok" if hints else "no_match",
    )


def _collapse(text: str) -> str:
    return " ".join(str(text or "").split())


def _target_key(text: str) -> str:
    """目标译法的比较键：只折叠空白，**保留大小写**。

    用户写 `mW` 还是 `MW` 可能是有意的（毫瓦 / 兆瓦）；把它们 casefold 成
    同一个字符串，会静默丢掉一条指定译法。
    """
    return _collapse(text)


def _has_latin(text: str) -> bool:
    return bool(re.search(r"[A-Za-z]", text))


def _contains(haystack: str, needle: str) -> bool:
    """拉丁词按词边界匹配（避免 API 命中 CAPITAL），CJK 按子串匹配。"""
    h = _collapse(haystack)
    n = _collapse(needle)
    if not n:
        return False
    if _has_latin(n):
        # Mixed-script entries only require a boundary on the Latin edge.
        left = "" if re.match(r"[\u3400-\u9fff]", n[0]) else r"(?<![A-Za-z0-9])"
        right = "" if re.match(r"[\u3400-\u9fff]", n[-1]) else r"(?![A-Za-z0-9])"
        pattern = left + re.escape(n) + right
        return re.search(pattern, h, re.I) is not None
    return n in h


def _parse_bool(value: Any, *, where: str = "") -> bool:
    if isinstance(value, bool):
        return value
    s = str(value or "").strip().lower()
    if s in _TRUE:
        return True
    if s in _FALSE:
        return False
    raise GlossaryError(f"{where} mandatory 无法识别：{value!r}（用 true/false/1/0/是/否）")


def _check_text(value: Any, name: str, where: str) -> str:
    if not isinstance(value, str):
        raise GlossaryError(f"{where} {name} 必须是字符串")
    t = value.strip()
    if not t:
        raise GlossaryError(f"{where} {name} 不能为空")
    if len(t) > MAX_FIELD:
        raise GlossaryError(f"{where} {name} 超过 {MAX_FIELD} 字")
    if "\n" in t or "\r" in t:
        raise GlossaryError(f"{where} {name} 不能含换行")
    return t


@dataclass(frozen=True)
class Term:
    """一条术语。`aliases` 是"也算命中"的写法，不改变指定译法。"""

    source: str
    target: str
    src_lang: str = "auto"
    dst_lang: str = "auto"
    domain: str = "general"
    mandatory: bool = False
    aliases: tuple[str, ...] = ()
    note: str = ""

    @property
    def term_id(self) -> str:
        return f"{self.src_lang}>{self.dst_lang}:{self.domain}:{self.source}"

    @property
    def surfaces(self) -> tuple[str, ...]:
        return (self.source, *self.aliases)

    def matches_direction(self, src_lang: str, dst_lang: str) -> bool:
        def ok(want: str, actual: str) -> bool:
            w = (want or "auto").strip().lower()
            a = (actual or "auto").strip().lower()
            return w == "auto" or a == "auto" or w == a

        return ok(self.src_lang, src_lang) and ok(self.dst_lang, dst_lang)

    def matches_domain(self, domain: str | None) -> bool:
        """未给领域时只取 general；`all`/`*` 才跨领域全取。

        默认不跨领域，是为了避免"医学会议命中金融术语"这类假阳性；
        P4-04 应该把配置里的领域传进来，而不是靠全表扫描。
        """
        d = (domain or "").strip().lower()
        if d in ("all", "*"):
            return True
        if not d:
            return self.domain == "general"
        return self.domain in ("general", d)

    def matched_surfaces(self, text: str) -> tuple[str, ...]:
        """实际命中的写法（原词或别名）。排序/冲突都按这个长度算。"""
        return tuple(s for s in self.surfaces if _contains(text, s))

    def found_in(self, text: str) -> bool:
        return bool(self.matched_surfaces(text))

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "target": self.target,
            "src_lang": self.src_lang,
            "dst_lang": self.dst_lang,
            "domain": self.domain,
            "mandatory": self.mandatory,
            "aliases": list(self.aliases),
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, where: str = "term") -> "Term":
        if not isinstance(raw, dict):
            raise GlossaryError(f"{where} 不是对象")
        unknown = set(raw) - _TERM_KEYS
        if unknown:
            raise GlossaryError(f"{where} 含未知字段：{', '.join(sorted(unknown))}")
        source = _check_text(raw.get("source"), "source", where)
        target = _check_text(raw.get("target"), "target", where)
        src_lang = str(raw.get("src_lang") or "auto").strip().lower()
        dst_lang = str(raw.get("dst_lang") or "auto").strip().lower()
        if src_lang not in LANGS:
            raise GlossaryError(f"{where} src_lang={src_lang!r} 不支持")
        if dst_lang not in LANGS:
            raise GlossaryError(f"{where} dst_lang={dst_lang!r} 不支持")
        domain = str(raw.get("domain") or "general").strip().lower()
        if not domain:
            raise GlossaryError(f"{where} domain 不能为空")
        aliases_raw = raw.get("aliases") or []
        if isinstance(aliases_raw, str):
            aliases_raw = [a for a in aliases_raw.split("|")]
        if not isinstance(aliases_raw, (list, tuple)):
            raise GlossaryError(f"{where} aliases 必须是数组或 `|` 分隔字符串")
        aliases = tuple(
            _check_text(a, f"aliases[{i}]", where) for i, a in enumerate(aliases_raw) if str(a).strip()
        )
        if len(set(a.casefold() for a in aliases)) != len(aliases):
            raise GlossaryError(f"{where} aliases 有重复")
        note = str(raw.get("note") or "").strip()
        return cls(
            source=source,
            target=target,
            src_lang=src_lang,
            dst_lang=dst_lang,
            domain=domain,
            mandatory=_parse_bool(raw.get("mandatory", False), where=where),
            aliases=aliases,
            note=note,
        )


@dataclass
class Glossary:
    terms: list[Term] = field(default_factory=list)
    version: int = 1

    def __len__(self) -> int:
        return len(self.terms)

    def __iter__(self) -> Iterable[Term]:
        return iter(self.terms)

    def validate(self) -> list[str]:
        errors: list[str] = []
        if len(self.terms) > MAX_TERMS:
            errors.append(f"术语 {len(self.terms)} 条，超过上限 {MAX_TERMS}")
        seen: dict[tuple[str, str, str, str], int] = {}
        for i, term in enumerate(self.terms, 1):
            mark = f"T{i}({term.source or '?'})"
            try:
                _check_text(term.source, "source", mark)
                _check_text(term.target, "target", mark)
            except GlossaryError as exc:
                errors.append(str(exc))
            if term.src_lang not in LANGS:
                errors.append(f"{mark} src_lang={term.src_lang!r} 不支持")
            if term.dst_lang not in LANGS:
                errors.append(f"{mark} dst_lang={term.dst_lang!r} 不支持")
            if term.src_lang == term.dst_lang and term.src_lang != "auto":
                errors.append(f"{mark} 源语言与目标语言相同（{term.src_lang}），不会产生翻译")
            if not term.domain.strip():
                errors.append(f"{mark} domain 不能为空")
            if not isinstance(term.mandatory, bool):
                errors.append(f"{mark} mandatory 必须是布尔值")
            for alias in term.aliases:
                try:
                    _check_text(alias, "alias", mark)
                except GlossaryError as exc:
                    errors.append(str(exc))
            key = (
                term.src_lang,
                term.dst_lang,
                term.domain.strip().lower(),
                term.source.strip().casefold(),
            )
            if key in seen:
                errors.append(f"{mark} 与 T{seen[key]} 重复（同方向/领域/原词）")
            else:
                seen[key] = i
        return errors

    def _effective_matches(
        self,
        text: str,
        *,
        src_lang: str,
        dst_lang: str,
        domain: str | None,
    ) -> list[tuple[Term, tuple[str, ...], int]]:
        out: list[tuple[Term, tuple[str, ...], int]] = []
        for index, term in enumerate(self.terms):
            if not term.matches_direction(src_lang, dst_lang):
                continue
            if not term.matches_domain(domain):
                continue
            surfaces = term.matched_surfaces(text)
            if surfaces:
                out.append((term, surfaces, index))
        return out

    def conflicts(
        self,
        text: str,
        *,
        src_lang: str = "auto",
        dst_lang: str = "auto",
        domain: str | None = None,
    ) -> list[Conflict]:
        """同一命中面、同一有效方向/领域下给出不同译法 → 冲突。

        检查的是**本次文本的实际命中面**，不是整张表：`yield→产量/general` 与
        `yield→收益率/finance` 在 medicine 领域不冲突，在 finance 领域才冲突。
        """
        groups: dict[str, dict[str, tuple[str, list[Term]]]] = {}
        for term, surfaces, _ in self._effective_matches(
            text, src_lang=src_lang, dst_lang=dst_lang, domain=domain
        ):
            target_key = _target_key(term.target)
            for surface in surfaces:
                surface_key = _collapse(surface).casefold()
                bucket = groups.setdefault(surface_key, {})
                if target_key in bucket:
                    display, terms = bucket[target_key]
                    if term not in terms:
                        terms.append(term)
                else:
                    bucket[target_key] = (term.target.strip(), [term])

        out: list[Conflict] = []
        for surface_key, targets in groups.items():
            if len(targets) <= 1:
                continue
            terms: list[Term] = []
            for _, (_, bucket_terms) in targets.items():
                for term in bucket_terms:
                    if term not in terms:
                        terms.append(term)
            surface = next(
                (
                    s
                    for term in terms
                    for s in term.surfaces
                    if _collapse(s).casefold() == surface_key
                ),
                surface_key,
            )
            out.append(
                Conflict(
                    surface=surface,
                    targets=tuple(display for display, _ in targets.values()),
                    terms=tuple(terms),
                )
            )
        out.sort(key=lambda c: c.surface.casefold())
        return out

    def select(
        self,
        text: str,
        *,
        src_lang: str = "auto",
        dst_lang: str = "auto",
        domain: str | None = None,
        limit: int | None = 8,
    ) -> Selection:
        """P4-04 的选择顺序：冲突 → 强制优先 → 实际命中长度 → 稳定排序 → 截断。

        冲突检查**早于截断**：哪怕冲突项排在 8 条之外，也必须先报出来，
        不能因为截断把"这张表自相矛盾"藏掉。
        """
        conflicts = self.conflicts(
            text, src_lang=src_lang, dst_lang=dst_lang, domain=domain
        )
        if conflicts:
            raise GlossaryConflictError(conflicts)

        matched = self._effective_matches(
            text, src_lang=src_lang, dst_lang=dst_lang, domain=domain
        )
        matched.sort(
            key=lambda item: (
                not item[0].mandatory,
                -max(len(s) for s in item[1]),
                # 原词命中优先于"仅别名命中"，避免注入时把 return 当成 yield 的原词
                0
                if _collapse(item[0].source).casefold()
                in {_collapse(s).casefold() for s in item[1]}
                else 1,
                item[0].source.casefold(),
                item[2],
            )
        )

        unique: list[Term] = []
        hints: list[TermHint] = []
        seen: set[tuple[str, str]] = set()
        for term, surfaces, _ in matched:
            keys = {
                (_collapse(s).casefold(), _target_key(term.target))
                for s in surfaces
            }
            if keys & seen:
                continue
            seen |= keys
            unique.append(term)
            hints.append(TermHint(term.source, term.target, term.mandatory, surfaces))

        total = len(unique)
        kept = tuple(unique[:limit]) if limit is not None and limit >= 0 else tuple(unique)
        kept_hints = tuple(hints[: len(kept)])
        omitted = unique[len(kept) :]
        return Selection(
            terms=kept,
            hints=kept_hints,
            total=total,
            truncated=len(omitted),
            truncated_mandatory=sum(1 for t in omitted if t.mandatory),
        )

    def match(
        self,
        text: str,
        *,
        src_lang: str = "auto",
        dst_lang: str = "auto",
        domain: str | None = None,
        limit: int | None = None,
    ) -> list[Term]:
        """诊断用：返回命中项，不因冲突抛异常。

        排序与 `select` 一致：强制优先、实际命中面越长越前；同一术语只出现一次。
        """
        matched = self._effective_matches(
            text, src_lang=src_lang, dst_lang=dst_lang, domain=domain
        )
        matched.sort(
            key=lambda item: (
                not item[0].mandatory,
                -max(len(s) for s in item[1]),
                0
                if _collapse(item[0].source).casefold()
                in {_collapse(s).casefold() for s in item[1]}
                else 1,
                item[0].source.casefold(),
                item[2],
            )
        )
        terms = [t for t, _, _ in matched]
        if limit is not None and limit >= 0:
            return terms[:limit]
        return terms

    def pairs(
        self,
        text: str,
        *,
        src_lang: str = "auto",
        dst_lang: str = "auto",
        domain: str | None = None,
        limit: int | None = 8,
    ) -> list[tuple[str, str]]:
        """给 P4-04 用的最小注入形态；有冲突直接抛 `GlossaryConflictError`。"""
        return self.select(
            text, src_lang=src_lang, dst_lang=dst_lang, domain=domain, limit=limit
        ).pairs

    def to_dict(self) -> dict[str, Any]:
        return {"version": int(self.version), "terms": [t.to_dict() for t in self.terms]}

    @classmethod
    def from_dict(cls, raw: Any) -> "Glossary":
        if isinstance(raw, list):
            terms_raw, version = raw, 1
        elif isinstance(raw, dict):
            unknown = set(raw) - {"version", "terms"}
            if unknown:
                raise GlossaryError(f"顶层含未知字段：{', '.join(sorted(unknown))}")
            terms_raw = raw.get("terms", [])
            try:
                version = int(raw.get("version", 1))
            except (TypeError, ValueError) as exc:
                raise GlossaryError(f"version 必须是整数：{raw.get('version')!r}") from exc
        else:
            raise GlossaryError("JSON 顶层必须是对象（version/terms）或术语数组")
        if not isinstance(terms_raw, list):
            raise GlossaryError("terms 必须是数组")
        terms = [Term.from_dict(t, where=f"T{i}") for i, t in enumerate(terms_raw, 1)]
        return cls(terms=terms, version=version)

    @classmethod
    def load(cls, path: str | Path) -> "Glossary":
        p = Path(path)
        if not p.exists():
            raise GlossaryError(f"术语表不存在：{p}")
        suffix = p.suffix.lower()
        if suffix == ".json":
            try:
                raw = json.loads(p.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                raise GlossaryError(f"{p.name} 不是合法 JSON：{exc}") from exc
            return cls.from_dict(raw)
        if suffix == ".csv":
            return cls._from_csv(p)
        raise GlossaryError(f"不支持的文件类型：{p.suffix}（用 .json / .csv）")

    @classmethod
    def _from_csv(cls, path: Path) -> "Glossary":
        text = path.read_text(encoding="utf-8-sig")
        reader = csv.DictReader(io.StringIO(text))
        fields = reader.fieldnames or []
        if "source" not in fields or "target" not in fields:
            raise GlossaryError(f"{path.name} 缺少必需列 source/target")
        unknown = set(fields) - set(CSV_FIELDS)
        if unknown:
            raise GlossaryError(f"{path.name} 含未知列：{', '.join(sorted(unknown))}")
        terms: list[Term] = []
        for row in reader:
            if not any((v or "").strip() for v in row.values()):
                continue
            where = f"{path.name}:{reader.line_num}"
            try:
                terms.append(Term.from_dict(row, where=where))
            except GlossaryError as exc:
                raise GlossaryError(str(exc)) from exc
        return cls(terms=terms, version=1)

    def save(self, path: str | Path) -> Path:
        """先校验再落盘；JSON 用 UTF-8，CSV 用 UTF-8 BOM（Excel 友好）。"""
        errors = self.validate()
        if errors:
            raise GlossaryError("术语表不合法：\n" + "\n".join(errors))
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        suffix = p.suffix.lower()
        if suffix == ".json":
            body = json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n"
            _atomic_write(p, body, encoding="utf-8")
        elif suffix == ".csv":
            # `|` 是 CSV 的别名分隔符；别名本身含 `|` 时导出会静默变成两条。
            # 明确拒绝，让人改用 JSON，而不是悄悄改语义。
            bad = [t for t in self.terms if any("|" in a for a in t.aliases)]
            if bad:
                names = "、".join(t.term_id for t in bad[:5])
                raise GlossaryError(
                    f"CSV 的 aliases 用 `|` 分隔，以下术语的别名含 `|`，无法无损导出：{names}；请改用 .json"
                )
            buf = io.StringIO()
            writer = csv.DictWriter(buf, fieldnames=CSV_FIELDS, lineterminator="\n")
            writer.writeheader()
            for t in self.terms:
                row = t.to_dict()
                row["aliases"] = "|".join(t.aliases)
                writer.writerow(row)
            _atomic_write(p, buf.getvalue(), encoding="utf-8-sig")
        else:
            raise GlossaryError(f"不支持的文件类型：{p.suffix}（用 .json / .csv）")
        return p


def _atomic_write(path: Path, text: str, *, encoding: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding=encoding, newline="\n") as fh:
        fh.write(text)
    tmp.replace(path)
