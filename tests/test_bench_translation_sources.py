"""译文来源记账：外部 MT 与识别器自带终译分开对账。

验收口径（A 的第十七轮要求）：
* 一条旧 ASR 自带终译 + 两条新外部 MT 定稿 →
  `submitted=2 / published=2 / unknown=0 / missing=0 / duplicate=0 / ok=true`；
* 纯自带译文轮 → 外部 MT 账本 `applicable=false`、`unknown=0`，自带终译仍计一次。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from echobridge import bench
from echobridge.config import AppConfig
from echobridge.engine import Engine, _Segment
from echobridge.subtitle import LineBook


def _bench_mod():
    spec = importlib.util.spec_from_file_location(
        "bench_e2e_for_sources", ROOT / "tools" / "bench_e2e.py"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _MT:
    name = "echo"
    supports_context = False
    glossary_mode = "none"

    def translate(self, text, context=None, *, terms=None):
        return "T:" + text


class _Local:
    """同步落句的本机替身：`result()` 返回当前段全文。"""

    name = "rumble2_flash"
    provides_translation = False

    def __init__(self) -> None:
        self.text = ""

    def set_segment(self, _sid: int) -> None:
        pass

    def reset(self) -> None:
        pass

    def warmup(self) -> None:
        pass

    def result(self) -> str:
        return self.text


class _Azure:
    """一体识别替身：回调同时带原文和自带终译。"""

    name = "azure_speech"
    provides_translation = True

    def __init__(self) -> None:
        self._sink = None

    def bind_final_sink(self, cb) -> None:
        self._sink = cb

    def set_segment(self, _sid: int) -> None:
        pass

    def reset(self) -> None:
        pass

    def result(self) -> str:
        return ""

    def close(self) -> None:
        pass


def _begin(eng: Engine) -> int:
    eng._begin(0.0, 0.0)
    return eng._seg.id


def _drain(eng: Engine) -> None:
    while eng._feeder_step():
        pass
    eng._stop.set()
    eng._mt_exit_ok.set()
    eng._mt_loop()
    eng._stop.clear()
    eng._mt_exit_ok.clear()


def _wire(monkeypatch):
    cfg = AppConfig()
    cfg.mode = "interp"
    cfg.asr.provider = "azure"
    cfg.azure.language = "en"
    cfg.mt.source_lang = "en"
    cfg.mt.target_lang = "zh"
    eng = Engine(cfg, lambda ev: None)
    eng._translate = True
    eng._book = LineBook()
    eng._mt = _MT()
    eng._seg_id = 800
    azure = _Azure()
    eng._asr = azure
    eng._bind_asr_final()

    local = _Local()

    import echobridge.engine as engine_mod

    monkeypatch.setattr(engine_mod, "build_asr", lambda *a, **kw: local)
    eng.running = True
    return eng, azure, local


def _ledger(mod):
    col = mod.Collector()
    bench.subscribe(lambda rec: mod._route(rec, col))
    return col


def test_ledger_pairs_external_mt_and_keeps_asr_separate(tmp_path, monkeypatch) -> None:
    mod = _bench_mod()
    bench.bind(tmp_path / "log.jsonl", clip="sources")
    try:
        col = _ledger(mod)
        eng, azure, local = _wire(monkeypatch)
        events = []
        real_on_event = eng._on_event
        eng._on_event = lambda ev: (events.append(ev), real_on_event(ev))

        # 旧一体识别的迟到回调：自带终译，只记 asr 来源
        s1 = _begin(eng)
        eng._awaiting[s1] = (_Segment(s1, 0.0, 1.0), 1.0, 1.0)
        eng._fallback_asr()
        azure._sink(s1, "old asr sentence", "ASR translation")
        _drain(eng)

        # 新连接两条外部 MT 定稿
        for text in ("first external sentence", "second external sentence"):
            local.text = text
            _begin(eng)
            eng._finalize_sync(eng._seg, 2.0, keep_vad=True)
            _drain(eng)

        rec = bench.reconcile_mt(
            col.mt_ledger["mt_submit"],
            col.mt_ledger["mt_publish"],
            col.mt_ledger["mt_superseded"],
            col.mt_ledger["mt_reject"],
            duplicates=col.mt_ledger["mt_dup"],
            dropped=col.mt_ledger["mt_drop_stale"],
            call_failed=col.mt_ledger["mt_fail"],
        )
        assert (rec["submitted"], rec["published"]) == (2, 2), rec
        assert rec["unknown"] == rec["missing"] == rec["duplicate"] == 0, rec
        assert rec["ok"] is True, rec
        assert len(col.asr_publishes) == 1, "自带终译单独记一次"
        assert len(col.mt_ledger["mt_submit"]) == 2
        assert len(col.mt_ledger["mt_publish"]) == 2
        asr_trans = [
            e for e in events
            if e.kind == "translation" and e.meta.get("by") == "asr"
        ]
        assert len(asr_trans) == 1, [(e.seg_id, e.meta.get("by")) for e in asr_trans]
        assert asr_trans[0].text == "ASR translation"
    finally:
        bench.close()


def test_ledger_not_applicable_when_only_asr_translation(tmp_path, monkeypatch) -> None:
    mod = _bench_mod()
    bench.bind(tmp_path / "log.jsonl", clip="asr-only")
    try:
        col = _ledger(mod)
        eng, azure, _local = _wire(monkeypatch)

        s1 = _begin(eng)
        eng._awaiting[s1] = (_Segment(s1, 0.0, 1.0), 1.0, 1.0)
        eng._fallback_asr()
        azure._sink(s1, "old asr sentence", "ASR translation")
        _drain(eng)

        rec = bench.reconcile_mt(
            col.mt_ledger["mt_submit"],
            col.mt_ledger["mt_publish"],
            col.mt_ledger["mt_superseded"],
            col.mt_ledger["mt_reject"],
            duplicates=col.mt_ledger["mt_dup"],
            dropped=col.mt_ledger["mt_drop_stale"],
            call_failed=col.mt_ledger["mt_fail"],
        )
        assert rec["applicable"] is False, rec
        assert rec["unknown"] == 0, rec
        assert rec["submitted"] == 0 and rec["published"] == 0, rec
        assert len(col.asr_publishes) == 1
    finally:
        bench.close()
