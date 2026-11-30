"""按行拦迟到的旧原文与旧译文（主面板与悬浮字幕条共用）。

事件里的 `rev` / `src_rev` / `seq` / `vid` 都是**受理那一刻**的值；迟到抵达时要跟
本界面已经收到的版本比，旧的一律丢。不拦就会出现两种错配：

* 原文先更到带条件的新版，旧译文才到 → 「新原文 + 旧译文」同一行；
* 旧原文最后抵达 → 原文被回退，新版译文配到旧原文上。

两个界面必须用同一份判据，否则主面板拦住了、悬浮字幕条照样错配（A 的反例）。
"""

from __future__ import annotations

from ..subtitle import is_prefix_version


def order_key(seg_id: int, meta: dict | None) -> int:
    """按**音频段**取键：事件里的 `meta.seg` 就是音频段号。

    一行可能由多个音频段拼成（`ev.seg_id` 是行号），确认状态必须挂在段上：
    挂在行上会把**下一段**的正常占位也拦掉（A 的反例）。
    """
    meta = meta or {}
    seg = meta_int(meta, "seg")
    return seg if seg is not None else seg_id


def meta_int(meta: dict, key: str) -> int | None:
    v = meta.get(key) if meta else None
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


class RowOrderGuard:
    """按行记"已经显示到哪个版本"，判新到的事件是不是迟到旧货。

    存储就是三个 dict（面板的探针还按旧字段名读它们，别改成别的结构）。
    """

    def __init__(self) -> None:
        self.src_rev: dict[int, int] = {}
        self.src_vid: dict[int, int] = {}
        self.dst_seq: dict[int, int] = {}
        #: 已显示译文所属的原文版本：原文升版后据此清掉旧版译文
        self.dst_src_rev: dict[int, int] = {}
        #: 界面**实际持有**译文的行。不能用 `dst_seq` 代替：ASR 自带草稿的
        #: 事件既没有 `rev` 也没有 `seq`，按序号推断会漏掉它。
        self.dst_present: set[int] = set()
        #: 已**确认**（收到过真定稿）的**音频段** → 行号。迟到占位不得再改
        #: 原文：同文占位晚送达时版本号一样，光比 rev 拦不住，必须认状态；
        #: 键又必须是段号而不是行号，否则两段拼一行时下一段的正常占位也被拦。
        self.src_confirmed: dict[int, int] = {}
        #: 行号 → {原文版本: 正文}，只留最近几版。译文送达时若原文又长了一版，
        #: 用它复验"这条译文覆盖的那一版，还是不是当前正文的前缀"——
        #: 与引擎 `is_prefix_version` 同一套判据，避免"引擎受理、界面拒收"。
        self.src_texts: dict[int, dict[int, str]] = {}

    # -- 原文 ---------------------------------------------------------
    def same_confirmed_segment(self, row: int, meta: dict) -> bool:
        seg = meta_int(meta, "seg")
        return seg is not None and self.src_confirmed.get(seg) == row

    def stale_source(self, seg_id: int, meta: dict | None) -> bool:
        """原文事件是不是比已显示的更旧（rev 或 vid 任一更旧即算）。

        **真定稿优先**：已确认的行收到迟到占位一律拦——哪怕同文、哪怕 rev
        不旧。占位会让界面切回灰字，还会把已上屏的终译判成过期。
        """
        meta = meta or {}
        if meta.get("placeholder") and order_key(seg_id, meta) in self.src_confirmed:
            return True
        rev = meta_int(meta, "rev")
        cur = self.src_rev.get(seg_id)
        if rev is not None and cur is not None and rev < cur:
            return True
        vid = meta_int(meta, "vid")
        cur_vid = self.src_vid.get(seg_id)
        if vid is not None and cur_vid is not None and vid < cur_vid:
            return True
        return False

    def note_source(
        self,
        seg_id: int,
        meta: dict | None,
        *,
        prev_text: str | None = None,
        new_text: str | None = None,
    ) -> bool:
        """记下新一版原文；返回 True = 已显示的译文属于旧版，应清掉。

        原文升版后，旧版译文挂在新原文下就是错配（缺了限定/条件的那句）。
        但**"只是变长"不等于"被改写"**：云端每次回包都给整句全文，说话时
        这句话每秒都在长，旧译文翻的是它的前缀，仍然成立。

        原来这里凡见版本号变大就清屏，结果是：说话过程中每 0.5–1 秒把译文
        擦掉一次，新版要 0.5–2 秒才回来——屏幕上大半时间**没有译文**。
        现在只在原文被改写（不是 `extends` 续写）时清；单纯变长就保留，
        等新版覆盖。两个界面共用这一条判据。
        """
        meta = meta or {}
        rev = meta_int(meta, "rev")
        # 用**受理侧同一套**前缀判据：`extends` 会忽略撇号/连字符，
        # 把 well→we'll 当"同一句变长"，旧译文就会继续挂在改写的正文下。
        # 占位不是"正文又长了"：它是压暗的预览，替换掉之前的草稿时旧译要清。
        grew = (
            bool(prev_text)
            and bool(new_text)
            and not meta.get("placeholder")
            and is_prefix_version(prev_text, new_text)
        )
        drop_translation = False
        if rev is not None:
            # 译文版本比新原文旧就清掉。**首条 final 也要比**：此前这里只在
            # "已经记过原文版本"时才查，而首条 partial 不带 rev，草稿属于 rev0，
            # 首条 rev1 定稿一到就该清——否则无条件旧草稿会一直挂到终译到达。
            shown_rev = self.dst_src_rev.get(seg_id)
            if shown_rev is not None:
                if shown_rev < rev and not grew:
                    drop_translation = True
            elif seg_id in self.dst_present and not grew:
                # 界面手里有译文但没记版本（ASR 自带草稿既无 rev 也无 seq）→
                # 比任何 rev 都旧，首条定稿一到就清
                drop_translation = True
            self.src_rev[seg_id] = max(self.src_rev.get(seg_id, rev), rev)
        vid = meta_int(meta, "vid")
        if vid is not None:
            self.src_vid[seg_id] = max(self.src_vid.get(seg_id, vid), vid)
        if new_text is not None:
            hist = self.src_texts.setdefault(seg_id, {})
            if rev is not None:
                hist[rev] = new_text
                # 留 12 版：慢接口 + 快语速时，译文送达那一刻原文可能已经长过
                # 好几版，留太少会查不到"它覆盖的那一版"。
                if len(hist) > 12:
                    for k in sorted(hist)[:-12]:
                        hist.pop(k, None)
            elif not hist:
                # 还没有任何定稿：先记 rev0 的原文。首条草稿的 cover_rev 就是 0，
                # 不记的话界面查不到覆盖文本，只能保守拒收。
                hist[0] = new_text
            # 长时间开会：只留最近 400 行（行号单调），否则整场原文都压在内存里
            if len(self.src_texts) > 400:
                for k in sorted(self.src_texts)[:100]:
                    self.src_texts.pop(k, None)
        # 只有**真定稿**才算确认：partial 不是确认（它后面还会有占位/定稿），
        # 拿它当确认会把正常的占位也拦掉。
        if not meta.get("placeholder") and meta_int(meta, "rev") is not None:
            self.src_confirmed[order_key(seg_id, meta)] = seg_id
        return drop_translation

    # -- 译文 ---------------------------------------------------------
    def stale_translation(self, seg_id: int, meta: dict | None) -> bool:
        """译文事件对应的原文版本/序号是不是已经过期。

        **按 `attach_rev` 判**：它表示"受理时正文到哪一版"，前缀版本虽然
        `src_rev` 旧，attach 是新的。按 `src_rev` 判会出现"引擎记发布、
        界面全拒收"——实时译文永远上不了屏（报告 §4 的两处接缝之一）。
        """
        meta = meta or {}
        src_rev = meta_int(meta, "attach_rev")
        if src_rev is None:
            src_rev = meta_int(meta, "src_rev")
        if src_rev is None:
            src_rev = meta_int(meta, "rev")
        cur = self.src_rev.get(seg_id)
        if src_rev is not None and cur is not None and src_rev < cur:
            # 原文在译文送达前又长了一版：**用同一套前缀判据复验**。
            # 覆盖的那一版仍然是当前正文的前缀 → 这条译文仍然有效，
            # 不能因为 rev 号小就丢（否则实时译文又会被整条饿死）。
            cover_rev = meta_int(meta, "cover_rev")
            if cover_rev is None:
                cover_rev = src_rev
            hist = self.src_texts.get(seg_id) or {}
            cover_text = hist.get(cover_rev)
            if cover_text is None:
                # 没有精确那一版时取不晚于它的最近一版，仍按前缀判
                older = [k for k in hist if k <= cover_rev]
                if older:
                    cover_text = hist[max(older)]
                # 窗口外（同一行连出 13 版以上）不猜：拿更晚的一版外推会把
                # "内容相同"当成前缀通过。宁可丢这一条（下一版很快会来），
                # 也不能把旧译文挂到已经改写的新正文上。
            current_text = hist.get(cur)
            if cover_text is None or current_text is None:
                return True
            if not is_prefix_version(cover_text, current_text):
                return True
        seq = meta_int(meta, "seq")
        cur_seq = self.dst_seq.get(seg_id)
        if seq is not None and cur_seq is not None and seq <= cur_seq:
            return True
        return False

    def note_translation(self, seg_id: int, meta: dict | None) -> None:
        meta = meta or {}
        # 「界面手里有译文」必须无条件记：ASR 自带草稿不带 rev/seq，
        # 只按序号推断会在首条定稿到达时漏清它。
        self.dst_present.add(seg_id)
        seq = meta_int(meta, "seq")
        if seq is not None:
            self.dst_seq[seg_id] = max(self.dst_seq.get(seg_id, seq), seq)
        # 记**实际覆盖**的版本：判断"新草稿是否比屏上终译更新"要看它翻到哪一版，
        # 而不是它挂在哪一版（attach 永远等于当前版本，会让草稿永远不算更新）。
        src_rev = meta_int(meta, "cover_rev")
        if src_rev is None:
            src_rev = meta_int(meta, "src_rev")
        if src_rev is None:
            src_rev = meta_int(meta, "rev")
        if src_rev is not None:
            self.dst_src_rev[seg_id] = src_rev

    def newer_than_shown(self, seg_id: int, meta: dict | None) -> bool:
        """这条译文的原文版本，是否比界面上已显示译文的那一版更新。

        终译是"终态"，一般不许草稿改回灰字；但原文又长了之后，旧终译只是
        半句的译文，新草稿覆盖的是更长的那句——这正是 iTour 654 的行为。
        """
        meta = meta or {}
        # 比"覆盖到哪一版"：attach 永远等于当前版本，拿它比等于永远不新
        rev = meta_int(meta, "cover_rev")
        if rev is None:
            rev = meta_int(meta, "src_rev")
        if rev is None:
            rev = meta_int(meta, "rev")
        if rev is None:
            return False
        shown = self.dst_src_rev.get(seg_id)
        return shown is None or rev > shown

    # -- 回收 ---------------------------------------------------------
    def reset(self) -> None:
        """换场/清屏：原地清空所有台账。

        面板的 `_src_rev` / `_dst_seq` 等是这里 dict 的别名，**不能换对象**，
        只能 clear；否则探针与拦截逻辑会指向一份没人再写的旧字典。
        """
        for store in (
            self.src_rev,
            self.src_vid,
            self.dst_seq,
            self.dst_src_rev,
            self.src_texts,
        ):
            store.clear()
        self.dst_present.clear()
        self.src_confirmed.clear()

    def drop(self, seg_id: int) -> None:
        for store in (self.src_rev, self.src_vid, self.dst_seq, self.dst_src_rev):
            store.pop(seg_id, None)
        self.dst_present.discard(seg_id)
        self.src_texts.pop(seg_id, None)
        for key, row in list(self.src_confirmed.items()):
            if row == seg_id:
                self.src_confirmed.pop(key, None)
