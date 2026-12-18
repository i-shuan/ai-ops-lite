"""src/ontology.py 的快照計分（純函式）：候選／確立、靜默凍結、沒比到不算分母、兩端照字母序、不留原始值。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from src import ontology

DAY1 = datetime(2026, 12, 17, 3, 0, tzinfo=timezone.utc)
DAY2 = DAY1 + timedelta(days=1)


def test_seen_once_is_a_candidate_and_twice_on_different_days_is_established():
    first = ontology.score(None, seen=True, both_active=True, now=DAY1, detail={"x": 1})
    assert (first["runs_seen"], first["runs_both_active"]) == (1, 1) and ontology.status(first) == "候選"
    same_day = ontology.score(first, seen=True, both_active=True, now=DAY1 + timedelta(hours=2))
    assert same_day["runs_seen"] == 2 and ontology.status(same_day) == "候選"   # 同一天重跑兩次還是候選
    next_day = ontology.score(first, seen=True, both_active=True, now=DAY2)
    assert ontology.status(next_day) == "確立"
    assert ontology.status({**next_day, "first_seen": DAY1.isoformat(), "last_seen": DAY2.isoformat()}) == "確立"   # 資料庫讀回來是字串


def test_silent_or_unchecked_edges_are_frozen_and_unseen_only_grows_the_denominator():
    edge = {"detail": {}, "first_seen": DAY1, "last_seen": DAY1, "runs_seen": 3, "runs_both_active": 4}
    assert ontology.score(edge, seen=False, both_active=False, now=DAY2) is edge              # 凍結：不扣分、不刪
    missed = ontology.score(edge, seen=False, both_active=True, now=DAY2)
    assert (missed["runs_seen"], missed["runs_both_active"], missed["last_seen"]) == (3, 5, DAY1)
    assert ontology.score(None, seen=False, both_active=True, now=DAY2) is None               # 新的又沒看到：不寫


def test_score_run_only_touches_edges_that_were_really_compared():
    existing = [{"kind": "shared_key", "a": "a", "b": "b", "key": "k↔k", "detail": {}, "first_seen": DAY1, "last_seen": DAY1,
                 "runs_seen": 1, "runs_both_active": 1},
                {"kind": "shared_key", "a": "a", "b": "c", "key": "k↔k", "detail": {}, "first_seen": DAY1, "last_seen": DAY1,
                 "runs_seen": 1, "runs_both_active": 1}]
    new = {"kind": "hosted_on", "a": "a", "b": "host-1", "key": "", "detail": {"records": 5}}
    rows = ontology.score_run(existing, [new], {("shared_key", "a", "b", "k↔k")}, DAY2)
    got = {(r["kind"], r["b"]): (r["runs_seen"], r["runs_both_active"]) for r in rows}
    assert got == {("shared_key", "b"): (1, 2), ("hosted_on", "host-1"): (1, 1)}   # a↔c 這次沒比到：不在回傳裡（不動）


def test_shared_key_edges_are_ordered_and_both_directions_merge():
    fwd = ontology.shared_key_edge("gw", "lot_id", "svc", "_msg", found=27, checked=30, pattern="AAA9999")
    back = ontology.shared_key_edge("svc", "_msg", "gw", "lot_id", found=3, checked=10, pattern="")
    assert (fwd["a"], fwd["b"], fwd["key"]) == (back["a"], back["b"], back["key"]) == ("gw", "svc", "lot_id↔_msg")
    [row] = ontology.score_run([], [fwd, back], set(), DAY1)
    assert row["detail"]["ratio"] == {"a_in_b": 0.9, "b_in_a": 0.3}
    assert row["detail"]["values_checked"] == {"a": 30, "b": 10}
    swapped = ontology.shared_key_edge("zz", "id", "aa", "ref", found=5, checked=5, pattern="9")
    assert (swapped["a"], swapped["b"], swapped["key"], swapped["detail"]["ratio"]) == ("aa", "zz", "ref↔id", {"b_in_a": 1.0})
    assert ontology.is_seen(ontology.MIN_SHARED_VALUES) and not ontology.is_seen(ontology.MIN_SHARED_VALUES - 1)


def test_hosted_on_takes_the_first_host_field_of_each_row_and_keeps_the_host_ips():
    rows = {"web": [{"host.name": "h1", "s-ip": "10.0.0.1"}, {"s-ip": "10.0.0.2"}, {"message": "no host"},
                    {"host.name": "h1", "host.ip": '["10.0.0.1","::ffff:10.0.0.9"]'}]}   # VictoriaLogs 把陣列存成 JSON 字串
    assert ontology.hosted_on(rows) == {("web", "h1"): {"records": 2, "ips": ["10.0.0.1", "10.0.0.9"]},
                                        ("web", "10.0.0.2"): {"records": 1, "ips": ["10.0.0.2"]}}


def test_addresses_are_written_the_same_way_before_comparing():
    assert [ontology.address(v) for v in ("10.0.0.5:51234", "[2001:db8::1]:443", "::FFFF:10.0.0.5", " HOST-01 ", "host-01:8080")] == \
        ["10.0.0.5", "2001:db8::1", "10.0.0.5", "host-01", "host-01"]


def test_ip_owners_maps_host_names_and_ips_to_every_service_living_there():
    hosted = [{"a": "web", "b": "H1", "detail": {"ips": ["10.0.0.1"]}}, {"a": "api", "b": "h1", "detail": {"ips": ["10.0.0.1"]}},
              {"a": "db", "b": "10.0.0.7", "detail": {}}]
    assert ontology.ip_owners(hosted) == {"h1": {"web", "api"}, "10.0.0.1": {"web", "api"}, "10.0.0.7": {"db"}}


def test_candidates_keep_values_in_memory_only_and_mark_structured_fields():
    start = datetime(2026, 12, 17, 1, 0, tzinfo=timezone.utc)
    rows = {"gw": [{"_time": (start + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ"), "_msg": f"dispatch done step {i % 3}",
                    "service.name": "gw", "lot_id": f"LOT{i // 2:04d}"} for i in range(60)]}
    sources = ontology.sources_from_rows(rows, skip=("service.name",))
    [cand] = [c for c in ontology.candidates(sources, {"gw": {"lot_id", "_time", "_msg", "service.name"}}, max_keys=5, max_values=7)
              if c["field"] == "lot_id"]
    assert cand["structured"] and cand["pattern"] == "AAA9{4}" and len(cand["values"]) == 7
    edge = ontology.shared_key_edge("gw", "lot_id", "svc", "_msg", found=7, checked=7, pattern=cand["pattern"])
    assert not any(value in json.dumps(edge, ensure_ascii=False) for value in cand["values"])   # 邊裡沒有任何一個原始值
