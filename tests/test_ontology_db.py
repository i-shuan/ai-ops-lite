"""src/db.py 的 Ontology 快照表：ontology_edges 照寫不計分、唯一鍵、鄰居怎麼找、只讀有寫完的排程。
SQLite 預設；設 TEST_DATABASE_URL 就在真的 PostgreSQL 上跑同一批測試（tests/conftest.py 的 db_url）。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from src.db import Database

T0 = datetime(2026, 12, 17, 3, 0, tzinfo=timezone.utc)


@pytest.fixture
def db(db_url):
    d = Database(db_url)
    yield d
    d.close()


def edge(kind, a, b, key="", *, seen=1, both=1, first=T0, last=T0, detail=None):
    return {"kind": kind, "a": a, "b": b, "key": key, "detail": detail or {}, "first_seen": first, "last_seen": last,
            "runs_seen": seen, "runs_both_active": both}


def test_upsert_overwrites_the_same_edge_and_keeps_different_keys_apart(db):
    run = db.start_run(T0 - timedelta(hours=24), T0, T0)
    db.upsert_ontology_edges([edge("shared_key", "svc-a", "svc-b", "lot_id↔msg#p1", detail={"pattern": "AA999A"})], run)
    db.upsert_ontology_edges([edge("shared_key", "svc-a", "svc-b", "lot_id↔msg#p1", seen=2, both=3, last=T0 + timedelta(days=1)),
                              edge("shared_key", "svc-a", "svc-b", "eqp_id↔eqp")], run)
    rows = {e["key"]: e for e in db.all_ontology_edges()}
    assert set(rows) == {"lot_id↔msg#p1", "eqp_id↔eqp"}
    lot = rows["lot_id↔msg#p1"]
    assert (lot["runs_seen"], lot["runs_both_active"], lot["last_run_id"]) == (2, 3, run)
    assert lot["first_seen"] == T0.isoformat() and lot["last_seen"] == (T0 + timedelta(days=1)).isoformat()
    assert lot["detail"] == {}   # 照寫：這一次給的 detail 是空的就是空的，db 不合併


def test_detail_round_trips_as_json(db):
    run = db.start_run(T0, T0, T0)
    detail = {"key_fields": {"a": "lot_id", "b": "msg#p1"}, "pattern": "AA999A", "ratio": {"a_in_b": 0.97, "b_in_a": 0.41}}
    db.upsert_ontology_edges([edge("shared_key", "svc-a", "svc-b", "lot_id↔msg#p1", detail=detail)], run)
    assert db.all_ontology_edges()[0]["detail"] == detail


def test_neighbors_are_shared_keys_only_and_hosts_come_back_separately(db):
    """IPO-spec 第 9.11 節 A：同主機不是鄰居。hosted_on 不進 ontology_neighbors（也就不佔它的上限），另外由 hosted_on_edges 取。"""
    run = db.start_run(T0, T0, T0)
    db.upsert_ontology_edges([
        edge("hosted_on", "svc-a", "host-01"), edge("hosted_on", "svc-c", "host-01"), edge("hosted_on", "svc-x", "host-02"),
        edge("shared_key", "svc-a", "svc-b", "k"), edge("shared_key", "svc-x", "svc-y", "k"),
    ], run)
    got = {(e["kind"], e["a"], e["b"]) for e in db.ontology_neighbors(["svc-a"], 50)}
    assert got == {("shared_key", "svc-a", "svc-b")}                      # svc-c 只是同主機：不在這裡
    assert [(e["a"], e["b"]) for e in db.hosted_on_edges(["svc-a", "svc-b"])] == [("svc-a", "host-01")]
    assert db.hosted_on_edges([]) == []
    assert db.ontology_neighbors(["svc-b"], 50)[0]["a"] == "svc-a"   # shared_key 從 b 端也找得到
    assert db.ontology_neighbors([], 50) == []


def test_neighbors_are_ranked_by_active_ratio_then_recency_without_any_cutoff(db):
    run = db.start_run(T0, T0, T0)
    db.upsert_ontology_edges([
        edge("shared_key", "svc-a", "svc-low", "k", seen=1, both=10),
        edge("shared_key", "svc-a", "svc-old", "k", seen=5, both=5, last=T0),
        edge("shared_key", "svc-a", "svc-new", "k", seen=5, both=5, last=T0 + timedelta(days=1)),
        edge("shared_key", "svc-a", "svc-none", "k", seen=0, both=0),
    ], run)
    ranked = db.ontology_neighbors(["svc-a"], 50)
    assert [e["b"] for e in ranked] == ["svc-new", "svc-old", "svc-low", "svc-none"]   # 比例再低也列出，只是排後面
    assert ranked[2]["active_ratio"] == pytest.approx(0.1) and ranked[3]["active_ratio"] is None
    assert [e["b"] for e in db.ontology_neighbors(["svc-a"], 2)] == ["svc-new", "svc-old"]


def test_latest_run_ignores_a_run_that_never_finished(db):
    assert db.latest_run() is None
    first = db.start_run(T0 - timedelta(hours=24), T0, T0)
    db.finish_run(first, sampled={"svc-a": 2000}, silent=["svc-e"], failed={"svc-c": "GrafanaUnreachable"}, edges_written=3,
                  now=T0 + timedelta(minutes=5))
    db.start_run(T0, T0 + timedelta(hours=24), T0 + timedelta(days=1))   # 跑到一半掛了
    run = db.latest_run()
    assert run["id"] == first
    assert (run["sampled"], run["silent"], run["failed"], run["edges_written"]) == (
        {"svc-a": 2000}, ["svc-e"], {"svc-c": "GrafanaUnreachable"}, 3)
    assert run["window_start"] == (T0 - timedelta(hours=24)).isoformat()


def test_nothing_in_the_tables_is_deleted_by_writing(db):
    """跟 observed_calls 不同：快照的邊不因為久沒看到就被刪（CLAUDE.md Ontology 快照的規則 4）。"""
    old = db.start_run(T0, T0, T0)
    db.upsert_ontology_edges([edge("hosted_on", "svc-a", "host-01", last=T0 - timedelta(days=400))], old)
    db.upsert_ontology_edges([edge("hosted_on", "svc-b", "host-02", last=T0)], db.start_run(T0, T0, T0))
    assert len(db.all_ontology_edges()) == 2
    assert json.loads(json.dumps(db.all_ontology_edges()))   # 讀回來的都能序列化（給證據包用）
