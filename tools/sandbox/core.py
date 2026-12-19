"""日誌沙盒的核心：上傳的資料列 → 正式的 VictoriaLogs 類別與 Ontology 快照（src/ 一行不改）。

查詢的路：src.logs.VictoriaLogs → src.grafana.Grafana → httpx 的 transport（這裡的 handle）→ logsql.run（只懂 aiops-lite 會送的
LogsQL；跟真的 VictoriaLogs 答案一樣由 tests/test_grafana.py 把關）。handle 只回日誌查詢，其他任何請求一律 400：
註記、指標、Trace、事故 API 在這裡結構上送不出去，不是靠程式記得不要呼叫。

頁籤二（事故重播）：選的系統各做一筆告警 → main.observe（合併的連結）→ grouping.converge → main.evidence_for（證據）→
main._analyze（問 LLM、檢查回答），跟正式的一輪同樣的呼叫；不建 outputs、不寫註記，註記只用 report.render 排出來給人看。
LLM 預設不問（沙盒的設定沒有 llm.url）；啟動時給了 --llm config.yaml 才帶上那一段，這是沙盒唯一會連出去的地方，畫面上按了才送。

快照照資料的日期（UTC）一天跑一次 snapshot.run，每天的 now ＝那天結束：多天的日誌會跟正式排程一樣，從「候選」變成「確立」。
資料庫是暫存的 SQLite，每次重跑都重建，不讀 config.yaml 的 database.url。
"""
from __future__ import annotations

import bisect
import json
import os
import shutil
import tempfile
from dataclasses import dataclass, replace
from urllib.parse import urlsplit
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import sqlalchemy as sa

from src import db as dbmod
from src import graph, grouping, main, ontology, rca, report, snapshot
from src.config import Settings
from src.db import Database
from src.grafana import Grafana
from src.logs import VictoriaLogs
from tools.sandbox import logsql
from tools.sandbox.load import STANDARD, FileSettings, Loaded, iso, load

UID = "sandbox"
GRAFANA_URL = "http://sandbox.invalid"   # 不會真的連：transport 是 handle
MAX_ROWS = 500_000   # 全部檔案加起來最多幾筆：資料都在記憶體、每條查詢掃一遍。成本上限，不影響判斷；跑得動多少沒量過
COLORS = {"service_graph": "#5794F2", "trace": "#73BF69", "access_log": "#B877D9", "log": "#FF9830",
          "shared_key": "#F2CC0C", "hosted_on": "#8E8E8E"}
RANK = {k: i for i, k in enumerate(COLORS)}   # 同一對節點的線照這個順序取顏色（跟儀表板一樣）
LABELS = {"service_graph": "service graph", "trace": "呼叫鏈", "access_log": "存取日誌", "log": "錯誤日誌指名",
          "shared_key": "共用業務鍵", "hosted_on": "住在這台主機"}


@dataclass
class Upload:
    id: int
    filename: str
    path: str
    settings: FileSettings
    loaded: Loaded


class Sandbox:
    """一個人在本機用的沙盒：上傳的檔案與資料列都在這個物件裡，程式結束就沒了（暫存資料夾在 close 刪掉）。"""

    def __init__(self, workdir: str | None = None, llm: Settings | None = None, llm_transport: httpx.BaseTransport | None = None):
        """llm：--llm 讀進來的 config.yaml，只用它的 llm 那一段（網址、模型、金鑰、選項）；None = 不問 LLM。
        llm_transport 是問 LLM 那條 HTTP 的注入點（None = 真的連出去）。"""
        self.workdir = workdir or tempfile.mkdtemp(prefix="aiops-sandbox-")
        self.llm, self.llm_transport = llm, llm_transport
        self.uploads: dict[int, Upload] = {}
        self.next_id = 1
        self._rows: list[dict[str, Any]] = []
        self._times: list[datetime] = []

    def close(self) -> None:
        shutil.rmtree(self.workdir, ignore_errors=True)

    # ── 檔案 ──
    def add(self, filename: str, content: bytes, settings: FileSettings) -> Upload:
        path = os.path.join(self.workdir, f"upload-{self.next_id}")
        with open(path, "wb") as fh:
            fh.write(content)
        upload = Upload(self.next_id, os.path.basename(filename), path, settings, load(path, filename, settings))
        self.next_id += 1
        self.uploads[upload.id] = upload
        self._check_size(upload)
        self._reindex()
        return upload

    def update(self, upload_id: int, settings: FileSettings) -> Upload:
        upload = self.uploads[upload_id]
        upload.settings, upload.loaded = settings, load(upload.path, upload.filename, settings)
        self._check_size(upload)
        self._reindex()
        return upload

    def remove(self, upload_id: int) -> None:
        upload = self.uploads.pop(upload_id)
        os.remove(upload.path)
        self._reindex()

    def _check_size(self, upload: Upload) -> None:
        total = sum(len(u.loaded.rows) for u in self.uploads.values())
        if total > MAX_ROWS:
            upload.loaded.problem = f"全部加起來 {total} 筆，超過沙盒的上限 {MAX_ROWS} 筆（資料都在記憶體）：這份先不收"
            upload.loaded.rows = []

    def _reindex(self) -> None:
        rows = [row for u in self.uploads.values() for row in u.loaded.rows]
        rows.sort(key=lambda row: row["_time"])
        self._rows, self._times = rows, [logsql.when(row["_time"]) for row in rows]

    # ── 假的資料源：只回日誌查詢 ──
    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == f"/api/datasources/proxy/uid/{UID}/select/logsql/query":
            form = dict(httpx.QueryParams(request.content.decode()))
            start, end = logsql.when(form["start"]), logsql.when(form["end"])
            window = self._rows[bisect.bisect_left(self._times, start):bisect.bisect_right(self._times, end)]
            try:
                rows = logsql.run(window, form["query"], start, end)
            except logsql.LogsQLError as e:
                return httpx.Response(400, text=f"沙盒看不懂這條查詢：{e}")
            return httpx.Response(200, text="".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
                                  headers={"Content-Type": "application/stream+json"})
        return httpx.Response(400, text=f"日誌沙盒只回日誌查詢，不送出任何東西：{request.method} {request.url.path}")

    def log_store(self, settings: Settings) -> VictoriaLogs:
        return VictoriaLogs(self.grafana(), UID, settings.log_fields)

    # ── 頁籤一：Ontology 快照 ──
    def settings(self, db_file: str = "snapshot.db", with_llm: bool = False) -> Settings:
        """沙盒用的設定：日誌來源是沙盒自己（UID），沒有 Trace、指標；with_llm 才帶上 --llm 那份設定的 llm 一段。"""
        url = "sqlite:///" + os.path.join(self.workdir, db_file).replace("\\", "/")
        settings = Settings(grafana_url=GRAFANA_URL, grafana_token="sandbox", webhook_token="sandbox", database_url=url,
                            logs_datasource_uid=UID)
        if with_llm and self.llm:
            settings = replace(settings, llm_api_url=self.llm.llm_api_url, llm_api_key=self.llm.llm_api_key,
                               llm_model=self.llm.llm_model, llm=self.llm.llm)
        return settings

    def grafana(self) -> Grafana:
        return Grafana(GRAFANA_URL, "sandbox", transport=httpx.MockTransport(self.handle), retries=0)

    def llm_view(self) -> dict[str, str] | None:
        """畫面上「會送到哪裡」：只給主機與模型，金鑰不出這個物件。"""
        if not (self.llm and self.llm.llm_api_url and self.llm.llm_model):
            return None
        return {"host": urlsplit(self.llm.llm_api_url).netloc, "model": self.llm.llm_model}

    def days(self) -> list[datetime]:
        """資料涵蓋的每一天（UTC 的日期），各跑一次快照。"""
        return sorted({datetime(t.year, t.month, t.day, tzinfo=timezone.utc) for t in self._times})

    def run_snapshot(self) -> dict[str, Any]:
        settings = self.settings()
        path = os.path.join(self.workdir, "snapshot.db")
        if os.path.exists(path):
            os.remove(path)   # 每次從空的資料庫重跑：結果只跟這次上傳的檔案有關
        logs = self.log_store(settings)
        db = Database(settings.database_url)
        try:
            runs = [snapshot.run(settings, now=day + timedelta(days=1), logs=logs, db=db) for day in self.days()]
            edges = db.all_ontology_edges()
            with db.engine.connect() as conn:
                calls = [dict(r) for r in conn.execute(sa.select(dbmod.calls)).mappings()]
        finally:
            db.close()
        picked: dict[tuple[str, str], dict[str, Any]] = {}
        for day in self.days():   # 每一天挑出的候選鍵；同一個系統同一個欄位留最後一天的
            for c in self._candidates(settings, logs, day + timedelta(days=1)):
                picked[(c["service"], c["field"])] = c | {"day": day.date().isoformat()}
        names = {e["a"] for e in edges} | {e["b"] for e in edges if e["kind"] != "hosted_on"} | {c["caller"] for c in calls} | {c["callee"] for c in calls}
        return {"days": [d.date().isoformat() for d in self.days()], "runs": [_run_view(r) for r in runs],
                "edges": _edge_rows(edges, calls, self.fields()), "lines": _lines(edges, calls, self.fields()),
                "hosts": graph.host_labels(edges, names),
                "candidates": [picked[k] for k in sorted(picked)], "services": self.services_view()}

    def _candidates(self, settings: Settings, logs: VictoriaLogs, now: datetime) -> list[dict[str, Any]]:
        """這一天的候選業務鍵：跟 snapshot.run 第 1、4 步同樣的呼叫（services → sample → sources_from_rows → candidates）。
        只給人看挑出了哪些欄位；值只在畫面上露幾個例子，不寫進任何地方。"""
        start = now - timedelta(hours=settings.ontology_window_hours)
        services = logs.services(start, now, snapshot.MAX_SERVICES)
        rows = logs.sample(services, start, now, settings.ontology_sample_size) if services else {}
        active = {s: r for s, r in rows.items() if r}
        fields = settings.log_fields
        skip = [f for f in (fields.service, fields.time, fields.message, fields.client_address) if f]
        sources = ontology.sources_from_rows(active, skip=skip)
        structured = {s: {key for row in active[s] for key in row} for s in active}
        cands = ontology.candidates(sources, structured, max_keys=settings.ontology_max_keys,
                                    max_values=settings.ontology_max_values_per_key)
        return [{"service": c["service"], "field": c["field"], "where": _side(c["field"], c["structured"]), "pattern": c["pattern"],
                 "values": len(c["values"]), "examples": c["values"][:3]} for c in cands]

    def fields(self) -> dict[str, set[str]]:
        """每個系統的資料列裡有哪些結構化欄位（不在這裡的鍵，是 Ontology 從訊息文字裡的 key=值 拆出來的）。"""
        out: dict[str, set[str]] = {}
        for row in self._rows:
            out.setdefault(row["service.name"], set()).update(row)
        return out

    def services_view(self) -> list[dict[str, Any]]:
        """每個系統：幾筆、哪幾天、統一欄位有沒有（欄位缺口）。"""
        out: dict[str, dict[str, Any]] = {}
        for row, t in zip(self._rows, self._times):
            s = out.setdefault(row["service.name"], {"service": row["service.name"], "rows": 0, "days": set(),
                                                     **{name: 0 for name in STANDARD[1:]}})
            s["rows"] += 1
            s["days"].add(t.date().isoformat())
            if ontology.level_of(row.get("_msg", "")) == "error":   # 只是給時間窗的預設值，不是判斷：分析時照正式的查詢撈錯誤
                s["first_error"] = s.get("first_error") or row["_time"]
                s["last_error"] = row["_time"]
                s["errors"] = s.get("errors", 0) + 1
            for name in STANDARD[1:]:
                if row.get(name) not in (None, ""):
                    s[name] += 1
        return [{**s, "days": sorted(s["days"])} for _, s in sorted(out.items())]

    def state(self) -> dict[str, Any]:
        return {"uploads": [{"id": u.id, "filename": u.filename, "settings": vars(u.settings), **u.loaded.summary()}
                            for u in self.uploads.values()],
                "rows": len(self._rows), "max_rows": MAX_ROWS, "days": [d.date().isoformat() for d in self.days()],
                "services": self.services_view(), "llm": self.llm_view(),
                "snapshot": os.path.exists(os.path.join(self.workdir, "snapshot.db"))}

    # ── 頁籤二：事故重播 ──
    def replay(self, services: list[str], started_at: datetime, now: datetime, use_llm: bool = False) -> dict[str, Any]:
        """選的系統各響一筆告警（started_at 開始），在 now 這個時間點跑一次正式的「一輪」裡收斂與分析那幾步。
        關係的資料庫是頁籤一快照的複本（有跑過的話）：存取日誌、service graph 學到的呼叫會進關係；這一次記下的關係不寫回快照。"""
        if not services:
            raise ValueError("至少選一個告警的系統")
        if not started_at < now:
            raise ValueError("分析的時間點要在告警開始之後")
        if use_llm and not self.llm_view():
            raise ValueError("沒有 LLM 的設定：啟動時加 --llm config.yaml")
        snap, path = os.path.join(self.workdir, "snapshot.db"), os.path.join(self.workdir, "replay.db")
        if os.path.exists(path):
            os.remove(path)
        if os.path.exists(snap):
            shutil.copyfile(snap, path)
        settings, grafana = self.settings("replay.db", with_llm=use_llm), self.grafana()
        firing = [grouping.Alert(f"sandbox-{s}", "firing", f"sandbox-{s}", "沙盒模擬告警", s, "P2", started_at, None)
                  for s in services]
        db = Database(settings.database_url)
        try:
            links, graph_edges = main.observe(settings, grafana, db, firing, [], now)
            incidents = grouping.converge([], firing, [], links, now=now, close_after_seconds=settings.close_after_seconds)
            out = []
            for inc in incidents:
                evidence = main.evidence_for(settings, db, grafana, inc, graph_edges, now)
                groups = report.overview(evidence, settings.log_fields, settings.evidence.error_levels)
                prompt = rca.build_prompt(evidence, report.overview_text(groups))
                errors: list[str] = []
                main._analyze(settings, db, grafana, inc, graph_edges, now, self.llm_transport, use_llm, errors, evidence=evidence)
                body = report.render(inc, settings.grafana_url, settings.tz, settings.annotation_max_rule_links)
                out.append({"services": inc.services, "alerts": inc.alert_count, "evidence": evidence, "overview": groups,
                            "prompt": prompt, "prompt_chars": len(prompt), "analyzed": inc.analyzed, "summary": inc.summary,
                            "chain": inc.chain, "errors": errors, "annotation": body["text"]})
        finally:
            db.close()
        return {"links": [list(link) for link in links], "incidents": out, "llm": self.llm_view() if use_llm else None,
                "window": {"started_at": iso(started_at), "now": iso(now)}, "relations_from_snapshot": os.path.exists(snap)}


def _side(field: str, structured: bool) -> str:
    """業務鍵在哪裡：結構化欄位、訊息裡的 key=值、整段訊息文字、訊息第 N 個參數（跟儀表板同樣的講法，多分出 key=值）。"""
    if field == ontology.MESSAGE_KEY:
        return "訊息文字"
    if "#p" in field and field.rsplit("#p", 1)[1].isdigit():
        return f"訊息第 {field.rsplit('#p', 1)[1]} 個參數"
    return f"欄位 {field}" if structured else f"訊息裡的 {field}=…"


def _ratio(edge: dict[str, Any]) -> str:
    """包含比例講成人話：a_in_b ＝ a 抽到的值有多少比例在 b 也查得到。"""
    names = {"a": edge["a"], "b": edge["b"]}
    parts = [f"{names[k[0]]} 的值有 {round(v * 100)}% 在 {names[k[-1]]} 也查得到"
             for k, v in sorted(edge["detail"].get("ratio", {}).items()) if k in ("a_in_b", "b_in_a")]
    return "；".join(parts) or "沒有比例"


def _run_view(run: dict[str, Any]) -> dict[str, Any]:
    return {"window": f"{run['window_start'][:16]} ～ {run['window_end'][:16]} UTC", "sampled": run["sampled"],
            "silent": run["silent"], "failed": run["failed"], "edges_written": run["edges_written"], "access_log": run["access_log"]}


def _relations(edges: list[dict[str, Any]], calls: list[dict[str, Any]], fields: dict[str, set[str]]) -> list[dict[str, Any]]:
    """兩張表攤成同一種列：一條關係一列。"""
    out = []
    for c in calls:
        out.append({"kind": c["source"], "a": c["caller"], "b": c["callee"], "source": f"svc:{c['caller']}",
                    "target": f"svc:{c['callee']}", "call": True, "candidate": False, "state": f"看過 {c['times']} 輪",
                    "said": f"{c['caller']} 呼叫 {c['callee']}" + ("（訊息佇列）" if c.get("kind") == "messaging" else "")})
    for e in edges:
        status = ontology.status(e)
        state = f"{status} {e['runs_seen']}/{e['runs_both_active']}"
        if e["kind"] == "hosted_on":
            ips = "、".join(e["detail"].get("ips", []))
            said = f"{e['a']} 住在 {e['b']}" + (f"（IP {ips}）" if ips else "")
            target = f"host:{e['b']}"
        else:
            keys, patterns = e["detail"].get("key_fields", {}), "／".join(sorted(set(e["detail"].get("pattern", {}).values())))
            side = {k: _side(keys.get(k, ""), keys.get(k, "") in fields.get(e[k], set())) for k in ("a", "b")}
            said = (f"樣式 {patterns}：{e['a']} 的{side['a']} ↔ {e['b']} 的{side['b']}"
                    f"（方向不明；{_ratio(e)}）")
            target = f"svc:{e['b']}"
        out.append({"kind": e["kind"], "a": e["a"], "b": e["b"], "source": f"svc:{e['a']}", "target": target, "call": False,
                    "candidate": status != "確立", "state": state, "said": said})
    return out


def _edge_rows(edges: list[dict[str, Any]], calls: list[dict[str, Any]], fields: dict[str, set[str]]) -> list[dict[str, Any]]:
    return sorted(({k: r[k] for k in ("kind", "a", "b", "said", "state")} | {"label": LABELS.get(r["kind"], r["kind"])}
                   for r in _relations(edges, calls, fields)), key=lambda r: (RANK.get(r["kind"], 99), r["a"], r["b"]))


def _lines(edges: list[dict[str, Any]], calls: list[dict[str, Any]], fields: dict[str, set[str]]) -> list[dict[str, Any]]:
    """畫圖用：同一對節點（不分方向）只一條線，跟儀表板同樣的規則（顏色取最有份量的來源、全部是候選才畫虛線、箭頭照呼叫方向）。
    只畫系統之間的關係：hosted_on 不畫成線，主機是節點的標籤（回傳的 hosts，IPO-spec 第 9.11 節 A）；表格照樣列出。"""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in _relations([e for e in edges if e["kind"] != "hosted_on"], calls, fields):
        groups.setdefault(tuple(sorted((r["source"], r["target"]))), []).append(r)
    out = []
    for members in groups.values():
        members.sort(key=lambda r: (RANK.get(r["kind"], 99), r["source"]))
        top = members[0]
        both = len({r["source"] for r in members if r["call"]}) > 1
        out.append({"source": top["source"], "target": top["target"], "color": COLORS.get(top["kind"], "#8E8E8E"),
                    "dashed": all(r["candidate"] for r in members), "both": both, "call": any(r["call"] for r in members),
                    "label": ("雙向：" if both else "") + "＋".join(dict.fromkeys(LABELS.get(r["kind"], r["kind"]) for r in members)),
                    "details": [f"{LABELS.get(r['kind'], r['kind'])}：{r['said']}，{r['state']}" for r in members]})
    return out
