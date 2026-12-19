"""人工覆寫檔 ontology-overrides.yaml（IPO-spec 第 9.11 節 B）：讀的時候疊上去（自動學到的 − block ＋ pin），每一輪重讀；
格式錯整份不套用；只影響查證範圍（關係、陪查、缺席），永遠不拿來合併事故（R2）；資料庫照舊只存自動學的。"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta

import pytest

from src import db as dbmod
from src import graph, overrides, rca, snapshot
from src.config import Settings
from tests.test_main import T0, rows, world  # noqa: F401（fixture）
from tests.test_scope import DAY1, DAY2, onto

PIN_CALL = {"type": "calls", "caller": "mq-broker", "callee": "pack-svc", "reason": "新系統還沒接 Trace", "added_at": "2026-12-19"}
PIN_KEY = {"type": "shared_key", "services": ["line-ctl", "new-pack"], "fields": {"line-ctl": "lot_id", "new-pack": "batch_no"},
           "reason": "新系統上線冷啟動", "added_at": date(2026, 12, 19)}   # YAML 不加引號的日期讀出來是 date


def call(caller, callee, source="service_graph"):
    return {"caller": caller, "callee": callee, "source": source, "kind": ""}


# ── 格式（嚴格：錯一處整份不收，一次列出全部的錯）──

def test_a_valid_file_parses_and_dates_come_back_as_text():
    got = overrides.parse({"block": [{"type": "shared_key", "services": ["a", "b"], "reason": "預設值 NONE"}], "pin": [PIN_CALL, PIN_KEY]})
    assert got.blocks == ({"type": "shared_key", "pair": frozenset({"a", "b"}), "reason": "預設值 NONE"},)
    assert got.pins[1]["note"] == {"reason": "新系統上線冷啟動", "added_at": "2026-12-19"}
    assert overrides.parse(None) == overrides.NONE and not overrides.NONE


def test_every_format_problem_is_listed_and_nothing_is_kept():
    bad = {"blok": [], "block": [{"type": "calls", "services": ["a"], "reason": "x"}, {"type": "hosted_on", "services": ["a", "h"], "reason": "x"}],
           "pin": [{"type": "calls", "caller": "a", "callee": "a", "reason": " ", "added_at": "昨天"},
                   {"type": "shared_key", "services": ["a", "b"], "fields": {"a": "lot_id"}, "reason": "x"},
                   {"type": "edge", "services": ["a", "b"], "reason": "x"}, {**PIN_CALL, "note": "多的鍵"}]}
    with pytest.raises(overrides.OverridesError) as e:
        overrides.parse(bad)
    text = str(e.value)
    for expected in ("不認得的鍵 'blok'", "block 第 1 項：services 要是兩個不同的系統名稱", "hosted_on 不開放覆寫", "reason 要寫原因",
                     "added_at 要是日期", "caller 跟 callee 是同一個系統", "pin 第 2 項：缺 added_at", "fields 要寫兩個系統各用哪個欄位",
                     "type 要是 shared_key 或 calls", "pin 第 4 項：不認得的鍵 'note'"):
        assert expected in text


def test_reading_an_empty_path_means_no_overrides_and_a_missing_file_is_an_error(tmp_path):
    assert overrides.read("") is overrides.NONE
    with pytest.raises(overrides.OverridesError, match="讀不到覆寫檔"):
        overrides.read(str(tmp_path / "nope.yaml"))
    broken = tmp_path / "broken.yaml"
    broken.write_text("pin: [\n", encoding="utf-8")
    with pytest.raises(overrides.OverridesError, match="不是合法的 YAML"):
        overrides.read(str(broken))


# ── 疊合（純函式）──

def test_calls_block_both_directions_and_every_source_and_pin_adds_a_manual_row_only_when_it_touches():
    hand = overrides.parse({"block": [{"type": "calls", "services": ["web", "api"], "reason": "假的"}], "pin": [PIN_CALL]})
    rows_ = [call("web", "api"), call("api", "web", "log"), call("web", "db")]
    assert overrides.calls(hand, ["web"], rows_) == [call("web", "db")]
    got = overrides.calls(hand, ["mq-broker"], [])
    assert got == [{"caller": "mq-broker", "callee": "pack-svc", "source": "manual", "kind": "",
                    "pinned": {"reason": "新系統還沒接 Trace", "added_at": "2026-12-19"}}]


def test_a_pin_that_was_already_learned_keeps_the_learned_rows_and_marks_them():
    hand = overrides.parse({"pin": [PIN_CALL]})
    got = overrides.calls(hand, ["mq-broker"], [call("mq-broker", "pack-svc", "trace")])
    assert got == [{**call("mq-broker", "pack-svc", "trace"), "pinned": {"reason": "新系統還沒接 Trace", "added_at": "2026-12-19"}}]


def test_block_wins_over_pin_for_the_same_pair():
    hand = overrides.parse({"block": [{"type": "calls", "services": ["pack-svc", "mq-broker"], "reason": "止血"}], "pin": [PIN_CALL]})
    assert overrides.calls(hand, ["mq-broker"], []) == []


def test_ontology_pins_are_shared_keys_with_fields_and_blocks_leave_hosts_alone():
    hand = overrides.parse({"block": [{"type": "shared_key", "services": ["web", "mes"], "reason": "User-Agent"}], "pin": [PIN_KEY]})
    edges = [onto("shared_key", "mes", "web", "ua↔ua"), onto("hosted_on", "web", "H")]
    got = overrides.ontology_edges(hand, ["web", "line-ctl"], edges)
    assert [(e["kind"], e["a"], e["b"]) for e in got] == [("hosted_on", "web", "H"), ("shared_key", "line-ctl", "new-pack")]
    assert got[1]["key"] == "lot_id↔batch_no" and got[1]["detail"] == {"key_fields": {"a": "lot_id", "b": "batch_no"}}


def test_a_pinned_shared_key_counts_as_established_and_carries_the_fields_6_4_needs():
    hand = overrides.parse({"pin": [PIN_KEY]})
    [mine], cut = graph.scope(["line-ctl"], [], overrides.ontology_edges(hand, ["line-ctl"], []), 5)
    assert mine["system"] == "new-pack" and cut == 0
    assert mine["via"] == [{"source": "shared_key", "key": "lot_id↔batch_no", "member": "line-ctl",
                            "fields": {"member": "lot_id", "neighbor": "batch_no"},
                            "pinned": {"reason": "新系統上線冷啟動", "added_at": "2026-12-19"}}]
    learned_but_new = {**onto("shared_key", "line-ctl", "new-pack", "lot_id↔LOT", established=False), "detail": {}}
    [both], _ = graph.scope(["line-ctl"], [], overrides.ontology_edges(hand, ["line-ctl"], [learned_but_new]), 5)
    assert both["via"][0]["key"] == "lot_id↔LOT" and "pinned" in both["via"][0]   # 自動學到的留著（還是候選），pin 讓它算數


def test_the_review_lists_pins_already_learned_and_blocks_that_match_nothing():
    hand = overrides.parse({"block": [{"type": "calls", "services": ["x", "y"], "reason": "舊的"},
                                      {"type": "shared_key", "services": ["a", "b"], "reason": "還在"}],
                            "pin": [PIN_CALL, PIN_KEY]})
    got = overrides.review(hand, [("mq-broker", "pack-svc")], [("a", "b", False), ("line-ctl", "new-pack", False)])
    assert got["pins_learned"] == [{"type": "calls", "caller": "mq-broker", "callee": "pack-svc", "reason": "新系統還沒接 Trace", "added_at": "2026-12-19"}]
    assert got["blocks_unmatched"] == [{"type": "calls", "services": ["x", "y"], "reason": "舊的"}]   # shared_key 那條對得到（候選也算）


def test_the_prompt_says_so_only_when_something_is_pinned():
    base = {"anomalies": [{"system": "mq-broker"}], "error_logs": [], "id_counts": {}, "timelines": [], "call_chains": [], "metrics": [], "notes": []}
    plain = rca.build_prompt({**base, "edges": [{"upstream": "db", "downstream": "mq-broker", "source": "trace"}]})
    assert "manual" not in plain and "覆寫檔" not in plain
    pinned = rca.build_prompt({**base, "edges": [{"upstream": "pack-svc", "downstream": "mq-broker", "source": "manual",
                                                  "pinned": {"reason": "r", "added_at": "2026-12-19"}}]})
    assert "人工在覆寫檔裡寫的" in pinned and "不代表這次有呼叫、有失敗" in pinned


# ── 整條流程 ──

def with_file(w, tmp_path, content):
    path = tmp_path / "ontology-overrides.yaml"
    path.write_text(content, encoding="utf-8")
    return replace(w.settings, ontology_overrides_file=str(path)), path


def test_a_pinned_quiet_system_is_checked_and_shown_as_hand_written(world, tmp_path):
    w = world
    settings, _ = with_file(w, tmp_path, json.dumps({"pin": [PIN_CALL]}, ensure_ascii=False))
    w.receive("firing_mq")
    out = w.run(64, settings=settings)
    assert out["status"] == "ok"
    prompt = w.llm_calls[-1]["messages"][1]["content"]
    assert '"source": "manual"' in prompt and "人工在覆寫檔裡寫的" in prompt
    assert '"system": "pack-svc"' in prompt.split("【3n.")[1]                        # 陪查鄰居也查了它
    assert any("pack-svc" in q for q in w.fake.queries(""))
    assert not [r for r in rows(w, dbmod.calls) if "pack-svc" in (r["caller"], r["callee"])]   # 資料庫照舊只有自動學的


def test_a_broken_file_is_not_applied_and_the_round_says_so(world, tmp_path):
    w = world
    settings, _ = with_file(w, tmp_path, "pin:\n  - type: calls\n    caller: mq-broker\n    callee: pack-svc\n")   # 缺 reason、added_at
    w.receive("firing_mq")
    out = w.run(64, settings=settings)
    assert out["status"] == "degraded" and any("覆寫檔這一輪沒有套用" in e and "缺 reason" in e for e in out["errors"])
    assert "pack-svc" not in w.llm_calls[-1]["messages"][1]["content"]


def test_the_file_is_read_again_every_round_without_a_restart(world, tmp_path):
    w = world
    settings, path = with_file(w, tmp_path, "")
    w.receive("firing_mq")
    w.run(64, settings=settings)
    assert "pack-svc" not in w.llm_calls[-1]["messages"][1]["content"]
    path.write_text(json.dumps({"pin": [PIN_CALL]}, ensure_ascii=False), encoding="utf-8")
    w.receive("firing_cim")                                                       # 成員變了，重新分析
    w.run(124, settings=settings)
    assert "pack-svc" in w.llm_calls[-1]["messages"][1]["content"]


def test_r2_a_pin_between_two_alerting_systems_never_merges_them(world, tmp_path):
    w = world
    w.fake.service_graph = []
    w.fake.logs = [r for r in w.fake.logs if "mq" not in str(r.get("_msg", "")).lower()]   # 拿掉錯誤日誌指名（合法的合併理由）
    pin = {"type": "calls", "caller": "cim-eap", "callee": "mq-broker", "reason": "r", "added_at": "2026-12-19"}
    settings, _ = with_file(w, tmp_path, json.dumps({"pin": [pin]}, ensure_ascii=False))
    w.receive("firing_mq", "firing_cim")
    out = w.run(64, settings=settings)
    assert out["open_incidents"] == 2
    assert sorted(json.loads(r["services"]) for r in rows(w, dbmod.incidents)) == [["cim-eap"], ["mq-broker"]]


def test_the_snapshot_writes_the_review_into_ontology_runs(db_url, tmp_path):
    path = tmp_path / "o.yaml"
    path.write_text(json.dumps({"pin": [PIN_CALL]}, ensure_ascii=False), encoding="utf-8")
    settings = Settings(grafana_url="http://g", grafana_token="t", webhook_token="w", database_url=db_url, ontology_overrides_file=str(path))
    d = dbmod.Database(db_url)
    try:
        d.record_calls([("mq-broker", "pack-svc")], "trace", T0, 30)
        assert snapshot._review_overrides(settings, d)["pins_learned"][0]["callee"] == "pack-svc"
        path.write_text("pin: 3\n", encoding="utf-8")
        assert "pin 要是清單" in snapshot._review_overrides(settings, d)["error"]
        assert snapshot._review_overrides(replace(settings, ontology_overrides_file=""), d) is None
        run = d.start_run(T0 - timedelta(days=1), T0, T0)
        d.finish_run(run, sampled={}, silent=[], failed={}, edges_written=0, now=T0, overrides={"pins_learned": [], "blocks_unmatched": []})
        assert d.latest_run()["overrides"] == {"pins_learned": [], "blocks_unmatched": []}
    finally:
        d.close()
