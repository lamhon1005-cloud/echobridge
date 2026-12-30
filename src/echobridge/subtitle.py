"""字幕行的状态与规则 —— 纯逻辑，不碰 Qt。

行状态会被两个线程碰到（引擎线程发事件、SDK 回调改文本），所以每行带一把
**短锁**：`apply_*`/`seal` 在锁内改，`LineBook.context_entries()` 在锁内读。
锁只覆盖"改字段"或"读字段"，不跨翻译调用、不跨事件发送。

这一版把 iTour 1.4.2.1 逆向出来的四条硬规则固化下来（详见
`docs/改动记录_字幕重构_20261101.md`）：

1. **句末只认白名单**。iTour 用 `char.IsPunctuation` 判句末，结果中文的
   `、：；…` 全被当成句子结束——顿号也会切行。这里只认 `。！？!?…` 和
   不受缩写干扰的英文句点；逗号、顿号、冒号、分号一律不算。

2. **一行有单调递增的 `rev`**。原文每被改写一次就 +1。下游（界面、导出、
   历史）拿着 rev 就能丢掉乱序到达的旧消息，不需要自己再猜。

3. **译文带 `src_rev`**。它记录"这条译文翻的是第几版原文"。比该行已接受的
   译文更旧的，一律丢弃——iTour 用 `lastDateTime` 做同一件事，我们换成显式版本号，
   不依赖墙钟，也不怕同毫秒。

4. **行只能封口一次**。`sealed` 之后：草稿译文不再接受，原文仍可被云端修正，
   终稿译文只要不比已接受的旧就还能覆盖。这样"字幕被迟到的草稿改回灰字"
   和"整句翻译回来后又被半句翻译盖掉"两个毛病同时消失。

界面只消费事件，不复制这些判断；判断只在本模块里写一遍。
"""

from __future__ import annotations

import os
import re
import sys
import threading
import time
from dataclasses import dataclass, field

#: `EB_TRACE_ROWS=1` 时把行装配的每一次判定打到 stderr。
#: 只在排查"为什么又换行了"时开，正常跑不受影响。
_TRACE = bool(os.environ.get("EB_TRACE_ROWS"))


def _trace(msg: str) -> None:
    if _TRACE:
        print(f"[rows] {msg}", file=sys.stderr, flush=True)

# ---------------------------------------------------------------- 文本规则

_CJK = re.compile(r"[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]")

_PUNCT_ONLY = re.compile(r"^[\s\.,!?;:'\"，。！？；：、“”‘’\-—…·]+$")

#: 句末标点白名单。**故意不含** `,` `，` `、` `：` `；` `:` `;`
SENT_END = "。！？!?…"

#: 只有这么短的一段话不值得单独成句（"好。""Yes." 仍然算）
PUNCT_MIN_CHARS = 8

#: 英文缩写不能当句尾：否则 "Mr. Smith went home" 会被切在 "Mr." 后面
ABBREV = {
    "mr", "mrs", "ms", "dr", "prof", "st", "vs", "etc", "no", "inc", "ltd",
    "co", "jr", "sr", "fig", "al", "approx", "u.s", "e.g", "i.e",
}

#: 句末标点后面可能跟的收尾符号（引号、括号）——判断时要能穿透
_TAIL = "\"'”’」』）)]】》"


def is_meaningful(text: str) -> bool:
    """有实际内容（不是纯标点/空白）。"""
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return bool(core.is_meaningful(text or ""))
    t = (text or "").strip()
    return bool(t) and not _PUNCT_ONLY.match(t)


def stable_prefix(text: str) -> str:
    """取「已稳定」的前缀：末尾 1–2 个字符还可能被模型改写，暂时不送翻译。"""
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return core.stable_prefix(text or "")
    t = (text or "").strip()
    if len(t) <= 2:
        return ""
    if _CJK.search(t[-2:]):
        return t[:-2].strip() if len(t) > 4 else ""
    parts = t.split()
    return " ".join(parts[:-1]) if len(parts) > 2 else ""


_LIVE_SENTENCE_END = re.compile(r"[。！？?!]+[\"”’')\]]*|\.(?:[\"”’')\]]*)(?=\s|[A-Z]|$)")
_LIVE_CLAUSE_END = re.compile(r"[,;:]\s|\s+[—–]\s+")


def caption_unit_sentences(cfg=None) -> int:
    """一块几句 / 一个送译单元几句。

    **英文给 2 句，中文仍 1 句。** 英文讲者语速快、停顿不规律，云端又在停顿处
    补句号：一句一断的话，块与块之间没有上下文——上一句刚上屏就被下一句顶走，
    而识别器一改写句界，译文就得整块重发（"译文一直回退"）。两句一块之后，
    第二句是在第一句的上下文里翻的，改动只落在本组内。

    中文不给 2 句：中文句子短、句界本来就可靠，两句一块会白吃掉一行高度，
    而且 `align_blocks` 的句数对齐更难凑。
    """
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        if cfg is None:
            return 1
        src = str(getattr(getattr(cfg, "mt", None), "source_lang", "") or "")
        return int(core.caption_unit_sentences(src))
    if cfg is None:
        return 1
    return 2 if getattr(getattr(cfg, "mt", None), "source_lang", "") == "en" else 1


def group_pairs(sources: list[str], targets: list[str], n: int) -> tuple[list[str], list[str]]:
    """按 n 句一组**同时**合并原文与译文；没说完的最后一句并进当前组。

    封组只在"攒够 n 句完整句"时发生。正在说的那句挂在本组尾巴上，
    所以它收口的那一刻组不变（屏幕上不跳），下一句才另起一组——
    这条正是 `_split_sentence_blocks` 的语义，界面两个视图共用。

    `targets` 可以更短甚至为空（还没有译文）：原文照样按组排，
    译文按序号取，缺的由调用方留空。
    """
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        out_s, out_t = core.group_pairs(list(sources), list(targets), max(0, int(n)))
        return list(out_s), list(out_t)
    if n <= 1 or len(sources) <= 1:
        return list(sources), list(targets)
    out_s: list[str] = []
    out_t: list[str] = []
    buf_s = buf_t = ""
    closed = 0
    for i, src in enumerate(sources):
        dst = targets[i] if i < len(targets) else ""
        buf_s = chain_text(buf_s, src)
        buf_t = chain_text(buf_t, dst)
        if ends_with_sentence(src):
            closed += 1
        if closed >= n:
            out_s.append(buf_s)
            out_t.append(buf_t)
            buf_s = buf_t = ""
            closed = 0
    if buf_s or buf_t:
        out_s.append(buf_s)
        out_t.append(buf_t)
    # 一条译文都没有时保持空表：调用方按 `len(targets)` 判"有没有译文"，
    # 这里塞一串空串会让它们以为"有译文但都是空的"。
    return out_s, (out_t if targets else [])


def group_sentences(sentences: list[str], n: int) -> list[str]:
    """把逐句列表按 n 句并成一组（只看原文）。"""
    return group_pairs(sentences, [], n)[0]


def live_caption_units(text: str, cfg=None) -> list[str]:
    """可独立送译的中英文字幕。长句优先在从句标点处分组。

    **英文本函数按 `caption_unit_sentences()` 两句一组**：这里既是送译单元，
    也是字幕条与字幕流的显示块（`caption_index` 也按它编号），改一处两边同步。
    """
    from ._rust_core import extract_live_caption_options, get_core

    core = get_core()
    if core is not None:
        asr_provider, google_model, source_lang = extract_live_caption_options(cfg)
        qwen_bounds = None
        if asr_provider == "qwen_cloud_asr" and source_lang == "zh" and len(text) > 48:
            from .asr.zh_boundary import word_boundaries
            wb = word_boundaries(text)
            qwen_bounds = sorted(wb) if wb else None
        return list(
            core.live_caption_units(
                text or "",
                asr_provider=asr_provider,
                google_model=google_model,
                source_lang=source_lang,
                qwen_word_boundaries=qwen_bounds,
            )
        )
    units: list[str] = []
    short_zh = (cfg is not None and cfg.asr.provider == "google"
                and cfg.google.model == "short" and cfg.mt.source_lang == "zh")
    monotonic_zh = (cfg is not None and cfg.mt.source_lang == "zh"
                    and ((cfg.asr.provider == "google" and not short_zh)
                         or cfg.asr.provider in ("gemini_transcribe", "qwen_cloud_asr")))
    # Short 经常把两三个字的临时猜测也标成句号，第二块须留给上一句及其迟译。
    clause_limit = 68 if short_zh else 48

    def append_clause(clause: str) -> None:
        clause = clause.strip()
        if monotonic_zh and _CJK.search(clause):
            # Google long/chirp_3 中文长段常只给逗号、不给句号。等超过 48 字再回退到
            # 前一个逗号切块会让前一块突然变短（如 45→38 字），导致已上屏的句块译文
            # 不再是前缀而瞬间清成 `…`。改为在 >=24 字的逗号后只要出现新字就单调切分：
            # 前一块只增不减，译文前缀始终成立，字也不会跨块回跳。
            while _CJK.search(clause):
                cut = 0
                for mark in re.finditer(r"[，；,;]", clause):
                    if mark.end() >= 24:
                        if is_meaningful(clause[mark.end():]):
                            cut = mark.end()
                        break
                if not cut and len(clause) > clause_limit:
                    pauses = list(re.finditer(r"[，；,;]", clause[:48]))
                    ends = [mark.end() for mark in pauses if mark.end() >= 12]
                    if ends:
                        cut = ends[-1]
                    elif cfg is not None and cfg.asr.provider == "qwen_cloud_asr":
                        from .asr.zh_boundary import word_boundaries
                        bounds = word_boundaries(clause[:48]) or set(range(1, min(48, len(clause))))
                        cand = [b for b in sorted(bounds) if 24 <= b <= 42]
                        if cand:
                            cut = cand[-1]
                if not cut:
                    break
                units.append(clause[:cut].strip())
                clause = clause[cut:].strip()
        else:
            while len(clause) > clause_limit and _CJK.search(clause):
                pauses = list(re.finditer(r"[，；,;]", clause[:48]))
                ends = [mark.end() for mark in pauses if mark.end() >= 12]
                if not ends:
                    break
                end = ends[-1]
                units.append(clause[:end].strip())
                clause = clause[end:].strip()
        while len(clause) > 170:
            end = max((m.end() for m in _LIVE_CLAUSE_END.finditer(clause, 70, 150)),
                      default=clause.rfind(" ", 90, 151))
            if end <= 0:
                break
            units.append(clause[:end].strip())
            clause = clause[end:].strip()
        if is_meaningful(clause):
            if short_zh and units and len(units[-1]) < 12 and len(units[-1]) + len(clause) <= 40:
                units[-1] += clause
            else:
                units.append(clause)

    for clause in _live_sentences(text):
        append_clause(clause)
    groups = caption_unit_sentences(cfg)
    return group_sentences(units, groups) if groups > 1 else units


def _py_live_sentences(text: str):
    start = 0
    for mark in _LIVE_SENTENCE_END.finditer(text):
        clause = text[start:mark.end()]
        if mark[0].startswith(".") and (
            _last_word_before(text, mark.start()) in ABBREV
            or (mark.start() > 0 and text[mark.start() - 1].isupper()
                and len(_last_word_before(text, mark.start())) == 1)
            or open_tail(clause)
        ):
            continue
        yield clause
        start = mark.end()
    if text[start:].strip():
        yield text[start:]


def _live_sentences(text: str):
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return iter(core.live_sentences(text or ""))
    return _py_live_sentences(text)


def single_caption_sentence(text: str) -> bool:
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return bool(core.single_caption_sentence(text or ""))
    return bool(text.strip()) and sum(1 for _ in _live_sentences(text)) == 1


def _last_word_before(text: str, dot: int) -> str:
    """英文句点前面那个"词"（用于缩写判断）。"""
    j = dot - 1
    while j >= 0 and (text[j].isalpha() or text[j] == "."):
        j -= 1
    return text[j + 1 : dot].lower()


def _dot_is_sentence(text: str, i: int) -> bool:
    """英文句点算不算句末。

    两条都要满足：不是缩写（Mr. / U.S.），并且后面紧跟空白或结尾
    （否则 1.5、v2.0、IP 地址、"a.b" 都会被当成句子结束）。
    """
    if _last_word_before(text, i) in ABBREV:
        return False
    nxt = text[i + 1] if i + 1 < len(text) else ""
    return (not nxt) or nxt.isspace()


def punct_end_index(text: str) -> int:
    """文本里最后一个**真正的**句末标点的位置（含标点）。没有返回 0。"""
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return int(core.punct_end_index(text or ""))
    t = (text or "").rstrip()
    for i in range(len(t) - 1, -1, -1):
        ch = t[i]
        if ch == ".":
            if not _dot_is_sentence(t, i):
                continue
            return i + 1
        if ch in SENT_END:
            return i + 1
    return 0


def ends_with_sentence(text: str) -> bool:
    """这句话是不是刚收口（末尾就是句末标点，允许后面跟引号括号）。"""
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return bool(core.ends_with_sentence(text or ""))
    t = (text or "").rstrip().rstrip(_TAIL)
    if not t:
        return False
    if t[-1] == ".":
        return _dot_is_sentence(t, len(t) - 1)
    return t[-1] in SENT_END


def cut_at_sentence(text: str) -> str:
    """只交付到最后一个句末标点，剩下的留给下一段。

    本身就以标点结尾的（正常情况）原样返回，一个字都不切。
    """
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return core.cut_at_sentence(text or "")
    t = (text or "").rstrip()
    if not t or ends_with_sentence(t):
        return t
    cut = punct_end_index(t)
    return t[:cut].strip() if cut else t


#: **行末标点**：遇到就在那里切一行（iTour 的做法）。
#:
#: 逗号**不切**——那是句子内部的停顿，切了会碎成"各位同事，/今天上午我们…"。
#: 顿号、分号、冒号 iTour 也切（`char.IsPunctuation` 一视同仁），块小一点、
#: 读起来反而舒服：一句 60 字的长句（辩论里常见）会被拆成三四个短块，
#: 而不是一整屏。没有标点模型时，这是唯一能拿到的"语义边界"。
PHRASE_BREAK = "。！？!?…、；：;:"


def phrase_breaks(text: str) -> list[str]:
    """按行末标点切段（标点留在段尾）。最后没切完的尾巴也返回，放在最后。

    和 `textflow.split_sentences` 的区别：**不看句末白名单，看标点**。
    没有标点模型辅助时，句号/问号/顿号/冒号都是可用的边界；
    严格按句号切（"一句一块"）做不到——服务端整句给标点时，一句就是 60 字。

    用在落句：**一段一行、一段一译**。段一旦切出来就不再改，
    观众看到的是"确定的字定下来，接着长下一个字"。
    """
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return list(core.phrase_breaks(text or ""))
    out: list[str] = []
    start = 0
    for i, ch in enumerate(text or ""):
        if ch in PHRASE_BREAK:
            piece = text[start : i + 1].strip()
            if piece:
                out.append(piece)
            start = i + 1
    tail = (text or "")[start:].strip()
    if tail:
        out.append(tail)
    return out


#: 比较前缀时忽略的字符（标点 + 空白）。云端会在停顿处**插一个句号**，
#: 下一包再把那个句号吃掉继续往后写——逐字符比较永远对不上。
_IGNORE = set(" \t\r\n\u3000.,!?;:'\"()[]{}<>，。！？；：、…—–-·“”‘’「」『』（）【】《》")


def _skeleton(text: str) -> str:
    """去掉标点与空白后的文本（只用于比较，不用于显示）。"""
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return core.skeleton(text or "")
    return "".join(ch.lower() for ch in (text or "") if ch not in _IGNORE)


def chain_text(prefix: str, inc: str) -> str:
    """把增量接到「已交付链」后面（不看前缀是否对得上）。

    只服务全局水位 `Engine._delivered`：它的语义是"这一场到目前为止交付过的
    文字"，历史用例与基准都按它取前缀。真正的**逐段前缀**用
    `cumulative_text()`——那个才要求"确实剥掉了前缀"。
    """
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return core.chain_text(prefix or "", inc or "")
    if not prefix:
        return inc
    if not inc:
        return prefix
    if prefix[-1].isspace() or inc[0].isspace():
        return prefix + inc
    if prefix[-1].isascii() and inc[0].isascii():
        return prefix + " " + inc
    return prefix + inc


def cumulative_text(prefix: str, inc: str, text: str) -> str:
    """累积型识别器这一包交付后的"已交付全文"水位。

    `inc` 是剥出来的增量：**只有真的剥掉了前缀才往前接**。前缀对不上时
    `_diff_text` 会把整段原样返回，这时再 `prefix + inc` 就等于把上一段全文
    又粘一遍——这个假水位下一段永远对不上，于是每段都把整段话重新发一遍，
    屏幕上同一句出现三到四遍（阿里中文实测：45 秒 13 行变 18 行、多 287 字）。
    """
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return core.cumulative_text(prefix or "", inc or "", text or "")
    if not prefix or not inc or inc == text:
        return text
    if prefix[-1].isspace() or inc[0].isspace():
        return prefix + inc
    if prefix[-1].isascii() and inc[0].isascii():
        return prefix + " " + inc
    return prefix + inc


def same_phrase(a: str, b: str) -> bool:
    """两段字幕是不是同一句（忽略标点/空白/大小写）。

    只用于"这句刚刚已经交付过"的判重：云端在下一段里会把上一句再带一遍，
    按字面比会因为句号/逗号改写而漏判，屏幕上就是同一句出现两遍。
    """
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return bool(core.same_phrase(a or "", b or ""))
    return bool(a) and bool(b) and _skeleton(a) == _skeleton(b)


def _shared_prefix(head: str, text: str) -> int:
    """`text` 从第几个字符开始是 `head` 之后的新内容（忽略标点/空白/大小写）。

    对不上返回 0。返回 `len(text)` 说明 text 就是 head 本身（没有新内容）。
    """
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return int(core.shared_prefix(head or "", text or ""))
    h = _skeleton(head)
    if not h:
        return 0
    k = 0
    for i, ch in enumerate(text or ""):
        if ch in _IGNORE:
            continue
        if k >= len(h) or ch.lower() != h[k]:
            return 0
        k += 1
        if k == len(h):
            return i + 1
    return 0


def strip_head(head: str, text: str) -> str:
    """去掉「上一段已经交付过」的前缀。

    云端一个 utterance 往往比本地一段长：切段之后它给的 final 是整段全文，
    不剥掉已交付的部分，新段就会从这句话的开头重来一遍。

    比较时**忽略标点与空白**：云端会在停顿处插句号，下一包又把句号吃掉
    （`... and getting.` → `... and getting to.`）。原来按字面比前缀，
    这一下就永远匹配不上，整段原文被当成新内容重发——
    屏幕上就是"同一句话每停顿一次多一行、每行都带前面全文"。

    只在**确知重复**（前缀相同、或尾部有 ≥6 字重叠）时剥离；
    用户真的重复说同一句时不满足条件，不会被误删。
    """
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return core.strip_head(head or "", text or "")
    if not head or not text:
        return text
    if text.startswith(head):
        return text[len(head) :].lstrip("".join(_IGNORE))
    n = _shared_prefix(head, text)
    if n:
        return text[n:].lstrip("".join(_IGNORE))
    # 云端只留下了前一段的尾巴：按尾部重叠剥（不忽略标点，这里要保守）
    for n in range(min(len(head), len(text)) - 1, 5, -1):
        if text.startswith(head[-n:]):
            return text[n:].strip()
    return text


def extends(prev: str, text: str) -> bool:
    """`text` 是不是 `prev` 的续写（同一句话又长了）。

    这是判断"该不该另起一行"的唯一依据：只看文本，不看段号。
    段号是本地 VAD 切出来的，云端根本不认；它只会在同一个 utterance 里
    不停地给全文，段号每周转一次就被当成新句，才会疯狂分行。
    """
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return bool(core.extends(prev or "", text or ""))
    a, b = _skeleton(prev), _skeleton(text)
    return bool(a) and len(b) > len(a) and b.startswith(a)


#: 前缀判定里要**保留**的符号：撇号/连字符会改变词义（well / we'll），
#: 不能像显示用的 `_skeleton` 那样一并抹掉。
_KEEP_IN_PREFIX = set("'\u2019-")


def _prefix_skeleton(text: str) -> str:
    """前缀判定专用骨架：去空白与标点，但保留撇号/连字符，统一小写。

    显示用的 `_skeleton` 为了"云端补标点"把 `'` 也去掉了，于是
    `well` 和 `we'll` 会被判成同一句——那是语义变化，不是标点变化。
    """
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return core.prefix_skeleton(text or "")
    return "".join(
        ch.lower()
        for ch in (text or "")
        if ch not in _IGNORE or ch in _KEEP_IN_PREFIX
    )


def _prefix_index(translated: str, current: str) -> int:
    """`translated` 的骨架在 `current` 里结束于第几个字符（0 = 对不上）。"""
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return int(core.prefix_index(translated or "", current or ""))
    old = _prefix_skeleton(translated)
    if not old:
        return 0
    k = 0
    for i, ch in enumerate(current or ""):
        if ch in _IGNORE and ch not in _KEEP_IN_PREFIX:
            continue
        if k >= len(old) or ch.lower() != old[k]:
            return 0
        k += 1
        if k == len(old):
            return i + 1
    return 0


def is_prefix_version(translated: str, current: str) -> bool:
    """译文对应的那段原文，是不是当前正文的**前缀版本**。

    云端给的是"这句话到目前为止的全文"，而一次翻译往返要 0.5–2 秒：这期间
    原文通常已经长了一两版。旧译文翻的是当前正文的前缀，对视听者仍然成立
    （随后会被新版覆盖），必须受理。

    原来这里要求"译文对应的原文 == 当前正文"，等于要求翻译比说话快——
    实测火山英文 32 秒：38 条定稿只发出 **1 条**译文（说完全程才落一条），
    而 11-04 基线是 31 条。整条译文流就是被这条严格核对饿死的。

    **判据只有一条：忽略标点/空白/大小写后，旧文本是当前正文的前缀。**
    原来还允许"共同前缀 ≥ 八成"的模糊匹配，那等于拿相似度猜语义：只改一个
    数字、一个否定词、一个条件从句（"仅当警报解除"）时旧译会被误收，
    而屏幕上恰好是"阀门保持开启"少了下半句。宁可不收，也不能收错。

    另外要卡**词边界**：旧文本停在词中间时（"record" 对 "recorded"）不算
    前缀版本——那不是"还没说完"，是另一个词。
    """
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return bool(core.is_prefix_version(translated or "", current or ""))
    old, cur = _prefix_skeleton(translated), _prefix_skeleton(current)
    if not old or not cur or not cur.startswith(old):
        return False
    idx = _prefix_index(translated, current)
    if not idx:
        return False
    if idx < len(current):
        prev_ch, next_ch = current[idx - 1], current[idx]
        # 英文切在词中：旧文本不是完整的词，不能当"同一句的前半截"。
        # **只看 ASCII**：中文没有空格，每个汉字 `isalnum()` 都是 True，
        # 照这条判会把所有中文前缀都判死（草稿、终译、界面复验全中）。
        if (
            prev_ch.isascii()
            and next_ch.isascii()
            and prev_ch.isalnum()
            and next_ch.isalnum()
        ):
            return False
        # 数字内部的分隔符不能当"补标点"：2 → 2,000、1 → 1.5、3 → 3.14。
        # `_IGNORE` 把 `.` `,` 当格式符号跳过，不单独拦就会把旧译文挂到
        # 一个数值已经变了的句子上。
        if (
            prev_ch.isdigit()
            and next_ch in ".,:：/-"
            and idx + 1 < len(current)
            and current[idx + 1].isdigit()
        ):
            return False
        # 连字符/撇号把词接下去：well → well-known、we → we'll 都是另一个词
        if prev_ch.isalnum() and next_ch in "-'\u2019":
            return False
    return True


# ---------------------------------------------------------------- 真句末 / 假句末
#
# 云端流式识别会在 **VAD 停顿处补一个句号**——不管那句话说完没有。
# 火山给的是 `result_type=single`，一个 utterance 一条结果，段尾一律带标点：
#
#     "…It's a privilege to be the White House press."   ← 假的，后面还有 secretary
#     "…ask the president of the United States questions, that's an."  ← 假的，后面是 invitation
#     "…many of you in this room who don't have the."     ← 假的，后面是 privilege
#
# 拿这个句号当句末收口，屏幕上就是每行断在半句、下一行从 "secretary." 这种
# 小写残片开头——iTour 的漂亮效果正是因为它只在**真句末**换行。
#
# 判据一：句子不会停在冠词/介词/连词/助动词上。这是事前判据，收到即用。
#: 英文里后面一定还跟着话的词。
#:
#: **名单只放「几乎不可能收句」的词**。误判成"没说完"的代价是把两句话粘成一块
#: （"It's a privilege to be here. Thank you." 会变成一块），比漏判更难看；
#: 漏判有兜底——下一段以小写开头时会被并回来（`starts_new_sentence`）。
#: 所以 `here` / `there` / `more` / `only` 这些能自然收句的，一个都不放。
_OPEN_EN = {
    "a", "an", "the", "of", "to", "in", "on", "at", "for", "with", "by", "from",
    "into", "onto", "upon", "over", "under", "through", "between", "during",
    "about", "after", "before", "against", "per", "via", "than", "as",
    "and", "or", "but", "nor", "so", "yet", "because", "although", "though",
    "while", "when", "where", "whether", "if", "that", "which", "who", "whom",
    "whose", "what", "how", "why",
    "this", "these", "those", "my", "your", "his", "her", "its", "our", "their",
    "is", "am", "are", "was", "were", "be", "been", "being",
    "do", "does", "did", "have", "has", "had",
    "will", "would", "shall", "should", "can", "could", "may", "might", "must",
    "not", "no", "very", "just",
}

#: 中文里后面一定还跟着话的字。**故意保守**：`了` `是` `在` 都能正常收句
#: （"他走了。""就是这样。""他在。"），判成未完会把两句并成一行。
_OPEN_CJK = set("的和与及或而但因把被从对之于其这那个些着们更最")

_WORD_TAIL = re.compile(r"([A-Za-z][A-Za-z'’\-]*)$")
_CJK_TAIL = re.compile(r"([\u4e00-\u9fff])$")

#: 判断「这段是不是从句子开头起」时要跳过的前导符号
_LEAD_SKIP = set(" \t\r\n\u3000\"'“”‘’「」『』（）()[]【】《》")

#: 句子状态三态
STRONG = "strong"   # 真句末：下一段一定是新句子
SOFT = "soft"       # 有句号，但停在不能收尾的词上 —— 云端补的假句末
NONE = "none"       # 根本没有句末标点


def tail_word(text: str) -> str:
    """句末标点前面那个词（小写；中文取最后一个字）。判不了返回空串。

    先把尾部的标点和收尾引号一起剥掉再取词：`…that's an.` → `an`，
    `…"done."` → `done`。用 `\\W*$` 让正则自己吃掉尾部符号是不行的——
    `re.search` 会从最左边起匹配，`…that's an.` 会返回 `that's`。
    """
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return core.tail_word(text or "")
    t = (text or "").rstrip().rstrip(_TAIL).rstrip()
    t = t.rstrip(".。！？!?…,，、").rstrip().rstrip(_TAIL).rstrip()
    if not t:
        return ""
    m = _WORD_TAIL.search(t)
    if m:
        return m.group(1).lower()
    m = _CJK_TAIL.search(t)
    return m.group(1) if m else ""


def open_tail(text: str) -> bool:
    """这句话是不是**还没说完**（结尾那个标点不算数）。"""
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return bool(core.open_tail(text or ""))
    t = (text or "").strip()
    if not t or not ends_with_sentence(t):
        return True
    w = tail_word(t)
    if not w:
        # 结尾是数字或纯标点（"第 3." / "……"）——判不了，当未完更安全：
        # 并进上一行最多让一行变长，判错成句末就是屏幕上多一个半句。
        return True
    return w in _OPEN_EN or w in _OPEN_CJK


def sentence_state(text: str) -> str:
    """STRONG / SOFT / NONE —— 只有 STRONG 才允许换行、才允许封口。"""
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return core.sentence_state(text or "")
    t = (text or "").strip()
    if not t or not ends_with_sentence(t):
        return NONE
    return SOFT if open_tail(t) else STRONG


def starts_new_sentence(text: str) -> bool:
    """这段文本是不是从「句子开头」起的。

    英文句首永远大写。小写开头只有一个解释：上一句在句中被切开了
    （云端在停顿处补了句号、或者本地 VAD 硬切了段）。这条判据比任何
    长度/时长阈值都准——iTour 的每行首字母大写不是排版，是结果。

    中文没有大小写，一律当句首（中文句子的续接靠 `open_tail` 的尾字判）。
    """
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return bool(core.starts_new_sentence(text or ""))
    for ch in (text or ""):
        if ch in _LEAD_SKIP:
            continue
        if ch.isascii():
            return (not ch.isalpha()) or ch.isupper()
        return True
    return True


def trim_fake_end(text: str) -> str:
    """去掉尾部那个「云端在停顿处补的」标点（只在确知是假句末时调用）。"""
    from ._rust_core import get_core

    core = get_core()
    if core is not None:
        return core.trim_fake_end(text or "")
    t = (text or "").rstrip()
    if not t:
        return t
    if t[-1] in "。！？!?….":
        return t[:-1].rstrip()
    return t


# ---------------------------------------------------------------- 行状态


@dataclass(frozen=True)
class LineSnapshot:
    """行锁内一次取出的不可变行状态快照，供锁外事件分发，严禁解锁后回读 Line。"""

    seg_id: int
    source: str
    confirmed_source: str
    translation: str
    rev: int
    mt_rev: int
    seq: int
    revision_gen: int
    sealed: bool
    draft: bool
    placeholder: bool
    committed_len: int
    src_seg: int
    active_caption_revision: dict | None = None
    source_confirmed: bool = True
    origin: str = ""
    truncated: bool = False
    incomplete_reason: str = ""


@dataclass
class Line:
    """一条字幕行（一个 seg_id 的全部可见状态）。

    只做"该不该接受"的判断，不负责发事件——发事件是引擎的事。
    """

    seg_id: int
    source: str = ""
    #: 最近一次**真定稿**（非占位）受理的正文。占位改成错误预览后，
    #: `source` 已经不是已确认内容，纠正时只能拿这一份回来（A 的反例）。
    confirmed_source: str = ""
    translation: str = ""
    rev: int = 0            # 原文版本，每次改写 +1
    mt_rev: int = -1        # 已接受译文对应的原文版本
    sealed: bool = False    # 已封口（云端不会再续写了）
    draft: bool = False     # 当前译文是不是草稿
    committed_len: int = 0  # 顺句两区渲染已锁亮字长度（同文由灰转亮放行依据）
    placeholder: bool = False  # 原文是"先用 partial 顶上"的占位
    #: 最近一次**改写正文**的音频段号。真定稿与已确认正文同文时，靠它区分
    #: "同一段的重复下发"（不重发）与"下一段说了同样的话"（要纠正本段预览）。
    src_seg: int = -1
    #: 事件序号：同一行每发一次变更 +1，界面据此丢弃乱序
    seq: int = 0
    history: list[tuple[int, str]] = field(default_factory=list)
    #: R7: 同行事实修订历史（保存旧原文/新原文/旧译文/修订元信息，便于双窗提示与审计追溯）
    revision_history: list[dict] = field(default_factory=list)
    #: R8: 行级修订代次与当前活跃修订授权快照（双窗消费前不可变）
    revision_gen: int = 0
    active_caption_revision: dict | None = None
    #: 权威确认状态：soft_cut / open_unconfirmed / stop_placeholder 为 False（可即时预译，但不封口、不进确认稿与 MT 历史）
    source_confirmed: bool = True
    origin: str = ""
    truncated: bool = False
    incomplete_reason: str = ""
    #: 行级短锁：只保护"改字段/读字段"，不跨翻译调用、不跨事件发送。
    #: 引擎线程与 SDK 回调都可能改同一行，没有它就做不到一致的上下文快照。
    _lock: threading.RLock = field(
        default_factory=threading.RLock, repr=False, compare=False
    )

    def _snapshot_locked(self) -> LineSnapshot:
        """调用方须已持有 `self._lock`。"""
        return LineSnapshot(
            seg_id=int(self.seg_id),
            source=self.source,
            confirmed_source=self.confirmed_source,
            translation=self.translation,
            rev=int(self.rev),
            mt_rev=int(self.mt_rev),
            seq=int(self.seq),
            revision_gen=int(self.revision_gen),
            sealed=bool(self.sealed),
            draft=bool(self.draft),
            placeholder=bool(self.placeholder),
            committed_len=int(self.committed_len),
            src_seg=int(self.src_seg),
            active_caption_revision=(
                dict(self.active_caption_revision)
                if self.active_caption_revision is not None
                else None
            ),
            source_confirmed=bool(self.source_confirmed),
            origin=self.origin,
            truncated=bool(self.truncated),
            incomplete_reason=self.incomplete_reason,
        )

    def snapshot(self) -> LineSnapshot:
        with self._lock:
            return self._snapshot_locked()

    # -- 原文 ---------------------------------------------------------
    def apply_source(self, text: str, *, placeholder: bool = False) -> int | None:
        """受理一版新的原文。

        返回**这一步分配到的 `rev`**；文本没变（或无文本）返回 `None`。
        调用方必须拿这个返回值去标注译文任务——提交后再去读 `line.rev`，
        中间只要插进一条更新的定稿，旧正文就会被贴上新的版本号，之后
        一路通过"版本不旧"的检查把新译文盖掉（A 的并发反例）。

        同文只有一个例外要受理：**占位转真定稿**。占位本身不入队翻译，
        真定稿若被同文去重挡掉，这一行就再也不会有译文（A 的并发反例）。
        这时不改文本、不 bump 版本号，但要把 `rev` 返回给调用方去触发一次终译。
        """
        return self.apply_source_ex(text, placeholder=placeholder)[0]

    def apply_source_ex(
        self, text: str, *, placeholder: bool = False, origin: int | None = None
    ) -> tuple[int | None, str]:
        """同 `apply_source`，但把"为什么没升版"一起返回。

        原因码：
        * `ok`   —— 文本变了，`rev` 已 +1；
        * `empty`——没有有效文本；
        * `same` —— 与当前正文同文，什么都没改；
        * `confirmed` —— 占位转真定稿（同文，`rev` 不变）。

        `origin` 是这次提交的音频段号，记在 `src_seg` 上：调用方据此区分
        "同一段的重复定稿"（不发事件）与"下一段说了同样的话"（要纠正该段
        的预览，A 的反例）。引擎要区分 `empty` 与 `same`：前者不能发事件，
        后者是**真定稿**——它与上一段已确认的正文同文时，行级去重会返回
        改不动，但音频段仍要登记确认，界面也要收到一条纠正事件。
        """
        return self.apply_source_snapshot(text, placeholder=placeholder, origin=origin)[:2]

    def apply_source_snapshot(
        self,
        text: str,
        *,
        placeholder: bool = False,
        origin: int | None = None,
        note_same_segment: bool = False,
        source_confirmed: bool = True,
        delivery_origin: str = "",
        truncated: bool = False,
        incomplete_reason: str = "",
    ) -> tuple[int | None, str, LineSnapshot]:
        """在行锁内原子受理原文并返回不可变快照（含 `prev_src_seg` 判断所需的同段信息）。"""
        t = (text or "").strip()
        eff_confirmed = bool(source_confirmed) and not bool(placeholder)
        with self._lock:
            if not t:
                return None, "empty", self._snapshot_locked()
            if t == self.source:
                if (self.placeholder and not placeholder) or (not self.source_confirmed and eff_confirmed):
                    # 原文状态确认：占位或未确认软切 -> 权威真定稿
                    self.placeholder = bool(placeholder)
                    if eff_confirmed:
                        self.source_confirmed = True
                        self.confirmed_source = self.source
                        self.truncated = bool(truncated)
                        self.incomplete_reason = str(incomplete_reason or "")
                    if delivery_origin:
                        self.origin = str(delivery_origin)
                    if origin is not None:
                        self.src_seg = origin
                    self.seq += 1
                    return self.rev, "confirmed", self._snapshot_locked()
                snap = self._snapshot_locked()
                if note_same_segment and origin is not None and not placeholder and self.src_seg != origin:
                    self.src_seg = origin
                return None, "same", snap
            # 这里**不按"行已确认"拦占位**：一行可能由多个音频段拼成，
            # 下一段的正常占位必须能进来。迟到占位按**音频段**判，由
            # `_publish_final_one` 在改拼行状态之前拦（见引擎）。
            self.source = t
            self.placeholder = placeholder
            self.source_confirmed = eff_confirmed
            if delivery_origin:
                self.origin = str(delivery_origin)
            self.truncated = bool(truncated)
            self.incomplete_reason = str(incomplete_reason or "")
            if eff_confirmed:
                # 只有权威真定稿才能当"已确认正文"；占位与软切/未结束尾巴不可冒充定稿
                self.confirmed_source = t
            if origin is not None:
                self.src_seg = origin
            self.rev += 1
            self.seq += 1
            # 原文又长了 = 之前那次封口作废。同一句在云端可能跨好几段，
            # 早先按"最后一片之后静默 1.5 秒"封的口，后面还会被续写。
            if self.sealed:
                self.sealed = False
            # 只留最近 4 版，够定位"这句为什么变了"，也不会无限长
            self.history.append((self.rev, t))
            if len(self.history) > 4:
                del self.history[0]
            return self.rev, "ok", self._snapshot_locked()

    def note_segment(self, seg_id: int) -> None:
        """记下「这个音频段已经与正文对过账」。

        真定稿与已确认正文同文时正文不会升版，`src_seg` 也不会变；
        不记的话，同一段的重复定稿会再发一次纠正事件（界面反复重排）。
        """
        with self._lock:
            self.src_seg = seg_id

    def apply_revision_source(
        self,
        text: str,
        *,
        run: int,
        parent_delivery_id: int | None,
        reason: str,
        keep_target_len: int = 0,
        origin: int | None = None,
        rev_rec: dict | None = None,
    ) -> tuple[int, int, int, dict] | None:
        """在行锁内原子完成实质修订：解封、清锁、递增 rev 与 revision_gen 并返回不可变 caption_revision 快照。"""
        t = (text or "").strip()
        if not t:
            return None
        with self._lock:
            from_rev = int(self.rev)
            self.source = t
            self.confirmed_source = t
            self.placeholder = False
            self.source_confirmed = True
            self.origin = "server_final"
            self.truncated = False
            self.incomplete_reason = ""
            if origin is not None:
                self.src_seg = origin
            self.sealed = False
            keep_len = max(0, int(keep_target_len))
            self.committed_len = keep_len
            self.rev += 1
            self.revision_gen += 1
            self.seq += 1
            to_rev = int(self.rev)
            gen = int(self.revision_gen)
            cap_rev = {
                "id": f"r{int(run)}-row{int(self.seg_id)}-v{from_rev}->{to_rev}-g{gen}",
                "run": int(run),
                "row_id": int(self.seg_id),
                "from_rev": from_rev,
                "to_rev": to_rev,
                "parent_delivery_id": parent_delivery_id,
                "generation": gen,
                "reason": str(reason),
                "keep_target_len": keep_len,
            }
            self.active_caption_revision = dict(cap_rev)
            self.history.append((to_rev, t))
            if len(self.history) > 4:
                del self.history[0]
            if rev_rec is not None:
                rec_copy = dict(rev_rec)
                rec_copy.setdefault("from_rev", from_rev)
                rec_copy.setdefault("to_rev", to_rev)
                rec_copy.setdefault("generation", gen)
                rec_copy.setdefault("reason", str(reason))
                rec_copy.setdefault("caption_revision", dict(cap_rev))
                self.revision_history.append(rec_copy)
            return to_rev, self.seq, gen, dict(cap_rev)

    # -- 译文 ---------------------------------------------------------
    def try_accept_translation_snapshot(
        self,
        text: str,
        src_rev: int | None = None,
        *,
        draft: bool,
        source_text: str | None = None,
        accept_prefix: bool = False,
        preview_request: str | None = None,
        require_exact_source: bool = False,
        spoken_committed_len: int | None = None,
        numeric_update: tuple | None = None,
        check_locked_prefix: bool = False,
        allow_revision_override: bool = False,
        caption_revision: dict | None = None,
        generation: int | None = None,
        replace_draft: bool = False,
    ) -> tuple[bool, str, int, int, int, dict | None, int, LineSnapshot, bool]:
        """在行锁内原子受理译文并返回不可变快照及 `draft_replaced` 标志。

        返回 `(ok, reason, cover_rev, seq, attach_rev, matched_caption_revision, revision_gen, snapshot, draft_replaced)`。
        """
        t = (text or "").strip()
        with self._lock:
            # `src_rev=None` = 调用方没给（识别器自带译文）：用**此刻**的原文版本
            rev = self.rev if src_rev is None else int(src_rev)
            # 受理时行的当前版本：前缀版本（rev 旧）靠它挂到最新正文上
            attach = self.rev
            row_gen = int(self.revision_gen)
            if not t:
                return False, "empty", rev, self.seq, attach, None, row_gen, self._snapshot_locked(), False
            if require_exact_source and self.source.strip() != (source_text or "").strip():
                return False, "stale_source", rev, self.seq, attach, None, row_gen, self._snapshot_locked(), False
            # 核对显式或隐式修订授权（全在行锁内原子判定；绝不检查 reason 拼写）
            matched_cap_rev: dict | None = None
            active_cap = self.active_caption_revision
            if caption_revision is not None:
                if not isinstance(caption_revision, dict):
                    return False, "invalid_caption_revision", rev, self.seq, attach, None, row_gen, self._snapshot_locked(), False
                cap_row = caption_revision.get("row_id")
                cap_to = caption_revision.get("to_rev")
                cap_gen = caption_revision.get("generation")
                if cap_row is not None and int(cap_row) != int(self.seg_id):
                    return False, "stale_revision", rev, self.seq, attach, None, row_gen, self._snapshot_locked(), False
                if cap_to is not None and (int(cap_to) != rev or int(cap_to) != self.rev):
                    return False, "stale_revision", rev, self.seq, attach, None, row_gen, self._snapshot_locked(), False
                if active_cap is not None:
                    if (
                        caption_revision.get("id") != active_cap.get("id")
                        or int(cap_gen or 0) != int(active_cap.get("generation", 0))
                        or int(cap_to if cap_to is not None else -1) != int(active_cap.get("to_rev", -2))
                    ):
                        return False, "stale_revision", rev, self.seq, attach, None, row_gen, self._snapshot_locked(), False
                    matched_cap_rev = dict(active_cap)
                else:
                    matched_cap_rev = dict(caption_revision)
            elif allow_revision_override and active_cap is not None:
                if int(active_cap.get("to_rev", -1)) == rev == self.rev:
                    if generation is None or int(generation) >= int(active_cap.get("generation", 0)):
                        matched_cap_rev = dict(active_cap)
            revision_authorized = bool(allow_revision_override or matched_cap_rev is not None)
            # 普通草稿清除/整段替换：只允许在当前行尚无已确认终译时清除旧草稿锁，绝不覆盖已确认内容。
            has_confirmed_final = bool(self.translation and not self.draft)
            draft_replaced = bool(replace_draft and not has_confirmed_final)
            # 草稿与终译都核对原文版本，原文续写时仍可受理有效前缀。
            if source_text is not None and self.rev > rev and preview_request != "caption":
                if draft and preview_request != "final":
                    fresh = is_prefix_version(source_text, self.source)
                else:
                    fresh = (
                        accept_prefix
                        and is_prefix_version(source_text, self.source)
                    ) or (self.source.strip() == (source_text or "").strip())
                if not fresh:
                    return False, "stale_source", rev, self.seq, attach, None, row_gen, self._snapshot_locked(), False
            if draft and self.sealed and preview_request not in ("final", "caption"):
                return False, "sealed_draft", rev, self.seq, attach, None, row_gen, self._snapshot_locked(), False
            if (
                draft
                and preview_request != "caption"
                and self.translation
                and not self.draft
                and (rev if preview_request else self.rev) <= self.mt_rev
            ):
                return False, "after_final_draft", rev, self.seq, attach, None, row_gen, self._snapshot_locked(), False
            if rev < self.mt_rev and preview_request != "caption":
                return False, "older_rev", rev, self.seq, attach, None, row_gen, self._snapshot_locked(), False
            if (
                check_locked_prefix
                and self.committed_len > 0
                and self.translation
                and not revision_authorized
                and not draft_replaced
            ):
                locked = self.translation[: self.committed_len]
                if locked and not t.startswith(locked):
                    return False, "locked_prefix_mismatch", rev, self.seq, attach, None, row_gen, self._snapshot_locked(), False
            clen: int | None = None
            if spoken_committed_len is not None:
                try:
                    clen = max(0, min(len(t), int(spoken_committed_len)))
                except (TypeError, ValueError):
                    clen = 0
            committed_advanced = clen is not None and clen > self.committed_len
            if (
                t == self.translation
                and draft == self.draft
                and rev <= self.mt_rev
                and not committed_advanced
                and not revision_authorized
                and not draft_replaced
            ):
                return False, "same_text", rev, self.seq, attach, None, row_gen, self._snapshot_locked(), False
            # 流式切片只用于预览，完整响应才写入可导出的已受理译文。
            if preview_request is None:
                prev_t = self.translation
                self.translation = t
                self.draft = draft
                self.mt_rev = max(self.mt_rev, rev)
                if clen is not None:
                    self.committed_len = clen
                elif not draft:
                    self.committed_len = len(t)
                elif draft_replaced or t != prev_t:
                    self.committed_len = 0
            self.seq += 1
            snap = self._snapshot_locked()
            return (
                True,
                "ok",
                rev,
                self.seq,
                attach,
                dict(matched_cap_rev) if matched_cap_rev is not None else None,
                row_gen,
                snap,
                draft_replaced,
            )

    def try_accept_translation_ex(
        self,
        text: str,
        src_rev: int | None = None,
        *,
        draft: bool,
        source_text: str | None = None,
        accept_prefix: bool = False,
        preview_request: str | None = None,
        require_exact_source: bool = False,
        spoken_committed_len: int | None = None,
        numeric_update: tuple | None = None,
        check_locked_prefix: bool = False,
        allow_revision_override: bool = False,
        caption_revision: dict | None = None,
        generation: int | None = None,
        replace_draft: bool = False,
    ) -> tuple[bool, str, int, int, int, dict | None, int]:
        """受理一条译文并在同一把行锁内返回版本/修订授权不可变快照。

        返回 `(ok, reason, cover_rev, seq, attach_rev, matched_caption_revision, revision_gen)`。
        """
        ok, reason, rev, seq, attach, matched_cap_rev, row_gen, _snap, _rep = self.try_accept_translation_snapshot(
            text,
            src_rev,
            draft=draft,
            source_text=source_text,
            accept_prefix=accept_prefix,
            preview_request=preview_request,
            require_exact_source=require_exact_source,
            spoken_committed_len=spoken_committed_len,
            numeric_update=numeric_update,
            check_locked_prefix=check_locked_prefix,
            allow_revision_override=allow_revision_override,
            caption_revision=caption_revision,
            generation=generation,
            replace_draft=replace_draft,
        )
        return ok, reason, rev, seq, attach, matched_cap_rev, row_gen

    def try_accept_translation(
        self,
        text: str,
        src_rev: int | None = None,
        *,
        draft: bool,
        source_text: str | None = None,
        accept_prefix: bool = False,
        preview_request: str | None = None,
        require_exact_source: bool = False,
        spoken_committed_len: int | None = None,
        numeric_update: tuple | None = None,
        check_locked_prefix: bool = False,
        allow_revision_override: bool = False,
        caption_revision: dict | None = None,
        generation: int | None = None,
    ) -> tuple[bool, str, int, int, int]:
        """受理一条译文，**把版本核对与写入放在同一把行锁里**（向后兼容 5 元组返回）。"""
        ok, reason, rev, seq, attach, _cap_rev, _row_gen = self.try_accept_translation_ex(
            text,
            src_rev,
            draft=draft,
            source_text=source_text,
            accept_prefix=accept_prefix,
            preview_request=preview_request,
            require_exact_source=require_exact_source,
            spoken_committed_len=spoken_committed_len,
            numeric_update=numeric_update,
            check_locked_prefix=check_locked_prefix,
            allow_revision_override=allow_revision_override,
            caption_revision=caption_revision,
            generation=generation,
        )
        return ok, reason, rev, seq, attach

    def apply_translation(self, text: str, src_rev: int, *, draft: bool) -> bool:
        """受理一条译文（布尔版，给不关心原因码的调用方）。

        拒绝的三种情况，每一种都对应一个真实事故：
        * 已封口后到的草稿 —— 整句译文都定了，半句翻译再回来只会把黑字改回灰字；
        * 已有终稿，来的还是草稿 —— 同上，发生在封口之前；
        * `src_rev` 比已接受的译文更旧 —— 慢接口下两条译文乱序回来，
          旧的那条会把新的盖掉（iTour 用 lastDateTime 挡，这里用版本号）。
        """
        ok, _reason, _rev, _seq, _attach = self.try_accept_translation(
            text, src_rev, draft=draft
        )
        return ok

    # -- 封口 ---------------------------------------------------------
    def seal(self) -> bool:
        """封口。只能成功一次——重复封口不产生事件。"""
        return self.seal_snapshot()[0]

    def seal_snapshot(self) -> tuple[bool, LineSnapshot]:
        """在行锁内封口并返回不可变快照。"""
        with self._lock:
            if self.sealed:
                return False, self._snapshot_locked()
            self.sealed = True
            self.seq += 1
            return True, self._snapshot_locked()

    # -- 查询 ---------------------------------------------------------
    @property
    def terminal(self) -> bool:
        """对观众来说这一行还会不会再变。"""
        return self.sealed and bool(self.translation) and not self.draft


class LineBook:
    """按 seg_id 管理若干行，顺手做容量回收。

    引擎里所有 dict 型缓存（_pub_src/_pub_dst）合并到这里，避免三份状态
    各自过期、互相对不上。
    """

    def __init__(self, capacity: int = 240) -> None:
        self._lines: dict[int, Line] = {}
        self.capacity = max(32, int(capacity))
        #: 保护字典本身（创建行、遍历快照、回收），不参与行内字段的读写
        self._lock = threading.RLock()

    def get(self, seg_id: int) -> Line:
        with self._lock:
            line = self._lines.get(seg_id)
            if line is None:
                line = Line(seg_id)
                self._lines[seg_id] = line
            return line

    def find(self, seg_id: int) -> Line | None:
        return self._lines.get(seg_id)

    def remove(self, seg_id: int) -> Line | None:
        """移除已撤回行，确保被撤回的内容永不进入上下文历史。"""
        with self._lock:
            return self._lines.pop(seg_id, None)

    def snapshot_lines(self) -> list[dict]:
        """在锁内导出全部行的不可变状态快照，供停机结案逐行核对。"""
        with self._lock:
            items = list(self._lines.items())
        out: list[dict] = []
        for row_id, line in items:
            with line._lock:
                out.append(
                    {
                        "row_id": int(row_id),
                        "source": line.source,
                        "confirmed_source": line.confirmed_source,
                        "translation": line.translation,
                        "rev": int(line.rev),
                        "mt_rev": int(line.mt_rev),
                        "sealed": bool(line.sealed),
                        "draft": bool(line.draft),
                        "placeholder": bool(line.placeholder),
                        "source_confirmed": bool(line.source_confirmed),
                        "origin": line.origin,
                        "truncated": bool(line.truncated),
                        "revision_gen": int(line.revision_gen),
                        "active_caption_revision": (
                            dict(line.active_caption_revision)
                            if line.active_caption_revision is not None
                            else None
                        ),
                    }
                )
        return out

    def context_entries(self) -> list[tuple[int, str, str, int, int, bool]]:
        """给 MT 上下文用的只读快照：(行号, 原文, 译文, mt_rev, rev, 是否草稿)。

        只导出状态，不做判断——候选条件、去重与截断都在 `mt/context.py`。
        **一致性**：先在行锁内把整组字段读完。原文/译文/版本号必须来自同一版，
        否则会出现"新原文配旧译文、两个版本号却相同"的假一致（云端回调
        与引擎线程本来就会同时改同一行）。锁只覆盖读字段，不跨调用。
        字典本身在 `_lock` 内取快照，避免回收线程删行时遍历报错。
        """
        out: list[tuple[int, str, str, int, int, bool]] = []
        with self._lock:
            items = list(self._lines.items())
        for row_id, line in items:
            with line._lock:
                out.append(
                    (
                        row_id,
                        line.source,
                        line.translation,
                        line.mt_rev,
                        line.rev,
                        bool(line.draft or not line.source_confirmed),
                    )
                )
        return out

    def prune(self, alive_ids: set[int]) -> list[int]:
        """回收：不在 alive 里、且已封口的行优先丢；否则按 id 从小到大丢。"""
        with self._lock:
            if len(self._lines) <= self.capacity:
                return []
            dropped: list[int] = []
            sealed = [k for k, v in self._lines.items() if v.sealed and k not in alive_ids]
            for k in sorted(sealed):
                if len(self._lines) <= self.capacity // 2:
                    break
                self._lines.pop(k, None)
                dropped.append(k)
            if len(self._lines) > self.capacity // 2:
                for k in sorted(self._lines):
                    if len(self._lines) <= self.capacity // 2:
                        break
                    if k in alive_ids:
                        continue
                    self._lines.pop(k, None)
                    dropped.append(k)
            return dropped

    def __len__(self) -> int:
        with self._lock:
            return len(self._lines)


# ---------------------------------------------------------------- 行装配


def _join(prefix: str, text: str, *, soft_end: bool = False) -> str:
    """把一段新文本接到行前缀后面。

    云端在"本地切段、云端没切"时会把整段又给一遍，所以先按前缀/尾巴重叠剥一次；
    两段都是拉丁字母时补一个空格（`strip_head` 只动文本，不负责排版）。

    `soft_end=True` 表示已经确认这是**同一句话的后半截**：上一行末尾那个句号
    是云端在停顿处补的，拼之前要把它去掉，否则屏幕上出现
    "…White House press. secretary." 这种句中被句号劈开的写法。
    """
    if not prefix:
        return text
    if not text:
        return prefix
    t = strip_head(prefix, text)
    if not t:
        return prefix
    p = trim_fake_end(prefix) if soft_end else prefix
    if p and p[-1].isascii() and t[0].isascii():
        if p[-1].isspace() or t[0].isspace():
            return p + t
        return p + " " + t
    return p + t


@dataclass
class Row:
    """一行字幕 = 一段连续的句子流，可以由多个 VAD 段拼成。"""

    id: int
    seg_id: int = 0
    #: 这一行所属的**识别连接**（引擎的 `_link_no`）。降级换连接后，新连接的
    #: 首段就算说了一模一样的话，也是一次独立发言，必须另起一行——并回旧行
    #: 会把两次说话合成一次，且沿用旧行的版本与终译（A 的反例）。
    link: int = 0
    base: str = ""        # 建行时云端全文的前缀（累积型引擎要据此剥掉已显示部分）
    full: str = ""        # 这一行当前完整的显示文本
    closed: bool = False  # 已经收口（暂时不再变长）
    hard: bool = False    # 收口原因是长度/时长：后续续写只能另起一行
    t0: float = 0.0
    rev: int = 0
    #: 当前活跃段是从这一行的第几个字符接上来的。0 表示整行都是这一段。
    #:
    #: 这一行可能由 3 个 VAD 段拼成："Let me … press." + "secretary. Nobody …"。
    #: 第二段还在说的时候，识别器对**这一段**会给很多版结果（partial 再到 final）。
    #: 没有这个游标，同段分支就会拿"本段的全文"整行覆盖，
    #: 前面两段的文字当场消失——屏幕上表现为块数忽多忽少、旧块残留、同一句重复。
    tail_from: int = 0
    #: 换行时的上一行，以及**换行前**的切分前缀 `_cut`（可能比上一行的可见正文
    #: 更长）。撤掉这一行时要按它回退：`_row` 回到 `prev`，`_cut` 恢复成
    #: `prev_cut`，下一段的累积全文才会从正确的位置剥前缀（A 的反例）。
    prev: "Row | None" = None
    prev_cut: str = ""
    #: 向这一行贡献过内容的**音频段**。`_seg_row` 会在段换行时改指向，
    #: 不能拿它判"这一行只由本段产生"；整行撤销必须看这份历史归属。
    owners: set[int] = field(default_factory=set)
    #: 这一行里**每个音频段贡献的文本**，按首次加入顺序。历史段回来纠正时
    #: 只替换它自己那一段，再按原顺序拼回整行——追加到行尾会把条件从句顶到
    #: 后半句、整行变成两句叠加（A 的反例）。
    parts: list[tuple[int, str]] = field(default_factory=list)
    #: 最近一次**真定稿**确认下来的状态（正文 + 分段边界 + 游标）。
    #: partial 会把错误预览写进 `full`/`parts`；空增量纠正时按这份快照
    #: 一起恢复，否则后来按段重组又会把撤回的内容带回来（A 的反例）。
    confirmed_full: str = ""
    confirmed_parts: list[tuple[int, str]] = field(default_factory=list)
    confirmed_tail_from: int = 0


class RowAssembler:
    """把「VAD 段」拼成「句」，行为对齐 iTour 的 650/651/652。

    关键：**行的归属只看文本，不看段号、也不看长度**。

    段号是本地 VAD 切的，云端完全不认它——同一个 utterance 里，云端每一包
    都给"这句话到目前为止的全文"，而本地可能已经切了七八段。原来拿段号
    判行，每切一段就多一行，每行还都带着前面全文（前缀剥离又因为云端
    回写的句号对不上而失效），屏幕上就是同一句话反复出现。

    现在按 iTour 的语义重新定：

    * 新文本是当前行的**续写** → 还是这一行，原地变长（哪怕上一版已收口）；
    * 新文本**不是从句首起的**（英文小写开头） → 上一句在句中被切开了，
      并回这一行，并把那个假句号吃掉；
    * 不是续写、且上一行没收口 → 接在后面（iTour 的 651 追加）；
    * 不是续写、且上一行已收口 → 这一行真的说完了，另起一行（650）。

    **收口只认真句末**。云端在 VAD 停顿处补的句号（"…press." / "…have the."
    / "…that's an."）不算，见 `sentence_state`。长度和时长只是防内存的兜底，
    阈值大到正常一句话绝不会碰到——按 120 字硬切，等于每 7 秒把句子劈成两半，
    屏幕上就是"每行都断在半句、下一行从小写单词开始"。
    """

    def __init__(
        self,
        max_chars: int = 800,
        max_s: float = 120.0,
        clock=time.monotonic,
        cased: bool = True,
        cjk: bool = False,
        link: int = 0,
    ) -> None:
        # 一行 = 一段连续的句子流（界面再按句切块）。真句末才换行，
        # 所以这两个值只是**内存兜底**，正常讲话碰不到：
        # 一段通常 1–4 句、400 字符以内；800 字符已经是 8 句连读。
        self.max_chars = max(80, int(max_chars))
        self.max_s = max(10.0, float(max_s))
        #: 云端文本是否句首大写。百度这种全小写引擎把它关掉——
        #: "小写开头 = 句子被切断"这条判据对全小写文本永远成立，
        #: 开了会把每一段都并回一行（八百字一行）。关掉之后分行只看收口。
        self.cased = bool(cased)
        #: 源语言是中文/日文/韩文。这类语言没有大小写，也**不吃** `open_tail`
        #: 的尾字判据（见 `_cjk_ended`），句界只看 `。！？…`。
        self.cjk = bool(cjk)
        self._clock = clock
        self._row: Row | None = None
        self._seg_row: dict[int, int] = {}
        #: 旧连接迟到定稿、且**没有历史行**时单独交付的行。它不进 `_row`
        #: 回退链：新连接的活跃行与切分前缀不能被旧连接的回调动到。
        self._detached_rows: dict[int, Row] = {}
        #: 当前识别连接。新连接的第一段不并回旧连接的行（见 `set_link`）。
        self._link = int(link)
        #: 硬收口时云端给过的全文。累积型识别器下一包还是这句的全文，
        #: 新行必须从这之后开始，否则换行会把整段重抄一遍。
        self._cut: str = ""

    def set_link(self, link: int) -> None:
        """识别连接切换（降级安装）：建立拼行边界。

        只改边界不够——`_cut` 是**旧连接**的已交付全文，新音频里合法复说的
        同一句会被它当残留剥掉。连接一切换就清掉，新连接从自己的首段开始。
        """
        link = int(link)
        if link == self._link:
            return
        self._link = link
        self._cut = ""

    # -- 内部 ---------------------------------------------------------
    def _view(self, row: Row, text: str) -> str:
        """云端全文 → 这一行该显示的部分（剥掉建行前已经显示过的前缀）。"""
        return (strip_head(row.base, text) or text) if row.base else text

    def _bind(self, row: Row, seg_id: int) -> None:
        """记下这一段贡献了这一行：当前映射 + **历史归属**。

        当前映射会在段换行时改指向；`owners` 只增不减，撤行时用它判
        "这一行是否只由本段产生"。
        """
        row.owners.add(seg_id)
        self._seg_row[seg_id] = row.id

    def _note_part(self, row: Row, seg_id: int, text: str) -> None:
        """记下/替换这一段在这一行里的文本片段（按首次加入顺序）。"""
        for i, (sid, _old) in enumerate(row.parts):
            if sid == seg_id:
                row.parts[i] = (seg_id, text)
                return
        row.parts.append((seg_id, text))

    def _part_start(self, row: Row, seg_id: int) -> int | None:
        """这一段在整行里的起点；这一行没有它的片段时返回 `None`。"""
        out = ""
        for sid, part in row.parts:
            if sid == seg_id:
                return len(out)
            out = _join(out, part) if out else part
        return None

    def _rebuild_parts(self, row: Row) -> None:
        """按分段顺序拼回整行，并重算「本段从第几个字符接上来」。"""
        out = ""
        for _sid, part in row.parts:
            if not part:
                continue
            out = _join(out, part) if out else part
        row.full = out
        if row.parts and row.parts[-1][0] == row.seg_id:
            row.tail_from = max(0, len(out) - len(row.parts[-1][1]))
        else:
            row.tail_from = 0

    def _ensure(
        self, seg_id: int, text: str, final: bool = False, *, link: int | None = None
    ) -> Row:
        now = self._clock()
        link_id = self._link if link is None else int(link)
        row = self._row
        if row is None:
            row = self._row = Row(
                id=seg_id, seg_id=seg_id, full=text, t0=now, link=link_id,
                parts=[(seg_id, text)],
            )
            self._bind(row, seg_id)
            return row

        # **识别连接边界**：降级换连接后，新连接的首段就算说了一模一样的话，
        # 也是一次独立发言。并回旧行会沿用旧行的 `rev`/终译，界面上两次说话
        # 合成一次，新连接也不会为这句提交翻译（A 的反例）。
        if row.link != link_id:
            if link_id < row.link:
                # 旧连接的迟到定稿：按**原音频段**归属更新它自己的历史行，
                # 绝不把 `_row` 切回旧连接——新连接可能正在这一行上续写，
                # 切回去会让它的定稿另起一行、只剩条件从句（A 的反例）。
                target = self._historical_row(seg_id, link_id)
                if target is not None:
                    return self._update_historical(target, seg_id, text, final)
                if final:
                    # 没有历史行：单独交付，不进回退链、不动活跃行与切分前缀。
                    return self._detach(seg_id, text, link_id)
                return row
            return self._start_new(seg_id, text, now, link=link_id)

        view = self._view(row, text)

        if seg_id == row.seg_id:
            # 同一段的多次结果。定稿是权威版本，哪怕比占位短也要收
            # （云端会把识别错的半句改短，不能拿"更长"当"更新"）；
            # 中途结果则只接受变长的，识别器缩回半截时不跟着抖。
            #
            # 但**硬收口之后不能再整行替换**：火山在同一段里继续给全文，
            # 原来这里直接把 row.full 换成更长的一版，已经封口的行又长出一截，
            # 下一段再从这截的后面接——屏幕上就是 "…press." 之后冒出一行
            # "secretary."，同一个词出现两次。
            if row.hard and not extends(row.full, view):
                return self._start_new(seg_id, text, now, link=link_id)
            if row.tail_from:
                # 这一行是「前面几段 + 本段」拼出来的。`view` 可能只是**本段**
                # 的尾句，也可能是**累计全文**（会把句首的 stays 改成 remains）。
                head = row.full[: row.tail_from]
                old_tail = row.full[row.tail_from :]
                # 累计全文的判据：不比整行短，或与已确认的句首共享一段前缀。
                # 累计全文覆盖整行 → 整行归本段（`parts` 与正文一致）；
                # 只是尾句 → 只替换游标之后那一段，前序各段原样保留。
                covers_row = (
                    len(_skeleton(view)) >= len(_skeleton(row.full))
                    or _shared_prefix(head, view) >= 6
                )
                if covers_row:
                    row.full = view
                    row.parts = [(seg_id, view)]
                    row.tail_from = 0
                elif final or len(_skeleton(view)) >= len(_skeleton(old_tail)):
                    row.full = _join(head, view, soft_end=True) if head else view
                    # 这一段的片段随定稿更新；历史段回来纠正时按它替换。
                    self._note_part(row, seg_id, row.full[row.tail_from :])
                return row
            if final or len(_skeleton(view)) >= len(_skeleton(row.full)):
                row.full = view
                row.parts = [(seg_id, row.full)]
            return row

        # 迟到的旧版本（比这一行已有的还短）：直接忽略。
        # 云端补发的 final 经常晚于下一段的 partial 到达，不挡就会把旧文本
        # 当成新内容接在行尾，屏幕上同一句出现两遍。
        if extends(view, row.full):
            return row

        # **内容一个字没变的重复下发**。VAD 在一句话中间切了两段（停顿只有 0.3 秒），
        # 而云端那段还没产出新 final：第二段拿 seg.text 占位，文本正好是上一行的原文。
        # 但若上一行已真定稿收口（closed 且有 confirmed_full），新的独立正式发言（final=True）
        # 即使文本相同也是强调性重复说两遍，必须另起一行保留两次。
        if _skeleton(view) == _skeleton(row.full):
            if final and row.closed and row.confirmed_full and seg_id != row.seg_id:
                return self._start_new(seg_id, text, now, link=link_id)
            row.seg_id = seg_id
            row.tail_from = 0
            # 同一整行的重发：本段没有新增内容，已有分段边界不能丢，
            # 否则前一段的历史纠正找不到自己的位置（A 的反例）。
            if not row.parts:
                row.parts = [(seg_id, row.full)]
            self._bind(row, seg_id)
            _trace(f"seg{seg_id} 与 row{row.id} 内容相同，并回（不换行）")
            return row

        # --- 换段了：先看文本是不是同一句话还在长 ---
        _cont = extends(row.full, view)
        _tail = strip_head(row.full, view) if _cont else ""
        if _TRACE:
            _a, _b = _skeleton(row.full), _skeleton(view)
            _trace(
                f"seg{seg_id} 换段判定: extends={_cont} "
                f"| prev({len(_a)})={_a[:40]!r} | view({len(_b)})={_b[:40]!r} "
                f"| view.startswith(prev)={_b.startswith(_a)} "
                f"| closed={row.closed} hard={row.hard} base={row.base[:20]!r}"
            )
        if _cont and not (row.closed and row.hard):
            # 后段回的是**累计全文**：前序各段的边界必须保留。只把可对齐的
            # 新增尾部登记给本段——整行都记在本段名下的话，前一段回来纠正
            # 就找不到自己的位置，只能追加到行尾（A 的反例）。
            old_full = row.full
            tail = _tail
            row.seg_id = seg_id
            row.full = view
            if tail:
                self._note_part(row, seg_id, tail)
                row.tail_from = len(view) - len(tail)
            else:
                # 没有可归属的新增内容（只是重发/只改了标点）：边界不动。
                row.tail_from = 0
            row.closed = False
            self._bind(row, seg_id)
            return row

        # 上一行是**硬收口**（长度/时长兜底，不是句末）：这一行已经不再接受续写，
        # 后面的都归新行。必须排在下面"小写开头并回"之前——硬收口场景下
        # `view` 往往还是整段累积全文（小写开头），并回去就永远分不了行。
        if row.closed and row.hard:
            return self._start_new(seg_id, text, now, link=link_id)

        # **这一段的开头不是句首**（英文小写开头）——上一句在句中被切开了：
        # 要么云端在停顿处补了假句号，要么本地 VAD 在句中硬切了段。
        # 并回上一行，顺手把那个假句号吃掉，屏幕上不会出现
        # "…White House press." / "secretary." 这种半句行。
        #
        # 全小写引擎（百度）**必须跳过这一段**：它的每段都是小写开头，
        # 这条判据永远成立，会把三十秒的话并成一行。它的句界由
        # "停顿 + 本地补的句号"给出，交给下面的收口分支。
        if self.cased and not starts_new_sentence(view):
            sv, sf = _skeleton(view), _skeleton(row.full)
            if sv and sf.endswith(sv):
                # 这一段**已经并进这一行了**：云端把同一段又发了一遍（换了个 seg_id）。
                # 再并一次就是整段重复——"…hundreds of outlets … don't have the."
                # 后面再接一遍 "invitation that is given. And there are hundreds…"。
                row.seg_id = seg_id
                self._bind(row, seg_id)
                _trace(f"seg{seg_id} 是 row{row.id} 已并入的尾部，跳过")
                return row
            row.tail_from = len(row.full)
            row.seg_id = seg_id
            row.full = _join(row.full, view, soft_end=True)
            self._note_part(row, seg_id, view)
            row.closed = False
            row.hard = False
            self._bind(row, seg_id)
            return row

        if not row.closed:
            # 上一行还没收口：接上去（iTour 的 651）
            row.tail_from = len(row.full)
            row.seg_id = seg_id
            row.full = _join(row.full, view)
            self._note_part(row, seg_id, view)
            self._bind(row, seg_id)
            _trace(f"seg{seg_id} 追加到 row{row.id}（未收口）")
            return row

        _trace(
            f"seg{seg_id} 换新行（row{row.id} 已收口 closed={row.closed} hard={row.hard} "
            f"结尾={row.full[-24:]!r} 新文本开头={view[:24]!r}）"
        )
        return self._start_new(seg_id, text, now, link=link_id)

    def _start_new(
        self, seg_id: int, text: str, now: float, *, link: int | None = None
    ) -> Row:
        """另起一行，只保留增量（云端可能把整段又给一遍）。"""
        link_id = self._link if link is None else int(link)
        # 先存回退点：下面 `if not base` 会把 `_cut` 清掉，等撤行时再找就晚了。
        prev = self._row
        prev_cut = self._cut
        # `_cut` 只属于同一条连接：旧连接的已交付全文不能从新连接的首段里剥字。
        base = (
            self._cut
            if (self._cut and link_id == self._link and extends(self._cut, text))
            else ""
        )
        if not base:
            self._cut = ""
        fresh = (strip_head(base, text) if base else text) or text
        row = self._row = Row(
            id=seg_id, seg_id=seg_id, base=base, full=fresh, t0=now,
            prev=prev, prev_cut=prev_cut, link=link_id,
            parts=[(seg_id, fresh)],
        )
        self._bind(row, seg_id)
        return row

    def _historical_row(self, seg_id: int, link: int) -> Row | None:
        """这个音频段原来属于哪一行（只认**同一条旧连接**的行）。"""
        rid = self._seg_row.get(seg_id)
        if rid is None:
            return None
        row = self._find_row(rid) or self._detached_rows.get(rid)
        if row is None or row.link != link:
            return None
        return row

    def _update_historical(
        self, target: Row, seg_id: int, text: str, final: bool
    ) -> Row:
        """旧段更新自己的历史行，不碰当前活跃行与 `_cut`。

        **按音频段替换片段**：这一行可能由旧连接的两段拼成
        「The valve stays open」+「only if the alarm clears」。较早那段回来
        纠正时，只替换它自己的片段，再按原顺序拼回整行；追加到行尾会把
        条件从句顶到后半句、整行变成两句叠加（A 的反例）。
        """
        view = self._view(target, text)
        if target.parts:
            if not final:
                old = next((t for sid, t in target.parts if sid == seg_id), "")
                if len(_skeleton(view)) < len(_skeleton(old)):
                    return target
            self._note_part(target, seg_id, view)
            target.seg_id = seg_id
            self._rebuild_parts(target)
            self._bind(target, seg_id)
            return target
        # 老行没有分段边界：保留原来的单段语义。
        if seg_id == target.seg_id:
            if target.hard and not extends(target.full, view):
                return target
            if target.tail_from:
                head = target.full[: target.tail_from]
                old_tail = target.full[target.tail_from :]
                if final or len(_skeleton(view)) >= len(_skeleton(old_tail)):
                    target.full = _join(head, view, soft_end=True) if head else view
                return target
            if final or len(_skeleton(view)) >= len(_skeleton(target.full)):
                target.full = view
            return target
        # 这一行是几个旧段拼出来的：按续写接上，不换行、不动活跃指针。
        if extends(target.full, view):
            return target
        if not (target.closed and target.hard):
            target.tail_from = len(target.full)
            target.full = _join(target.full, view, soft_end=True)
            target.seg_id = seg_id
            self._bind(target, seg_id)
        return target

    def _detach(self, seg_id: int, text: str, link: int) -> Row:
        """旧段没有历史行：单独交付一行，**不进 `_row` 回退链**。

        新连接可能正在活跃行上续写；把旧正文塞进 `_row` 或改 `_cut`，它的
        下一次定稿就只剩尾句（A 的反例）。
        """
        row = self._detached_rows.get(seg_id)
        if row is None:
            row = Row(
                id=seg_id, seg_id=seg_id, full=text, t0=self._clock(), link=link,
                parts=[(seg_id, text)],
            )
            self._detached_rows[seg_id] = row
        else:
            row.full = text
            row.parts = [(seg_id, text)]
        self._seg_row[seg_id] = row.id
        return row

    @staticmethod
    def _cjk_ended(text: str) -> bool:
        """中文句末：`。！？…` 就是句号，不看在它前面的是哪个字。

        `open_tail` 的 `_OPEN_CJK` 是给"英文式续写"判断用的。中文句子
        "这是需要得到邀请的。" 停在"的"上，按 `_OPEN_CJK` 会被判成没说完，
        于是和下一句并成一行——界面按句切块没错，但**译文是整行翻的**：
        中文三句一行、英文译文两句，`align_blocks` 严格对齐失败，退回顺序分配，
        从某一块开始整体错位（第 5 块吃两句译文、第 8 块空白）。

        界面层早就为这件事放开了（`textflow._sentences` 只对英文句点查
        `open_tail`，中文 `。` 一律切），行层现在跟它一致：一句一行、一句一译。
        """
        t = (text or "").rstrip().rstrip(_TAIL).rstrip()
        return bool(t) and t[-1] in "。！？…"

    def _close_state(self, row: Row, full: str) -> tuple[bool, bool]:
        """返回（是否收口，是否硬收口）。

        **只有真句末才收口**（`sentence_state == STRONG`）。云端在 VAD 停顿处
        补的句号不算：那句号后面的词（press / an / the …）说明话还没说完，
        按它收口就是把一句话劈成两行。

        长度/时长只是防内存的兜底，阈值放到正常一句话绝不会碰到的程度。
        真正的上限由使用方把握：一行越长，界面滚动越慢，但**绝不因此切句**。

        中文例外：`。！？…` 直接收口（`_cjk_ended`）。中文没有大小写，
        "尾字还在句子里"这条判据对中文不适用——"…的。" 是完整句。
        """
        if sentence_state(full) == STRONG:
            return True, False
        if self.cjk and self._cjk_ended(full):
            return True, False
        if len(full) >= self.max_chars:
            return True, True
        if row.t0 and (self._clock() - row.t0) >= self.max_s:
            return True, True
        return False, False

    # -- 对外 ---------------------------------------------------------
    def preview(self, seg_id: int, text: str, *, link: int | None = None) -> tuple[int, str]:
        """这一段的中间结果落在哪一行、整行现在长什么样。"""
        row = self._ensure(seg_id, text, link=link)
        return row.id, row.full

    def restore(self, seg_id: int, text: str) -> tuple[int, str, bool] | None:
        """把**当前活跃段**的预览纠回已确认正文（真定稿同文时才调用）。

        这一段的 partial 走 `preview()` 改的是 `row.full`，而真定稿与已确认
        正文同文时不会产生新文本，行装配也就没有机会自己改回来——不纠，
        界面会一直显示那段错误预览，下一段续写还会从错误文本后面接。

        **只动当前活跃段**（`row.seg_id == seg_id`）：后面已经有别的段提交过，
        说明这一行早就往前走了，再拿旧正文覆盖就是回退。已经硬切过的行
        也不退回"可续写"，与 `commit` 的处理一致。
        """
        row = self._row
        if row is None or row.seg_id != seg_id:
            return None
        t = (text or "").strip()
        if not t:
            return None
        row.full = t
        # 正文和**分段边界**一起恢复：partial 把错误预览写进了 `parts`，
        # 只改 `full` 的话，后来按段重组会把撤回的内容重新拼回来（A 的反例）。
        if row.confirmed_parts and _skeleton(row.confirmed_full) == _skeleton(t):
            row.parts = list(row.confirmed_parts)
            # 游标要按**当前音频段**重算：当前段在确认快照里还没有片段时，
            # 后续尾句必须从恢复正文的末尾接入——沿用快照的 `tail_from`
            # 会让它覆盖整行，丢掉已确认的那截（A 的反例）。
            start = self._part_start(row, seg_id)
            row.tail_from = len(row.full) if start is None else start
        else:
            row.parts = [(seg_id, t)]
            row.tail_from = 0
        closed, hard = self._close_state(row, row.full)
        if row.hard:
            closed, hard = True, True
        row.closed, row.hard = closed, hard
        return row.id, row.full, closed

    def retract(self, seg_id: int) -> int | None:
        """撤掉一行的拼行状态（真定稿证明整行只是本段的错误预览）。

        * **当前活跃行**：`_row` 回退到它的上一行，`_cut` 恢复成换行前保存的
          前缀（`prev_cut`，可能比上一行的可见正文更长）。下一段的累积全文
          才会从正确位置剥前缀，不会把已经显示过的正文重抄一遍。
        * **历史行**（后面已经另起了新行）：只把链上指向它的回退引用接到它的
          上一行，`_row` 与 `_cut` **都不动**——当前活跃行还在说新内容。

        不满足条件（找不到行、或不在当前回退链上）返回 `None`，不动状态。
        返回被撤的行号；段映射一并清掉，同一确认重复到达不会再撤一次。
        """
        row_id = self._seg_row.get(seg_id)
        if row_id is None:
            return None
        target = self._find_row(row_id)
        if target is None:
            return None
        if target is self._row:
            self._row = target.prev
            self._cut = target.prev_cut
        else:
            cur = self._row
            while cur is not None:
                if cur.prev is target:
                    cur.prev = target.prev
                    cur.prev_cut = target.prev_cut
                    break
                cur = cur.prev
        for k, v in list(self._seg_row.items()):
            if v == row_id:
                self._seg_row.pop(k, None)
        return row_id

    def only_segment(self, row_id: int, seg_id: int) -> bool:
        """这一行是不是**只由这一段**产生（整行撤销的第三个条件）。

        同一行可能由多个音频段拼成；只要还有别的段向它贡献过内容，就不能
        整行删掉。看 `owners` 的历史归属，不看会改指向的 `_seg_row`。
        """
        target = self._find_row(row_id)
        return target is not None and target.owners == {seg_id}

    def _find_row(self, row_id: int) -> Row | None:
        cur = self._row
        while cur is not None:
            if cur.id == row_id:
                return cur
            cur = cur.prev
        return None

    def commit(
        self,
        seg_id: int,
        text: str,
        *,
        cut: bool = False,
        link: int | None = None,
        confirmed: bool = False,
    ) -> tuple[int, str, bool]:
        """这一段定稿了。返回（行号，整行文本，这一行是否收口）。

        `cut=True` 表示这一刀是**本地硬切**（到 `max_segment_s` 了），不是云端
        说完了一句。对这种引擎（百度/Azure/Google，`SubtitlePolicy.cut_is_boundary`）
        没有句号可依，本地这一刀就是唯一的句界：必须当场封行，否则下一段
        会接着往这一行里长，六刀并成一块、屏幕上"一句话"占满整屏。

        封行时还要把 `_cut` 记下来：累积型识别器下一包还是整段全文，
        新行得从这之后开始，不能把整段重抄一遍。
        """
        row = self._ensure(seg_id, text, final=True, link=link)
        row.rev += 1
        closed, hard = self._close_state(row, row.full)
        # 已经硬切过的行不许退回"可续写"：迟到定稿会再 commit 一次（同一个 seg），
        # 那时 `_close_state` 可能判它没说完；一退回去，下一段就会并进这一行，
        # 硬切白做了。
        if row.hard or cut:
            closed, hard = True, True
        row.closed, row.hard = closed, hard
        # `_cut` 是**当前连接活跃行**的切分水位；旧连接的历史行不能改它，
        # 否则新连接下一段会从旧正文后面剥字（A 的反例）。
        # 一行几句：**真句末收口也要记水位**——下一句另起一行时，累积型识别器
        # 还会把这一句的全文再给一遍，没有水位就会整段重抄。
        if hard and row is self._row:
            # 记下云端这一版全文：下一行要从此之后开始，不能重抄
            self._cut = text
        if confirmed:
            # 真定稿是权威状态：正文、分段边界、游标一起留档，
            # 空增量纠正时按它整体回滚（partial 的预览不能留在 parts 里）。
            row.confirmed_full = row.full
            row.confirmed_parts = list(row.parts)
            row.confirmed_tail_from = row.tail_from
        return row.id, row.full, closed

    def close(self) -> None:
        """外部要求收口（例如长时间没新段、或用户停止）。"""
        if self._row is not None:
            self._row.closed = True

    def row_of(self, seg_id: int) -> int | None:
        return self._seg_row.get(seg_id)

    @property
    def current(self) -> Row | None:
        return self._row


# ---------------------------------------------------------------- Rust 核心可选委托
def _line_snapshot_from_dict(d: dict) -> LineSnapshot:
    cap = d.get("active_caption_revision")
    return LineSnapshot(
        seg_id=int(d["seg_id"]),
        source=d["source"],
        confirmed_source=d["confirmed_source"],
        translation=d["translation"],
        rev=int(d["rev"]),
        mt_rev=int(d["mt_rev"]),
        seq=int(d["seq"]),
        revision_gen=int(d["revision_gen"]),
        sealed=bool(d["sealed"]),
        draft=bool(d["draft"]),
        placeholder=bool(d["placeholder"]),
        committed_len=int(d["committed_len"]),
        src_seg=int(d["src_seg"]),
        active_caption_revision=dict(cap) if cap is not None else None,
        source_confirmed=bool(d["source_confirmed"]),
        origin=d["origin"],
        truncated=bool(d["truncated"]),
        incomplete_reason=d["incomplete_reason"],
    )


class _RustRowProxy(Row):
    """动态读取 Rust `CoreRowAssembler` 中指定 `row_id` 最新状态的代理对象。"""

    def __new__(cls, *args, **kwargs):
        return object.__new__(cls)

    def __init__(self, core_asm, row_id: int, initial: dict) -> None:
        self._core_asm = core_asm
        self._row_id = int(row_id)
        self._last = dict(initial)

    def _snap(self) -> dict:
        fresh = self._core_asm.find_row(self._row_id)
        if fresh is not None:
            self._last = fresh
        return self._last

    @property
    def id(self) -> int:
        return int(self._snap()["id"])

    @property
    def seg_id(self) -> int:
        return int(self._snap()["seg_id"])

    @property
    def link(self) -> int:
        return int(self._snap()["link"])

    @property
    def base(self) -> str:
        return self._snap()["base"]

    @property
    def full(self) -> str:
        return self._snap()["full"]

    @property
    def closed(self) -> bool:
        return bool(self._snap()["closed"])

    @property
    def hard(self) -> bool:
        return bool(self._snap()["hard"])

    @property
    def t0(self) -> float:
        return float(self._snap()["t0"])

    @property
    def rev(self) -> int:
        return int(self._snap()["rev"])

    @property
    def tail_from(self) -> int:
        return int(self._snap()["tail_from"])

    @property
    def prev(self):
        return None

    @property
    def prev_cut(self) -> str:
        return self._snap()["prev_cut"]

    @property
    def owners(self) -> set[int]:
        return set(self._snap()["owners"])

    @property
    def parts(self) -> list[tuple[int, str]]:
        return [(int(s), str(t)) for s, t in self._snap()["parts"]]

    @property
    def confirmed_full(self) -> str:
        return self._snap()["confirmed_full"]

    @property
    def confirmed_parts(self) -> list[tuple[int, str]]:
        return [(int(s), str(t)) for s, t in self._snap()["confirmed_parts"]]

    @property
    def confirmed_tail_from(self) -> int:
        return int(self._snap()["confirmed_tail_from"])

    def __repr__(self) -> str:
        d = self._snap()
        return (
            f"Row(id={d['id']}, seg_id={d['seg_id']}, link={d['link']}, "
            f"full={d['full']!r}, closed={d['closed']}, hard={d['hard']}, "
            f"rev={d['rev']}, tail_from={d['tail_from']}, parts={d['parts']!r})"
        )


def _row_from_dict(core_asm, d: dict | None) -> Row | None:
    if d is None:
        return None
    proxy = object.__new__(_RustRowProxy)
    proxy.__init__(core_asm, int(d["id"]), d)
    return proxy


class _RustLine(Line):
    """由 Rust `echobridge_core.CoreLine` 驱动的 `Line` 子类（`ECHOBRIDGE_USE_RUST=1`）。"""

    def __new__(cls, *args, **kwargs):
        return object.__new__(cls)

    def __init__(
        self,
        seg_id: int,
        source: str = "",
        confirmed_source: str = "",
        translation: str = "",
        rev: int = 0,
        mt_rev: int = -1,
        sealed: bool = False,
        draft: bool = False,
        committed_len: int = 0,
        placeholder: bool = False,
        src_seg: int = -1,
        seq: int = 0,
        history=None,
        revision_history=None,
        revision_gen: int = 0,
        active_caption_revision=None,
        source_confirmed: bool = True,
        origin: str = "",
        truncated: bool = False,
        incomplete_reason: str = "",
        _core_handle=None,
    ) -> None:
        from ._rust_core import get_core

        self._lock = threading.RLock()
        if _core_handle is not None:
            self._core = _core_handle
        else:
            core = get_core()
            assert core is not None
            self._core = core.CoreLine(int(seg_id))
            if source:
                self._core.source = source
            if confirmed_source:
                self._core.confirmed_source = confirmed_source
            if translation:
                self._core.translation = translation
            if rev:
                self._core.rev = int(rev)
            if mt_rev != -1:
                self._core.mt_rev = int(mt_rev)
            if sealed:
                self._core.sealed = bool(sealed)
            if draft:
                self._core.draft = bool(draft)
            if committed_len:
                self._core.committed_len = int(committed_len)
            if placeholder:
                self._core.placeholder = bool(placeholder)
            if src_seg != -1:
                self._core.src_seg = int(src_seg)
            if seq:
                self._core.seq = int(seq)
            if revision_gen:
                self._core.revision_gen = int(revision_gen)
            if active_caption_revision is not None:
                self._core.active_caption_revision = active_caption_revision
            if not source_confirmed:
                self._core.source_confirmed = False
            if origin:
                self._core.origin = origin
            if truncated:
                self._core.truncated = bool(truncated)
            if incomplete_reason:
                self._core.incomplete_reason = incomplete_reason
        self._revision_history: list[dict] = (
            list(revision_history) if revision_history is not None else []
        )

    @property
    def seg_id(self) -> int:
        return int(self._core.seg_id)

    @property
    def source(self) -> str:
        return self._core.source

    @source.setter
    def source(self, v: str) -> None:
        self._core.source = v

    @property
    def confirmed_source(self) -> str:
        return self._core.confirmed_source

    @confirmed_source.setter
    def confirmed_source(self, v: str) -> None:
        self._core.confirmed_source = v

    @property
    def translation(self) -> str:
        return self._core.translation

    @translation.setter
    def translation(self, v: str) -> None:
        self._core.translation = v

    @property
    def rev(self) -> int:
        return int(self._core.rev)

    @rev.setter
    def rev(self, v: int) -> None:
        self._core.rev = int(v)

    @property
    def mt_rev(self) -> int:
        return int(self._core.mt_rev)

    @mt_rev.setter
    def mt_rev(self, v: int) -> None:
        self._core.mt_rev = int(v)

    @property
    def sealed(self) -> bool:
        return bool(self._core.sealed)

    @sealed.setter
    def sealed(self, v: bool) -> None:
        self._core.sealed = bool(v)

    @property
    def draft(self) -> bool:
        return bool(self._core.draft)

    @draft.setter
    def draft(self, v: bool) -> None:
        self._core.draft = bool(v)

    @property
    def committed_len(self) -> int:
        return int(self._core.committed_len)

    @committed_len.setter
    def committed_len(self, v: int) -> None:
        self._core.committed_len = int(v)

    @property
    def placeholder(self) -> bool:
        return bool(self._core.placeholder)

    @placeholder.setter
    def placeholder(self, v: bool) -> None:
        self._core.placeholder = bool(v)

    @property
    def src_seg(self) -> int:
        return int(self._core.src_seg)

    @src_seg.setter
    def src_seg(self, v: int) -> None:
        self._core.src_seg = int(v)

    @property
    def seq(self) -> int:
        return int(self._core.seq)

    @seq.setter
    def seq(self, v: int) -> None:
        self._core.seq = int(v)

    @property
    def revision_gen(self) -> int:
        return int(self._core.revision_gen)

    @revision_gen.setter
    def revision_gen(self, v: int) -> None:
        self._core.revision_gen = int(v)

    @property
    def source_confirmed(self) -> bool:
        return bool(self._core.source_confirmed)

    @source_confirmed.setter
    def source_confirmed(self, v: bool) -> None:
        self._core.source_confirmed = bool(v)

    @property
    def origin(self) -> str:
        return self._core.origin

    @origin.setter
    def origin(self, v: str) -> None:
        self._core.origin = v

    @property
    def truncated(self) -> bool:
        return bool(self._core.truncated)

    @truncated.setter
    def truncated(self, v: bool) -> None:
        self._core.truncated = bool(v)

    @property
    def incomplete_reason(self) -> str:
        return self._core.incomplete_reason

    @incomplete_reason.setter
    def incomplete_reason(self, v: str) -> None:
        self._core.incomplete_reason = v

    @property
    def history(self) -> list[tuple[int, str]]:
        return list(self._core.history)

    @property
    def revision_history(self) -> list[dict]:
        return self._revision_history

    @property
    def active_caption_revision(self) -> dict | None:
        return self._core.active_caption_revision

    @active_caption_revision.setter
    def active_caption_revision(self, v: dict | None) -> None:
        self._core.active_caption_revision = v

    @property
    def terminal(self) -> bool:
        return bool(self._core.terminal)

    def snapshot(self) -> LineSnapshot:
        with self._lock:
            return _line_snapshot_from_dict(self._core.snapshot())

    def apply_source_snapshot(
        self,
        text: str,
        *,
        placeholder: bool = False,
        origin: int | None = None,
        note_same_segment: bool = False,
        source_confirmed: bool = True,
        delivery_origin: str = "",
        truncated: bool = False,
        incomplete_reason: str = "",
    ) -> tuple[int | None, str, LineSnapshot]:
        with self._lock:
            rev, reason, snap = self._core.apply_source_snapshot(
                text or "",
                placeholder=bool(placeholder),
                origin=None if origin is None else int(origin),
                note_same_segment=bool(note_same_segment),
                source_confirmed=bool(source_confirmed),
                delivery_origin=str(delivery_origin or ""),
                truncated=bool(truncated),
                incomplete_reason=str(incomplete_reason or ""),
            )
            return rev, reason, _line_snapshot_from_dict(snap)

    def note_segment(self, seg_id: int) -> None:
        with self._lock:
            self._core.note_segment(int(seg_id))

    def apply_revision_source(
        self,
        text: str,
        *,
        run: int,
        parent_delivery_id: int | None,
        reason: str,
        keep_target_len: int = 0,
        origin: int | None = None,
        rev_rec: dict | None = None,
    ) -> tuple[int, int, int, dict] | None:
        import json

        rev_json = json.dumps(rev_rec, ensure_ascii=False) if rev_rec is not None else None
        with self._lock:
            res = self._core.apply_revision_source(
                text or "",
                int(run),
                parent_delivery_id=None if parent_delivery_id is None else int(parent_delivery_id),
                reason=str(reason),
                keep_target_len=max(0, int(keep_target_len)),
                origin=None if origin is None else int(origin),
                rev_rec_json=rev_json,
            )
            if res is None:
                return None
            if rev_rec is not None:
                hist = self._core.revision_history_json
                if hist:
                    self._revision_history.append(json.loads(hist[-1]))
            to_rev, seq, gen, cap_rev = res
            return int(to_rev), int(seq), int(gen), dict(cap_rev)

    def try_accept_translation_snapshot(
        self,
        text: str,
        src_rev: int | None = None,
        *,
        draft: bool,
        source_text: str | None = None,
        accept_prefix: bool = False,
        preview_request: str | None = None,
        require_exact_source: bool = False,
        spoken_committed_len: int | None = None,
        numeric_update: tuple | None = None,
        check_locked_prefix: bool = False,
        allow_revision_override: bool = False,
        caption_revision: dict | None = None,
        generation: int | None = None,
        replace_draft: bool = False,
    ) -> tuple[bool, str, int, int, int, dict | None, int, LineSnapshot, bool]:
        clen: int | None = None
        if spoken_committed_len is not None:
            try:
                clen = max(0, int(spoken_committed_len))
            except (TypeError, ValueError):
                clen = 0
        with self._lock:
            ok, reason, rev, seq, attach, matched_cap, row_gen, snap, draft_replaced = (
                self._core.try_accept_translation_snapshot(
                    text or "",
                    src_rev=None if src_rev is None else int(src_rev),
                    draft=bool(draft),
                    source_text=source_text,
                    accept_prefix=bool(accept_prefix),
                    preview_request=preview_request,
                    require_exact_source=bool(require_exact_source),
                    spoken_committed_len=clen,
                    check_locked_prefix=bool(check_locked_prefix),
                    allow_revision_override=bool(allow_revision_override),
                    caption_revision=caption_revision,
                    generation=None if generation is None else int(generation),
                    replace_draft=bool(replace_draft),
                )
            )
            return (
                bool(ok),
                reason,
                int(rev),
                int(seq),
                int(attach),
                dict(matched_cap) if matched_cap is not None else None,
                int(row_gen),
                _line_snapshot_from_dict(snap),
                bool(draft_replaced),
            )

    def seal_snapshot(self) -> tuple[bool, LineSnapshot]:
        with self._lock:
            ok, snap = self._core.seal_snapshot()
            return bool(ok), _line_snapshot_from_dict(snap)


class _RustLineBook(LineBook):
    """由 Rust `echobridge_core.CoreLineBook` 驱动的 `LineBook` 子类（`ECHOBRIDGE_USE_RUST=1`）。"""

    def __new__(cls, *args, **kwargs):
        return object.__new__(cls)

    def __init__(self, capacity: int = 240) -> None:
        from ._rust_core import get_core

        core = get_core()
        assert core is not None
        self._core = core.CoreLineBook(int(capacity))
        self.capacity = int(self._core.capacity)
        self._lines: dict[int, _RustLine] = {}
        self._lock = threading.RLock()

    def get(self, seg_id: int) -> Line:
        sid = int(seg_id)
        with self._lock:
            line = self._lines.get(sid)
            if line is None:
                line = object.__new__(_RustLine)
                line.__init__(sid, _core_handle=self._core.get(sid))
                self._lines[sid] = line
            return line

    def find(self, seg_id: int) -> Line | None:
        sid = int(seg_id)
        with self._lock:
            return self._lines.get(sid)

    def remove(self, seg_id: int) -> Line | None:
        sid = int(seg_id)
        with self._lock:
            self._core.remove(sid)
            return self._lines.pop(sid, None)

    def snapshot_lines(self) -> list[dict]:
        with self._lock:
            items = list(self._lines.items())
        out: list[dict] = []
        for row_id, line in items:
            with line._lock:
                s = line._core.snapshot()
                out.append(
                    {
                        "row_id": int(row_id),
                        "source": s["source"],
                        "confirmed_source": s["confirmed_source"],
                        "translation": s["translation"],
                        "rev": int(s["rev"]),
                        "mt_rev": int(s["mt_rev"]),
                        "sealed": bool(s["sealed"]),
                        "draft": bool(s["draft"]),
                        "placeholder": bool(s["placeholder"]),
                        "source_confirmed": bool(s["source_confirmed"]),
                        "origin": s["origin"],
                        "truncated": bool(s["truncated"]),
                        "revision_gen": int(s["revision_gen"]),
                        "active_caption_revision": (
                            dict(s["active_caption_revision"])
                            if s["active_caption_revision"] is not None
                            else None
                        ),
                    }
                )
        return out

    def context_entries(self) -> list[tuple[int, str, str, int, int, bool]]:
        with self._lock:
            items = list(self._lines.items())
        out: list[tuple[int, str, str, int, int, bool]] = []
        for row_id, line in items:
            with line._lock:
                s = line._core.snapshot()
                out.append(
                    (
                        int(row_id),
                        s["source"],
                        s["translation"],
                        int(s["mt_rev"]),
                        int(s["rev"]),
                        bool(s["draft"] or not s["source_confirmed"]),
                    )
                )
        return out

    def prune(self, alive_ids: set[int]) -> list[int]:
        with self._lock:
            dropped = list(self._core.prune({int(x) for x in alive_ids}))
            for k in dropped:
                self._lines.pop(k, None)
            return dropped

    def __len__(self) -> int:
        return int(len(self._core))


class _RustRowAssembler(RowAssembler):
    """由 Rust `echobridge_core.CoreRowAssembler` 驱动的 `RowAssembler` 子类（`ECHOBRIDGE_USE_RUST=1`）。"""

    def __new__(cls, *args, **kwargs):
        return object.__new__(cls)

    def __init__(
        self,
        max_chars: int = 800,
        max_s: float = 120.0,
        clock=time.monotonic,
        cased: bool = True,
        cjk: bool = False,
        link: int = 0,
    ) -> None:
        from ._rust_core import get_core

        core = get_core()
        assert core is not None
        self._core = core.CoreRowAssembler(
            int(max_chars), float(max_s), bool(cased), bool(cjk), int(link)
        )
        self._clock = clock

    @property
    def max_chars(self) -> int:
        return int(self._core.max_chars)

    @max_chars.setter
    def max_chars(self, v: int) -> None:
        self._core.max_chars = int(v)

    @property
    def max_s(self) -> float:
        return float(self._core.max_s)

    @max_s.setter
    def max_s(self, v: float) -> None:
        self._core.max_s = float(v)

    @property
    def cased(self) -> bool:
        return bool(self._core.cased)

    @cased.setter
    def cased(self, v: bool) -> None:
        self._core.cased = bool(v)

    @property
    def cjk(self) -> bool:
        return bool(self._core.cjk)

    @cjk.setter
    def cjk(self, v: bool) -> None:
        self._core.cjk = bool(v)

    @property
    def _cut(self) -> str:
        return self._core.cut_watermark

    def set_link(self, link: int) -> None:
        self._core.set_link(int(link))

    def preview(self, seg_id: int, text: str, *, link: int | None = None) -> tuple[int, str]:
        rid, full = self._core.preview(
            int(seg_id), text or "", float(self._clock()), None if link is None else int(link)
        )
        return int(rid), full

    def restore(self, seg_id: int, text: str) -> tuple[int, str, bool] | None:
        res = self._core.restore(int(seg_id), text or "", float(self._clock()))
        if res is None:
            return None
        rid, full, closed = res
        return int(rid), full, bool(closed)

    def retract(self, seg_id: int) -> int | None:
        res = self._core.retract(int(seg_id))
        return None if res is None else int(res)

    def only_segment(self, row_id: int, seg_id: int) -> bool:
        return bool(self._core.only_segment(int(row_id), int(seg_id)))

    def _find_row(self, row_id: int) -> Row | None:
        return _row_from_dict(self._core, self._core.find_row(int(row_id)))

    def commit(
        self,
        seg_id: int,
        text: str,
        *,
        cut: bool = False,
        link: int | None = None,
        confirmed: bool = False,
    ) -> tuple[int, str, bool]:
        rid, full, closed = self._core.commit(
            int(seg_id),
            text or "",
            float(self._clock()),
            bool(cut),
            None if link is None else int(link),
            bool(confirmed),
        )
        return int(rid), full, bool(closed)

    def close(self) -> None:
        self._core.close()

    def row_of(self, seg_id: int) -> int | None:
        res = self._core.row_of(int(seg_id))
        return None if res is None else int(res)

    @property
    def current(self) -> Row | None:
        return _row_from_dict(self._core, self._core.current())


def _line_new(cls, *args, **kwargs):
    if cls is Line:
        from ._rust_core import is_active

        if is_active():
            return object.__new__(_RustLine)
    return object.__new__(cls)


def _linebook_new(cls, *args, **kwargs):
    if cls is LineBook:
        from ._rust_core import is_active

        if is_active():
            return object.__new__(_RustLineBook)
    return object.__new__(cls)


def _row_assembler_new(cls, *args, **kwargs):
    if cls is RowAssembler:
        from ._rust_core import is_active

        if is_active():
            return object.__new__(_RustRowAssembler)
    return object.__new__(cls)


Line.__new__ = staticmethod(_line_new)
LineBook.__new__ = staticmethod(_linebook_new)
RowAssembler.__new__ = staticmethod(_row_assembler_new)
