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

def test_scope_orders_one_hop_then_two_hops_then_shared_key_and_skips_the_alerting_systems():
    relations = [call("web", "api", 1), call("api", "db", 2)]
    edges = [onto("hosted_on", "web", "HOST1"), onto("hosted_on", "site-x", "HOST1"), onto("shared_key", "web", "mes", "lot_id↔lot_id")]
    got, cut = graph.scope(["web"], relations, edges, 10)
    assert [n["system"] for n in got] == ["api", "db", "mes"] and cut == 0        # site-x 只是同主機：不是鄰居
    assert got[2]["via"] == [{"source": "shared_key", "key": "lot_id↔lot_id", "member": "web", "fields": {"member": "lot_id", "neighbor": "lot_id"}}]


def test_a_crowded_host_adds_no_neighbors_and_takes_none_of_the_limit():
    """一台 IIS 掛 12 個站（IPO-spec 第 9.11 節 A）：同主機的站不會被拉進來，也不佔上限、不算被截掉。"""
    relations = [call("web", "api", 1)]
    same_host = [onto("hosted_on", "web", "IIS1")] + [onto("hosted_on", f"site-{i}", "IIS1") for i in range(12)]
    got, cut = graph.scope(["web"], relations, same_host, 5)
    assert [n["system"] for n in got] == ["api"] and cut == 0


def test_a_neighbor_reached_several_ways_keeps_every_reason_and_its_best_rank():
    got, _ = graph.scope(["web"], [call("web", "mes", 1)], [onto("shared_key", "mes", "web", "lot_id↔LOT"),
                                                            onto("hosted_on", "web", "H"), onto("hosted_on", "mes", "H")], 5)
    assert got == [{"system": "mes", "via": [{"source": "service_graph", "hops": 1},
                                             {"source": "shared_key", "key": "lot_id↔LOT", "member": "web", "fields": {"member": "LOT", "neighbor": "lot_id"}}]}]


# ── 主機是標籤（graph.host_labels、report.shared_hosts）──

def hosted(system, host, last, *, established=False):
    return {"kind": "hosted_on", "a": system, "b": host, "key": "", "first_seen": DAY1 if established else last,
            "last_seen": last, "runs_seen": 2 if established else 1, "runs_both_active": 2}


def test_host_labels_take_the_hosts_of_the_latest_snapshot_only_and_need_no_establishment():
    edges = [hosted("web", "OLD-IIS", DAY1, established=True),               # 搬家前的主機：邊不會刪，但不是最近一次看到的
             hosted("web", "IIS1", DAY2), hosted("web", "IIS2", DAY2),          # 同一次快照看到兩台：都列
             hosted("mes", "APP1", DAY1),                                       # 只看過一次也算：主機是日誌上寫的，不是推論
             hosted("other", "IIS1", DAY2),                                     # 不是要的系統
             onto("shared_key", "web", "mes", "lot_id↔lot_id")]
    assert graph.host_labels(edges, ["web", "mes", "db"]) == {"mes": ["APP1"], "web": ["IIS1", "IIS2"]}


def test_overview_lists_alerting_systems_on_the_same_host_but_not_a_neighbor_on_it():
    base = {**evidence_with([]), "anomalies": [{"system": "web"}, {"system": "api"}], "timelines": [],
            "hosts": {"web": ["VWEB2001"], "api": ["VWEB2001", "VWEB2002"], "cache": ["VWEB2001"]}}
    have = report.overview(base, LogFields(), ("ERROR",))["have"]
    assert "api、web 都在 VWEB2001" in have                                   # cache 不是告警系統：不列
    assert not any("VWEB2002" in line for line in have)
    assert report.shared_hosts({"web": ["H"]}, ["web"]) == {}


def test_the_prompt_lists_hosts_as_labels_only_when_there_are_any():
    ev = {**evidence_with([]), "timelines": [], "call_chains": [], "metrics": []}
    assert "【3h." not in rca.build_prompt(ev) and "hosted_on" not in rca.build_prompt(ev)
    prompt = rca.build_prompt({**ev, "hosts": {"web": ["VWEB2001"]}})
    assert "【3h. 主機" in prompt and "VWEB2001" in prompt and "不代表彼此有關係" in prompt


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
        {"system": "cache", "via": [{"source": "shared_key", "key": "lot_id↔lot_id"}], "error_patterns": []},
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


def test_a_crowded_host_becomes_a_label_in_the_prompt_not_a_dozen_neighbors(world):
    """整條流程（IPO-spec 第 9.11 節 A）：mq-broker 跟 12 個站住同一台主機。提示詞有主機標籤，同主機的站一個都沒被陪查。"""
    w = world
    db = dbmod.Database(w.settings.database_url)
    run = db.start_run(T0 - timedelta(days=2), T0 - timedelta(days=1), T0)
    db.upsert_ontology_edges([onto("hosted_on", "mq-broker", "HOST1")] + [onto("hosted_on", f"site-{i}", "HOST1") for i in range(12)], run)
    db.close()
    w.receive("firing_mq")
    assert w.run(64)["status"] == "ok"
    prompt = w.llm_calls[-1]["messages"][1]["content"]
    hosts = prompt.split("【3h. 主機")[1].split("【")[0]
    assert json.loads(hosts[hosts.index("{"):hosts.rindex("}") + 1]) == {"mq-broker": ["HOST1"]}
    assert "site-" not in prompt                                             # 同主機的站：不是鄰居、也不出現在標籤裡
    assert not any("site-" in q for q in w.fake.queries(""))                 # 也沒有替它們查日誌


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
