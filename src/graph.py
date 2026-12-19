"""系統之間的關係：全部從資料來，沒有手寫的設定（使用者的決定，2026-11-27）。

四個來源，都只記「真的看到的東西」，存進資料庫的 observed_calls 表（db.record_calls），各自標來源：
  service_graph  Trace 資料庫自己統計的誰呼叫誰。兩種都要對方有開才有：
                 Tempo：metrics-generator 的 service graph 指標，存在另一個 Prometheus 相容的資料源，有請求數與失敗數（service_graph）
                 VictoriaTraces：-servicegraph.enableTask，從同一個 Jaeger 資料源的 /api/dependencies 讀，只有誰呼叫誰（dependencies）
  trace          事故時撈到的呼叫鏈裡的父子關係（gather.calls_in）
  log            某個系統的錯誤日誌裡，原樣出現另一個已知系統的名稱（mentions）。方向不一定是呼叫，比前兩種弱
  access_log     B 的存取日誌寫著請求來自哪個位址（client.address），那個位址只住著 A 一個系統，就記 A 呼叫 B（access_calls）。
                 位址怎麼對回系統靠 Ontology 快照的 hosted_on（ontology.ip_owners）；由 src/snapshot.py 在排程裡算、寫進來，不在事故的一輪裡做

兩個用途：
  1. 合併事故（access_log 不算，只有這一輪即時看到的才傳進去）：這裡只提供事實（這段時間誰呼叫誰、失敗幾次、誰的日誌指名誰）；要不要併成一張的規則在 grouping.failing_links。
     只是「平常有呼叫關係」不算：大家都連的元件不會把不相干的告警拉成同一張。
  2. 給 LLM 當線索：跟事故的系統有關的關係附進證據（main.py 用 db.calls_touching 取）。

不做的：不從「哪些系統常常一起告警」學（那是巧合，不是關係）；不用時間接近去猜誰接誰。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

from src import promql
from src.ontology import address, status
from src.grafana import DatasourceProxy, Grafana, GrafanaError
from src.promql import MAX_RANGE_MINUTES, Window

log = logging.getLogger("aiops_lite.graph")

REQUESTS, FAILED = "traces_service_graph_request_total", "traces_service_graph_request_failed_total"
# 延遲直方圖：server 端是被呼叫的那一段自己量的；client 端是呼叫的那一段量的（含網路）。
# Tempo 2.9.0 實測：沒埋點的資料庫，它把呼叫端量的耗時也填進 server 那一份（兩端一模一樣，見 service_graph.json）
LATENCY = {"server": "traces_service_graph_request_server_seconds", "client": "traces_service_graph_request_client_seconds"}
QUANTILE = 0.95
BY = "client, server, connection_type"
KINDS = {"messaging_system": "messaging", "database": "database"}   # Tempo 標的連線種類 → 我們用的寫法
VIRTUAL_CLIENT = "user"   # Tempo 把「沒有上游的入口請求」畫成 client="user" 的虛擬節點：不是系統，不記
MIN_NAME_CHARS = 3        # 用名稱比對日誌文字時，名稱至少要這麼長（跟 rca.MIN_NAME_CHARS 同一個理由）。未驗證泛化
# 一條邊在這段時間的數字（latency() 算的）。查詢層算、裁切層照搬、證據層原樣交給 LLM：三個地方用同一份清單
EDGE_COUNTS = ("requests", "failed", "kind")   # service graph 每條邊都有的（VictoriaTraces 的 requests／failed 是 None）
EDGE_FIELDS = ("rps", "rps_baseline", "error_rate_pct", "error_rate_baseline_pct", "p95_ms", "p95_baseline_ms", "p95_ratio",
               "avg_ms", "avg_baseline_ms", "avg_ratio", "latency_from")


# 一條 service graph 的邊（service_graph()、dependencies() 回傳的每一項）：
#   {"caller", "callee", "requests", "failed", "kind"} ＋ 有延遲的話 EDGE_FIELDS 裡的欄位
#   requests／failed 是 None＝這個來源沒有次數（VictoriaTraces）；kind 是 database／messaging／空字串
# 要接另一種 service graph（例如之後的 Instana 的服務相依圖）：寫一個回傳同一種邊的函式，在 read_service_graph 加一個選項。


# ── 查詢與算術 ──

def _per_edge(grafana: Grafana, datasource_uid: str, expr: str, at: datetime) -> dict[tuple[str, str], float]:
    """一條單點查詢的結果照 (呼叫的, 被呼叫的) 加總。不是系統的（client="user" 的虛擬入口、自己呼叫自己）丟掉。"""
    out: dict[tuple[str, str], float] = {}
    for series in grafana.query_instant(datasource_uid, expr, at):
        labels = series["labels"]
        caller, callee = str(labels.get("client") or ""), str(labels.get("server") or "")
        if caller and callee and caller != callee and caller != VIRTUAL_CLIENT:
            out[(caller, callee)] = out.get((caller, callee), 0.0) + series["value"]
    return out


def service_graph(grafana: Grafana, datasource_uid: str, start: datetime, end: datetime,
                  baseline_minutes: int = 0) -> list[dict[str, Any]]:
    """[start, end] 這段時間 Tempo service graph 看到的呼叫：[{"caller", "callee", "requests", "failed", "kind"}]。
    兩次單點查詢（請求數、失敗數的增量）。kind 是 Tempo 標的連線種類（database／messaging_system／空字串）。
    baseline_minutes > 0 時每條呼叫再帶上延遲與基線（latency()）：拿不到就只有請求數與失敗數，不擋路。
    格式以 tests/fixtures/grafana13/service_graph.json 為準（Tempo 2.9.0 的 metrics-generator 寫進 VictoriaMetrics，經 Grafana 查）。"""
    window = Window(start, end, baseline_minutes)
    edges: dict[tuple[str, str], dict[str, Any]] = {}
    for metric, key in ((REQUESTS, "requests"), (FAILED, "failed")):
        for series in grafana.query_instant(datasource_uid, promql.increase(metric, BY, window.minutes), end):
            labels = series["labels"]
            caller, callee = str(labels.get("client") or ""), str(labels.get("server") or "")
            if not caller or not callee or caller == callee or caller == VIRTUAL_CLIENT:
                continue
            edge = edges.setdefault((caller, callee), {"caller": caller, "callee": callee, "requests": 0, "failed": 0,
                                                       "kind": KINDS.get(str(labels.get("connection_type") or ""), "")})
            edge[key] += round(series["value"])
    if baseline_minutes > 0 and edges:
        try:
            numbers = latency(grafana, datasource_uid, window, {key: (e["requests"], e["failed"]) for key, e in edges.items()})
        except GrafanaError as e:   # 優雅降級：延遲拿不到，請求數與失敗數照用
            log.warning("讀不到 service graph 的延遲（只用請求數與失敗數）：%s", e)
            numbers = {}
        for key, edge in edges.items():
            edge.update(numbers.get(key, {}))
    return sorted(edges.values(), key=lambda e: (e["caller"], e["callee"]))


def latency(grafana: Grafana, datasource_uid: str, window: Window,
            counts: dict[tuple[str, str], tuple[int, int]]) -> dict[tuple[str, str], dict[str, Any]]:
    """每條呼叫在事故期間（window.start～end）與基線（事故前 window.baseline_minutes 分鐘）的數字。只做算術，沒有門檻：
      rps、rps_baseline                每秒請求數（請求數的增量 ÷ 秒數）
      error_rate_pct、…_baseline_pct   失敗數 ÷ 請求數 × 100
      p95_ms、p95_baseline_ms           histogram_quantile(0.95)。是在直方圖的桶裡線性內插出來的：Tempo 預設的桶是 0.1、0.2、0.4…12.8 秒，
                                       100 毫秒以下的差別分不出來（12 毫秒與 45 毫秒都算成桶內的同一段）
      avg_ms、avg_baseline_ms           平均（耗時總和 ÷ 次數）。不受桶寬影響，補 p95 在快的呼叫上量不準的地方
      p95_ratio、avg_ratio              事故期間 ÷ 基線（基線是 0 或沒有就不算）
      latency_from                      數字取自哪一端：server（被呼叫的那一段自己量的）；server 端沒有資料改用 client
                                        （呼叫的那一段量的，含網路）
    counts 是事故期間的 (請求數, 失敗數)，service_graph() 已經查過。事故期間與基線用同一端，兩邊才比得了。
    拿不到的欄位不放（不寫 0、不寫 null）。共 10 次單點查詢（基線的請求數與失敗數；兩端 × 兩段時間 × p95 與平均）。"""
    raw = _latency_queries(grafana, datasource_uid, window)
    return {key: edge_numbers(key, requests, failed, raw, window) for key, (requests, failed) in counts.items()}


def _latency_queries(grafana: Grafana, datasource_uid: str, window: Window) -> dict[str, dict[tuple[str, str], float]]:
    """查詢：照 (呼叫的, 被呼叫的) 分好的原始數值，鍵是 requests_baseline、p95_server、avg_client_baseline 這種名稱。"""
    points = {"": (window.end, window.minutes), "_baseline": (window.start, window.baseline_minutes)}   # (查詢的時間點, 往回看幾分鐘)
    raw = {name: _per_edge(grafana, datasource_uid, promql.increase(metric, BY, window.baseline_minutes), window.start)
           for metric, name in ((REQUESTS, "requests_baseline"), (FAILED, "failed_baseline"))}
    for suffix, (at, minutes) in points.items():
        for side, histogram in LATENCY.items():
            raw[f"p95_{side}{suffix}"] = _per_edge(grafana, datasource_uid, promql.quantile(QUANTILE, histogram, BY, minutes), at)
            raw[f"avg_{side}{suffix}"] = _per_edge(grafana, datasource_uid, promql.mean(histogram, BY, minutes), at)
    return raw


def edge_numbers(key: tuple[str, str], requests: int, failed: int, raw: dict[str, dict[tuple[str, str], float]],
                 window: Window) -> dict[str, Any]:
    """算術（純函式）：一條呼叫的原始數值 → 給 LLM 的數字。欄位見 latency()。"""
    row: dict[str, Any] = {}
    for suffix, n, bad, seconds in (("", requests, failed, window.minutes * 60),
                                    ("_baseline", raw["requests_baseline"].get(key), raw["failed_baseline"].get(key, 0.0),
                                     window.baseline_minutes * 60)):
        if n is not None:
            row[f"rps{suffix}"] = promql.round4(n / seconds)
            if n > 0:
                row[f"error_rate{suffix}_pct"] = promql.round4(100 * bad / n)
    side = next((s for s in LATENCY if key in raw[f"p95_{s}"] or key in raw[f"p95_{s}_baseline"]), None)
    if side:
        row["latency_from"] = side
        for stat in ("p95", "avg"):
            value, before = raw[f"{stat}_{side}"].get(key), raw[f"{stat}_{side}_baseline"].get(key)
            if value is not None:
                row[f"{stat}_ms"] = promql.round4(value * 1000)
            if before is not None:
                row[f"{stat}_baseline_ms"] = promql.round4(before * 1000)
            if (r := promql.ratio(value, before)) is not None:
                row[f"{stat}_ratio"] = r
    return row


def dependencies(grafana: Grafana, datasource_uid: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """VictoriaTraces 的 service graph（Jaeger 相容的 /api/dependencies）：[{"caller", "callee", "requests": None, "failed": None, "kind": ""}]。
    它只告訴我們誰呼叫誰：沒有失敗數；callCount 會重複計算（實測 v0.5.0，6 條 Trace 回報 108 次），所以不用；
    沒埋點的對象（只出現在 peer.service 的資料庫）不會在上面。沒開 -servicegraph.enableTask 的話回空的。"""
    raw = DatasourceProxy(grafana, datasource_uid).request("GET", "/api/dependencies", params={
        "endTs": int(end.timestamp() * 1000), "lookback": min(MAX_RANGE_MINUTES * 60_000, max(60_000, int((end - start).total_seconds() * 1000)))})
    data = raw.get("data") if isinstance(raw, dict) else None
    if not isinstance(data, list):
        raise GrafanaError(f"相依關係查詢的回應沒有 data：{str(raw)[:200]}")
    pairs = sorted({(str(d.get("parent") or ""), str(d.get("child") or "")) for d in data if isinstance(d, dict)})
    return [{"caller": a, "callee": b, "requests": None, "failed": None, "kind": ""} for a, b in pairs if a and b and a != b]


def mentions(logs: list[dict[str, Any]], names: set[str]) -> list[tuple[str, str]]:
    """錯誤日誌裡「A 的訊息原樣提到 B」的 (A, B)。logs 是證據裡的日誌樣本（system、message）；names 是已知的系統名稱。
    比對完整的名稱、不分大小寫（前後不能是字母、數字、底線、連字號、點，免得 mes 對到 mes-api）。只認已知的名稱：
    沒有告警過、也不在圖上的元件，這裡學不到。"""
    pairs: list[tuple[str, str]] = []
    for name in sorted(n for n in names if len(n) >= MIN_NAME_CHARS):
        pattern = re.compile(rf"(?<![\w.\-]){re.escape(name)}(?![\w\-]|\.\w)", re.IGNORECASE)
        for entry in logs:
            owner = str(entry.get("system") or "")
            if owner and owner != name and pattern.search(str(entry.get("message") or "")):
                pairs.append((owner, name))
    return list(dict.fromkeys(pairs))


def read_service_graph(grafana: Grafana, *, traces_type: str, traces_uid: str, metrics_uid: str, start: datetime, end: datetime,
                       baseline_minutes: int = 0) -> list[dict[str, Any]]:
    """照 Trace 的來源讀它的 service graph，不擋路：沒有可讀的回空清單；查不動記一行 log、回空清單（這一輪當成沒有這個來源）。
    Tempo：要另外設 traces.service_graph_datasource_uid（存指標的資料源）。VictoriaTraces：用同一個 traces.datasource_uid。
    baseline_minutes > 0：Tempo 的每條呼叫多帶延遲與基線（VictoriaTraces 沒有這些數字，照舊只有誰呼叫誰）。"""
    try:
        if metrics_uid:
            return service_graph(grafana, metrics_uid, start, end, baseline_minutes)
        return dependencies(grafana, traces_uid, start, end) if traces_type == "victoriatraces" and traces_uid else []
    except GrafanaError as e:
        log.warning("讀不到 service graph：%s", e)
        return []


# ── 子圖裁切（給 LLM 之前：取哪幾條、照什麼順序）──

def prune(first: list[dict[str, Any]], second: list[dict[str, Any]], live: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """純函式。first 是直接連到告警系統的關係（hops=1），second 是那些鄰居自己連到的（hops=2），都是 db.calls_touching 的列；
    live 是這段時間 service graph 上的邊（帶次數與延遲）。回傳最多 limit 條，service graph 來源的列帶上這段時間的數字。
    排序只是算術，沒有門檻：一跳的在前；同一跳裡 p95（沒有就看平均）變成基線的幾倍由大到小，沒有倍數的照原本的順序（最近看到的在前）。"""
    numbers_of = {(e["caller"], e["callee"]): e for e in live}
    out, seen = [], set()
    for hops, rows in ((1, first), (2, second)):
        for row in rows:
            key = (row["caller"], row["callee"], row["source"])
            if key in seen:
                continue
            seen.add(key)
            numbers = numbers_of.get((row["caller"], row["callee"])) if row["source"] == "service_graph" else None
            out.append({**row, "hops": hops, **({k: numbers[k] for k in (*EDGE_COUNTS, *EDGE_FIELDS)
                                                 if numbers.get(k) is not None} if numbers else {})})
    growth = lambda e: e.get("p95_ratio", e.get("avg_ratio"))
    order = sorted(range(len(out)), key=lambda i: (out[i]["hops"], growth(out[i]) is None, -(growth(out[i]) or 0), i))
    return [out[i] for i in order][:limit]



# ── 查證範圍（IPO-spec 第 9.2 節）：告警主體之外，還要順便查哪幾個沒有告警的系統 ──

def scope(members: list[str], relations: list[dict[str, Any]], ontology_edges: list[dict[str, Any]],
          limit: int) -> tuple[list[dict[str, Any]], int]:
    """純函式。挑出「陪查鄰居」：跟告警系統有關係、自己沒有告警的系統，回傳 (鄰居, 被上限截掉幾個)。
    relations 是 prune 的結果（db.calls_touching 的列：caller、callee、source）；評估案例的列沒有 source，記成 observed。
    有一端是告警系統的邊，另一端是一跳；其餘的邊上、還不是一跳的系統是兩跳。ontology_edges 是 db.ontology_neighbors 的結果，**只用確立的**
    （不同天看過兩次，ontology.status）：候選的邊還可能是雜訊，不拿來擴大查詢。人工覆寫檔 pin 的邊（帶 pinned）視同確立，via 照實帶 pinned。
    排序：呼叫關係一跳 → 兩跳 → shared_key，同一種照傳進來的順序。每個鄰居帶 via：被拉進來的所有原因。
    hosted_on 不拉鄰居（IPO-spec 第 9.11 節 A）：一台 IIS 掛十幾個站，同主機的多半無關；主機只當標籤（host_labels）。
    只決定「要不要順便查」，不拿來合併事故（R2：grouping.failing_links 不讀這裡），也不代表它跟這次有關。
    limit 是查詢量的上限（logs.max_neighbors）；0 = 不查鄰居。"""
    if limit <= 0:
        return [], 0
    inside = set(members)
    found: dict[str, dict[str, Any]] = {}

    def add(name: str, rank: int, via: dict[str, Any]) -> None:
        if not name or name in inside:
            return
        item = found.setdefault(name, {"system": name, "rank": rank, "via": []})
        item["rank"] = min(item["rank"], rank)
        if via not in item["via"]:
            item["via"].append(via)

    # 跳數照「這條邊有沒有碰到告警系統」算，不讀列上的 hops：兩跳那條邊靠近告警系統的那一端已經是一跳的鄰居，不再多記一個兩跳的原因
    touching = [row for row in relations if row["caller"] in inside or row["callee"] in inside]
    pinned = lambda row: {"pinned": row["pinned"]} if row.get("pinned") else {}   # 人工覆寫檔釘的（src/overrides.py）：照實帶著
    for row in touching:
        for name in (row["caller"], row["callee"]):
            add(name, 0, {"source": row.get("source") or "observed", "hops": 1, **pinned(row)})
    one_hop = set(found)
    for row in relations:
        if row not in touching:
            for name in (row["caller"], row["callee"]):
                if name not in one_hop:
                    add(name, 1, {"source": row.get("source") or "observed", "hops": 2, **pinned(row)})
    for edge in ontology_edges:
        if status(edge) != "確立" and not edge.get("pinned"):   # pin 的邊視同確立：人講的，不等兩天
            continue
        if edge["kind"] == "shared_key" and (edge["a"] in inside or edge["b"] in inside):
            for name in (edge["a"], edge["b"]):
                if name not in inside:
                    add(name, 2, shared_key_via(edge, name))
    ordered = sorted(found.values(), key=lambda item: item["rank"])   # sorted 是穩定的：同一種照傳進來的順序
    kept = [{"system": item["system"], "via": item["via"]} for item in ordered[:limit]]
    return kept, max(0, len(ordered) - limit)


def host_labels(edges: list[dict[str, Any]], systems: list[str] | set[str]) -> dict[str, list[str]]:
    """純函式。系統 → 它跑在哪幾台主機（hosted_on 邊，db.hosted_on_edges 的形狀）。主機是節點的標籤，不是系統之間的邊。
    只取每個系統**最近一次快照看到的**主機（last_seen 最新的那一批：同一次排程寫的 last_seen 一樣）：hosted_on 邊從不刪，
    系統搬過主機的話舊主機也還在表上，全列會誤導「兩個系統在同一台」。不要求確立：主機是同一筆日誌上寫的，不是推論出來的。
    沒有 hosted_on 的系統不出現在回傳裡。"""
    wanted, latest = set(systems), {}
    for e in edges:
        if e.get("kind") == "hosted_on" and e["a"] in wanted:
            latest[e["a"]] = max(latest.get(e["a"], ""), str(e.get("last_seen") or ""))
    out: dict[str, set[str]] = {}
    for e in edges:
        if e.get("kind") == "hosted_on" and e["a"] in wanted and str(e.get("last_seen") or "") == latest[e["a"]]:
            out.setdefault(e["a"], set()).add(e["b"])
    return {name: sorted(hosts) for name, hosts in sorted(out.items())}


def shared_key_via(edge: dict[str, Any], neighbor: str) -> dict[str, Any]:
    """一條確立的 shared_key 邊 → 鄰居的 via：鍵、兩邊各是哪個欄位（「_msg」＝訊息文字）、快照量到的平常比例
    （告警系統的值有多少比例出現在鄰居；快照沒從這個方向比過就沒有）。缺席證據（6.4）靠 fields 知道兩邊各查哪個欄位。"""
    detail = edge.get("detail") or {}
    fa, _, fb = (edge.get("key") or "").partition("↔")
    fields = {"a": fa, "b": fb, **(detail.get("key_fields") or {})}
    near, far = ("a", "b") if neighbor == edge["b"] else ("b", "a")
    member = edge[near]
    out = {"source": "shared_key", "key": edge.get("key") or "", "member": member,
           "fields": {"member": fields[near], "neighbor": fields[far]}}
    ratio = (detail.get("ratio") or {}).get(f"{near}_in_{far}")
    if ratio is not None:
        out["ratio"] = ratio
    if edge.get("pinned"):
        out["pinned"] = edge["pinned"]
    return out


def access_calls(rows_by_service: dict[str, list[dict[str, Any]]], owners: dict[str, set[str]],
                 field: str) -> tuple[list[tuple[str, str]], dict[str, dict[str, int]]]:
    """存取日誌的來源位址 → (呼叫端, 被呼叫端)。純函式。rows_by_service 是 LogStore.sample 的結果（被呼叫端 → 它的日誌列），
    owners 是 ontology.ip_owners 的結果，field 是來源位址的欄位（logs.fields.client_address）。
    只在一個位址剛好對到一個系統、而且不是被呼叫端自己時才算（R3：對不準的寧可不記，不猜）：
      matched    對到唯一的系統 → 記成關係
      self       對到的就是被呼叫端自己（同主機的健康檢查、本機代理）→ 不記
      ambiguous  同一個位址住著好幾個系統（一台主機跑好幾個服務）→ 分不出是誰，不記
      no_owner   對不到任何系統（負載平衡器、使用者的電腦、沒送日誌或沒寫主機 IP 的系統）→ 不記
    第二個回傳值是每個被呼叫端這四種各幾筆，照實寫進 ontology_runs，看得出漏了多少。
    經過負載平衡器或代理時，來源位址是它們的：它們自己也送日誌（有 hosted_on）就記成「代理 → 被呼叫端」，否則算 no_owner；
    不讀 X-Forwarded-For 之類的轉送標頭去猜原本的呼叫端。"""
    pairs: dict[tuple[str, str], None] = {}
    coverage: dict[str, dict[str, int]] = {}
    for callee, rows in rows_by_service.items():
        counts = {"matched": 0, "self": 0, "ambiguous": 0, "no_owner": 0}
        for row in rows:
            raw = row.get(field)
            if raw in (None, ""):
                continue
            who = owners.get(address(str(raw)), set())
            if not who:
                counts["no_owner"] += 1
            elif len(who) > 1:
                counts["ambiguous"] += 1
            elif who == {callee}:
                counts["self"] += 1
            else:
                counts["matched"] += 1
                pairs[(next(iter(who)), callee)] = None
        if any(counts.values()):
            coverage[callee] = counts
    return list(pairs), coverage
