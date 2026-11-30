"""用**已有产物**重算小样本表格（不重跑引擎、不联网）。

什么时候用
----------
口径改了（比如 `L4` 的适用条件、`L5` 改成精确 `rev` 配对），但原始 `*.jsonl`
还在。重跑一遍既费钱又会让样本条件漂移，这时用这个脚本。

能重算什么、不能重算什么
------------------------
* **能**：`L4`、`L4_kind`、`L4_na_reason`、`L5`、`mt_paired`、`R1` 的分子/分母
  （由旧表的 `R1_prefix_stable` 与 `n_partial` 反推，二者定义等价）；
  `L3` 也能重算——它只要 final 到达时刻与该条 final 对应音频段的句尾
  （`seg_clock`），不需要文本；撤行记录会让该行退出 L3 分母。
* **不能**：`L1/L2`、`R1_prefix_stable` 本身、`R2`——这些依赖 partial/final
  的**文本**，而日志按隐私口径只存长度与指纹，无法离线复原。这几列沿用旧表。

时间基准（与 ClockMap 的差异必须说清楚）
----------------------------------------
* `_t0 = wall − t`（来自 `feed_done`），`音频位置 0 的帧时钟 = 合成钟原点`。
  帧时钟与音频位置是严格线性的，所以 `音频位置 = 帧时钟 − a0` 是精确的。
* **零点怎么恢复**（R3）：优先用新日志里明确记录的 `frame_zero`；没有就用
  `frame_clock − frame_blocks × block_ms`；两者都没有（旧产物）才退回
  `frame_clock − audio_end`，并标记 `origin=approx`——**这条不精确**，因为
  最后一小块不足 `block_ms` 时引擎仍推进整块，差值正是尾块（12ms / 15ms）。
  缺必要信息时只标注、不猜测。
* 但"音频位置 → 单调时间"这一段，原本由进程内的 `ClockMap` 插值给出。
  新脚本会把映射抽稀存进 `clock_map` 记录，重算时走 `bench.map_audio()` 插值（**exact**）。
  旧产物没有这一条，只能退化成 `a0 + 音频位置`（**identity**）；
  脚本把两者在 onset 处的差值写成 `map_divergence_ms`，让"差多少"是数字而不是猜测。
  这也是为什么本轮的 L4 与在线值会差 12–15ms：**差的不是数据，是换算方式**。

用法
----
    PYTHONPATH=src .venv/Scripts/python.exe tools/rescore.py \
        docs/quality/results/<xxx>.jsonl
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

from echobridge import bench

MIN_READ_CHARS = 4


def origin_from_feed(feed: dict) -> tuple[float | None, str, float | None]:
    """从 `feed_done` 恢复**合成钟原点**。返回 (a0_abs, 模式, 尾块差 ms)。

    模式：
    * `explicit`  —— 日志直接记了 `frame_zero`（新产物，最可靠）
    * `blocks`    —— 记了 `frame_blocks` + `block_ms`，按实际推进量反推
    * `approx`    —— 只有 `audio_end`（旧产物）：**不精确**，差一个尾块
    * `unknown`   —— 连 frame_clock 都没有，无法恢复

    尾块差只在知道块数时才算得出来；不知道就是 `None`，不猜。
    """
    if feed.get("frame_clock") is None:
        return None, "unknown", None
    fc = float(feed["frame_clock"])
    if feed.get("frame_zero") is not None:
        return float(feed["frame_zero"]), "explicit", feed.get("tail_block_ms")
    if feed.get("frame_blocks") is not None and feed.get("block_ms") is not None:
        advance = float(feed["frame_blocks"]) * float(feed["block_ms"]) / 1000.0
        tail = None
        if feed.get("audio_end") is not None:
            tail = round((advance - float(feed["audio_end"])) * 1000, 3)
        return fc - advance, "blocks", tail
    if feed.get("audio_end") is not None:
        return fc - float(feed["audio_end"]), "approx", None
    return None, "unknown", None


def load(path: Path) -> tuple[list[dict], dict]:
    recs = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    feed = next((r for r in recs if r.get("kind") == "feed_done"), None)
    if feed is None:
        raise SystemExit("这份日志里没有 feed_done，无法还原时间基准（旧版本脚本产物）")
    t0 = float(feed["wall"]) - float(feed["t"])
    a0_abs, origin_mode, tail_ms = origin_from_feed(feed)
    if a0_abs is None:
        raise SystemExit("feed_done 缺 frame_clock，无法恢复合成钟零点")
    samples = next((r.get("samples") for r in recs if r.get("kind") == "clock_map"), None)
    return recs, {
        "t0": t0,
        "a0_abs": a0_abs,
        "samples": samples,
        "origin_mode": origin_mode,
        "tail_block_ms": tail_ms,
    }


def collect(
    recs: list[dict], base: dict
) -> tuple[dict[int, dict], set[int], list[dict], dict[int, dict]]:
    """按行号归集：final 的 rev、译文、句尾、草稿长度、撤行与绘制记录。

    `retract` / `paint` 都从**现场实际写出的 JSONL** 读：撤行行号/段/时刻/原因，
    以及绘制记录（`(which, v)` 同版本只保留**最早**一次，与现场 `_route` 一致）。
    离线不另立一套去重口径。
    """
    rows: dict[int, dict] = {}
    retract_rows: set[int] = set()
    retracts: list[dict] = []
    paints: dict[int, dict[tuple[str, int], dict]] = {}
    for r in recs:
        k = r.get("kind")
        rid = r.get("row")
        if k == "event" and r.get("ev") == "retract":
            if rid is not None:
                rid = int(rid)
                retract_rows.add(rid)
                retracts.append(
                    {
                        "row": rid,
                        "seg": r.get("seg"),
                        "t": r.get("t"),
                        "reason": r.get("reason") or "",
                    }
                )
            continue
        if k == "paint":
            if rid is None:
                continue
            rid = int(rid)
            slot = paints.setdefault(rid, {})
            # 与现场 `_route` 共用同一份去重：同 (which, v) 只留最早一次
            bench.paint_keep_earliest(slot, r)
            continue
        if k == "event" and r.get("ev") in ("final", "mt", "draft"):
            g = rows.setdefault(rid, {"final": [], "mt": [], "draft": [], "clocks": []})
            t = float(r["t"])
            if r["ev"] == "final":
                g["final"].append((t, int(r.get("n") or 0), bool(r.get("ph")), r.get("rev")))
            elif r["ev"] == "mt":
                g["mt"].append((t, int(r.get("n") or 0), r.get("rev")))
            else:
                g["draft"].append((t, int(r.get("n") or 0)))
        elif k == "seg_clock":
            g = rows.setdefault(rid, {"final": [], "mt": [], "draft": [], "clocks": []})
            on, off = r.get("t_onset"), r.get("t_end")
            g["clocks"].append(
                (
                    (float(on) - base["t0"]) if on is not None else None,
                    (float(off) - base["t0"]) if off is not None else None,
                )
            )
    return rows, retract_rows, retracts, paints


def _l4_reason(born: str, a_on: float | None, has_mt: bool, readable: bool) -> str:
    """与在线路径共用同一份判定（`bench.l4_reason`），避免两套口径漂移。"""
    return bench.l4_reason(born, a_on, has_mt, readable)


def rescore(jsonl: Path) -> tuple[list[dict], dict]:
    recs, base = load(jsonl)
    rows, retract_rows, retracts, paints = collect(recs, base)
    csv_path = jsonl.with_suffix(".csv")
    old = list(csv.DictReader(csv_path.open(encoding="utf-8-sig"))) if csv_path.exists() else []

    a0 = base["a0_abs"] - base["t0"]      # 音频位置 0 的帧时钟（相对）
    samples = base["samples"]
    every = next((r.get("every") for r in recs if r.get("kind") == "clock_map"), None)
    # 采样点上与在线一致，两点之间是线性插值——所以叫 sampled，不叫 exact
    mode = f"sampled:{every}" if samples else "identity"

    def mono_at(audio_pos: float | None) -> float | None:
        if audio_pos is None:
            return None
        if samples:
            return bench.map_audio(samples, audio_pos)
        return a0 + audio_pos

    out: list[dict] = []
    offsets: list[float] = []

    for rec in old:
        rid = int(rec["row"])
        g = rows.get(rid, {"final": [], "mt": [], "draft": [], "clocks": []})
        born = rec.get("born_by") or ""
        # 音频位置 = 帧时钟 − a0，严格线性；与实际时钟的换算交给 mono_at
        a_on = (g["clocks"][0][0] - a0) if (g["clocks"] and g["clocks"][0][0] is not None) else None

        # 与旧表对比：校准后残差应≈0；残差就是"离线恒等映射 vs 在线 ClockMap"的剩余误差
        a_on_csv = float(rec["a_on"]) if rec.get("a_on") else None
        if a_on is not None and a_on_csv is not None:
            offsets.append((a_on - a_on_csv) * 1000)

        cands = [(t, "x" * n, "draft") for t, n in g["draft"]]
        cands += [(t, "x" * n, "final") for t, n, _rev in g["mt"]]
        read = bench.first_readable(cands, MIN_READ_CHARS)
        l4_app = bench.l4_applicable(born, a_on)
        reason = _l4_reason(born, a_on, bool(g["draft"] or g["mt"]), read is not None)
        l4 = None
        if l4_app and reason == "" and read is not None:
            l4 = round((read[0] - mono_at(a_on)) * 1000, 1)

        l5, paired = None, False
        if g["mt"]:
            mt_t, _n, mt_rev = g["mt"][-1]
            fake = [(t, "", ph, {"rev": rev}) for t, _n2, ph, rev in g["final"]]
            i = bench.rev_index(fake, mt_rev)
            if i is not None and i < len(g["clocks"]) and g["clocks"][i][1] is not None:
                a_off = g["clocks"][i][1] - a0
                l5 = round((mt_t - mono_at(a_off)) * 1000, 1)
                paired = True

        np_ = int(rec.get("n_partial") or 0)
        compared = max(0, np_ - 1)
        rate = float(rec["R1_prefix_stable"]) if rec.get("R1_prefix_stable") else None
        rewritten = None if rate is None else compared - round(rate * compared)

        # ---- L3：真 final 到达 − 该条 final 对应音频段的句尾 ----------
        # 不需要文本：final 事件带时刻、`seg_clock` 带句尾，按 final 下标配对。
        # 撤行不进分母（与现场共用 `bench.l3_eligible`）。
        finals = g["final"]
        exact_idx = [i for i, f in enumerate(finals) if not f[2]]
        l3 = None
        if exact_idx:
            i_fin = exact_idx[-1]
            if i_fin < len(g["clocks"]) and g["clocks"][i_fin][1] is not None:
                a_off = g["clocks"][i_fin][1] - a0
                l3 = round((finals[i_fin][0] - mono_at(a_off)) * 1000, 1)
        retracted = rid in retract_rows

        # ---- 显示变更：从 JSONL 的 `paint` 复算，去重与计数走现场同一份实现 ----
        # `(which, v)` 同版本只留最早一次（见 `collect`），再按版本号排序取 op；
        # 没有绘制记录 → `display_missing`，显示变更记 0 不等于"没改过"。
        paint_list = sorted(
            (paints.get(rid) or {}).values(), key=lambda p: float(p.get("t") or 0)
        )
        # 去重后的 `(which, v)` 记录 → 按版本排序取 op（与现场共用 `bench.paint_ops`）
        src_ops = bench.paint_ops(paints.get(rid), "src")
        dst_ops = bench.paint_ops(paints.get(rid), "dst")
        disp_src = bench.displayed_rewrite_counts(src_ops)
        disp_dst = bench.displayed_rewrite_counts(dst_ops)

        row = dict(rec)
        row.update(
            {
                "L4_mt_first_ms": "" if l4 is None else l4,
                "L4_kind": (read[1] if read else ""),
                "L4_applicable": l4_app,
                "L4_failed": bool(l4_app and reason != ""),
                "L4_na_reason": reason,
                "L5_mt_final_ms": "" if l5 is None else l5,
                "mt_paired": paired,
                "R1_rewritten": "" if rewritten is None else rewritten,
                "R1_compared": compared,
                # 离线与现场同一判据：`n_final` 取事件日志、`retracted` 取撤行记录，
                # 再由 `bench.l3_eligible` 决定进不进 L3 分母。
                "n_final": len(finals),
                "retracted": retracted,
                "L3_eligible": bench.l3_eligible(
                    {"n_final": len(finals), "retracted": retracted}
                ),
                "L3_final_ms": "" if (l3 is None or retracted) else l3,
                # 显示变更与现场同名字段；撤行不扣这些统计（画过就是画过）。
                "display_src_rewrites": disp_src["rewrites"],
                "display_src_compared": disp_src["compared"],
                "display_src_appends": disp_src["appends"],
                "display_src_reorders": disp_src["reorders"],
                "display_dst_rewrites": disp_dst["rewrites"],
                "display_dst_compared": disp_dst["compared"],
                "display_dst_appends": disp_dst["appends"],
                "display_dst_reorders": disp_dst["reorders"],
                "display_src_seen": any(q.get("which") == "src" for q in paint_list),
                "display_dst_seen": any(q.get("which") == "dst" for q in paint_list),
                "display_missing": not paint_list,
            }
        )
        out.append(row)

    origin_mode = base.get("origin_mode", "unknown")
    summary = {
        "source": jsonl.name,
        "rescored_version": "v3",
        "rows": len(out),
        "rows_with_final_mt_shown": sum(1 for r in out if int(r.get("n_final_mt") or 0) > 0),
        "rows_mt_unpaired": sum(
            1 for r in out if int(r.get("n_final_mt") or 0) > 0 and not r.get("mt_paired")
        ),
        "rows_with_draft_shown": sum(1 for r in out if int(r.get("n_draft_mt") or 0) > 0),
        "l4_not_applicable": {
            k: sum(1 for r in out if r.get("L4_na_reason") == k)
            for k in ("born_by_final", "no_onset")
        },
        "l4_failed": {
            k: sum(1 for r in out if r.get("L4_na_reason") == k)
            for k in ("no_translation", "no_readable")
        },
        "L4": _l4_stat(out),
        "L5": _stat(out, "L5_mt_final_ms"),
        "L3": _l3_stat(out),
        # 与现场 `summarize` 同名字段：显示变更、撤行、缺绘制证据
        "display": _display_stat(out),
        "rows_display_missing": sum(1 for r in out if r.get("display_missing")),
        "retract": {
            "n": len({x["row"] for x in retracts}),
            "events": len(retracts),
            "drawn": sum(1 for rid in retract_rows if paints.get(rid)),
            "by_reason": {
                k: sum(1 for x in retracts if (x.get("reason") or "") == k)
                for k in sorted({x.get("reason") or "" for x in retracts})
            },
        },
        "R1": {
            "rewritten": sum(int(r["R1_rewritten"]) for r in out if r.get("R1_rewritten") not in ("", None)),
            "compared": sum(int(r["R1_compared"]) for r in out if r.get("R1_compared") not in ("", None)),
            "rows_with_two_partials": sum(1 for r in out if int(r.get("n_partial") or 0) > 1),
        },
        "map_mode": mode,
        "clock_origin": {
            "mode": origin_mode,
            "tail_block_ms": base.get("tail_block_ms"),
            "note": {
                "explicit": "日志直接记录了合成钟零点（frame_zero），可直接使用",
                "blocks": "按 frame_blocks × block_ms 反推合成钟零点，精确",
                "approx": "旧产物只有 audio_end：零点含尾块误差，**不能精确恢复**",
                "unknown": "缺 frame_clock，无法恢复零点",
            }.get(origin_mode, ""),
        },
        # 旧产物只能恒等近似：把"帧时钟算出的 a_on"与"在线 ClockMap 给出的 a_on"
        # 相减，就是这次重算的偏差。新产物带 clock_map，理论上只剩插值残差（应≈0）。
        "map_divergence_ms": {
            "n": len(offsets),
            "max_abs": round(max((abs(x) for x in offsets), default=0.0), 2),
            "mean": round(sum(offsets) / len(offsets), 2) if offsets else None,
            "sign_note": "mean 是 a_on 的差（音频位置），符号与延迟差相反；延迟差请看报告",
            "affects": ["L4", "L5"],
            "note": (
                "sampled：重算用 clock_map 插值，采样点上一致，点间线性插值；"
                "插值误差未测量，不声明上界"
                if samples else
                "identity：旧产物缺 clock_map，用 a0+音频位置近似。"
                "L4/L5 的基准都会受影响，幅度随位置变化，且只对应本批这几行"
            ),
        },
        "note": (
            "L1/L2/R1/R2 沿用旧表：文本未落盘，无法离线重算；"
            "L3 已按 final + seg_clock 重算，撤行不进分母（与现场同一判据）。"
        ),
    }
    return out, summary


def _stat(rows: list[dict], key: str) -> dict:
    vals = [float(r[key]) for r in rows if r.get(key) not in ("", None)]
    if not vals:
        return {"n": 0, "p50": None}
    return {
        "n": len(vals),
        "p50": round(bench.pct(vals, 50), 1),
        "p95": round(bench.pct(vals, 95), 1),
        "max": round(max(vals), 1),
    }


def _l4_stat(rows: list[dict]) -> dict:
    """L4 要同时给"分母"和"成功观测数"：分母 − 成功 = 失败，不能只报成功。"""
    elig = sum(1 for r in rows if str(r.get("L4_applicable")) == "True")
    vals = [float(r["L4_mt_first_ms"]) for r in rows if r.get("L4_mt_first_ms") not in ("", None)]
    out: dict = {"n": len(vals), "eligible": elig, "failed": elig - len(vals)}
    if vals:
        out.update(
            p50=round(bench.pct(vals, 50), 1),
            p95=round(bench.pct(vals, 95), 1),
            max=round(max(vals), 1),
        )
    return out


def _display_stat(rows: list[dict]) -> dict:
    """显示变更汇总：字段与现场 `bench_e2e.summarize` 的 `display` 完全一致。"""

    def one(prefix: str) -> dict:
        return {
            "rewrites": sum(int(r.get(f"display_{prefix}_rewrites") or 0) for r in rows),
            "compared": sum(int(r.get(f"display_{prefix}_compared") or 0) for r in rows),
            "appends": sum(int(r.get(f"display_{prefix}_appends") or 0) for r in rows),
            "reorders": sum(int(r.get(f"display_{prefix}_reorders") or 0) for r in rows),
            "rows_with_compared": sum(
                1 for r in rows if int(r.get(f"display_{prefix}_compared") or 0) > 0
            ),
        }

    return {"src": one("src"), "dst": one("dst")}


def _l3_stat(rows: list[dict]) -> dict:
    """L3 覆盖账：eligible / valid / missing + 撤行数（现场同名口径）。"""
    elig = sum(1 for r in rows if r.get("L3_eligible"))
    vals = [
        float(r["L3_final_ms"]) for r in rows
        if r.get("L3_eligible") and r.get("L3_final_ms") not in ("", None)
    ]
    out: dict = {
        "eligible": elig,
        "valid": len(vals),
        "missing": max(0, elig - len(vals)),
        "retracted": sum(1 for r in rows if r.get("retracted")),
    }
    if vals:
        out.update(
            p50=round(bench.pct(vals, 50), 1),
            p95=round(bench.pct(vals, 95), 1),
            max=round(max(vals), 1),
        )
    return out


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    for arg in argv:
        p = Path(arg)
        rows, summary = rescore(p)
        cols = list(rows[0].keys()) if rows else []
        # v3：零点恢复口径变了（尾块不再混进零点）。旧 v2 产物保留不动。
        out_csv = p.with_name(p.stem + "_rows_v3.csv")
        out_json = p.with_name(p.stem + "_summary_v3.json")
        with out_csv.open("w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        out_json.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n== {p.name}")
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        print(f"→ {out_csv.name}\n→ {out_json.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
