"""Ontology 快照的排程入口：K8s CronJob 跑 `python -m src.snapshot`（同映像檔、同一份 config.yaml），每次跑一次就結束。

一次排程做的事（設定在 config.yaml 的 ontology 區段，全部是成本上限，涵蓋了多少照實寫進 ontology_runs）：
  1. 列出時間窗內有日誌的系統（LogStore.services），每個系統各抽最新的幾筆原文（LogStore.sample）
     抽到 0 筆的系統是「靜默」：它的邊這次不計分（凍結）
  2. hosted_on：同一筆日誌同時寫著系統與主機
  3. access_log：存取日誌的來源位址（logs.fields.client_address）用 hosted_on 對回系統，只有對到唯一一個系統才記
     「A 呼叫 B」，寫進 observed_calls（graph.access_calls；對不到、對到好幾個的筆數寫進 ontology_runs.access_log）
  4. shared_key：ontology.candidates 從抽樣裡挑出像業務鍵的欄位與它的值，拿去別的系統精確反查（LogStore.count_values）：
       結構化欄位 → 別的系統同名欄位的值要完全一樣；再到其他系統的訊息文字裡找
     共用的值夠多（ontology.is_seen）就算這次看到；比例照實記下
  5. ontology.score_run 計分（只有兩端都有日誌、而且真的比到的邊才動分母），寫進 ontology_edges；這次的涵蓋寫進 ontology_runs
另外（跟日誌無關）：讀一次這個時間窗的 service graph（Trace 資料庫自己的誰呼叫誰），寫進 observed_calls（source＝service_graph）。
事故的一輪只在有告警時才讀，一直沒出事的系統就不會被記下；這裡補上，讓關係圖看得到它們。只記誰呼叫誰（不存次數與延遲），
跟一輪裡記的是同一種邊、一樣只當線索：合併事故只看那一輪即時讀到的（grouping.failing_links），不讀資料庫。

業務鍵的值只在記憶體裡（CLAUDE.md 第 1 節 Ontology 快照的規則 1）。查詢失敗不讓整次失敗：失敗的系統記進 failed、它的邊不計分；
遇到 GrafanaUnreachable 就不再對這個來源發查詢（不每一條都再等一次逾時），已經比完的照寫。
"""
from __future__ import annotations

import logging
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

from src import graph, ontology, overrides
from src.config import ConfigError, Settings
from src.db import Database
from src.grafana import Grafana, GrafanaError, GrafanaUnreachable
from src.main import log_store, service_graph_of, setup_logging

log = logging.getLogger("aiops_lite.snapshot")
MAX_SERVICES = 500   # 一次最多抽幾個系統（成本上限，跟 db.known_systems 同一個量級）；超過的照筆數少的先略過，記在 log


def run(settings: Settings, *, now: datetime, logs: Any, db: Database, grafana: Grafana | None = None) -> dict[str, Any]:
    """跑一次排程，回傳這次的 ontology_runs 列（db.latest_run 的形狀）。logs 是 LogStore；沒有日誌來源就什麼都不抽。
    grafana：給了就順便讀一次 service graph（沒設 Trace、查不動都只是這次沒有，不影響日誌的部分）。"""
    now = now.astimezone(timezone.utc)
    start = now - timedelta(hours=settings.ontology_window_hours)
    run_id = db.start_run(start, now, now)
    if grafana is not None:
        _service_graph(settings, grafana, db, start, now)
    sampled: dict[str, int] = {}
    failed: dict[str, str] = {}
    try:
        services = logs.services(start, now, MAX_SERVICES)
        if len(services) >= MAX_SERVICES:
            log.warning("時間窗內的系統超過 %d 個，只抽筆數最多的 %d 個", MAX_SERVICES, MAX_SERVICES)
        rows = logs.sample(services, start, now, settings.ontology_sample_size) if services else {}
    except GrafanaError as e:
        log.error("列系統或抽樣失敗，這次不計分：%s", e)
        return _finish(db, run_id, start, now, sampled={}, silent=[], failed={"*": type(e).__name__}, edges_written=0, access_log={})
    for service in services:
        sampled[service] = len(rows.get(service, []))
    silent = [s for s in services if not sampled[s]]
    active = [s for s in services if sampled[s]]
    active_rows = {s: rows[s] for s in active}
    structured = {s: {key for row in active_rows[s] for key in row} for s in active}
    existing = db.all_ontology_edges()

    observed: list[dict[str, Any]] = []
    evaluated: set[tuple[str, str, str, str]] = set()
    for (service, host), detail in ontology.hosted_on(active_rows).items():
        observed.append({"kind": "hosted_on", "a": service, "b": host, "key": "", "detail": detail})
    evaluated |= {ontology.edge_id(e) for e in existing if e["kind"] == "hosted_on" and e["a"] in active}

    fields = settings.log_fields
    access_log = _access_log(settings, db, now, active_rows, observed, existing, active)
    skip = (fields.service, fields.time, fields.message, fields.client_address)   # 來源位址不當業務鍵（同一台電腦連很多系統不代表它們有關）
    sources = ontology.sources_from_rows(active_rows, skip=[f for f in skip if f])
    candidates = ontology.candidates(sources, structured, max_keys=settings.ontology_max_keys,
                                     max_values=settings.ontology_max_values_per_key)
    unreachable = False
    for n, cand in enumerate(candidates):
        if unreachable:
            for rest in candidates[n:]:
                failed.setdefault(rest["service"], "GrafanaUnreachable")
            break
        others = [s for s in active if s != cand["service"]]
        holders = [s for s in others if cand["structured"] and cand["field"] in structured[s]]
        for field, targets in ((cand["field"], holders), ("", [s for s in others if s not in holders])):
            if not targets:
                continue
            try:
                counts = logs.count_values(cand["values"], targets, start, now, field)
            except GrafanaUnreachable as e:
                log.error("日誌來源連不上，後面的反查都不做：%s", e)
                failed.setdefault(cand["service"], type(e).__name__)
                unreachable = True
                break
            except GrafanaError as e:
                log.warning("%s 的 %s 反查失敗：%s", cand["service"], cand["field"], e)
                failed.setdefault(cand["service"], type(e).__name__)
                continue
            for target in targets:
                found = sum(1 for value in cand["values"] if counts.get(value, {}).get(target, 0) > 0)
                edge = ontology.shared_key_edge(cand["service"], cand["field"], target, field or ontology.MESSAGE_KEY,
                                                found=found, checked=len(cand["values"]), pattern=cand["pattern"])
                evaluated.add(ontology.edge_id(edge))
                if ontology.is_seen(found):
                    observed.append(edge)

    rows_to_write = ontology.score_run(existing, observed, evaluated, now)
    edges_written = db.upsert_ontology_edges(rows_to_write, run_id)
    return _finish(db, run_id, start, now, sampled=sampled, silent=silent, failed=failed, edges_written=edges_written,
                   access_log=access_log, overrides=_review_overrides(settings, db))


def _review_overrides(settings: Settings, db: Database) -> dict[str, Any] | None:
    """人工覆寫檔的回頭清單（IPO-spec 第 9.11 節 B）：已經自動學到、可以刪的 pin，對不到東西的 block。只照實列出，不動覆寫檔。
    沒設覆寫檔 = None；讀不到或格式錯 = {"error": ...}（服務那邊同樣不會套用）。"""
    if not settings.ontology_overrides_file:
        return None
    try:
        hand = overrides.read(settings.ontology_overrides_file)
    except overrides.OverridesError as e:
        return {"error": str(e)}
    keys = [(e["a"], e["b"], ontology.status(e) == "確立") for e in db.all_ontology_edges() if e["kind"] == "shared_key"]
    return overrides.review(hand, db.call_pairs(), keys)


def _access_log(settings: Settings, db: Database, now: datetime, active_rows: dict[str, list[dict[str, Any]]],
                observed: list[dict[str, Any]], existing: list[dict[str, Any]], active: list[str]) -> dict[str, dict[str, int]]:
    """存取日誌 → observed_calls（source＝access_log）。位址對回系統用「最新看到的」hosted_on：
    這次有日誌的系統用這次看到的主機（搬走的舊主機不算），這次靜默的系統用上次記下的。回傳每個被呼叫端的涵蓋筆數。"""
    field = settings.log_fields.client_address
    if not field or not settings.graph_retention_days:   # 沒設欄位，或關係整個關掉（traces.graph_retention_days: 0）
        return {}
    hosted = [e for e in observed if e["kind"] == "hosted_on"] + \
        [e for e in existing if e["kind"] == "hosted_on" and e["a"] not in active]
    pairs, coverage = graph.access_calls(active_rows, ontology.ip_owners(hosted), field)
    if pairs:
        db.record_calls(pairs, "access_log", now, settings.graph_retention_days)
    return coverage


def _service_graph(settings: Settings, grafana: Grafana, db: Database, start: datetime, now: datetime) -> None:
    """這個時間窗 service graph 上的誰呼叫誰 → observed_calls。查不動 graph.read_service_graph 會記 log、回空的。
    Tempo 的查詢區間跟 VictoriaTraces 的 lookback 最長一天（promql.MAX_RANGE_MINUTES），時間窗設更長也只看最近一天。"""
    if not settings.graph_retention_days:   # 關係整個關掉（traces.graph_retention_days: 0）
        return
    edges = service_graph_of(settings, grafana, start, now)
    if edges:
        db.record_calls([(e["caller"], e["callee"]) for e in edges], "service_graph", now, settings.graph_retention_days,
                        [(e["caller"], e["callee"]) for e in edges if e["kind"] == "messaging"])
    log.info("service graph：記了 %d 條呼叫", len(edges))


def _finish(db: Database, run_id: int, start: datetime, now: datetime, **result: Any) -> dict[str, Any]:
    db.finish_run(run_id, now=now, **result)
    return {"id": run_id, "window_start": start.isoformat(), "window_end": now.isoformat(), **result}


def main() -> int:
    setup_logging()
    try:
        settings = Settings.load()
        setup_logging(settings.log_level)
        grafana = Grafana(settings.grafana_url, settings.grafana_token, timeout=settings.grafana_timeout_seconds,
                          retries=settings.grafana_retries, retry_backoff_seconds=settings.grafana_retry_backoff_seconds)
        logs = log_store(settings, grafana)
        if logs is None:
            log.error("沒有設 logs.datasource_uid：Ontology 快照沒有日誌可以抽")
            return 2
        db = Database(settings.database_url)
        try:
            result = run(settings, now=datetime.now(timezone.utc), logs=logs, db=db, grafana=grafana)
        finally:
            db.close()
    except ConfigError as e:
        log.error("設定錯誤：%s", e)
        return 2
    log.info("Ontology 快照結束：run=%s 系統 %d 個（靜默 %d、失敗 %d）、寫了 %d 條邊", result["id"], len(result["sampled"]),
             len(result["silent"]), len(result["failed"]), result["edges_written"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
