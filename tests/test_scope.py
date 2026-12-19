"""查證範圍（IPO-spec 第 9.2 節，6.2）：告警系統之外，順便查哪幾個沒有告警的系統（陪查鄰居），以及它們怎麼進證據、怎麼評等級。
R2 鎖死：hosted_on／shared_key／access_log 只拿來決定「要不要順便查」，永遠不拿來合併事故。"""
from __future__ import annotations

import json
from datetime import timedelta

from src import db as dbmod
from src import graph, rca, report
from src.evidence import evidence_grade
from src.logs import LogFields
from tests.test_main import T0, rows, world  # noqa: F401  world 是 fixture

DAY1, DAY2 = "2026-11-01T00:00:00+00:00", "2026-11-02T00:00:00+00:00"


def onto(kind, a, b, key="", *, established=True):
    """一條 Ontology 邊（db.ontology_neighbors 的形狀）。確立 = 不同天看過兩次。"""
    return {"kind": kind, "a": a, "b": b, "key": key, "first_seen": DAY1, "last_seen": DAY2 if established else DAY1,
            "runs_seen": 2 if established else 1, "runs_both_active": 2}


def call(caller, callee, hops=None, source="service_graph"):
    return {"caller": caller, "callee": callee, "source": source, **({"hops": hops} if hops else {})}


# ── graph.scope（純函式）──

def test_scope_orders_one_hop_then_two_hops_then_shared_key_then_same_host_and_skips_the_alerting_systems():
    relations = [call("web", "api", 1), call("api", "db", 2)]
    edges = [onto("hosted_on", "web", "HOST1"), onto("hosted_on", "site-x", "HOST1"), onto("shared_key", "web", "mes", "lot_id↔lot_id")]
    got, cut = graph.scope(["web"], relations, edges, 10)
    assert [n["system"] for n in got] == ["api", "db", "mes", "site-x"] and cut == 0
    assert got[2]["via"] == [{"source": "shared_key", "key": "lot_id↔lot_id", "member": "web", "fields": {"member": "lot_id", "neighbor": "lot_id"}}]
    assert got[3]["via"] == [{"source": "hosted_on", "host": "HOST1"}]


def test_scope_cuts_from_the_end_so_same_host_neighbors_go_first_and_says_how_many():
    relations = [call("web", "api", 1)]
    same_host = [onto("hosted_on", "web", "IIS1")] + [onto("hosted_on", f"site-{i}", "IIS1") for i in range(12)]
    got, cut = graph.scope(["web"], relations, same_host, 5)
    assert [n["system"] for n in got] == ["api", "site-0", "site-1", "site-2", "site-3"] and cut == 8


def test_a_neighbor_reached_several_ways_keeps_every_reason_and_its_best_rank():
    got, _ = graph.scope(["web"], [call("web", "mes", 1)], [onto("shared_key", "mes", "web", "lot_id↔LOT"),
                                                            onto("hosted_on", "web", "H"), onto("hosted_on", "mes", "H")], 5)
    assert got == [{"system": "mes", "via": [{"source": "service_graph", "hops": 1},
                                             {"source": "shared_key", "key": "lot_id↔LOT", "member": "web", "fields": {"member": "LOT", "neighbor": "lot_id"}},
                                             {"source": "hosted_on", "host": "H"}]}]


def test_candidate_ontology_edges_never_widen_the_scope():
    """候選的邊（只看過一次、或兩次都在同一天）可能還是雜訊（例如同主機的 User-Agent 被當成業務鍵）：不拿來擴大查詢。"""
    got, cut = graph.scope(["web"], [], [onto("shared_key", "web", "mes", "ua↔ua", established=False),
                                          onto("hosted_on", "web", "H", established=False),
                                          onto("hosted_on", "other", "H", established=False)], 5)
    assert (got, cut) == ([], 0)


def test_scope_is_off_at_zero_and_case_rows_without_hops_count_as_one_hop_when_they_touch_an_alert():
    assert graph.scope(["web"], [call("web", "api", 1)], [], 0) == ([], 0)
    got, _ = graph.scope(["web"], [{"caller": "web", "callee": "api"}, {"caller": "api", "callee": "db"}], [], 5)   # 評估案例的列
    assert got == [{"system": "api", "via": [{"source": "observed", "hops": 1}]},
                   {"system": "db", "via": [{"source": "observed", "hops": 2}]}]


# ── 依據等級：鄰居自己的事實算數，只因為關係被拉進來的不算 ──

def evidence_with(neighbors):
    return {"anomalies": [{"system": "web"}], "edges": [], "error_logs": [], "error_patterns": [], "id_counts": {}, "notes": [],
            "neighbors": neighbors}


def pattern(system, example, new):
    return {"system": system, "pattern": example, "example": example, "during": 5, "before": 0 if new else 40, "new": new}


def test_a_neighbors_own_new_error_is_direct_a_usual_one_is_indirect_and_none_is_inference():
    ev = evidence_with([
        {"system": "pricing", "via": [{"source": "observed", "hops": 1}], "error_patterns": [pattern("pricing", "Login failed: password expired", True)]},
        {"system": "audit", "via": [{"source": "observed", "hops": 1}], "error_patterns": [pattern("audit", "audit queue slow", False)]},
        {"system": "cache", "via": [{"source": "hosted_on", "host": "H"}], "error_patterns": []},
    ])
    assert [evidence_grade(s, ev) for s in ("pricing", "audit", "cache")] == ["direct", "indirect", "inference"]


def test_a_neighbor_naming_another_system_in_its_error_counts_as_being_named():
    ev = evidence_with([{"system": "pricing", "via": [], "error_patterns": [pattern("pricing", "cannot reach billing-db:1433", False)]}])
    assert evidence_grade("billing-db", ev) == "direct"


def test_the_prompt_marks_neighbors_as_not_alerting_and_hides_the_internal_pattern():
    ev = evidence_with([{"system": "pricing", "via": [{"source": "shared_key", "key": "lot_id↔lot_id"}],
                         "error_patterns": [{**pattern("pricing", "Login failed for user *", True), "example": "Login failed for user 'x'"}]}])
    prompt = rca.build_prompt({**ev, "timelines": [], "call_chains": [], "metrics": []})
    assert "【3n. 陪查鄰居" in prompt and "沒有告警" in prompt and "lot_id↔lot_id" in prompt
    assert "Login failed for user *" not in prompt                                   # 樣板不給模型看（會被照抄）
    assert rca.Grounding.of(ev).has("pricing")                                       # 程式查過的鄰居算有憑據


def test_overview_counts_neighbors_and_reports_a_failed_lookup():
    base = {**evidence_with([{"system": "a", "via": [], "error_patterns": [pattern("a", "x", True)]},
                             {"system": "b", "via": [], "error_patterns": []}]), "timelines": []}
    have = report.overview({**base, "sources": {"neighbors": "ok"}}, LogFields(), ("ERROR",))["have"]
    assert "陪查鄰居 2 個（1 個這段時間有錯誤）" in have
    failed = report.overview({**base, "sources": {"neighbors": "failed"}}, LogFields(), ("ERROR",))["failed"]
    assert [name for name, _why in failed] == ["陪查鄰居"]


# ── 整條流程：鄰居的查詢排在告警系統之後；R2 鎖死 ──

def test_a_lone_alert_gets_its_quiet_neighbors_checked_after_its_own_evidence(world):
    w = world
    w.receive("firing_mq")                     # 只有 mq-broker 告警；service graph 上 cim-eap 呼叫它、amhs-mcs 再呼叫 cim-eap
    out = w.run(64)
    assert out["status"] == "ok"
    prompt = w.llm_calls[-1]["messages"][1]["content"]
    assert "【3n. 陪查鄰居" in prompt and '"system": "cim-eap"' in prompt and '"system": "amhs-mcs"' in prompt
    searches = w.fake.queries("sort by (_time) desc")
    assert '"mq-broker"' in searches[0] and '"mq-broker"' not in searches[-1]  # 先查告警系統，鄰居排在後面、而且不含告警系統


def test_r2_shared_key_same_host_and_access_log_never_merge_two_alerting_systems(world):
    """兩個系統都在告警，之間只有 shared_key、hosted_on、access_log（沒有失敗的呼叫、沒有錯誤指名）→ 各開一張事故。"""
    w = world
    w.fake.service_graph = []                  # 這段時間 service graph 上沒有它們之間的失敗呼叫
    db = dbmod.Database(w.settings.database_url)
    run = db.start_run(T0 - timedelta(days=2), T0 - timedelta(days=1), T0)
    db.upsert_ontology_edges([onto("shared_key", "cim-eap", "mq-broker", "lot_id↔lot_id"),
                              onto("hosted_on", "cim-eap", "HOST1"), onto("hosted_on", "mq-broker", "HOST1")], run)
    db.record_calls([("cim-eap", "mq-broker")], "access_log", T0, w.settings.graph_retention_days)
    db.close()
    w.fake.logs = [row for row in w.fake.logs if "mq" not in str(row.get("_msg", "")).lower()]   # 拿掉錯誤日誌指名（那是合法的合併理由）
    w.receive("firing_mq", "firing_cim")
    out = w.run(64)
    assert out["open_incidents"] == 2
    assert sorted(json.loads(r["services"]) for r in rows(w, dbmod.incidents)) == [["cim-eap"], ["mq-broker"]]


def test_a_shared_key_neighbor_carries_which_field_to_check_on_each_side_and_the_usual_ratio():
    """缺席證據（6.4）要知道兩邊各查哪個欄位：a、b 照字母序排，告警系統可能在任一端。比例取「告警系統的值在鄰居裡」那個方向。"""
    edge = {**onto("shared_key", "line-ctl", "pack-svc", "lot_id↔LOT"),
            "detail": {"key_fields": {"a": "lot_id", "b": "LOT"}, "ratio": {"a_in_b": 0.92, "b_in_a": 0.5}}}
    [mine], _ = graph.scope(["line-ctl"], [], [edge], 5)
    assert mine["via"] == [{"source": "shared_key", "key": "lot_id↔LOT", "member": "line-ctl",
                            "fields": {"member": "lot_id", "neighbor": "LOT"}, "ratio": 0.92}]
    [theirs], _ = graph.scope(["pack-svc"], [], [edge], 5)
    assert theirs["via"][0]["fields"] == {"member": "LOT", "neighbor": "lot_id"} and theirs["via"][0]["ratio"] == 0.5
