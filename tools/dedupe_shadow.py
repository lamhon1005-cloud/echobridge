"""离线回放任一 shadow JSONL：逐条判定表 + **连续状态重放**。

    # 采集（只读，不改输出）
    PYTHONPATH=src .venv/Scripts/python.exe tools/run_provider.py aliyun \
        "test video/quality_samples/zh-fin-120s.wav" --no-mt --lang=zh \
        --shadow-dedupe=docs/quality/results/dedupe_shadow_aliyun.jsonl

    # 离线重放（不联网、不重跑引擎）
    PYTHONPATH=src .venv/Scripts/python.exe tools/dedupe_shadow.py \
        docs/quality/results/dedupe_shadow_aliyun.jsonl

为什么要连续重放：单条重放里每条记录的"已交付"是当时的内存状态，看不出
「换判据之后，下一步的状态会变成什么」。连续重放把同一串文本按顺序喂给两套判据，
各自维护自己的水位，再比较两者真正下发出去的增量——
这样"新内容是否完整""重复是否保留""拼接是否恶化"才有对照。

口径（写死，避免再算反）
    strip = 被丢掉的字数；keep = 留下来当新内容下发的字数；两者之和 = 本版文本长度。
"""

from __future__ import annotations

import json
import sys
from difflib import SequenceMatcher
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from echobridge import dedupe  # noqa: E402
from echobridge.subtitle import _skeleton, phrase_breaks, strip_head  # noqa: E402

KIND_ZH = {
    "no_watermark": "无水位",
    "too_short": "锚点过短",
    "exact_ok": "精确唯一",
    "exact_ambiguous": "精确歧义",
    "unsafe_prefix": "前文不像",
    "fuzzy_ok": "模糊唯一",
    "fuzzy_ambiguous": "模糊歧义",
    "fuzzy_end_ambiguous": "结尾同分歧义",
    "none": "未命中",
}

#: 判"这句话以前下发过"的最低相似度（按最长公共片段占句长的比例）。
#: 用比例不用 shingle：云端会把已交付的句子改写几个字，
#: shingle 一比就全"不见了"，那是检查器太严，不是真丢字。
COVER_RATIO = 0.8
#: 短于这个长度的句子不单独判（"对。"这种到处都有）。
COVER_MIN_CHARS = 4


def _records(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if rec.get("kind") == "dedupe_shadow":
            out.append(rec)
    return out


def _covered(part: str, emitted_skel: str) -> bool:
    """这句话以前出现过吗？

    看**所有匹配块的合计长度**占句长的比例，不看单个最长块：
    云端常在中间插一个"是/的"，最长块会被切成两段，
    只取最长块就会把"改写过的一句"误判成新句子。
    """
    p = _skeleton(part)
    if len(p) < COVER_MIN_CHARS:
        return True
    if not emitted_skel:
        return False
    sm = SequenceMatcher(None, p, emitted_skel, autojunk=False)
    total = sum(b.size for b in sm.get_matching_blocks())
    return total >= int(len(p) * COVER_RATIO)


def _uncovered(prefix_text: str, emitted: list[str]) -> list[str]:
    """`prefix_text` 里哪些句子是**新**的（以前从没下发过）。"""
    if not prefix_text.strip():
        return []
    joined = _skeleton("".join(emitted))
    return [x for x in phrase_breaks(prefix_text) if x.strip() and not _covered(x, joined)]


def _diff_text_now(delivered: str, text: str) -> str:
    """复刻 `Engine._diff_text_now`，用于连续重放。"""
    if not delivered:
        return text
    if text.startswith(delivered):
        return text[len(delivered) :]
    return strip_head(delivered, text) or text


def _table(recs: list[dict], versions: set[str]) -> None:
    print(f"记录 {len(recs)} 条   判定版本 {sorted(versions) or '—'}   当前代码 {dedupe.VERSION}")
    if versions and dedupe.VERSION not in versions:
        print("  ⚠ 采集时的判据版本与当前代码不同，下表是**按当前代码重算**的结果")
    print()
    print(
        f"{'#':>3} {'已交付':>6} {'本版':>6} | {'现剥':>5} {'现留':>5} | "
        f"{'判定':>8} {'应剥':>5} {'应留':>5} {'唯一':>4}  保留尾文"
    )
    print("-" * 118)
    for r in recs:
        phrases, text = r.get("phrases"), r.get("text")
        if phrases is None or text is None:
            print(f"{r.get('n'):>3}  （采集时未落原文，无法重放）")
            continue
        p = dedupe.plan(phrases, text)
        # 旧记录只有 current_strip（口径正确：丢掉的字数）
        cur_strip = r.get("current_strip") or 0
        cur_keep = len(text) - cur_strip
        new_strip = p.cut
        new_keep = len(text) - p.cut if p.cut is not None else None
        tail = (text[p.cut : p.cut + 30] if p.cut is not None else "—").replace("\n", " ")
        print(
            f"{r.get('n'):>3} {r.get('delivered_chars'):>6} {len(text):>6} | "
            f"{cur_strip:>5} {cur_keep:>5} | {KIND_ZH.get(p.kind, p.kind):>8} "
            f"{new_strip if new_strip is not None else '—':>5} "
            f"{new_keep if new_keep is not None else '—':>5} "
            f"{'是' if p.unique else '否':>4}  {tail}"
        )


def _chain(recs: list[dict]) -> bool:
    """把同一串文本按顺序喂给两套判据，各自维护水位，比较真正下发的增量。"""
    usable = [r for r in recs if r.get("phrases") is not None and r.get("text") is not None]
    if len(usable) < 2:
        print("\n（记录不足两条，跳过连续重放）")
        return True

    cur_delivered = ""           # 现判据的水位（整段文本）
    new_phrases: list[str] = []  # 锚点判据的水位（短语列表）
    cur_out: list[str] = []
    new_out: list[str] = []
    prior: list[str] = []        # 这一步之前出现过的所有原始文本
    rows: list[tuple] = []
    ok = True

    for r in usable:
        text = r["text"]
        # ---- 现判据 ----
        inc_cur = _diff_text_now(cur_delivered, text)
        cur_delivered = text
        cur_out.append(inc_cur)
        # ---- 锚点判据 ----
        p = dedupe.plan(new_phrases, text)
        inc_new = text[p.cut :] if p.cut is not None else text
        # 内容保全：被切掉的那截，必须是**输入流里以前就出现过**的句子。
        # 用历史输入比，不用"已下发"比——云端会改写已交付的句子，
        # 拿改写版去比"已下发"，会把改写误判成新内容。
        lost = _uncovered(text[: p.cut] if p.cut else "", prior)
        if lost:
            ok = False
        new_phrases.extend(x.strip() for x in phrase_breaks(inc_new) if x.strip())
        new_phrases = new_phrases[-40:]
        new_out.append(inc_new)
        prior.append(text)
        rows.append(
            (r.get("n"), len(text), len(inc_cur), len(inc_new), p.kind, len(lost), p.cut, text[: p.cut or 0])
        )

    print()
    print("── 连续状态重放（同一串文本，各自维护水位）────────────")
    print(f"{'#':>3} {'本版':>6} {'现下发':>6} {'锚点下发':>7} {'判定':>8} {'删新句':>5}")
    for n, ln, a, b, kind, lost, _cut, _txt in rows:
        print(f"{n:>3} {ln:>6} {a:>6} {b:>7} {KIND_ZH.get(kind, kind):>8} {lost:>5}")

    print()
    print("── 删除区间核验（cut 之前的全部内容）───────────────")
    any_cut = False
    for n, ln, a, b, kind, lost, cut, deleted in rows:
        if not cut:
            continue
        any_cut = True
        head = deleted[:14].replace("\n", " ")
        tail = deleted[-12:].replace("\n", " ")
        flag = "✓ 全部在前序输入出现过" if lost == 0 else f"✗ {lost} 句是新的"
        print(f"  #{n}  0–{cut}（{cut}/{ln} 字）  「{head}…{tail}」  {flag}")
    if not any_cut:
        print("  （本串没有发生剥离）")

    miss_new: list[str] = []
    miss_cur: list[str] = []
    for r in usable:
        miss_new += _uncovered(r["text"], new_out)
        miss_cur += _uncovered(r["text"], cur_out)
    extra = [x for x in miss_new if x not in miss_cur]
    print()
    print("── 内容保全（逐句匹配块合计 ≥ %d%%）──────────────" % int(COVER_RATIO * 100))
    print(f"  原始句数     {sum(len([x for x in phrase_breaks(r['text']) if x.strip()]) for r in usable)}")
    print(f"  现判据缺句   {len(miss_cur)}")
    print(f"  锚点判据缺句 {len(miss_new)}（其中本次改动造成的：{len(extra)}）")
    print(f"  下发字数  现 {sum(len(x) for x in cur_out)} / 锚点 {sum(len(x) for x in new_out)}")
    if extra:
        ok = False
        print(f"  ✗ 锚点判据多丢了内容：{extra[:2]}")
    if miss_cur:
        print(f"  ! 现判据本身缺 {len(miss_cur)} 句（不是本次改动造成的），示例：{miss_cur[:1]}")
    print(f"  结论：{'通过' if ok else '不通过'}（新内容完整 / 重复至少保留一次 / 拼接未恶化）")
    return ok


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    path = Path(sys.argv[1])
    recs = _records(path)
    if not recs:
        print(f"{path} 里没有 dedupe_shadow 记录")
        return 1

    _table(recs, {r.get("version") for r in recs if r.get("version")})
    ok = _chain(recs)
    print()
    print("注：本工具只重算，不改任何状态。")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
