"""src/snapshot.py 一次排程：經假的 Grafana（tests/logsql.py 照 LogsQL 真的去篩）抽樣、反查、計分、寫 ontology_edges／ontology_runs。
資料是這裡寫的日誌列（VictoriaLogs 回的那種形狀）；查詢語法跟真的 VictoriaLogs 有沒有一樣由 test_grafana.py 對著錄下來的回應把關。"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from src import ontology, snapshot
from src.config import Settings
from src.db import Database
from src.grafana import Grafana, GrafanaUnreachable
from src.logs import LogFields, VictoriaLogs
from tests.conftest import FakeGrafana

NOW = datetime(2026, 12, 17, 3, 0, tzinfo=timezone.utc)
LOTS = [f"LOT{n:04d}" for n in range(30)]
SETTINGS = replace(Settings(grafana_url="http://grafana.test", grafana_token="t", webhook_token="w"),
                   ontology_window_hours=48, ontology_sample_size=500, ontology_max_keys=5, ontology_max_values_per_key=20)


def stamp(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def rows(day: datetime, *, with_svc: bool = True) -> list[dict]:
    """gw 把批號寫在 lot_id 欄位；svc 只寫在訊息文字裡；web 跟 gw 在同一台主機、沒有批號。"""
    out = []
    for i, lot in enumerate(LOTS):
        t = day - timedelta(hours=2, minutes=i)
        out.append({"_time": stamp(t), "_msg": "dispatch accepted", "service.name": "gw", "lot_id": lot, "host.name": "host-01"})
        out.append({"_time": stamp(t + timedelta(seconds=30)), "_msg": "dispatch done", "service.name": "gw", "lot_id": lot,
                    "host.name": "host-01"})
        if with_svc:
            out.append({"_time": stamp(t + timedelta(seconds=10)), "_msg": f"recipe check passed lot {lot} chamber A",
                        "service.name": "svc", "host.name": "host-02"})
        out.append({"_time": stamp(t + timedelta(seconds=5)), "_msg": "GET /portal/home 200", "service.name": "web", "host.name": "host-01"})
    return out


def store(data: list[dict]) -> VictoriaLogs:
    fake = FakeGrafana(shift=timedelta(0))
    fake.logs = data
    return VictoriaLogs(Grafana("http://grafana.test", "t", transport=fake.transport, retries=0), "vl", LogFields())


@pytest.fixture
def db(db_url):
    d = Database(db_url)
    yield d
    d.close()


def shared(db: Database) -> dict:
    return {(e["a"], e["b"], e["key"]): e for e in db.all_ontology_edges() if e["kind"] == "shared_key"}


def test_one_run_finds_a_key_in_another_services_message_text_and_the_hosts(db):
    run = snapshot.run(SETTINGS, now=NOW, logs=store(rows(NOW)), db=db)
    assert run["sampled"] == {"gw": 60, "svc": 30, "web": 30} and run["silent"] == [] and run["failed"] == {}
    edge = shared(db)[("gw", "svc", "lot_id↔_msg")]
    assert edge["detail"]["ratio"] == {"a_in_b": 1.0} and edge["detail"]["key_fields"] == {"a": "lot_id", "b": "_msg"}
    assert (edge["runs_seen"], edge["runs_both_active"], ontology.status(edge)) == (1, 1, "候選")
    hosted = {(e["a"], e["b"]) for e in db.all_ontology_edges() if e["kind"] == "hosted_on"}
    assert hosted == {("gw", "host-01"), ("web", "host-01"), ("svc", "host-02")}
    assert not any(("gw", "web") == k[:2] for k in shared(db))   # web 沒有批號：不會因為同主機就多一條 shared_key
    dumped = json.dumps(db.all_ontology_edges(), ensure_ascii=False) + json.dumps(db.latest_run(), ensure_ascii=False)
    assert not any(lot in dumped for lot in LOTS)                 # 資料庫裡沒有任何一個批號（規則 1）
    assert db.latest_run()["id"] == run["id"] and db.latest_run()["edges_written"] == run["edges_written"] > 0


def test_seen_again_the_next_day_is_established_and_a_silent_service_is_frozen(db):
    snapshot.run(SETTINGS, now=NOW, logs=store(rows(NOW)), db=db)
    next_day = NOW + timedelta(days=1)
    snapshot.run(SETTINGS, now=next_day, logs=store(rows(next_day)), db=db)
    edge = shared(db)[("gw", "svc", "lot_id↔_msg")]
    assert (edge["runs_seen"], edge["runs_both_active"], ontology.status(edge)) == (2, 2, "確立")

    day3 = NOW + timedelta(days=2)
    run = snapshot.run(replace(SETTINGS, ontology_window_hours=12), now=day3, logs=store(rows(day3, with_svc=False)), db=db)
    assert "svc" not in run["sampled"]                            # 時間窗內完全沒日誌的系統不會被列出來，也就不會被計分
    after = shared(db)[("gw", "svc", "lot_id↔_msg")]
    assert (after["runs_seen"], after["runs_both_active"]) == (2, 2)   # 凍結：不扣分、不刪


class Unreachable:
    """包一層真的 LogStore：第 n 次反查起丟 GrafanaUnreachable（模擬中途連不上）。"""

    def __init__(self, inner: VictoriaLogs, fail_from: int):
        self.inner, self.fail_from, self.calls = inner, fail_from, 0

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def count_values(self, *args, **kwargs):
        self.calls += 1
        if self.calls >= self.fail_from:
            raise GrafanaUnreachable("Grafana 連不上（測試）")
        return self.inner.count_values(*args, **kwargs)


def test_unreachable_midway_stops_querying_keeps_what_was_done_and_records_the_rest(db):
    logs = Unreachable(store(rows(NOW)), fail_from=2)
    run = snapshot.run(SETTINGS, now=NOW, logs=logs, db=db)
    assert logs.calls == 2                                        # 連不上之後就不再發查詢
    assert run["failed"] and set(run["failed"].values()) == {"GrafanaUnreachable"}
    assert db.latest_run()["id"] == run["id"]                     # 照樣寫完 ontology_runs
    assert {e["kind"] for e in db.all_ontology_edges()} >= {"hosted_on"}


def test_listing_or_sampling_failure_finishes_the_run_without_scoring(db):
    class Down:
        def services(self, *a):
            raise GrafanaUnreachable("Grafana 連不上（測試）")
    run = snapshot.run(SETTINGS, now=NOW, logs=Down(), db=db)
    assert run["failed"] == {"*": "GrafanaUnreachable"} and run["edges_written"] == 0
    assert db.latest_run()["id"] == run["id"] and db.all_ontology_edges() == []
