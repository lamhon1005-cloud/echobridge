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


def parse_caption_revision(
    meta: dict | None,
    *,
    expected_row_id: int | None = None,
    expected_run: int | None = None,
) -> tuple[dict | None, str]:
    """只读解析并校验 `meta["caption_revision"]`，绝不修改输入字典。

    返回 `(normalized_copy | None, reject_reason)`。
    """
    meta = meta or {}
    if "caption_revision" not in meta or meta.get("caption_revision") is None:
        return None, ""
    raw = meta.get("caption_revision")
    if not isinstance(raw, dict):
        return None, "invalid_caption_revision"
    rev_id = str(raw.get("id") or "").strip()
    row_id = meta_int(raw, "row_id")
    from_rev = meta_int(raw, "from_rev")
    to_rev = meta_int(raw, "to_rev")
    generation = meta_int(raw, "generation")
    keep_raw = raw.get("keep_target_len", 0)
    try:
        keep_target_len = int(keep_raw) if keep_raw is not None else 0
    except (TypeError, ValueError):
        return None, "invalid_keep_target_len"
    rev_run = meta_int(raw, "run")
    ev_run = meta_int(meta, "run")
    if not rev_id or row_id is None or from_rev is None or to_rev is None or generation is None:
        return None, "invalid_caption_revision"
    if to_rev <= from_rev:
        return None, "invalid_revision_range"
    if keep_target_len < 0:
        return None, "invalid_keep_target_len"
    if expected_row_id is not None and row_id != expected_row_id:
        return None, "revision_row_mismatch"
    if rev_run is not None and ev_run is not None and rev_run != ev_run:
        return None, "revision_run_mismatch"
    effective_run = rev_run if rev_run is not None else ev_run
    if expected_run is not None and effective_run is not None and effective_run != expected_run:
        return None, "run_mismatch"
    return (
        {
            "id": rev_id,
            "run": effective_run,
            "row_id": row_id,
            "from_rev": from_rev,
            "to_rev": to_rev,
            "parent_delivery_id": raw.get("parent_delivery_id"),
            "generation": generation,
            "reason": str(raw.get("reason") or ""),
            "keep_target_len": keep_target_len,
        },
        "",
    )


def make_event_decision(
    *,
    accepted: bool,
    reject_reason: str = "",
    run: int | None = None,
    row_id: int = 0,
    kind: str = "",
    src_rev: int | None = None,
    dst_rev: int | None = None,
    generation: int | None = None,
    revision_id: str = "",
) -> dict:
    """构造结构化事件受理决策记录（供两窗独立记录，F/G 只读查询）。"""
    return {
        "accepted": bool(accepted),
        "reject_reason": str(reject_reason or ""),
        "run": run,
        "row_id": int(row_id),
        "kind": str(kind or ""),
        "src_rev": src_rev,
        "dst_rev": dst_rev,
        "generation": generation,
        "revision_id": str(revision_id or ""),
    }


class RowOrderGuard:
    """按行记"已经显示到哪个版本"，判新到的事件是不是迟到旧货。

    存储保持既有 dict 对象引用不变（面板的探针还按旧字段名读它们，别换对象）。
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
        #: R8：按场次、行级修订代次与行修订授权隔离（reset() 仅原地 clear）
        self.run_no: int | None = None
        #: 只记录书稿产生的行级修订号（revision_gen / caption_revision.generation），绝不混入请求调度号
        self.row_gen: dict[int, int] = {}
        self.active_revision: dict[int, dict] = {}
        self.consumed_revisions: dict[int, set[str]] = {}
        #: 发生过正式事实修订的行 → 最低有效版本；低于此版本的旧译绝不可借前缀复验通过
        self.revised_rows: dict[int, int] = {}
        #: 正式终译的独立序列号与版本：瞬时预览的 seq 绝不能跳过迟到的正式终译
        self.final_dst_seq: dict[int, int] = {}
        self.final_dst_rev: dict[int, int] = {}

    def set_run_no(self, run_no: int | None) -> None:
        self.run_no = int(run_no) if run_no is not None else None

    def check_run(self, meta: dict | None) -> str:
        ev_run = meta_int(meta or {}, "run")
        if ev_run is not None and self.run_no is not None and ev_run != self.run_no:
            return "run_mismatch"
        return ""

    @staticmethod
    def _event_revision_gen(meta: dict | None) -> int | None:
        """提取事件中的行级修订号（优先 caption_revision.generation，其次 revision_gen）。"""
        meta = meta or {}
        cap = meta.get("caption_revision")
        if isinstance(cap, dict):
            cg = meta_int(cap, "generation")
            if cg is not None and cg > 0:
                return cg
        rg = meta_int(meta, "revision_gen")
        if rg is not None and rg > 0:
            return rg
        return None

    def check_generation(self, seg_id: int, meta: dict | None) -> str:
        """仅在行已进入修订态（存在行修订号）时核对代次，绝不把普通请求号当行修订号比大小。"""
        cur_gen = self.row_gen.get(seg_id)
        if cur_gen is None:
            return ""
        meta = meta or {}
        gen = self._event_revision_gen(meta)
        if gen is None:
            gen = meta_int(meta, "generation")
        if gen is not None and gen < cur_gen:
            return "stale_generation"
        return ""

    def note_run_and_gen(self, seg_id: int, meta: dict | None) -> None:
        meta = meta or {}
        ev_run = meta_int(meta, "run")
        if ev_run is not None and self.run_no is None:
            self.run_no = ev_run
        # 只有真实行修订事件（caption_revision 或显式 revision_gen > 0）才更新 row_gen，
        # 彻底杜绝调度请求号污染行修订号。
        rev_gen = self._event_revision_gen(meta)
        if rev_gen is not None:
            self.row_gen[seg_id] = max(self.row_gen.get(seg_id, rev_gen), rev_gen)

    def validate_source(
        self, seg_id: int, kind: str, meta: dict | None
    ) -> tuple[bool, str, dict | None]:
        """纯校验原文事件（绝不修改任何状态）。"""
        meta = meta or {}
        run_err = self.check_run(meta)
        if run_err:
            return False, run_err, None
        cap, cap_err = parse_caption_revision(
            meta, expected_row_id=seg_id, expected_run=self.run_no
        )
        if cap_err:
            return False, cap_err, None
        if cap is not None:
            if kind != "final" or meta.get("placeholder"):
                return False, "invalid_revision_source_kind", None
            rev = meta_int(meta, "rev")
            if rev is None or rev != cap["to_rev"]:
                return False, "revision_rev_mismatch", None
            ev_gen = meta_int(meta, "generation")
            if ev_gen is not None and ev_gen != cap["generation"]:
                return False, "revision_generation_mismatch", None
            active = self.active_revision.get(seg_id)
            if cap["id"] in self.consumed_revisions.get(seg_id, ()) or (
                active is not None and active.get("id") == cap["id"]
            ):
                return False, "duplicate_revision", None
            cur_rev = self.src_rev.get(seg_id)
            if cur_rev is not None:
                if cap["from_rev"] > cur_rev:
                    return False, "revision_from_rev_mismatch", None
                if cap["to_rev"] <= cur_rev:
                    return False, "stale_source_rev", None
            cur_gen = self.row_gen.get(seg_id)
            if cur_gen is not None and cap["generation"] <= cur_gen:
                return False, "stale_generation", None
        gen_err = self.check_generation(seg_id, meta)
        if gen_err:
            return False, gen_err, None
        if meta.get("placeholder") and order_key(seg_id, meta) in self.src_confirmed:
            return False, "stale_placeholder", None
        rev = meta_int(meta, "rev")
        cur = self.src_rev.get(seg_id)
        if rev is not None and cur is not None and rev < cur:
            return False, "stale_source_rev", None
        vid = meta_int(meta, "vid")
        cur_vid = self.src_vid.get(seg_id)
        if vid is not None and cur_vid is not None and vid < cur_vid:
            return False, "stale_source_vid", None
        return True, "", cap

    def note_revision_source(self, seg_id: int, cap: dict) -> None:
        """在合法修订原文通过校验后登记本窗待消费的修订授权。"""
        self.active_revision[seg_id] = dict(cap)
        self.revised_rows[seg_id] = max(self.revised_rows.get(seg_id, 0), int(cap["to_rev"]))
        self.row_gen[seg_id] = max(self.row_gen.get(seg_id, 0), int(cap["generation"]))
        if cap.get("run") is not None and self.run_no is None:
            self.run_no = int(cap["run"])

    def validate_translation(
        self, seg_id: int, kind: str, meta: dict | None, *, has_final_dst: bool = False
    ) -> tuple[bool, str, dict | None]:
        """纯校验译文/草稿事件（绝不修改任何状态）。"""
        meta = meta or {}
        run_err = self.check_run(meta)
        if run_err:
            return False, run_err, None
        cap, cap_err = parse_caption_revision(
            meta, expected_row_id=seg_id, expected_run=self.run_no
        )
        if cap_err:
            return False, cap_err, None
        if cap is not None:
            if cap["id"] in self.consumed_revisions.get(seg_id, ()):
                return False, "duplicate_revision", None
            active = self.active_revision.get(seg_id)
            # 修订授权只核对 (id, row_id, from_rev, to_rev, generation, keep_target_len, run)，
            # reason 字段仅作诊断，彻底删除靠 reason 拼写推断授权的特判。
            if active is None:
                return False, "missing_active_revision", None
            for field in ("id", "row_id", "from_rev", "to_rev", "generation", "keep_target_len"):
                if active.get(field) != cap.get(field):
                    return False, "revision_mismatch", None
            if active.get("run") is not None and cap.get("run") is not None and active["run"] != cap["run"]:
                return False, "revision_run_mismatch", None
            ev_gen = meta_int(meta, "generation")
            if ev_gen is not None and ev_gen != cap["generation"]:
                return False, "revision_generation_mismatch", None
            for rkey in ("attach_rev", "src_rev", "rev"):
                rv = meta_int(meta, rkey)
                if rv is not None and rv != cap["to_rev"]:
                    return False, "revision_rev_mismatch", None
        gen_err = self.check_generation(seg_id, meta)
        if gen_err:
            return False, gen_err, None
        src_rev = meta_int(meta, "attach_rev")
        if src_rev is None:
            src_rev = meta_int(meta, "src_rev")
        if src_rev is None:
            src_rev = meta_int(meta, "rev")
        cur = self.src_rev.get(seg_id)
        if src_rev is not None and cur is not None and src_rev < cur:
            revised_floor = self.revised_rows.get(seg_id)
            if revised_floor is not None and src_rev < revised_floor:
                return False, "stale_translation_rev", None
            if self.stale_translation(seg_id, meta, is_final=(kind == "translation")):
                return False, "stale_translation_rev", None
        seq = meta_int(meta, "seq")
        if kind == "translation":
            # 完整正式终译绝不被瞬时预览的 seq 跳过：只在已接收终译之间比较版本与序号。
            cur_frev = self.final_dst_rev.get(seg_id)
            cur_fseq = self.final_dst_seq.get(seg_id)
            if cur_frev is not None and src_rev is not None and src_rev < cur_frev:
                return False, "stale_translation_rev", None
            if (
                seq is not None
                and cur_fseq is not None
                and (cur_frev is None or src_rev is None or src_rev <= cur_frev)
                and seq <= cur_fseq
            ):
                return False, "stale_seq", None
        else:
            cur_seq = self.dst_seq.get(seg_id)
            if seq is not None and cur_seq is not None and seq <= cur_seq:
                return False, "stale_seq", None
        return True, "", cap

    def note_revision_consumed(self, seg_id: int, cap: dict, *, is_final: bool) -> None:
        if seg_id not in self.active_revision:
            # 只在双窗各自完成全部校验后登记，后续切片必须沿用同一授权。
            self.note_revision_source(seg_id, cap)
        self.row_gen[seg_id] = max(self.row_gen.get(seg_id, 0), int(cap["generation"]))
        if is_final:
            self.consumed_revisions.setdefault(seg_id, set()).add(str(cap["id"]))
            active = self.active_revision.get(seg_id)
            if active is not None and active.get("id") == cap.get("id"):
                self.active_revision.pop(seg_id, None)

    def validate_error(
        self, seg_id: int, meta: dict | None, *, has_final_dst: bool = False
    ) -> tuple[bool, str]:
        """纯校验翻译错误事件（绝不修改任何状态）。"""
        meta = meta or {}
        run_err = self.check_run(meta)
        if run_err:
            return False, run_err
        gen_err = self.check_generation(seg_id, meta)
        if gen_err:
            return False, gen_err
        err_rev = meta_int(meta, "rev")
        if err_rev is None:
            err_rev = meta_int(meta, "src_rev")
        cur_src_rev = self.src_rev.get(seg_id)
        if err_rev is not None and cur_src_rev is not None and err_rev < cur_src_rev:
            return False, "stale_error_rev"
        cur_dst_rev = self.dst_src_rev.get(seg_id)
        if has_final_dst and (err_rev is None or cur_dst_rev is None or err_rev <= cur_dst_rev):
            return False, "stale_error_rev"
        return True, ""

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
    def stale_translation(
        self, seg_id: int, meta: dict | None, *, is_final: bool = False
    ) -> bool:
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
            # 发生过事实修订后，旧版译文绝不能借前缀复验重新挂回新原文。
            revised_floor = self.revised_rows.get(seg_id)
            if revised_floor is not None and src_rev < revised_floor:
                return True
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
        if is_final:
            cur_frev = self.final_dst_rev.get(seg_id)
            cur_fseq = self.final_dst_seq.get(seg_id)
            if cur_frev is not None and src_rev is not None and src_rev < cur_frev:
                return True
            if (
                seq is not None
                and cur_fseq is not None
                and (cur_frev is None or src_rev is None or src_rev <= cur_frev)
                and seq <= cur_fseq
            ):
                return True
            return False
        cur_seq = self.dst_seq.get(seg_id)
        if seq is not None and cur_seq is not None and seq <= cur_seq:
            return True
        return False

    def note_translation(self, seg_id: int, meta: dict | None, *, is_final: bool = False) -> None:
        meta = meta or {}
        # 「界面手里有译文」必须无条件记：ASR 自带草稿不带 rev/seq，
        # 只按序号推断会在首条定稿到达时漏清它。
        self.dst_present.add(seg_id)
        seq = meta_int(meta, "seq")
        if seq is not None:
            self.dst_seq[seg_id] = max(self.dst_seq.get(seg_id, seq), seq)
            if is_final:
                self.final_dst_seq[seg_id] = max(self.final_dst_seq.get(seg_id, seq), seq)
        # 记**实际覆盖**的版本：判断"新草稿是否比屏上终译更新"要看它翻到哪一版，
        # 而不是它挂在哪一版（attach 永远等于当前版本，会让草稿永远不算更新）。
        src_rev = meta_int(meta, "cover_rev")
        if src_rev is None:
            src_rev = meta_int(meta, "src_rev")
        if src_rev is None:
            src_rev = meta_int(meta, "rev")
        if src_rev is not None:
            self.dst_src_rev[seg_id] = src_rev
            if is_final:
                self.final_dst_rev[seg_id] = max(self.final_dst_rev.get(seg_id, src_rev), src_rev)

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
            self.row_gen,
            self.active_revision,
            self.consumed_revisions,
            self.revised_rows,
            self.final_dst_seq,
            self.final_dst_rev,
        ):
            store.clear()
        self.dst_present.clear()
        self.src_confirmed.clear()
        self.run_no = None

    def drop(self, seg_id: int) -> None:
        for store in (
            self.src_rev,
            self.src_vid,
            self.dst_seq,
            self.dst_src_rev,
            self.row_gen,
            self.active_revision,
            self.consumed_revisions,
            self.revised_rows,
            self.final_dst_seq,
            self.final_dst_rev,
        ):
            store.pop(seg_id, None)
        self.dst_present.discard(seg_id)
        self.src_texts.pop(seg_id, None)
        for key, row in list(self.src_confirmed.items()):
            if row == seg_id:
                self.src_confirmed.pop(key, None)


class SessionEventFilter:
    """桌面分发前的统一会话隔离、撤回行拦截与完全重复事件去重（双窗与会议记录共用入口）。"""

    def __init__(self, *, max_seen: int = 2048) -> None:
        self._run_no: int = 0
        self._retracted: set[int] = set()
        self._seen: dict[tuple, None] = {}
        self._max_seen = max(256, int(max_seen))

    def reset(self, run_no: int = 0) -> None:
        self._run_no = int(run_no)
        self._retracted.clear()
        self._seen.clear()

    def allow(self, ev, *, active_run: int = 0) -> bool:
        meta = ev.meta or {}
        kind = getattr(ev, "kind", "")
        ev_run = meta_int(meta, "run")
        eff_run = int(active_run) if active_run and active_run > 0 else self._run_no

        if kind == "status" and getattr(ev, "text", "") == "started":
            new_run = ev_run if ev_run is not None else int(active_run or 0)
            if new_run != self._run_no:
                self.reset(new_run)
            return True

        if kind == "status" and getattr(ev, "text", "") in ("draining", "stopped"):
            if ev_run is not None and eff_run > 0 and ev_run != eff_run:
                return False
            return True

        if kind == "error" and meta.get("scope") == "capture":
            if ev_run is not None and eff_run > 0 and ev_run != eff_run:
                return False
            return True

        row_scoped = (
            kind in ("partial", "final", "translation", "draft_translation", "sealed", "retract", "terms")
            or (kind == "error" and meta.get("scope") == "mt")
        )
        if not row_scoped:
            return True

        if ev_run is not None and eff_run > 0 and ev_run != eff_run:
            return False
        if ev_run is not None and eff_run == 0 and ev_run > self._run_no:
            self.reset(ev_run)

        row_id = getattr(ev, "seg_id", 0) or 0
        if row_id > 0 and row_id in self._retracted:
            return False
        if kind == "retract" and row_id > 0:
            self._retracted.add(row_id)
            return True
        if kind == "terms":
            # 同一版本可分多次合并术语，保留这些批次交给各视图。
            return True

        # 轻量流式预览与无 seq 事件不做跨事件去重；带明确 seq 的完整状态去重避免重复确认/渲染。
        seq = meta_int(meta, "seq")
        if seq is not None and not meta.get("stream_preview") and not meta.get("stream_end") and not meta.get("caption_only"):
            rev = meta_int(meta, "cover_rev")
            if rev is None:
                rev = meta_int(meta, "src_rev")
            if rev is None:
                rev = meta_int(meta, "rev")
            dedup_key = (ev_run or eff_run, kind, row_id, rev, seq, getattr(ev, "text", ""))
            if dedup_key in self._seen:
                return False
            self._seen[dedup_key] = None
            if len(self._seen) > self._max_seen:
                for old_k in list(self._seen)[: self._max_seen // 2]:
                    self._seen.pop(old_k, None)
        return True
