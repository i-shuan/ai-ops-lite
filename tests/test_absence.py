"""缺席證據（6.4，IPO-spec 第 9.10 節）：告警系統的業務鍵在有確立 shared_key 的鄰居裡集體不見。
純函式的門檻兩側、窗尾扣除；整條收集：缺席與缺口分得開、沒過門檻什麼都不寫、查詢次數有上限、等級最多間接（R4）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src import graph, rca
from src.evidence import EvidenceLimits, collect_evidence, evidence_grade
from src.evidence import absence as gone
from src.grafana import Grafana
from src.grouping import Alert, converge

NOW = datetime(2026, 12, 19, 4, 0, tzinfo=timezone.utc)
ALERT_AGO = 150                       # 告警在 150 秒前開始；事故窗 = 再往前 10 分鐘（750 秒前）到現在，事故前窗 = 1500～750 秒前
EDGE = {"kind": "shared_key", "a": "line-ctl", "b": "pack-svc", "key": "lot_id↔lot_id", "first_seen": "2026-12-01T00:00:00+00:00",
        "last_seen": "2026-12-02T00:00:00+00:00", "runs_seen": 2, "runs_both_active": 2,
        "detail": {"key_fields": {"a": "lot_id", "b": "lot_id"}, "ratio": {"a_in_b": 0.95}}}


def row(ago, service, msg, level="INFO", **fields):
    return {"_time": (NOW - timedelta(seconds=ago)).strftime("%Y-%m-%dT%H:%M:%SZ"), "_msg": msg, "service.name": service,
            "log.level": level, **fields}


def world(fake, *, downstream_stops_at=None, downstream_logs=True, lots_every=30):
    """上游 line-ctl 每 lots_every 秒處理一個批號；下游 pack-svc 處理同一批，downstream_stops_at 秒前起不再出現批號（只剩心跳）。"""
    lots = [(ago, f"QX{5000 + i}") for i, ago in enumerate(range(2400, 0, -lots_every))]
    rows = [row(ago, "line-ctl", f"lot {lot} tracked in", lot_id=lot) for ago, lot in lots]
    if downstream_logs:
        rows += [row(ago, "pack-svc", f"lot {lot} packed", lot_id=lot) for ago, lot in lots
                 if downstream_stops_at is None or ago > downstream_stops_at]
        rows += [row(ago, "pack-svc", "heartbeat ok") for ago in range(2400, 0, -60)]
    rows += [row(ago, "line-ctl", f"track-in {lot} not confirmed within 30s", "ERROR", lot_id=lot) for ago, lot in lots if ago <= 750]
    fake.logs = rows


def collect(fake, limits=EvidenceLimits(), edges=(EDGE,)):
    alert = Alert("a1", "firing", "r1", "track-in failures", "line-ctl", "P1", NOW - timedelta(seconds=ALERT_AGO), None, {"A": 1})
    [inc] = converge([], [alert], [], [], now=NOW, close_after_seconds=300)
    neighbors, cut = graph.scope(inc.services, [], list(edges), limits.max_neighbors)
    grafana = Grafana("http://grafana.test", "t", transport=fake.transport, retries=0)
    from src.logs import VictoriaLogs
    return collect_evidence(inc, [], grafana, logs=VictoriaLogs(grafana, "vl"), id_fields=["lot_id"], now=NOW, limits=limits,
                            neighbors=neighbors, neighbors_cut=cut)


# ── 純函式 ──

def test_values_skip_the_tail_of_the_window_and_empty_values_and_stop_at_the_limit():
    rows = [row(10, "a", "x", lot_id="L3"), row(100, "a", "x", lot_id="L2"), row(200, "a", "x"), row(300, "a", "x", lot_id="L1"),
            row(400, "a", "x", lot_id="L2")]
    until = NOW - timedelta(seconds=60)
    assert gone.values_in(rows, "lot_id", until, 10) == ["L2", "L1"]          # 10 秒前的 L3 在窗尾，鄰居可能還沒處理到
    assert gone.values_in(rows, "lot_id", until, 1) == ["L2"]


def test_a_collective_disappearance_is_absent_but_a_few_misses_or_a_low_usual_rate_are_not():
    absent = dict(neighbor_logs=40, alpha=0.001, min_values=5)
    assert gone.judge(now_hits=0, now_values=12, before_hits=24, before_values=24, **absent) == "absent"
    assert gone.judge(now_hits=3, now_values=5, before_hits=24, before_values=26, **absent) is None    # 少 2 個：可能是巧合
    assert gone.judge(now_hits=19, now_values=20, before_hits=26, before_values=26, **absent) is None  # 平常 100% 也不會因為少 1 個就報
    assert gone.judge(now_hits=0, now_values=12, before_hits=2, before_values=26, **absent) is None    # 平常就幾乎對不到（寫法不同）
    assert gone.judge(now_hits=0, now_values=4, before_hits=24, before_values=24, **absent) is None    # 當下的值太少
    assert gone.judge(now_hits=0, now_values=12, before_hits=4, before_values=4, **absent) is None     # 事故前的值太少


def test_a_neighbor_without_any_log_is_a_gap_not_absence():
    assert gone.judge(now_hits=0, now_values=12, before_hits=24, before_values=24, neighbor_logs=0, alpha=0.001, min_values=5) == "gap"


def test_the_left_tail_is_the_binomial_probability():
    assert abs(gone.left_tail(1, 5, 0.7) - 0.03078) < 1e-9 and abs(gone.left_tail(5, 5, 0.3) - 1.0) < 1e-9


# ── 整條收集 ──

def test_lots_vanishing_downstream_become_absence_evidence_with_only_a_summary(fake):
    world(fake, downstream_stops_at=780)
    ev = collect(fake)
    assert ev["sources"]["absence"] == "ok"
    [r] = ev["absence"]
    assert (r["system"], r["neighbor"], r["key"], r["found"], r["before_found"] == r["before_values"]) == \
        ("line-ctl", "pack-svc", "lot_id↔lot_id", 0, True)
    assert r["values"] >= 5 and r["neighbor_logs"] > 0 and not any(k in r for k in ("lots", "sample", "events"))   # 只有數字，沒有值
    prompt = rca.build_prompt({**ev, "timelines": [], "call_chains": [], "metrics": []})
    assert "【3a. 缺席證據" in prompt and "不說明是誰的問題" in prompt and "QX5" not in prompt.split("【3a.")[1].split("【")[0]


def test_absence_is_at_most_indirect_and_never_counts_as_being_named(fake):
    world(fake, downstream_stops_at=780)
    ev = collect(fake)
    assert evidence_grade("pack-svc", ev) == "indirect"
    no_absence = {**ev, "absence": []}
    assert evidence_grade("pack-svc", no_absence) == "inference"   # 同一份證據拿掉缺席：只剩被關係拉進來


def test_lots_that_keep_flowing_write_nothing(fake):
    world(fake)
    ev = collect(fake)
    assert "absence" not in ev and ev["sources"]["absence"] == "empty"
    assert not any("缺席" in n for n in ev["notes"])


def test_a_silent_neighbor_is_a_gap_in_the_notes_not_evidence(fake):
    world(fake, downstream_logs=False)
    ev = collect(fake)
    assert "absence" not in ev and any("資料缺口" in n and "pack-svc" in n for n in ev["notes"])


def test_no_established_shared_key_means_no_absence_queries(fake):
    world(fake, downstream_stops_at=780)
    before = len(fake.log_queries)
    candidate = {**EDGE, "runs_seen": 1, "last_seen": EDGE["first_seen"]}
    ev = collect(fake, edges=(candidate,))
    assert ev["sources"]["absence"] == "off" and "neighbors" not in ev
    assert len(fake.log_queries) - before == len(collect_queries_without_neighbors(fake))


def collect_queries_without_neighbors(fake):
    """沒有鄰居時，同一份資料收一次證據要幾次日誌查詢（對照用）。"""
    start = len(fake.log_queries)
    collect(fake, edges=())
    return fake.log_queries[start:]


def queries_of(fake, **kw):
    start = len(fake.log_queries)
    collect(fake, **kw)
    return len(fake.log_queries) - start


def test_absence_costs_two_samples_plus_three_queries_per_neighbor_and_respects_the_cap(fake):
    world(fake, downstream_stops_at=780)
    second = {**EDGE, "a": "line-ctl", "b": "ship-svc"}
    third = {**EDGE, "a": "label-svc", "b": "line-ctl", "detail": {"key_fields": {"a": "lot_id", "b": "lot_id"}}}
    edges = (EDGE, second, third)                                   # 三個鄰居都經確立的 shared_key 進來
    off = queries_of(fake, limits=EvidenceLimits(max_absence_checks=0), edges=edges)
    assert queries_of(fake, limits=EvidenceLimits(max_absence_checks=2), edges=edges) - off == 2 + 3 * 2   # 上限 2 個鄰居
    assert queries_of(fake, limits=EvidenceLimits(max_absence_checks=1), edges=edges) - off == 2 + 3 * 1
