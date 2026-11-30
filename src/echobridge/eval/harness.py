"""评测执行骨架：只定义"怎么记"，不定义"翻得好不好"。

P4-02 的边界：
  - **不接 engine**、不改任何路由；
  - 翻译器可以是替身（identity / mixed），用来验证输出格式与失败分母；
  - 术语命中、保真检查、人工评分留到 P4-03/P4-05，这里一律写 `null`，
    不拿 0 冒充"已检查且全对"。

统计口径（按 A 的复核修订）：
  - **日志只写实际发送的参数**：按 `switches` 决定发不发 context/terms，记的是
    真交给翻译器的那份；`request_sent=false`（标注归一失败、请求没组装出来）时
    `terms_sent` 必须为空。数据集里有什么另存 `context_available`。
  - **A/B 配对按冻结样本 ID**，指纹只作核验：按 `input_sha1` 配对会把"输入真的
    变了"的条目全漏掉，而它们正是开关对照要测的东西。
  - **冷启动移出暖调用分位**，但仍计入执行分母；
  - 超时按上限填充的视图叫 `timeout_penalty`，是**惩罚统计**，不是实际完成耗时 P95，
    也不是最坏上界；真实超时明细另存 `timeout_detail`。
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

from ..mt.glossary import TermHint
from .dataset import load_all
from .version import EVAL_VERSION, HARNESS_VERSION

STATUSES = ("ok", "empty", "timeout", "error")


class Translator(Protocol):
    name: str

    def translate(
        self,
        text: str,
        context: list[tuple[str, str]] | None = None,
        *,
        terms: list[Any] | None = None,
    ) -> str: ...


class IdentityStub:
    """原样返回：只验证格式，不产生任何"翻译质量"结论。"""

    name = "identity"

    def translate(self, text: str, context=None, *, terms=None) -> str:
        return text


class MixedStub:
    """每 10 条空结果、每 13 条超时，用来验证分母与失败明细。"""

    name = "mixed"

    def __init__(self) -> None:
        self._i = 0

    def translate(self, text: str, context=None, *, terms=None) -> str:
        self._i += 1
        if self._i % 13 == 0:
            raise TimeoutError("stub timeout")
        if self._i % 10 == 0:
            return ""
        return text


@dataclass
class RunConfig:
    run_id: str
    provider: str = "stub"
    model: str = "stub"
    timeout_ms: int = 12000
    switches: dict[str, bool] = field(default_factory=lambda: {"glossary": False, "context": False})
    #: 按**样本语向**选翻译器（`dir` → Translator）。双向评测必须给它：
    #: 单个翻译器的目标语是配置里定死的，14 条探针混两个方向时，9 条会被
    #: 翻成"要求输出中文却走了中译英"（A 的反例）。给了它就忽略 `translator`。
    translator_for: Callable[[str], "Translator"] | None = None


def _payload_sha1(payload: Any) -> str:
    """实际请求体的指纹。

    只认**发出去的**那份：`accept` 这类评分别名不进请求体，所以改评分口径
    不会改变指纹；`context_turns` 截掉的那几轮也不会算进来。
    """
    blob = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, default=str
    )
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


def is_timeout(exc: BaseException | None) -> bool:
    """沿异常链认超时。

    `httpx.ReadTimeout` 不继承内置 `TimeoutError`，而 `LlmTranslator` 又把它包成
    `TranslationError(...)`——只看最外层会把超时记成普通 error，超时率失真
    （A 的反例）。外层与 `__cause__`/`__context__` 都要查。
    """
    seen = 0
    e: BaseException | None = exc
    while e is not None and seen < 8:
        if isinstance(e, TimeoutError) or "timeout" in type(e).__name__.lower():
            return True
        e = e.__cause__ or e.__context__
        seen += 1
    return False


def expected_target(dir_str: str) -> str:
    """`"en>zh"` → `"zh"`：样本语向里的目标语。"""
    return (dir_str or "").split(">")[-1].strip()


def _source_sha1(source: str) -> str:
    """只对原文取指纹：配对时用来证明"两轮的正文是同一句"。"""
    return hashlib.sha1((source or "").strip().encode("utf-8")).hexdigest()[:16]


def _input_sha1(source: str, context: list, terms: list) -> str:
    """实际输入指纹：source + 发出的上下文 + 发出的术语。

    术语先转成 `TermHint.as_dict()` 再算，避免"标注 dict"与"TermHint"两种形态
    对同一份输入算出两个指纹——那样开关对照会误判成"输入变了"。
    """
    blob = json.dumps(
        {"source": source, "context": context, "terms": terms},
        ensure_ascii=False,
        sort_keys=True,
        default=str,
    )
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


def _pct(values: list[float], q: float) -> float | None:
    """最近秩百分位；空样本返回 None，不伪造 0。"""
    if not values:
        return None
    ordered = sorted(values)
    k = max(0, min(len(ordered) - 1, math.ceil(q / 100 * len(ordered)) - 1))
    return round(ordered[k], 1)


def _latency_block(
    values: list[float], *, scope: str, ceiling: int | None = None
) -> dict[str, Any]:
    """n<20 只报中位数：P95 在小样本上没有意义（沿用阶段 1 口径）。"""
    block: dict[str, Any] = {
        "n": len(values),
        "p50": _pct(values, 50),
        "p95": _pct(values, 95) if len(values) >= 20 else None,
        "scope": scope,
    }
    if not values:
        block["p95_note"] = "无样本"
    elif len(values) < 20:
        block["p95_note"] = "样本不足（n<20）"
    if scope == "warm_calls_only":
        block["cold_start_excluded"] = True
    if ceiling is not None:
        block["timeout_ceiling"] = ceiling
        block["kind"] = "penalty"
        block["note"] = (
            "按超时上限填充的惩罚统计，不是实际完成耗时 P95，也不是最坏上界"
        )
    return block


def _write_jsonl(path: Path, rows: Iterable[dict[str, Any]]) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def run(
    records: list[dict[str, Any]],
    translator: Translator,
    cfg: RunConfig,
    out_dir: str | Path,
    *,
    clock: Callable[[], float] = time.perf_counter,
) -> dict[str, Any]:
    """跑一遍固定集，写 `run.jsonl` 与 `report.json`，返回 report。

    `clock` 可注入，单测用可控时钟核对冷启动/超时/空/错误各自的分母。
    """
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    run_rows: list[dict[str, Any]] = []
    warm_ok: list[float] = []
    warm_timeout: list[float] = []
    cold_start: dict[str, Any] = {
        "n": 0,
        "status": None,
        "value_ms": None,
        "included_in_warm": False,
    }
    timeout_detail: list[dict[str, Any]] = []
    failures: dict[str, list[Any]] = {"empty": [], "timeout": [], "error": []}
    counts = {k: 0 for k in STATUSES}

    for index, rec in enumerate(records):
        # **按样本语向选翻译器**：混方向的固定集不能共用一个目标语
        translator = (
            cfg.translator_for(rec["dir"])
            if getattr(cfg, "translator_for", None) is not None
            else translator
        )
        t0 = clock()
        status = "ok"
        output = ""
        error = ""
        # 开关打开才真的发；记录"实际发出去的"，不是"数据集里有的"。
        # 旧骨架只调 translate(source)，日志里的 context_sent 恒为 []，
        # 数据集里 6 条带上文的条目等于没测。
        send_context = list(rec.get("context") or []) if cfg.switches.get("context") else []
        # 标注 → TermHint 必须发生在**发请求之前**，而且失败要记成
        # "请求没发出"：旧实现把标注 dict 直接丢给请求层，`_as_hint` 抛
        # TranslationError，实际 0 条请求，日志里却已经写了 2 项 terms_sent。
        raw_terms = list(rec.get("terms") or []) if cfg.switches.get("glossary") else []
        term_error = ""
        terms_ref: list[Any] = []
        layout = "stub"
        target_lang = ""
        context_turns = None
        http_timeout_ms = None
        prepared: dict[str, Any] = {}
        try:
            hints = [TermHint.coerce(t) for t in raw_terms]
            # **发送明细按实际组装的请求记**：`context_turns` 截掉的上文不能写成
            # 已发送；评分别名 `accept` 不进请求体，也不进 `*_sent`，单独存
            # `terms_ref`。指纹同样按请求体算。
            prep = getattr(translator, "prepare_request", None)
            if callable(prep):
                prepared = prep(rec["source"], send_context or None, terms=hints or None)
                target_lang = str(prepared.get("target_lang") or "")
                context_turns = prepared.get("context_turns")
                http_timeout_ms = prepared.get("http_timeout_ms")
                # 原样记：字符串上文仍是字符串，别 `list()` 拆成单字
                send_context = list(prepared.get("context_sent") or [])
                send_terms = list(prepared.get("terms_sent") or [])
                terms_ref = list(prepared.get("terms_ref") or [])
                input_sha1 = _payload_sha1(prepared.get("payload"))
                layout = str(prepared.get("layout") or "stub")
            else:
                send_terms = [h.wire_dict() for h in hints]
                terms_ref = [h.ref_dict() for h in hints if h.accept]
                input_sha1 = _input_sha1(rec["source"], send_context, send_terms)
                target_lang = ""
                context_turns = None
                http_timeout_ms = None
        except Exception as exc:  # 标注/组装失败：请求没发出，不是模型失败
            hints = []
            send_terms = []
            terms_ref = []
            input_sha1 = ""
            target_lang = ""
            context_turns = None
            http_timeout_ms = None
            term_error = f"{type(exc).__name__}: {exc}"
        request_sent = not term_error
        kwargs: dict[str, Any] = {}
        if send_context:
            kwargs["context"] = send_context
        if hints:
            kwargs["terms"] = hints
        try:
            if term_error:
                raise ValueError(f"术语标注无法归一：{term_error}")
            output = translator.translate(rec["source"], **kwargs) or ""
            if not output.strip():
                status = "empty"
        except Exception as exc:  # 替身与真实 provider 都走这里
            # httpx.ReadTimeout 之类不继承内置 TimeoutError，按类名兜住；
            # 否则超时会被记成普通 error，失败分母就失真。
            if is_timeout(exc):
                status = "timeout"
            else:
                status = "error"
            error = f"{type(exc).__name__}: {exc}"
        elapsed = (clock() - t0) * 1000
        is_cold = index == 0

        counts[status] += 1
        if is_cold:
            cold_start = {
                "n": 1,
                "status": status,
                "value_ms": round(elapsed, 1),
                "included_in_warm": False,
            }
        elif status == "ok":
            warm_ok.append(elapsed)
        elif status == "timeout":
            warm_timeout.append(elapsed)

        if status == "timeout":
            timeout_detail.append(
                {
                    "item_id": rec["id"],
                    "elapsed_ms": round(elapsed, 1),
                    "ceiling_ms": cfg.timeout_ms,
                    "cold_start": is_cold,
                }
            )
            failures["timeout"].append(rec["id"])
        elif status == "empty":
            failures["empty"].append(rec["id"])
        elif status == "error":
            failures["error"].append({"item_id": rec["id"], "error": error})

        run_rows.append(
            {
                "run_id": cfg.run_id,
                "item_id": rec["id"],
                "provider": cfg.provider,
                "model": cfg.model,
                "dir": rec["dir"],
                "switches": dict(cfg.switches),
                # A/B 核验要求这几项两轮一致：冻结版本、执行器版本、供应商、
                # 模型、语向、请求布局。不一致就不是"只翻一个开关"。
                "eval_version": EVAL_VERSION,
                "harness_version": HARNESS_VERSION,
                "layout": layout,
                # 语向按**实际请求**核：`target_lang` 来自请求组装，
                # `dir_ok` 是它与样本标签是否一致。替身没有语向概念 → None。
                "target_lang": target_lang,
                "dir_ok": (
                    None if not target_lang
                    else (target_lang == expected_target(rec["dir"]))
                ),
                "context_turns": context_turns,
                # 实际 HTTP 超时（来自请求配置）；下面那个才是 harness 自己的上限。
                # 两者分开记：A 的反例是"实际 1s vs 12s，日志都记 12s"。
                "http_timeout_ms": http_timeout_ms,
                "timeout_ms": cfg.timeout_ms,
                # 配对用**冻结样本 ID**（`pair_id`），不是指纹：按指纹配对时，
                # 恰恰是"输入真的变了"的那些行配不上，全被漏掉（A 的反例）。
                "pair_id": rec.get("pair_id") or "",
                "probe": rec.get("probe") or "",
                "review_focus": rec.get("review_focus") or "",
                # 盲评要按参考译文比对；`references` 同时用于核验"开/关两侧
                # 题面是否真的不同"——只在 ON 侧存一份，闭评时对不上。
                "references": list(rec.get("references") or []),
                "requires_context": bool(rec.get("requires_context")),
                # 只写**实际发出去**的；请求没组装出来就留空，
                # 不能拿"数据集里有"或"准备发"冒充已发送。
                "request_sent": request_sent,
                "terms_sent": send_terms,
                "terms_ref": terms_ref,
                "context_sent": send_context,
                "context_available": list(rec.get("context") or []),
                # 指纹只用来**核验**：正文是否同一句（source_sha1），
                # 以及除目标开关外输入是否确实只差那一项（input_sha1）。
                # `input_sha1` 按**实际请求体**算（见 `_payload_sha1`）。
                "source_sha1": _source_sha1(rec["source"]),
                "input_sha1": input_sha1,
                "status": status,
                "output": output,
                "error": error,
                "t_complete_ms": round(elapsed, 1),
                "cold_start": is_cold,
                "attempt": 1,
            }
        )

    total = len(run_rows)
    failed = counts["empty"] + counts["timeout"] + counts["error"]
    penalty_values = warm_ok + [float(cfg.timeout_ms)] * len(warm_timeout)
    report: dict[str, Any] = {
        "run_id": cfg.run_id,
        "eval_version": EVAL_VERSION,
        "harness_version": HARNESS_VERSION,
        "provider": cfg.provider,
        "model": cfg.model,
        "dir": "mixed" if len({r["dir"] for r in records}) > 1 else (run_rows[0]["dir"] if run_rows else ""),
        "switches": dict(cfg.switches),
        "counts": {
            "total": total,
            **counts,
            "ambiguous_excluded": sum(1 for r in records if r.get("ambiguous")),
        },
        "coverage": {
            "ok_rate": round(counts["ok"] / total, 4) if total else None,
            "failure_rate": round(failed / total, 4) if total else None,
        },
        "latency_ms": {
            # 主表只放"用户能感知的执行结果"：暖成功耗时 + 冷启动
            "complete": _latency_block(warm_ok, scope="warm_calls_only"),
            "cold_start": cold_start,
        },
        "diagnostics": {
            # 惩罚统计与失败明细只作诊断，不作默认替换门槛
            "note": "惩罚统计与失败明细只作诊断，不作默认替换门槛",
            "timeout_penalty": _latency_block(
                penalty_values, scope="warm_calls_only", ceiling=cfg.timeout_ms
            ),
            "timeout_detail": timeout_detail,
            "failures": failures,
        },
        # P4-05 才实现；这里保持 null，避免把"未检查"读成"零错误"
        "terms": {"status": "pending_p4_05", "strict": None, "preferred": None},
        "suspected": {"status": "pending_p4_05"},
        "human": {"status": "pending", "n": 0, "faithfulness_mean": None, "severe_rate": None},
        # 端到端才有重写率；文本评测不适用
        "rewrite": None,
    }

    _write_jsonl(out / "run.jsonl", run_rows)
    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return report


def load_records(data_dir: str | Path | None = None, limit: int | None = None) -> list[dict[str, Any]]:
    rows = load_all(data_dir)
    return rows[:limit] if limit else rows


def load_run(run_dir: str | Path) -> list[dict[str, Any]]:
    """读一轮的 `run.jsonl`。配对只认落盘记录，不认内存里的对象。"""
    path = Path(run_dir) / "run.jsonl"
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


#: 两轮必须一致的运行条件：不一致就不是"只翻一个开关"
RUN_KEYS = (
    "eval_version",   # 冻结集版本
    "harness_version",
    "provider",       # 供应商
    "model",
    "layout",         # 请求布局
    "context_turns",  # 上文保留轮数：改它等于改了输入，不是"只翻开关"
    "http_timeout_ms",  # 实际 HTTP 超时档位
)


def _index_rows(rows: list[dict]) -> tuple[dict[str, dict], list[str]]:
    """按样本 ID 建索引，并记下**重复出现**的样本（不许静默覆盖）。"""
    seen: dict[str, dict] = {}
    duplicates: list[str] = []
    for row in rows:
        key = str(row.get("item_id") or "")
        if key in seen:
            duplicates.append(key)
            continue
        seen[key] = row
    return seen, duplicates


#: 用户口径的开关名 → 产物里的开关名
EXPECT_TO_SWITCH = {
    "": "",
    "terms": "glossary",
    "glossary": "glossary",
    "context": "context",
}


def pair_by_id(
    rows_a: list[dict], rows_b: list[dict], *, expect: str = ""
) -> dict[str, Any]:
    """按**冻结样本 ID** 配对两轮，指纹只用来核验。

    上一版按 `input_sha1` 配对：同一份输入才配上——恰好把"输入真的因为开关
    变了"的那几条全漏掉（A 的反例：5 条全丢）。配对键必须是样本 ID。

    一次合格的开关对照必须同时满足（缺一即 `verified=false`）：
      * **运行条件一致**：冻结版本 / 执行器版本 / 供应商 / 模型 / 布局
        在两轮之间、以及同一轮内部都相同；语向按**逐条**核（同一样本两轮同向），
        因为一轮里本来就可以混多个方向；
      * **样本齐全且唯一**：两侧样本集合一致，没有缺项、没有重复；
      * **不是同一次运行**：拿一个 OFF 轮跟自己比，不是对照；
      * **只有目标开关翻转**：`input_sha1` 变没变，必须与实际发出的
        context/terms 是否不同一致；给了 `expect` 时，翻转的字段只能是它，
        且至少有一条真的翻了。

    指纹本身按**实际请求体**算（`_payload_sha1`）：评分别名 `accept` 不进请求体，
    改它不会让指纹变；`context_turns` 截掉的上文也不会算进来。
    """
    # `--expect terms` 说的是术语开关，产物里的键叫 `glossary`；
    # 不映射就永远判"目标开关没翻转"，正常的术语 A/B 过不了（A 的反例）。
    expect_switch = EXPECT_TO_SWITCH.get(expect, expect)

    a, a_dup = _index_rows(rows_a)
    b, b_dup = _index_rows(rows_b)
    pairs: list[dict[str, Any]] = []
    unpaired: list[str] = []

    # -- 运行条件 -----------------------------------------------------
    run_mismatch: list[dict[str, Any]] = []
    for key in RUN_KEYS:
        vals_a = sorted({str(a[k].get(key) or "") for k in a} or {""})
        vals_b = sorted({str(b[k].get(key) or "") for k in b} or {""})
        if len(vals_a) > 1 or len(vals_b) > 1:
            run_mismatch.append(
                {"field": key, "reason": "同一轮内不一致", "a": vals_a, "b": vals_b}
            )
        elif vals_a != vals_b:
            run_mismatch.append(
                {"field": key, "reason": "两轮不一致", "a": vals_a, "b": vals_b}
            )
    # **开关必须真的翻转**：两轮都是 context=on、只是上文轮数不同，
    # 请求内容当然会变，但那不是"开关造成的差异"（A 的反例）。
    # 目标开关要 True/False 对调，其余开关必须相同。
    sw_a = rows_a[0].get("switches") or {} if rows_a else {}
    sw_b = rows_b[0].get("switches") or {} if rows_b else {}
    switch_problems: list[str] = []
    flipped = [
        key
        for key in sorted(set(sw_a) | set(sw_b))
        if bool(sw_a.get(key)) != bool(sw_b.get(key))
    ]
    if expect_switch:
        # 目标开关必须真的翻转（True↔False），其余开关一个都不许动
        if expect_switch not in flipped:
            switch_problems.append(
                f"{expect_switch} 两轮同为 {bool(sw_a.get(expect_switch))}，目标开关没翻转"
            )
        for key in flipped:
            if key != expect_switch:
                switch_problems.append(
                    f"{key} 两轮不同（{bool(sw_a.get(key))} vs {bool(sw_b.get(key))}），"
                    "不只翻了一个开关"
                )
    else:
        # 没点名目标开关时：最多只许翻一个，且必须写明翻的是谁
        if len(flipped) > 1:
            switch_problems.append(f"一次翻了多个开关：{flipped}")

    run_ids_a = sorted({str(r.get("run_id") or "") for r in rows_a})
    run_ids_b = sorted({str(r.get("run_id") or "") for r in rows_b})
    # 同一次运行的两份文件不是对照（run_id 必须存在且相同才算）
    self_compare = bool(run_ids_a) and run_ids_a == run_ids_b and all(run_ids_a)

    # -- 逐条 ---------------------------------------------------------
    for key in sorted(set(a) | set(b)):
        ra, rb = a.get(key), b.get(key)
        if ra is None or rb is None:
            unpaired.append(key)
            continue
        same_source = ra.get("source_sha1") == rb.get("source_sha1")
        same_dir = (ra.get("dir") or "") == (rb.get("dir") or "")
        # 语向按**实际请求**核，不是只比样本标签：标签对、请求目标语错了
        # （双向评测共用一个目标语），照样不合格。
        same_target = ra.get("target_lang") == rb.get("target_lang")
        dir_ok = all(
            x.get("dir_ok") is not False for x in (ra, rb)
        ) and all(
            not x.get("target_lang")
            or x.get("target_lang") == expected_target(x.get("dir") or "")
            for x in (ra, rb)
        )
        changed = ra.get("input_sha1") != rb.get("input_sha1")
        changed_fields = [
            name
            for name in ("context", "terms")
            if ra.get(f"{name}_sent") != rb.get(f"{name}_sent")
        ]
        expected = bool(changed_fields)
        # 术语在产物里记的是 `terms_sent`，用户口径叫 terms——按映射后的开关比
        want_field = {"glossary": "terms", "context": "context"}.get(
            expect_switch, expect_switch
        )
        unexpected = bool(expect_switch) and any(
            f != want_field for f in changed_fields
        )
        verified = (
            bool(same_source) and bool(same_dir)
            and bool(same_target) and bool(dir_ok)
            and changed == expected and not unexpected
        )
        pairs.append(
            {
                "item_id": key,
                "pair_id": ra.get("pair_id") or rb.get("pair_id") or "",
                "source_same": bool(same_source),
                "dir_same": bool(same_dir),
                "target_lang_same": bool(same_target),
                "dir_ok": bool(dir_ok),
                "input_changed": bool(changed),
                "expected_changed": bool(expected),
                "changed_fields": changed_fields,
                "unexpected_change": unexpected,
                "verified": verified,
                "reference_same": (ra.get("references") or []) == (rb.get("references") or []),
            }
        )

    n_changed = sum(1 for p in pairs if p["input_changed"])
    reasons: list[str] = []
    if run_mismatch:
        reasons.append("运行条件不一致")
    if self_compare:
        reasons.append("两轮是同一次运行")
    if a_dup or b_dup:
        reasons.append("样本重复")
    if unpaired:
        reasons.append("样本不齐全")
    if any(not p["verified"] for p in pairs):
        reasons.append("存在未通过核验的条目")
    if switch_problems:
        reasons.extend(switch_problems)
    if expect_switch and n_changed == 0:
        reasons.append("没有任何样本翻转目标开关")
    verified = not reasons and bool(pairs)

    return {
        "expect": expect,
        "expect_switch": expect_switch,
        "n_pairs": len(pairs),
        "n_changed_inputs": n_changed,
        "n_unchanged_inputs": sum(1 for p in pairs if not p["input_changed"]),
        "run_mismatch": run_mismatch,
        "switch_problems": switch_problems,
        "flipped_switches": flipped,
        "self_compare": self_compare,
        "duplicates": {"a": sorted(set(a_dup)), "b": sorted(set(b_dup))},
        "unpaired": unpaired,
        "violations": [p for p in pairs if not p["verified"]],
        "reasons": reasons,
        "verified": verified,
        "pairs": pairs,
    }


def contrast_report(rows: list[dict]) -> dict[str, Any]:
    """按 `pair_id` 检查"开/关"两条题面是否真的不同。

    这是**题面属性**，与本次开关无关：靠 `requires_context` 分两侧，而不是
    靠"这次有没有发上下文"——关闭轮里两条都不发，按发送状态分会判成
    "不是一开一关两条"，把好题误报成坏题。

    两条都必须成立：ON 侧本来就带上文、OFF 侧本来就没有；两侧参考译文必须
    不同（否则直译就能命中，区分不出是否用了上文）。
    """
    groups: dict[str, list[dict]] = {}
    for row in rows:
        if row.get("probe") != "context":
            continue
        key = str(row.get("pair_id") or "")
        if key:
            groups.setdefault(key, []).append(row)
    out: dict[str, Any] = {"pairs": {}, "violations": [], "applicable": True}
    for key, items in sorted(groups.items()):
        ctx_rows = [r for r in items if r.get("requires_context")]
        off_rows = [r for r in items if not r.get("requires_context")]
        ok_shape = len(ctx_rows) == 1 and len(off_rows) == 1
        if not ok_shape:
            out["violations"].append({"pair_id": key, "reason": "不是一开一关两条"})
            out["pairs"][key] = {"ok": False, "items": [r.get("item_id") for r in items]}
            continue
        on, off = ctx_rows[0], off_rows[0]
        refs_differ = (on.get("references") or []) != (off.get("references") or [])
        inputs_differ = bool(on.get("context_available")) and not off.get("context_available")
        item = {
            "ok": bool(refs_differ and inputs_differ),
            "on": on.get("item_id"),
            "off": off.get("item_id"),
            "references_differ": bool(refs_differ),
            "inputs_differ": bool(inputs_differ),
            "review_focus": on.get("review_focus") or "",
        }
        out["pairs"][key] = item
        if not item["ok"]:
            out["violations"].append({"pair_id": key, "reason": "参考译文或输入相同"})
    if not out["pairs"]:
        # 固定集里没有语境探针（术语 A/B 就是这样）：题面检查不适用，
        # 不能因为"没得查"就判失败——那是把 N/A 记成不合格。
        out["applicable"] = False
        out["ok"] = True
        out["note"] = "本轮没有语境探针，题面检查不适用"
        return out
    out["ok"] = not out["violations"]
    return out
