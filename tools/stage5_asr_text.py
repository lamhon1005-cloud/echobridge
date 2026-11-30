"""阶段 5 · 同音频识别字错率（CER/WER）与字幕形态（只读工具）。

流程：
  1. 用 `tools/stage5_tts.py` 生成的 `zh.wav` / `en.wav`（固定文本、固定停顿）；
  2. 逐个 provider 跑 `tools/run_provider.py --no-mt --lang=<lang> --events-out=...`；
  3. 把所有真 final 拼起来，与参考文本算 CER（中文按字）/ WER（英文按词）。

**边界**：TTS 干净语音，不代表真实会议的噪声/口音/抢话；只用于同音频横向对照。
本工具不写 config.json、不改 Engine，只调用现有 CLI。
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PY = ROOT / ".venv" / "Scripts" / "python.exe"
CLI = ROOT / "tools" / "run_provider.py"

_PUNCT = re.compile(r"[\s。！？!?…，,、；;：:\.\"'“”‘’（）()\[\]【】—\-]+")
_CN_NUM = re.compile(r"[零一二三四五六七八九十百千万亿]+(?:点[零一二三四五六七八九]+)?")
_CN_DIGIT = {c: i for i, c in enumerate("零一二三四五六七八九")}
_CN_UNIT = {"十": 10, "百": 100, "千": 1000, "万": 10_000, "亿": 100_000_000}


def _cn_value(s: str) -> str | None:
    """把「二百」「十二亿」「二点四」换成阿拉伯数字；不是数量词就返回 None。

    只处理带单位或小数点的串：单字「一」在「第一」「统一」里不是数量，
    全换会把 CER 算出假错误。
    """
    if "点" in s:
        head, _, tail = s.partition("点")
        if not head or not tail:
            return None
        return f"{_cn_int(head)}.{''.join(str(_CN_DIGIT[c]) for c in tail)}"
    if not any(c in _CN_UNIT for c in s):
        return None
    return str(_cn_int(s))


def _cn_int(s: str) -> int:
    total = section = num = 0
    for ch in s:
        if ch in _CN_DIGIT:
            num = _CN_DIGIT[ch]
        elif ch in ("十", "百", "千"):
            section += (num or 1) * _CN_UNIT[ch]
            num = 0
        elif ch in ("万", "亿"):
            section += num
            total += section * _CN_UNIT[ch]
            section = num = 0
    return total + section + num


def _norm_zh(text: str) -> str:
    text = _CN_NUM.sub(lambda m: _cn_value(m.group(0)) or m.group(0), text or "")
    return _PUNCT.sub("", text).lower()


def _lev(a: str, b: str) -> int:
    if len(a) < len(b):
        a, b = b, a
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _skel(text: str) -> str:
    return _PUNCT.sub("", (text or "").lower())


def _sentences(text: str) -> list[str]:
    """按句末标点切句，保留标点；最后一段可能没有标点。"""
    out: list[str] = []
    start = 0
    for i, ch in enumerate(text or ""):
        if ch in "。！？.!?":
            out.append(text[start : i + 1])
            start = i + 1
    if start < len(text or ""):
        out.append(text[start:])
    return [s for s in out if s.strip()]


def _common_prefix(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def _merge_display(out: str, piece: str) -> str:
    """把逐条 final 还原成「屏幕上最终看到的整段文字」。

    同一件事有三种事件形态，不能只看 `rev`，也不能只看 seg_id：
      - 累计全文：`Gross margin.` → `Gross margin falls below.` → …；
      - 增量片段：按标点切行后，第二条只有 `18%。`；
      - 跨段改写：同一句被 VAD 切成两段，后一段又从整句开头重给一遍。

    判据按**句子**做，而不是按整段做：piece 若以 out 的某一整句开头，
    就从那一句起替换（累计全文）；若只跟最后一句共享长前缀，也替换最后一句
    （数字改写 `about one.` → `about 1 point.`）；否则追加（真正的下一句）。
    """
    if not out:
        return piece
    b = _skel(piece)
    if not b:
        return out
    sents = _sentences(out)
    if not sents:
        return piece
    for i in range(len(sents) - 1, -1, -1):
        a = _skel(sents[i])
        if not a:
            continue
        hit = b.startswith(a)
        if not hit and i == len(sents) - 1:
            # 最后一句常被改写：`about one.` → `about 1 point.`
            hit = _common_prefix(a, b) >= max(10, int(len(a) * 0.5))
        if hit:
            head = "".join(sents[:i])
            sep = " " if head and piece[:1].isascii() else ""
            return f"{head}{sep}{piece}".strip()
    # 英文还有一种「从句子中间续上」的累计版：`… per card.` 之后又来
    # `per card. If latency …`。按句子比不到，按词尾/词首重叠补一刀。
    if piece[:1].isascii():
        ow = list(re.finditer(r"[A-Za-z0-9']+", out))
        pw = re.findall(r"[A-Za-z0-9']+", piece)
        for k in range(min(8, len(ow), len(pw)), 1, -1):
            tail = [m.group(0).lower() for m in ow[-k:]]
            if tail == [w.lower() for w in pw[:k]] and any(len(w) >= 4 for w in tail):
                return f"{out[: ow[-k].start()].rstrip()}{' ' if out[: ow[-k].start()].strip() else ''}{piece}".strip()
    sep = " " if piece[:1].isascii() else ""
    return f"{out}{sep}{piece}"


_SMALL = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20,
    "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
    "eighty": 80, "ninety": 90,
}
_SCALE = {"hundred": 100, "thousand": 1_000, "million": 1_000_000, "billion": 1_000_000_000}
_TENS = {v for k, v in _SMALL.items() if v >= 20}


def _num_words(ws: list[str]) -> str | None:
    """把英文数字词串换成阿拉伯数字；`point` 保留小数，尾部 scale 做乘法。"""
    if not ws:
        return None
    # 年份读法：twenty twenty seven / nineteen ninety
    if 2 <= len(ws) <= 3 and all(w in _SMALL for w in ws):
        vals = [_SMALL[w] for w in ws]
        if all(v in _TENS for v in vals[:2]):
            if len(vals) == 2:
                return str(vals[0] * 100 + vals[1])
            if 1 <= vals[2] <= 9:
                return str(vals[0] * 100 + vals[1] + vals[2])
    scale = 1
    if ws[-1] in _SCALE and _SCALE[ws[-1]] >= 1000 and len(ws) > 1:
        scale = _SCALE[ws[-1]]
        ws = ws[:-1]
    if "point" in ws:
        i = ws.index("point")
        head, tail = ws[:i], ws[i + 1 :]
        if not head or not tail or any(w not in _SMALL for w in tail):
            return None
        base = float(f"{_parse_int(head)}.{''.join(str(_SMALL[w]) for w in tail)}")
        return _fmt_num(base * scale)
    val = _parse_int(ws)
    if val is None:
        return None
    return _fmt_num(int(val) * scale)


def _fmt_num(v: float) -> str:
    return str(int(v)) if float(v).is_integer() else f"{v:.6f}".rstrip("0").rstrip(".")


def _parse_int(ws: list[str]) -> str | None:
    total = current = 0
    for w in ws:
        if w in _SMALL:
            current += _SMALL[w]
        elif w in _SCALE:
            scale = _SCALE[w]
            if scale == 100:
                current = max(1, current) * 100
            else:
                total += max(1, current) * scale
                current = 0
        else:
            return None
    return str(total + current)


def _en_tokens(text: str) -> list[str]:
    """WER 的归一化：数字词→数字、单位缩写、币种符号、标点。

    不归一化会把「说了 twenty，写成 20」算成错词。实测百度英文 39% WER 里
    一多半是这种形式差，不是识别错。归一化后仍保留同义改写/漏词/错词。
    """
    s = (text or "").lower()
    s = re.sub(r"\bper\s+cent\b", "percent", s)
    s = s.replace("$", " ").replace("£", " ").replace("€", " ")
    s = re.sub(r"\b(dollars?|usd)\b", " ", s)
    s = re.sub(r"\b(milligrams?|mgs?)\b", " mg ", s)
    s = re.sub(r"\b(centimet(?:er|re)s?|cms?)\b", " cm ", s)
    s = re.sub(r"\b(kilomet(?:er|re)s?|kms?)\b", " km ", s)
    s = re.sub(r"\b(percent)\b", " % ", s)
    s = re.sub(r"(\d),(\d)", r"\1\2", s)
    raw = re.findall(r"[a-z]+|\d+(?:\.\d+)?|%", s)
    out: list[str] = []
    i = 0
    while i < len(raw):
        tok = raw[i]
        if re.fullmatch(r"\d+(?:\.\d+)?", tok) and i + 1 < len(raw) and raw[i + 1] in _SCALE:
            out.append(_fmt_num(float(tok) * _SCALE[raw[i + 1]]))
            i += 2
            continue
        if tok in _SMALL or tok in _SCALE or tok == "point":
            j = i
            while j < len(raw) and (raw[j] in _SMALL or raw[j] in _SCALE or raw[j] == "point"):
                j += 1
            val = _num_words(raw[i:j])
            if val is not None:
                out.append(val)
                i = j
                continue
        out.append(tok)
        i += 1
    return out


def _score(ref: str, hyp: str, lang: str) -> dict:
    if lang == "zh":
        r, h = _norm_zh(ref), _norm_zh(hyp)
        err = _lev(r, h)
        return {"unit": "char", "errors": err, "ref_len": len(r), "hyp_len": len(h),
                "rate": round(err / len(r), 4) if r else None}
    r, h = _en_tokens(ref), _en_tokens(hyp)
    err = _lev(r, h)
    return {"unit": "word", "errors": err, "ref_len": len(r), "hyp_len": len(h),
            "rate": round(err / len(r), 4) if r else None}


def _load_events(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="阶段 5 同音频 CER/WER")
    ap.add_argument("--providers", default="volc,aliyun,baidu,google,azure_translate,qwen_translate")
    ap.add_argument("--langs", default="zh,en")
    ap.add_argument("--corpus", default=str(ROOT / "test video" / "stage5_tts"))
    ap.add_argument("--out", default=str(ROOT / "docs" / "quality" / "results_stage5" / "asr_text"))
    ap.add_argument("--home", default="", help="ECHOBRIDGE_HOME；留空用当前配置")
    ap.add_argument("--score-only", action="store_true", help="只重算已有 events，不重跑引擎")
    args = ap.parse_args(argv)

    corpus, out = Path(args.corpus), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    summary: dict = {"corpus": str(corpus), "kind": "tts_clean_speech", "results": {}}
    env = dict(**__import__("os").environ)
    if args.home:
        env["ECHOBRIDGE_HOME"] = args.home
    env["PYTHONPATH"] = "src"

    for lang in [x.strip() for x in args.langs.split(",") if x.strip()]:
        ref = (corpus / f"{lang}.txt").read_text(encoding="utf-8").strip().replace("\n", " ")
        for provider in [p.strip() for p in args.providers.split(",") if p.strip()]:
            events = out / f"{lang}_{provider}.events.jsonl"
            log = out / f"{lang}_{provider}.log"
            cmd = [str(PY), str(CLI), provider, str(corpus / f"{lang}.wav"),
                   "--no-mt", f"--lang={lang}", f"--events-out={events}"]
            if not args.score_only:
                print(f"[{lang} {provider}] 跑 …", flush=True)
                with log.open("w", encoding="utf-8") as fh:
                    proc = subprocess.run(cmd, cwd=ROOT, env=env, stdout=fh, stderr=subprocess.STDOUT)
                if proc.returncode != 0 or not events.exists():
                    summary["results"].setdefault(provider, {})[lang] = {
                        "status": "run_failed", "exit": proc.returncode,
                        "log": log.name,
                    }
                    continue
            if not events.exists():
                summary["results"].setdefault(provider, {})[lang] = {
                    "status": "no_events", "log": log.name,
                }
                continue
            rows = _load_events(events)
            # 同一行会多次落句，而且「累计全文 / 增量片段」两种形态并存。
            # 直接拼所有 final 会把同一句算 3–6 遍（实测 volc 英文 12 句产生
            # 69 条 final），按 seg_id 取最后一条又会丢掉按标点切开的前半句。
            # `_merge_display` 只用文本判前缀/包含，两种形态都能还原。
            # 同一句会跨 seg_id 重复给（累计全文 / 增量片段 / 跨段改写），
            # 所以按**整段转写**做后缀-前缀合并，不按 seg_id 分组。
            pieces = [
                r.get("text") or ""
                for r in rows
                if r.get("kind") == "final" and not (r.get("meta") or {}).get("placeholder")
            ]
            finals = pieces
            hyp = ""
            for piece in pieces:
                hyp = _merge_display(hyp, piece)
            score = _score(ref, hyp, lang)
            score.update(status="ok", finals=len(finals), chars=len(hyp),
                         log=log.name, events=events.name)
            summary["results"].setdefault(provider, {})[lang] = score
            print(f"  {score['rate']} ({score['errors']}/{score['ref_len']} {score['unit']}) "
                  f"finals={len(finals)}", flush=True)

    path = out / "stage5_asr_text_summary.json"
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"输出 {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
