"""P4-04-C1：上下文快照、候选条件、会话/语言隔离与一致读取。

规则（与 `mt/context.py` 的 docstring 一致）：
  - 候选只认"当前行之前、有原文、有非草稿译文、译文覆盖当前原文版本"的行；
  - 入队那一刻取快照，之后别的行再出译文也不会改写这次请求；
  - 会话或语言方向一变，整窗作废；已入队的旧快照在出队时核对 scope，失配就不用，
    但**照常翻译**，不丢定稿；
  - 默认 `context_mode="legacy"` 时完全走旧 deque，请求与旧版一致。
"""

from __future__ import annotations

import json
import threading
import time

import pytest

from echobridge import bench
from echobridge.config import AppConfig
from echobridge.engine import Engine
from echobridge.mt.context import ContextScope, ContextWindow
from echobridge.subtitle import LineBook


# ------------------------------------------------------------------ 纯窗口规则
def _entry(row, src="s", dst="t", mt_rev=1, rev=1, draft=False):
    return (row, src, dst, mt_rev, rev, draft)


def _pairs(win, scope, rows, *, exclude=None):
    """只取本次快照的 pairs；trimmed 单独用返回值断言。"""
    return win.snapshot(scope, rows, exclude=exclude).pairs


def test_candidates_skip_draft_lagged_and_current_row() -> None:
    win = ContextWindow(limit=4)
    scope = ContextScope(session=1, src_lang="en", dst_lang="zh")
    win.begin(scope, [])  # 真实开场：水位 = 已有的最大行号（空场 = -1）

    rows = [
        _entry(1, "one", "一"),
        _entry(2, "two", "二", draft=True),        # 草稿不算
        _entry(3, "three", "三", mt_rev=1, rev=2),  # 译文没追上原文
        _entry(4, "four", "四"),
        _entry(5, "five", "五"),
    ]
    got = _pairs(win, scope, rows, exclude=5)
    assert got == (("one", "一"), ("four", "四"))
    assert win.lagged == 1


def test_candidates_never_include_later_rows() -> None:
    """重译旧行时，已经完成的"后文"不能当前文。"""
    win = ContextWindow(limit=4)
    scope = ContextScope(1, "en", "zh")
    win.begin(scope, [])
    rows = [_entry(1, "one", "一"), _entry(2, "two", "二")]
    assert _pairs(win, scope, rows, exclude=1) == ()


def test_limit_takes_latest_in_order() -> None:
    win = ContextWindow(limit=2)
    scope = ContextScope(1, "en", "zh")
    win.begin(scope, [])
    rows = [_entry(i, f"s{i}", f"t{i}") for i in range(1, 5)]
    assert _pairs(win, scope, rows, exclude=5) == (("s3", "t3"), ("s4", "t4"))


def test_limit_zero_means_no_context() -> None:
    win = ContextWindow(limit=0)
    scope = ContextScope(1, "en", "zh")
    win.begin(scope, [])
    assert _pairs(win, scope, [_entry(1, "a", "b")], exclude=2) == ()


def test_budget_drops_oldest_first_and_keeps_whole_items() -> None:
    """超预算从最旧的一条开始整条丢；留下的是完整的原文/译文。"""
    win = ContextWindow(limit=4, budget=20)
    scope = ContextScope(1, "en", "zh")
    win.begin(scope, [])
    rows = [
        _entry(1, "a" * 10, "b" * 10),   # 20 字符
        _entry(2, "c" * 10, "d" * 10),   # 20 字符
        _entry(3, "ee", "ff"),           # 4 字符
    ]
    snap = win.snapshot(scope, rows, exclude=4)
    assert snap.pairs == (("ee", "ff"),)
    assert snap.trimmed == 2


def test_single_context_over_budget_is_dropped_not_truncated() -> None:
    """单条就超预算时整条丢，不截半句。"""
    win = ContextWindow(limit=2, budget=5)
    scope = ContextScope(1, "en", "zh")
    win.begin(scope, [])
    snap = win.snapshot(scope, [_entry(1, "a" * 10, "bb")], exclude=2)
    assert snap.pairs == ()
    assert snap.trimmed == 1


def test_budget_zero_means_unlimited() -> None:
    win = ContextWindow(limit=2, budget=0)
    scope = ContextScope(1, "en", "zh")
    win.begin(scope, [])
    rows = [_entry(1, "a" * 100, "b" * 100), _entry(2, "c" * 100, "d" * 100)]
    snap = win.snapshot(scope, rows, exclude=3)
    assert snap.pairs == (("a" * 100, "b" * 100), ("c" * 100, "d" * 100))
    assert snap.trimmed == 0


def test_language_change_drops_old_rows_and_admits_new_ones() -> None:
    win = ContextWindow(limit=2)
    en = ContextScope(1, "en", "zh")
    win.begin(en, [])
    assert _pairs(win, en, [_entry(1, "a", "甲"), _entry(2, "b", "乙")], exclude=3) == (
        ("a", "甲"),
        ("b", "乙"),
    )

    zh = ContextScope(1, "zh", "en")
    # 切换那一刻已存在到第 2 行：水位=2，前两行都算旧货
    assert _pairs(win, zh, [_entry(1, "a", "甲"), _entry(2, "新句。", "New.")], exclude=2) == ()
    assert win.resets == 2
    # 之后只有第 3 行（边界之后新出现的）可以进
    rows = [
        _entry(1, "a", "甲"),
        _entry(2, "新句。", "New."),
        _entry(3, "又一句。", "Another."),
    ]
    assert _pairs(win, zh, rows, exclude=4) == (("又一句。", "Another."),)


def test_first_row_usable_by_second_without_priming() -> None:
    """全新开场（空场）里，首行终译必须能当第二行的上文。"""
    win = ContextWindow(limit=2)
    scope = ContextScope(1, "en", "zh")
    win.begin(scope, [])  # 真实开场：此时一行都还没有
    assert _pairs(win, scope, [_entry(1, "a", "甲")], exclude=1) == ()
    assert _pairs(win, scope, [_entry(1, "a", "甲")], exclude=2) == (("a", "甲"),)


def test_late_retranslation_does_not_lower_watermark() -> None:
    """切换后先重译一条旧行，不能把水位拉到旧行附近，让旧行 2、3 泄漏给新行 4。"""
    win = ContextWindow(limit=4)
    en = ContextScope(1, "en", "zh")
    win.begin(en, [])
    old = [_entry(1, "one", "一"), _entry(2, "two", "二"), _entry(3, "three", "三")]
    zh = ContextScope(1, "zh", "en")
    # 切换在重译旧行 1 时被发现：水位必须是边界时的最大行号 3
    assert _pairs(win, zh, old, exclude=1) == ()
    assert win.floor == 3, "水位来自真实边界，不是触发这次请求的行号"
    new_rows = [*old, _entry(4, "four", "四")]
    assert _pairs(win, zh, new_rows, exclude=4) == (), "旧行 2、3 不得当新行的上文"
    assert _pairs(win, zh, new_rows, exclude=5) == (("four", "四"),)


def test_new_session_resets_window() -> None:
    win = ContextWindow(limit=2)
    s1 = ContextScope(1, "en", "zh")
    win.begin(s1, [])
    assert _pairs(win, s1, [_entry(1, "a", "甲")], exclude=2) == (("a", "甲"),)

    s2 = ContextScope(2, "en", "zh")
    win.begin(s2, [_entry(1, "a", "甲")])  # 新一场开场时旧行 1 仍在书稿里
    assert win.floor == 1
    assert _pairs(win, s2, [_entry(1, "a", "甲")], exclude=2) == (), "新会话不带上一场的句子"
    assert win.resets == 2


# ------------------------------------------------------------------ 一致读取
def test_context_entries_never_reads_half_applied_source() -> None:
    """写原文与递增版本之间必须原子：快照不能读到"新原文 + 旧译文 + 同版本号"。"""
    book = LineBook()
    line = book.get(1)
    line.apply_source("Revenue rose.")
    line.apply_translation("营收上涨。", 1, draft=False)

    started = threading.Event()
    release = threading.Event()
    result: list[list[tuple]] = []

    def writer() -> None:
        with line._lock:
            line.source = "Profit did not rise."  # 已写原文……
            started.set()
            release.wait(2.0)
            line.rev += 1                        # ……还没递增版本

    def reader() -> None:
        result.append(book.context_entries())

    w = threading.Thread(target=writer, daemon=True)
    w.start()
    assert started.wait(2.0)

    r = threading.Thread(target=reader, daemon=True)
    r.start()
    time.sleep(0.05)
    assert r.is_alive(), "快照必须等这一行写完，不能读到半更新状态"

    release.set()
    w.join(2.0)
    r.join(2.0)

    row_id, source, translation, mt_rev, rev, draft = result[0][0]
    assert (source, rev) == ("Profit did not rise.", 2)
    assert (translation, mt_rev) == ("营收上涨。", 1)
    assert mt_rev < rev, "新原文配旧译文时必须能被 mt_rev<rev 过滤掉"


# ------------------------------------------------------------------ 引擎接线
class FakeMt:
    name = "fake"
    supports_context = True
    glossary_mode = "prompt"

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def translate(self, text, context=None, *, terms=None):
        self.calls.append({"text": text, "context": list(context or [])})
        return f"译[{text}]"

    def wait_calls(self, n: int, timeout: float = 2.0) -> bool:
        end = time.time() + timeout
        while time.time() < end:
            if len(self.calls) >= n:
                return True
            time.sleep(0.01)
        return False


@pytest.fixture(autouse=True)
def _clean_bench():
    bench.close()
    yield
    bench.close()


def _engine(mode: str = "legacy", *, supports_context: bool = True, events=None):
    cfg = AppConfig()
    cfg.mt.target_lang = "zh"
    cfg.mt.context_mode = mode
    cfg.asr.language = "en"
    cfg.azure.language = "en"
    eng = Engine(cfg, events.append if events is not None else (lambda _e: None))
    eng._mt = FakeMt()
    eng._mt.supports_context = supports_context
    eng._build_context()
    eng._new_session()  # 与生产一致：开场在**真实边界**建立水位（此时书稿为空）
    # 本文件不跑 start()/feeder 线程：入队后手动转交一步，让任务落到 `_mtq`
    # 供断言读取（B 版定稿先进 inbox）。
    real_enqueue = eng._enqueue_mt

    def enqueue(*args, **kwargs):
        real_enqueue(*args, **kwargs)
        eng._feeder_step()

    eng._enqueue_mt = enqueue
    return eng


def _line(eng, row_id: int, src: str, dst: str, *, draft: bool = False):
    line = eng._book.get(row_id)
    line.apply_source(src)
    line.apply_translation(dst, line.rev, draft=draft)
    return line


class _Runner:
    """启一个真的 MT 线程，按顺序喂任务。"""

    def __init__(self, eng: Engine) -> None:
        self.eng = eng
        self.t = threading.Thread(target=eng._mt_loop, name="mt-test", daemon=True)
        self.t.start()

    def __enter__(self) -> "_Runner":
        return self

    def __exit__(self, *exc) -> None:
        self.eng._stop.set()
        self.t.join(2.0)
        assert not self.t.is_alive()


def _records(path):
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_legacy_mode_keeps_old_deque_behaviour(tmp_path) -> None:
    """批次 5B：保留 context_mode='legacy' 旧配置读取，但统一从同一有序书稿 ContextWindow 取数。"""
    path = tmp_path / "legacy.jsonl"
    bench.bind(path, probe="ctx_legacy")
    eng = _engine("legacy")
    assert eng._ctxw is not None
    assert eng.cfg.mt.context_mode == "legacy"

    _line(eng, 1, "上一句", "previous line")
    eng._enqueue_mt(2, "Current sentence.")
    item = eng._mtq.queue[0]
    assert len(item) == 7 and item[6] is not None
    assert item[6].pairs == (("上一句", "previous line"),)

    with _Runner(eng):
        assert eng._mt.wait_calls(1)
    bench.close()

    assert eng._mt.calls[0]["context"] == [("上一句", "previous line")]
    rec = [r for r in _records(path) if r["kind"] == "mt"][0]
    assert rec["context_sent"] == 1
    assert rec["context_state"] == "ok"


def test_first_final_becomes_context_for_second(tmp_path) -> None:
    """首次真实入队不预置任何东西：第一行终译后必须能给第二行当上文。"""
    path = tmp_path / "first.jsonl"
    bench.bind(path, probe="ctx_first")
    eng = _engine("snapshot")

    with _Runner(eng):
        _line(eng, 1, "First sentence.", "第一句。")
        eng._enqueue_mt(1, "First sentence.")
        assert eng._mt.wait_calls(1)
        assert eng._mt.calls[0]["context"] == [], "第一行没有上文"

        _line(eng, 2, "Second sentence.", "第二句。")
        eng._enqueue_mt(2, "Second sentence.")
        assert eng._mt.wait_calls(2)
    bench.close()

    assert eng._mt.calls[1]["context"] == [
        ("First sentence.", "译[First sentence.]")
    ], "行 1 的终译来自这次翻译（书稿里的译文已被引擎结果覆盖）"
    recs = [r for r in _records(path) if r["kind"] == "mt"]
    assert [r["context_state"] for r in recs] == ["empty", "ok"]
    assert recs[1]["context_sent"] == 1


def test_later_rows_never_become_context_for_earlier_row(tmp_path) -> None:
    """重译第 1 行时，已完成的第 2 行不能当前文。"""
    bench.bind(tmp_path / "later.jsonl", probe="ctx_later")
    eng = _engine("snapshot")

    with _Runner(eng):
        _line(eng, 1, "First sentence.", "第一句。")
        eng._enqueue_mt(1, "First sentence.")
        assert eng._mt.wait_calls(1)

        _line(eng, 2, "Second sentence.", "第二句。")
        eng._enqueue_mt(2, "Second sentence.")
        assert eng._mt.wait_calls(2)

        eng._enqueue_mt(1, "First sentence.")  # 重译旧行
        assert eng._mt.wait_calls(3)
    bench.close()

    assert eng._mt.calls[2]["context"] == []


def test_late_retranslation_does_not_lower_watermark(tmp_path) -> None:
    """切换后先重译旧行，不能把水位拉低让旧行 2、3 泄漏给新行 4。"""
    bench.bind(tmp_path / "watermark.jsonl", probe="ctx_watermark")
    eng = _engine("snapshot")
    for row, src, dst in (
        (1, "Old one.", "旧一。"),
        (2, "Old two.", "旧二。"),
        (3, "Old three.", "旧三。"),
    ):
        _line(eng, row, src, dst)
    eng.cfg.mt.target_lang = "en"  # 切换发生在消费之前

    with _Runner(eng):
        eng._enqueue_mt(1, "Old one.")  # 迟到重译旧行，切换在这里被发现
        assert eng._mt.wait_calls(1)
        assert eng._mt.calls[0]["context"] == []

        _line(eng, 4, "New four.", "New four tr.")
        eng._enqueue_mt(4, "New four.")
        assert eng._mt.wait_calls(2)
        assert eng._mt.calls[1]["context"] == [], "旧行 2、3 不得当新行的上文"

        _line(eng, 5, "New five.", "New five tr.")
        eng._enqueue_mt(5, "New five.")
        assert eng._mt.wait_calls(3)
    bench.close()

    assert eng._mt.calls[2]["context"] == [("New four.", "译[New four.]")]


def test_boundary_update_publishes_scope_and_floor_as_one_pair(tmp_path, monkeypatch) -> None:
    """边界更新与新行入队并发：不能读到"新作用域 + 旧水位"，否则旧行会被发出去。"""
    import builtins

    import echobridge.mt.context as ctx_mod

    bench.bind(tmp_path / "race.jsonl", probe="ctx_race")
    events = []
    eng = _engine("snapshot", events=events)
    for row, src, dst in (
        (1, "Old one.", "旧一。"),
        (2, "Old two.", "旧二。"),
        (3, "Old three.", "旧三。"),
    ):
        _line(eng, row, src, dst)
    eng.cfg.mt.target_lang = "en"  # 切换方向

    entered = threading.Event()
    release = threading.Event()
    real_max = builtins.max

    def slow_max(*args, **kwargs):
        value = real_max(*args, **kwargs)
        if not entered.is_set():
            entered.set()          # A 路已进入"算水位"
            assert release.wait(2.0), "B 路没有放行 A 路"
        return value

    # 这是两支线程共用的唯一交错点：A 路在发布前被挂起，B 路此时入队
    monkeypatch.setattr(ctx_mod, "max", slow_max, raising=False)

    boundary = threading.Thread(target=eng._new_session, name="boundary", daemon=True)
    boundary.start()
    assert entered.wait(2.0), "A 路没有走到边界更新"

    # B 路：迟到的入队（SDK 回调/下一句）在边界更新尚未发布时发生
    _line(eng, 4, "New four.", "New four tr.")
    eng._enqueue_mt(4, "New four.")
    snap = eng._mtq.queue[0][6]
    release.set()
    boundary.join(2.0)

    assert snap is not None
    assert snap.pairs == (), "边界更新期间入队，不能带任何旧行"
    # B 路建立水位时行 4 已存在（入队前先落了行状态），水位抬到 4：
    # 保守但安全——行 4 自己不会成为后文的上文，行 5 起恢复
    assert eng._ctxw.state[1] == 4, "水位取边界时的最大行号，且不回退"

    with _Runner(eng):
        assert eng._mt.wait_calls(1)
    bench.close()

    assert eng._mt.calls[0]["context"] == []
    assert any(e.kind == "translation" and e.text for e in events), "定稿仍要产出"
    assert eng._mtq.empty()


def test_snapshot_taken_at_enqueue_not_at_dequeue(tmp_path) -> None:
    """入队后才出的译文不能挤进这次请求。"""
    bench.bind(tmp_path / "snapshot.jsonl", probe="ctx_snapshot")
    eng = _engine("snapshot")

    with _Runner(eng):
        _line(eng, 1, "First sentence.", "第一句。")
        eng._enqueue_mt(1, "First sentence.")
        assert eng._mt.wait_calls(1)

        _line(eng, 2, "Second sentence.", "第二句。")
        _line(eng, 3, "Draft only.", "草稿。", draft=True)
        eng._enqueue_mt(4, "Fourth sentence.")
        # 入队之后才出译文：不能出现在第 4 句的上下文里
        _line(eng, 5, "Later sentence.", "后出的句子。")
        assert eng._mt.wait_calls(2)
    bench.close()

    assert eng._mt.calls[1]["context"] == [
        ("First sentence.", "译[First sentence.]"),
        ("Second sentence.", "第二句。"),
    ], "只有行 1、2 是入队前已完成的非草稿；行 5 是入队后才出的"


def test_queued_snapshot_discarded_after_language_switch(tmp_path) -> None:
    """入队后、消费前换目标语言：快照非空但失配，发送空上下文，定稿照常产出。"""
    path = tmp_path / "switch.jsonl"
    bench.bind(path, probe="ctx_switch")
    events = []
    eng = _engine("snapshot", events=events)

    _line(eng, 1, "First sentence.", "第一句。")
    eng._enqueue_mt(2, "Second sentence.")
    snap = eng._mtq.queue[0][6]
    assert snap is not None and snap.pairs == (("First sentence.", "第一句。"),), "入队时快照非空"

    eng.cfg.mt.target_lang = "en"  # 切换发生在消费之前（确定顺序）

    with _Runner(eng):
        assert eng._mt.wait_calls(1)
    bench.close()

    assert eng._mt.calls[0]["context"] == [], "旧方向的上下文一句都不能发"
    rec = [r for r in _records(path) if r["kind"] == "mt"][0]
    assert rec["context_state"] == "scope_mismatch"
    assert rec["context_sent"] == 0
    assert any(e.kind == "translation" and e.text for e in events), "定稿仍要产出"
    assert eng._mtq.empty(), "停止后队列必须排空"


def test_queued_snapshot_discarded_after_new_session(tmp_path) -> None:
    path = tmp_path / "session.jsonl"
    bench.bind(path, probe="ctx_session")
    events = []
    eng = _engine("snapshot", events=events)

    _line(eng, 1, "First sentence.", "第一句。")
    eng._enqueue_mt(2, "Second sentence.")
    snap = eng._mtq.queue[0][6]
    assert snap is not None and snap.pairs == (("First sentence.", "第一句。"),)

    eng._new_session()  # 消费之前开新一场（确定顺序）

    with _Runner(eng):
        assert eng._mt.wait_calls(1)
    bench.close()

    assert eng._mt.calls[0]["context"] == []
    rec = [r for r in _records(path) if r["kind"] == "mt"][0]
    assert rec["context_state"] == "scope_mismatch"
    assert any(e.kind == "translation" and e.text for e in events)
    assert eng._mtq.empty()


def test_budget_never_truncates_text_being_translated(tmp_path) -> None:
    """预算只减上下文：待译正文必须整句送出。"""
    path = tmp_path / "budget.jsonl"
    bench.bind(path, probe="ctx_budget")
    eng = _engine("snapshot")
    eng.cfg.mt.context_budget_chars = 4  # 旧句 16 字符 → 整条丢掉
    eng._build_context()
    eng._new_session()

    _line(eng, 1, "Old sentence.", "旧句。")
    long_text = "This current sentence must be sent in full. " * 3

    with _Runner(eng):
        eng._enqueue_mt(2, long_text)
        assert eng._mt.wait_calls(1)
    bench.close()

    assert eng._mt.calls[0]["text"] == long_text, "正文不能因预算被截断"
    assert eng._mt.calls[0]["context"] == []
    rec = [r for r in _records(path) if r["kind"] == "mt"][0]
    assert rec["context_trimmed"] == 1
    assert rec["context_state"] == "empty"


def test_trimmed_count_belongs_to_each_snapshot(tmp_path, monkeypatch) -> None:
    """两路入队交错时，裁剪计数必须跟着各自的快照走，不能被后一次覆盖。"""
    path = tmp_path / "trim_race.jsonl"
    bench.bind(path, probe="ctx_trim_race")
    eng = _engine("snapshot")
    eng.cfg.mt.context_budget_chars = 4
    eng._build_context()
    eng._new_session()
    _line(eng, 1, "Old sentence.", "旧句。")  # 16 字符 > 预算 4

    real_snapshot = ContextWindow.snapshot
    state = {"busy": False}

    def wrapper(self, scope, entries, *, exclude=None):
        result = real_snapshot(self, scope, entries, exclude=exclude)
        if not state["busy"]:
            state["busy"] = True
            # 第一路的计数还没被引擎记录，第二路此时入队（确定交错）。
            # 先把行 1 变成"译文滞后"，让第二路没有可裁的上文。
            eng._book.get(1).apply_source("Old sentence. extended")
            eng._enqueue_mt(4, "Second job.")
            state["busy"] = False
        return result

    monkeypatch.setattr(ContextWindow, "snapshot", wrapper)

    eng._enqueue_mt(3, "First job.")
    with _Runner(eng):
        assert eng._mt.wait_calls(2)
    bench.close()

    recs = [r for r in _records(path) if r["kind"] == "mt"]
    # 第二路先入队（第一路的快照还没返回），所以按行号取，不看队列顺序
    assert {r["row"]: r["context_trimmed"] for r in recs} == {3: 1, 4: 0}, (
        "每条请求的裁剪计数必须跟着自己的快照，不能被后一次覆盖"
    )


def test_trimmed_resets_on_scope_switch(tmp_path) -> None:
    """上一请求裁掉过 1 条，切语种后的首条新请求必须记 0，不能继承旧作用域的数。"""
    path = tmp_path / "trim_switch.jsonl"
    bench.bind(path, probe="ctx_trim_switch")
    eng = _engine("snapshot")
    eng.cfg.mt.context_budget_chars = 4
    eng._build_context()
    eng._new_session()
    _line(eng, 1, "Old sentence.", "旧句。")

    eng._enqueue_mt(2, "First job.")
    assert eng._mtq.queue[0][6].trimmed == 1

    eng.cfg.mt.target_lang = "en"  # 消费前切语种
    _line(eng, 3, "New sentence.", "New sentence en.")
    eng._enqueue_mt(3, "New sentence.")
    snap = eng._mtq.queue[1][6]
    assert snap.pairs == () and snap.trimmed == 0, "新作用域不继承上一个作用域的裁剪计数"

    with _Runner(eng):
        assert eng._mt.wait_calls(2)
    bench.close()

    recs = [r for r in _records(path) if r["kind"] == "mt"]
    assert [r["context_trimmed"] for r in recs] == [1, 0]
    assert recs[1]["context_state"] == "empty"


def test_provider_without_context_gets_nothing(tmp_path) -> None:
    bench.bind(tmp_path / "baidu.jsonl", probe="ctx_baidu")
    eng = _engine("snapshot", supports_context=False)
    _line(eng, 1, "First sentence.", "第一句。")
    assert eng._context_snapshot(2) is None

    eng._enqueue_mt(2, "Current sentence.")
    assert eng._mtq.queue[0][6] is None

    with _Runner(eng):
        assert eng._mt.wait_calls(1)
    bench.close()
    assert eng._mt.calls[0]["context"] == []
