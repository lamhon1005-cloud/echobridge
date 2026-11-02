"""按「每块最多 N 行」把一段文字切成多个显示块。

**只做界面排版，不动识别和翻译。** 模型那边仍是一整段，译文也只翻一次；
这里只是把同一段文字摊成几个高度可控的块，往回找的时候不用在一屏里数句子。

为什么不在识别层按句切（试过，已回退）：云端根本不按句子给结果——
百度连续朗读 24 秒只回一条 FIN_TEXT，中间结果里连标点都没有；Google 的假设
又会被反复补句号。按句切只能靠猜，猜错就是切碎或吞字。
按行切是能算准的：字号和可用宽度都在界面手里。
"""

from __future__ import annotations

import re

#: 每块几句。**两个视图共用同一个值**。
#:
#: 字幕流（右侧，坐着回看）和字幕条（悬浮，投出去看）是同一份事件的两种排版，
#: 块边界必须停在同一批句子上。原来字幕条是「一段一块」——那是在"一行=一句"的
#: 时候定的，后来 `RowAssembler` 把行改成连续句子流（一行三句很常见），
#: 字幕条就把三句塞进一个块，主面板却是三块，两边彻底对不上。
BLOCK_SENTENCES = 1

from ..subtitle import open_tail

# CJK 字/标点各自成一个可断点；连续非空白（英文单词、数字）算一个整体；空白单独成 token。
# 这样中文按字断、英文按词断，不会把 "safety" 拆成 "safe" + "ty"。
_TOKEN = re.compile(
    r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]"
    r"|[^\s\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]+"
    r"|\s+"
)


# 不能出现在行首的标点（中文排版里"标点悬挂"的最简版）
_CLOSE = "，。、；：！？…·,.;:!?)]}》」』”’"


def wrap_lines(text: str, measure, width: int) -> list[str]:
    """按像素宽度折行。

    measure(s) 返回 s 的像素宽度（QFontMetrics.horizontalAdvance）。
    单词比一整行还宽时（长 URL、无空格长串）按字符硬切，不会让 Qt 再折一次。
    """
    if not text:
        return []
    width = max(24, int(width))
    out: list[str] = []

    # 按段处理：用户自己敲的换行不能被"尾行平衡"跨段搞乱
    for para in str(text).split("\n"):
        lines: list[str] = []
        line = ""
        for tok in _TOKEN.findall(para):
            if tok.isspace():
                if line:
                    line += tok
                continue
            if line and measure(line + tok) > width:
                # 行尾空格先留着：平衡尾行时要靠它认词边界
                lines.append(line)
                line = tok
            else:
                line += tok
            while len(line) > 1 and measure(line) > width:
                cut = _fit_chars(line, measure, width)
                lines.append(line[:cut])
                line = line[cut:]
        if line.strip() or not lines:
            lines.append(line)

        lines = _balance_last_line(lines, measure, width)
        lines = [ln.rstrip() for ln in lines]
        out.extend(_avoid_leading_punct(lines))

    return out


def _avoid_leading_punct(lines: list[str]) -> list[str]:
    """别让一行以标点开头。

    折行是按宽度硬算的，行尾正好占满时，下一个"。"就会被挤到下一行、
    独自占一行——截图里"…下个月的重点工作安排"下面孤零零一个"。"就是这么来的。
    处理办法是把上一行最后一个字一起挪下来（保持每行仍不超宽）。
    """
    for i in range(1, len(lines)):
        cur, prev = lines[i], lines[i - 1]
        if cur and cur[0] in _CLOSE and len(prev) > 1:
            lines[i - 1] = prev[:-1]
            lines[i] = prev[-1] + cur
    return lines


def _balance_last_line(lines: list[str], measure, width: int) -> list[str]:
    """最后一行别只剩两三个字。

    贪心折行的通病：前一行塞得满满的，最后一个词或标点被挤到下一行，
    屏幕上就是「…扣分合计 215.5」/「分。」这种尾巴。
    这里按**整词**从上一行往下挪（连同词间空格），尾行至少占五分之一宽。
    按字符挪会出两种事故：把 "27" 拆成 "2"/"7"、"items pending" 粘成 "itemspending"。
    """
    if len(lines) < 2:
        return lines
    target = width * 0.2
    prev, last = lines[-2], lines[-1]
    if measure(last.rstrip()) >= target:
        return lines

    toks = _TOKEN.findall(prev)
    while measure(last.rstrip()) < target:
        j = len(toks)
        while j > 0 and toks[j - 1].isspace():
            j -= 1
        if j == 0:
            break
        start = j - 1
        while start > 0 and toks[start - 1].isspace():
            start -= 1
        if len("".join(toks[:start]).strip()) < 2:
            break
        last = "".join(toks[start:]) + last
        toks = toks[:start]

    lines[-2], lines[-1] = "".join(toks), last.lstrip()
    return lines


def split_blocks(text: str, measure, width: int, max_lines: int) -> list[str]:
    """切成若干块，每块最多 max_lines 行。

    块内用 \\n 把行固定下来：Qt 的 QLabel 还会自己折行，行宽已经算到刚好放得下，
    再折就会多出一行——这正是要避免的。
    """
    lines = wrap_lines(text, measure, width)
    if not lines:
        return []
    n = max(1, int(max_lines))
    return ["\n".join(lines[i : i + n]) for i in range(0, len(lines), n)]
# 句末标点：中日文句号/问号/叹号/省略号，或英文句点（后面必须跟空白或结尾）。
# 英文缩写不能当句末——"Mr. Smith"、"U.S. policy" 被切开，每块句数就乱了。
_SENT_END = re.compile(r"[。！？!?…]+[”’」』）)]*|\.(?=\s|$)")
_ABBREV = {
    "mr", "mrs", "ms", "dr", "prof", "st", "vs", "etc", "no", "inc", "ltd",
    "co", "jr", "sr", "e.g", "i.e", "u.s", "fig", "al", "approx",
}


def _sentences(text: str) -> list[tuple[str, bool]]:
    """切句，附带「这句是否已收口（有句末标点）」。

    最后那句通常还在长，标 closed=False：它不参与「满 N 句封块」的计数，
    否则一句话说到一半就被封进块里，后半句只能另起一块。

    **假句末只防英文**。云端在 VAD 停顿处补的句号（`…that's an.` / `…don't have the.`）
    看着像句末，切下去就是"块 4 停在小写单词上、块 5 从 an 开头"。
    但这条判据**不能套到中文上**：`_OPEN_CJK` 里有"的"，于是
    `那是需要得到邀请的。` 被判成没说完、和下一句并成一句——
    译文句数少一个，`align_blocks` 按句对齐时后面整排错一格
    （第 5 块吃两句译文、第 8 块空白）。

    两层用途本来就不同：
    * 识别层（`RowAssembler`）判"要不要换行"，判错代价是并成一行，所以**宁保守**；
    * 显示层判"块边界在哪"，块是给人读的，`…的。` 就是完整句，**要忠实地切**。

    所以这里只在句末是英文句点时才查 `open_tail`；中文 `。！？…` 一律切。
    """
    out: list[tuple[str, bool]] = []
    start = 0
    for m in _SENT_END.finditer(text):
        punct = m.group(0)
        if punct.startswith("."):
            word = re.search(r"([A-Za-z.]+)$", text[: m.start()])
            if word and word.group(1).lower().strip(".") in _ABBREV:
                continue
            cand = text[start : m.end()]
            if open_tail(cand):
                continue
        else:
            cand = text[start : m.end()]
        out.append((cand, True))
        start = m.end()
    tail = text[start:]
    if tail.strip():
        out.append((tail, False))
    return out


def split_sentences(text: str) -> list[str]:
    """按句末标点切句（标点留在句尾）。只用于排版分组。"""
    return [s for s, _ in _sentences(text)]


#: 次级停顿（逗号、顿号、分号、冒号）。有这些说明是**正常语言**，
#: 只是这句话还没说完；一个都没有才是本地小模型那种「一口气吐字不带标点」。
_SOFT_PUNCT = re.compile(r"[，,、；;：:]")


def _split_sentence_blocks(
    text: str, measure, width: int, max_sentences: int, sentence_lines: int
) -> list[tuple[str, int]]:
    """每块最多 max_sentences 句，返回 (块文本, 这块里有几句)。

    **句子是原子单位，一句就是一块，多高都不拆。** 01 截图里
    "There are hundreds of outlets on this campus, … every single day."
    占三行，iTour 照样是一块；改成按行拆就会断在 "…who don't have the"
    这种小写单词上，等于把刚修好的句界又拆坏一次。

    正在说的那句话（末尾没句号）**同样不拆**——它只是还没说完，
    拆开就是屏幕上多一个以 "questions, that's an." 开头的小写块。
    只有**一个标点都没有**的长串（本地小模型常见）才按行拆，
    那种文本本来就没有句界可依，不拆会撑满整屏。
    """
    cap = max(1, int(sentence_lines))
    blocks: list[tuple[str, bool, int]] = []   # (文本, 是否已折行, 句数)
    buf: list[str] = []
    closed = 0

    def _seal() -> None:
        nonlocal buf, closed
        if buf:
            blocks.append(("".join(buf).lstrip(), False, closed))
            buf = []
            closed = 0

    for sent, is_closed in _sentences(text):
        lines = wrap_lines(sent, measure, width)
        # 未收口的长句：没有句界可依，按行拆。
        if not is_closed and len(lines) > cap and not _SOFT_PUNCT.search(sent):
            _seal()
            for i in range(0, len(lines), cap):
                blocks.append(("\n".join(lines[i : i + cap]), True, 1))
            continue
        # **已收口但长得离谱的**也要拆。正常一句话 2–4 行，`cap*4` 碰不到；
        # 但 Azure/百度会把"到最后才补一个句号"的整段（实测 510 字符、20 行）
        # 报成一句，`_sentences` 认它是完整句、这里又是"完整句不拆"，
        # 结果整屏一块、读都没法读。这种超过 4 倍行数的"句子"已经不是句子了。
        if is_closed and len(lines) > cap * 4:
            _seal()
            for i in range(0, len(lines), cap):
                blocks.append(("\n".join(lines[i : i + cap]), True, 1))
            continue
        buf.append(sent)
        if is_closed:
            closed += 1
            if closed >= max_sentences:
                _seal()

    _seal()

    out: list[tuple[str, int]] = []
    for body, prewrapped, count in blocks:
        text_out = body if prewrapped else "\n".join(wrap_lines(body, measure, width))
        if text_out.strip():
            out.append((text_out, max(1, count)))
    return out


def split_by_sentences(
    text: str, measure, width: int, max_sentences: int, sentence_lines: int
) -> list[str]:
    """每块最多 max_sentences 句；单句太长时按 sentence_lines 行再拆。"""
    if max_sentences <= 0:
        return split_blocks(text, measure, width, sentence_lines)
    return [b for b, _ in _split_sentence_blocks(text, measure, width, max_sentences, sentence_lines)]


def align_blocks(
    src: str,
    dst: str,
    measure_src,
    measure_dst,
    width: int,
    max_lines: int,
    max_sentences: int = 0,
) -> tuple[list[str], list[str]]:
    """把原文和译文对齐切块，**块数由原文决定**。

    原文是实时流，块边界必须稳定：文本只会往后长，前面的块不能跟着重排，
    否则每来一个中间结果整屏都在抖。

    `max_sentences > 0` 时按句分组（每块最多这么多句），否则退回按行切。

    译文分配：句模式下**按句对齐**——原文块里有几句，译文就给几句，
    这样译文块也停在句号上，不会出现"所以我们｜必须非常明确"这种半句断开。
    译文的句数和原文对不上（少太多或断句差异大）时退回按行数比例分配。
    """
    if max_sentences > 0:
        src_blocks = _split_sentence_blocks(src, measure_src, width, max_sentences, max_lines)
    else:
        src_blocks = [(c, 0) for c in split_blocks(src, measure_src, width, max_lines)]
    if not src_blocks:
        return [], []
    src_chunks = [c for c, _ in src_blocks]

    dst_lines = wrap_lines(dst, measure_dst, width)
    if not dst_lines:
        return src_chunks, []

    counts = [n for _, n in src_blocks]
    dst_sents = _sentences(dst)
    #: 只有**句数严格相等**才按句一一对齐。
    #: 用 `>= 0.6` 这种宽松阈值时，原文 8 句、译文 7 句照样走句对齐，
    #: 前 7 块各拿 1 句、第 8 块空；等译文少得再多一点，就从某一块开始整体后移一个字——
    #: 屏幕上就是"每块译文都是上一句的"（Qwen 实测：第 8 块之后全错一位）。
    use_sentences = max_sentences > 0 and bool(counts) and all(counts) and len(dst_sents) == sum(counts)

    out: list[str] = []
    pos = 0
    if use_sentences:
        for i, cnt in enumerate(counts):
            take = cnt if i < len(counts) - 1 else len(dst_sents) - pos
            take = max(0, min(take, len(dst_sents) - pos))
            body = "".join(t for t, _ in dst_sents[pos : pos + take])
            out.append("\n".join(wrap_lines(body, measure_dst, width)))
            pos += take
        return src_chunks, out

    # 句数不等：按**顺序**一一分配——每块取 `cnt` 句，取不到就空着，
    # 多出来的全堆给最后一块。
    #
    # 试过按位置切（字符占比 + 吸附句末），不行：中英文长度比在 0.24–0.33 之间
    # 逐句波动（"Nobody has the right… questions." 110 字符只有 26 字中文），
    # 累积起来照样从第 8 块开始漂，还会把两句挤进一块。
    # 顺序分配至少保证"前面能对的都对上"，缺的留在末尾等下一版译文。
    if dst_sents and counts and all(counts):
        for i, cnt in enumerate(counts):
            if i == len(counts) - 1:
                take = len(dst_sents) - pos
            else:
                take = min(cnt, max(0, len(dst_sents) - pos))
            body = "".join(t for t, _ in dst_sents[pos : pos + take])
            out.append("\n".join(wrap_lines(body, measure_dst, width)))
            pos += take
        return src_chunks, out

    # 连句都切不出来（纯数字、无标点）：按原文各块行数占比分译文行
    weights = [c.count("\n") + 1 for c in src_chunks]
    total = max(1, sum(weights))
    acc = 0
    for i, w in enumerate(weights):
        acc += w
        target = len(dst_lines) if i == len(weights) - 1 else int(round(len(dst_lines) * acc / total))
        take = max(0, target - pos)
        out.append("\n".join(dst_lines[pos : pos + take]))
        pos += take
    return src_chunks, out


def _fit_chars(s: str, measure, width: int) -> int:
    """s 里最多前几个字符能放进一行（至少 1）。"""
    lo, hi = 1, len(s)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if measure(s[:mid]) <= width:
            lo = mid
        else:
            hi = mid - 1
    return max(1, lo)
