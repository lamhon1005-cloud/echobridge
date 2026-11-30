"""P4-06：满队替换、发布前版本核对、会话边界清上下文。

A 的反例：
1. 28 条积压时，带「仅当警报解除」的 rev2 被拒，排空后发布了 rev1；
2. 停止后换供应商，legacy 上下文仍带着上一场的原文/译文。
"""

from __future__ import annotations

import queue
import threading
import types
from collections import deque

import echobridge.bench as bench
from echobridge.config import AppConfig
from echobridge.engine import Engine
from echobridge.subtitle import LineBook
from echobridge.usage import UsageTracker


class EchoMT:
    name = "echo"
    supports_context = False
    glossary_mode = "none"

    def __init__(self, prefix: str = "T:") -> None:
        self.prefix = prefix
        self.calls: list[str] = []

    def translate(self, text, context=None, *, terms=None) -> str:
        self.calls.append(text)
        return self.prefix + text


def _engine(tmp_path, mt=None) -> Engine:
    cfg = AppConfig()
    cfg.mode = "interp"
    eng = Engine(cfg, lambda ev: None)
    eng._translate = True
    eng._book = LineBook()
    eng._mtq = queue.Queue(maxsize=12)
    eng._stop = threading.Event()
    eng._usage = UsageTracker(path=tmp_path / "usage.json")
    eng._mt = mt or EchoMT()
    eng._run_no = 1
    return eng


def test_full_queue_replaces_same_row_old_version_in_place(tmp_path) -> None:
    eng = _engine(tmp_path)
    eng._enqueue_mt(1, "阀门保持开启。", 1, 1)
    for i in range(15):
        eng._enqueue_mt(100 + i, f"占位{i}", 1, 100 + i)
    assert len(eng._mt_inbox) == 16

    # 满队：新版不是被拒，而是把同一行的 rev1 原地换掉
    eng._enqueue_mt(1, "仅当警报解除，阀门保持开启。", 2, 1)

    assert len(eng._mt_inbox) == 16, "替换不改变队列长度"
    rows = [it for it in eng._mt_inbox if it[0] == 1]
    assert len(rows) == 1
    assert rows[0][1].startswith("仅当警报解除"), "留在队列里的必须是新版"
    assert rows[0][4] == 2
    assert eng._mt_superseded[-1] == {"row": 1, "rev": 1, "by_rev": 2}


def test_conditional_rev2_is_published_not_rev1(tmp_path) -> None:
    eng = _engine(tmp_path)
    line = eng._book.get(1)
    line.apply_source("阀门保持开启。")            # rev 1
    eng._enqueue_mt(1, "阀门保持开启。", 1, 1)
    for i in range(15):
        eng._enqueue_mt(100 + i, f"占位{i}", 1, 100 + i)

    line.apply_source("仅当警报解除，阀门保持开启。")  # rev 2
    eng._enqueue_mt(1, "仅当警报解除，阀门保持开启。", 2, 1)

    # 只留这一条跑发布（其余占位行没有对应书稿）
    eng._mt_inbox = deque([it for it in eng._mt_inbox if it[0] == 1])
    eng._feeder_step()
    eng._stop.set()
    eng._mt_exit_ok.set()
    eng._mt_loop()

    assert line.translation.startswith("T:仅当警报解除"), "上屏的必须是带条件的 rev2"
    assert "T:阀门保持开启。" not in line.translation


def test_stale_translation_is_not_published(tmp_path) -> None:
    eng = _engine(tmp_path)
    kinds: list[str] = []
    original = bench.note
    bench.note = lambda kind, **kw: kinds.append(kind)   # type: ignore[assignment]
    try:
        line = eng._book.get(1)
        line.apply_source("阀门保持开启。")
        eng._enqueue_mt(1, "阀门保持开启。", 1, 1)
        eng._feeder_step()
        # 译文还没回来，原文已经长出条件从句
        line.apply_source("仅当警报解除，阀门保持开启。")

        eng._stop.set()
        eng._mt_exit_ok.set()
        eng._mt_loop()
    finally:
        bench.note = original                          # type: ignore[assignment]

    assert line.translation == "", "旧版译文不得上屏"
    assert "mt_drop_stale" in kinds


def test_new_session_clears_legacy_context(tmp_path) -> None:
    eng = _engine(tmp_path)
    eng._context.append(("上一场原文", "上一场译文"))
    assert len(eng._context) == 1

    eng._new_session()
    assert len(eng._context) == 0, "换会话/语向/供应商后不得带上一场内容"

    # 快照模式仍然按边界重建水位
    eng.cfg.mt.context_mode = "snapshot"
    eng._build_context()
    assert eng._ctxw is not None
    eng._context.append(("旧", "old"))
    eng._new_session()
    assert len(eng._context) == 0


# ---------------------------------------------------------------- 并发反例（A 的第三轮）
def _seg(seg_id: int = 1):
    return types.SimpleNamespace(id=seg_id, t_onset=0.0, t_last_audio=1.0)


def test_delayed_final_keeps_the_rev_it_was_submitted_with(tmp_path) -> None:
    """暂停 rev1 的定稿回调、等 rev2 入队后再放行：旧正文不能贴上 rev2。

    旧实现是 `line.apply_source(full)` 之后再读 `line.rev` 去入队。回调被挂起
    期间 rev2 已经提交，回来一读就是 2 —— 旧正文带着新版本号进队，两版撞在
    同一个 rev 上，替换逻辑认不出先后，旧译文最后把新译文盖掉。
    """
    eng = _engine(tmp_path)
    seen: list[tuple] = []
    real = eng._enqueue_mt

    def pause_first(row_id, text, rev=None, seg_id=None):
        if not seen:
            seen.append((row_id, text, rev, seg_id))
            return  # 模拟：回调在 emit 之后被挂起，还没入队
        real(row_id, text, rev, seg_id)

    eng._enqueue_mt = pause_first  # type: ignore[assignment]
    eng._publish_final_one(_seg(), "阀门保持开启。", 1.0, 1.0, False, True, 1, independent=True)
    eng._publish_final_one(
        _seg(), "仅当警报解除，阀门保持开启。", 2.0, 2.0, False, True, 1, independent=True
    )
    # 放行被挂起的那次：用的是**提交时锁定的** rev
    real(*seen[0])

    assert seen[0][2] == 1, f"旧正文被贴上了 rev={seen[0][2]}"
    # 旧行已经有更新版本在排队：迟到的旧任务单独结案，不再进队
    assert [item[4] for item in eng._mt_inbox] == [2], [
        item[4] for item in eng._mt_inbox
    ]

    eng._feeder_step()
    eng._feeder_step()
    eng._stop.set()
    eng._mt_exit_ok.set()
    eng._mt_loop()

    line = eng._book.get(1)
    assert line.translation == "T:仅当警报解除，阀门保持开启。", line.translation
    assert line.mt_rev == 2


def test_version_check_and_accept_share_one_line_lock(tmp_path) -> None:
    """原文在"检查通过之后、写入之前"更新：旧译文不得上屏。

    做法：主线程先占住行锁，让译文线程卡在受理入口；这期间原文长一版；
    释放后若"核对"和"写入"在同一把锁里，译文线程会看到新原文并拒绝。
    两把锁分开时，核对早已通过，写入照样覆盖。
    """
    eng = _engine(tmp_path)
    line = eng._book.get(1)
    rev1 = line.apply_source("阀门保持开启。")
    assert rev1 == 1

    box: dict = {}

    def _publish():
        box["r"] = eng._publish_translation_ex(
            1, "T:old", rev1, source_text="阀门保持开启。"
        )

    with line._lock:
        worker = threading.Thread(target=_publish)
        worker.start()
        # 让译文线程先跑到"等锁"的位置，再模拟原文续写
        worker.join(timeout=0.05)
        assert worker.is_alive(), "受理必须卡在行锁上，否则核对与写入不在同一临界区"
        line.source = "仅当警报解除，阀门保持开启。"
        line.rev += 1

    worker.join(timeout=2.0)
    assert not worker.is_alive()
    ok, reason = box["r"]
    assert ok is False and reason == "stale_source", box["r"]

    # 新版自己可以正常受理
    ok2, reason2 = eng._publish_translation_ex(
        1, "T:new", line.rev, source_text=line.source
    )
    assert (ok2, reason2) == (True, "ok")


def test_full_queue_late_old_translation_is_dropped_not_displayed(tmp_path) -> None:
    """满队 + 并发：rev2 替换 rev1 后，rev1 的迟到译文必须记替代、不能上屏。"""
    eng = _engine(tmp_path)
    eng._enqueue_mt(1, "阀门保持开启。", 1, 1)
    for i in range(15):
        eng._enqueue_mt(100 + i, f"占位{i}", 1, 100 + i)
    eng._enqueue_mt(1, "仅当警报解除，阀门保持开启。", 2, 1)

    line = eng._book.get(1)
    line.apply_source("阀门保持开启。")
    line.apply_source("仅当警报解除，阀门保持开启。")

    assert eng._publish_translation_ex(1, "T:old", 1, source_text="阀门保持开启。") == (
        False,
        "stale_source",
    )
    assert eng._publish_translation_ex(
        1, "T:new", 2, source_text="仅当警报解除，阀门保持开启。"
    ) == (True, "ok")
    assert line.translation == "T:new"


def test_shorter_newer_version_survives_late_longer_old(tmp_path, monkeypatch) -> None:
    """rev1 长稿纠正成 rev2 短稿后，迟到的 rev1 不得挤掉排队中的 rev2。

    `extends(rev2, rev1)` 在这里成立（短稿是长稿的前缀），只看前缀就会让
    `rev1` 替换掉 `rev2`；随后 `rev1` 又被发布核对拦下，排空后这行**没有译文**。
    """
    notes: list[tuple] = []
    monkeypatch.setattr(
        bench, "note", lambda kind, **kw: notes.append((kind, kw.get("rev")))
    )
    eng = _engine(tmp_path)

    line = eng._book.get(1)
    rev1 = line.apply_source("阀门保持开启，仅当警报解除。")   # 长稿
    rev2 = line.apply_source("阀门保持开启。")               # 纠正后的短稿
    assert (rev1, rev2) == (1, 2)

    eng._enqueue_mt(1, line.source, rev2, 1)                 # 新版先入队
    eng._enqueue_mt(1, "阀门保持开启，仅当警报解除。", rev1, 1)  # 迟到旧稿

    assert [it[4] for it in eng._mt_inbox] == [2], "低版本不得替换高版本"
    assert ("mt_superseded", rev1) not in notes, "旧稿不该被记成取代"
    assert ("mt_drop_stale", rev1) in notes, "迟到旧稿单独结案"
    assert ("mt_submit", rev1) in notes and ("mt_submit", rev2) in notes

    eng._feeder_step()
    eng._stop.set()
    eng._mt_exit_ok.set()
    eng._mt_loop()

    assert line.translation == "T:阀门保持开启。", line.translation
    assert ("mt_publish", rev2) in notes
    # 账目结清：两条 submit 各有归宿（发布 / 旧稿结案）
    assert [k for k, r in notes if k == "mt_publish"] == ["mt_publish"]


def test_event_meta_keeps_acceptance_time_rev_and_seq(tmp_path, monkeypatch) -> None:
    """受理与发出之间插进一次原文更新：事件仍必须带**受理那一刻**的版本/序号。

    面板只认事件里的版本/序号来拦迟到旧译；这两项事后现读（`line.seq`）会被
    并发那一版顶掉，面板就拦不住。
    """
    eng = _engine(tmp_path)
    line = eng._book.get(1)
    rev = line.apply_source("阀门保持开启。")
    assert rev == 1

    captured: list = []
    monkeypatch.setattr(eng, "_emit", lambda ev: captured.append(ev))

    orig = line.try_accept_translation

    def racing(text, src_rev=None, *, draft, source_text=None, accept_prefix=False):
        res = orig(
            text,
            src_rev,
            draft=draft,
            source_text=source_text,
            accept_prefix=accept_prefix,
        )
        # 模拟并发：受理完、发出前，原文又长了一版（seq 也会跟着 +1）
        line.apply_source("仅当警报解除，阀门保持开启。")
        return res

    monkeypatch.setattr(line, "try_accept_translation", racing)
    ok, reason = eng._publish_translation_ex(1, "T:old", rev, source_text="阀门保持开启。")
    assert (ok, reason) == (True, "ok")

    ev = captured[-1]
    assert ev.kind == "translation"
    assert ev.meta["src_rev"] == rev, "必须是受理时的原文版本，不是并发那一版"
    assert ev.meta["rev"] == rev
    # 受理那一刻行内序号是 2（apply_source 占 1、受理占 2）；并发更新会把它顶到 3
    assert ev.meta["seq"] == 2, ev.meta
