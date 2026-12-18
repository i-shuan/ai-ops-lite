"""src/snapshot.py 一次排程：經假的 Grafana（tools/sandbox/logsql.py 照 LogsQL 真的去篩）抽樣、反查、計分、寫 ontology_edges／ontology_runs。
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


def access_rows(day: datetime, *, gw_host: str = "host-01", gw_ip: str = "10.0.0.1", newcomer: bool = False) -> list[dict]:
    """svc 的存取日誌寫著來源位址：gw 的主機 IP、一台跑兩個服務的主機、一台沒送日誌的負載平衡器。"""
    out = []
    for i in range(12):
        t = stamp(day - timedelta(hours=1, minutes=i))
        out += [{"_time": t, "_msg": "dispatch sent", "service.name": "gw", "host.name": gw_host, "host.ip": gw_ip},
                {"_time": t, "_msg": "GET /home 200", "service.name": "web", "host.name": "host-03", "host.ip": "10.0.0.3"},
                {"_time": t, "_msg": "GET /api 200", "service.name": "api", "host.name": "host-03", "host.ip": "10.0.0.3"},
                {"_time": t, "_msg": "POST /recipe 200", "service.name": "svc", "host.name": "host-02", "host.ip": "10.0.0.2",
                 "client.address": ["10.0.0.1:50123", "10.0.0.3", "10.9.9.9", "10.0.0.2"][i % 4]}]
        if newcomer:
            out.append({"_time": t, "_msg": "batch start", "service.name": "batch", "host.name": "host-01", "host.ip": "10.0.0.1"})
    return out


def test_access_logs_become_calls_only_when_the_source_address_has_exactly_one_owner(db):
    run = snapshot.run(SETTINGS, now=NOW, logs=store(access_rows(NOW)), db=db)
    calls = db.calls_touching(["svc"], NOW, SETTINGS.graph_retention_days, 50)
    assert [(c["caller"], c["callee"], c["source"]) for c in calls] == [("gw", "svc", "access_log")]
    assert run["access_log"] == {"svc": {"matched": 3, "self": 3, "ambiguous": 3, "no_owner": 3}}
    assert db.latest_run()["access_log"] == run["access_log"]
    hosted = {e["a"]: e["detail"]["ips"] for e in db.all_ontology_edges() if e["kind"] == "hosted_on"}
    assert hosted["gw"] == ["10.0.0.1"]                                   # 主機 IP 記在 hosted_on 的 detail
    assert not any("client.address" in e["key"] for e in db.all_ontology_edges())   # 來源位址不當業務鍵


def test_a_service_that_moved_hosts_no_longer_owns_its_old_address(db):
    snapshot.run(SETTINGS, now=NOW, logs=store(access_rows(NOW)), db=db)
    next_day = NOW + timedelta(days=1)
    # gw 搬到 host-05；舊的 10.0.0.1 現在住著 batch。用最新看到的主機，所以 10.0.0.1 只對到 batch，不會變成「分不出是誰」
    snapshot.run(SETTINGS, now=next_day, logs=store(access_rows(next_day, gw_host="host-05", gw_ip="10.0.0.5", newcomer=True)), db=db)
    calls = {(c["caller"], c["source"]): c["times"] for c in db.calls_touching(["svc"], next_day, SETTINGS.graph_retention_days, 50)}
    assert calls == {("gw", "access_log"): 1, ("batch", "access_log"): 1}


def test_access_log_learning_is_off_without_the_field_or_with_relations_turned_off(db):
    for settings in (replace(SETTINGS, log_fields=LogFields(client_address="")), replace(SETTINGS, graph_retention_days=0)):
        run = snapshot.run(settings, now=NOW, logs=store(access_rows(NOW)), db=db)
        assert run["access_log"] == {} and db.calls_touching(["svc"], NOW, 30, 50) == []


# ── service graph：一直沒出事的系統也記得到 ──

def test_the_run_also_records_who_calls_whom_from_the_service_graph(db):
    """事故的一輪只在有告警時讀 service graph；快照每天讀一次，平常健康的系統也進得了 observed_calls。
    VictoriaTraces（/api/dependencies）與 Tempo（存在指標資料源）兩種都走同一條路；查不動只是這次沒有，日誌的部分照跑。"""
    fake = FakeGrafana(shift=timedelta(0))
    fake.dependencies = [("web", "gw"), ("gw", "svc")]
    grafana = Grafana("http://grafana.test", "t", transport=fake.transport, retries=0)
    vt = replace(SETTINGS, traces_type="victoriatraces", traces_datasource_uid="vt-uid")
    run = snapshot.run(vt, now=NOW, logs=store(rows(NOW)), db=db, grafana=grafana)
    calls = {(c["caller"], c["callee"], c["source"]) for c in db.calls_touching(["gw"], NOW, vt.graph_retention_days, 50)}
    assert calls == {("web", "gw", "service_graph"), ("gw", "svc", "service_graph")}
    assert run["failed"] == {} and run["sampled"] == {"gw": 60, "svc": 30, "web": 30}
    assert fake.dependency_requests[0].url.params["lookback"] == str(24 * 60 * 60_000)   # 時間窗 48 小時，查詢最長看一天

    fake.service_graph = [("svc", "mq", 10, 0)]
    tempo = replace(SETTINGS, traces_type="tempo", traces_datasource_uid="tempo-uid", service_graph_datasource_uid="vm-uid")
    snapshot.run(tempo, now=NOW + timedelta(days=1), logs=store(rows(NOW)), db=db, grafana=grafana)
    assert ("svc", "mq", "service_graph") in {(c["caller"], c["callee"], c["source"])
                                              for c in db.calls_touching(["svc"], NOW + timedelta(days=1), 30, 50)}


def test_service_graph_off_or_unreadable_does_not_touch_the_rest_of_the_run(db):
    fake = FakeGrafana(shift=timedelta(0))
    fake.dependencies = [("web", "gw")]
    fake.fail = {"/api/datasources/proxy/uid/vt-uid"}
    grafana = Grafana("http://grafana.test", "t", transport=fake.transport, retries=0)
    vt = replace(SETTINGS, traces_type="victoriatraces", traces_datasource_uid="vt-uid")
    run = snapshot.run(vt, now=NOW, logs=store(rows(NOW)), db=db, grafana=grafana)        # 查不動：只是這次沒有
    assert db.calls_touching(["gw"], NOW, 30, 50) == [] and run["edges_written"] > 0 and run["failed"] == {}
    fake.fail = set()
    snapshot.run(replace(vt, graph_retention_days=0), now=NOW, logs=store(rows(NOW)), db=db, grafana=grafana)   # 關係整個關掉：不讀
    snapshot.run(replace(SETTINGS, traces_datasource_uid=""), now=NOW, logs=store(rows(NOW)), db=db, grafana=grafana)   # 沒接 Trace
    assert db.calls_touching(["gw"], NOW, 30, 50) == []
