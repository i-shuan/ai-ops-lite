"""補錄 Ontology 快照用的日誌查詢（sample、count_values、services）的腳本（留著是為了交代來源，測試不會執行它）。

為什麼另一支：record_victoria.py、record_elasticsearch.py 一跑就整份重錄（連 Trace 都要），這兩個查詢是後來加的，
只補錄它們、其他已經錄好的內容原樣不動。兩支完整的腳本也加了同樣兩條，之後整份重錄時會一起錄。

前提：本機拋棄式的 Grafana 13.0.7（127.0.0.1:23000，admin/admin，已裝外掛 victoriametrics-logs-datasource 0.34.0）、
VictoriaLogs v1.17.0（:29428）、Elasticsearch 8.19.23（:29200，關安全性）。Grafana 要連得到後兩者的同一個位址。
做的事：
  1. 把 victoria_logs.json 的 inserted["factory"]（同一批假資料）寫進 VictoriaLogs（dataset=factory）與 Elasticsearch（rec-factory）。
  2. **用 Editor 服務帳號的 Token**，經 Grafana 資料源代理呼叫兩種來源的 sample、count_values，請求與回應原樣記下，
     併進 victoria_logs.json、elasticsearch.json 的 exchanges（同名的覆蓋，其他不動）。

用法：python record_ontology.py <Editor Token 的檔案>
"""
import json
import pathlib
import sys
import time
from datetime import datetime, timedelta, timezone

import httpx

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))
from src.grafana import Grafana, GrafanaError  # noqa: E402
from src.logs import Elasticsearch, LogFields, VictoriaLogs  # noqa: E402

G, VL, ES = "http://127.0.0.1:23000", "http://127.0.0.1:29428", "http://127.0.0.1:29200"
HERE = pathlib.Path(__file__).parent
token = pathlib.Path(sys.argv[1]).read_text().strip()
admin = httpx.Client(base_url=G, auth=("admin", "admin"), timeout=30)
BASE = datetime(2026, 11, 21, 0, 36, 38, tzinfo=timezone.utc)   # 跟另外兩支同一個基準時間
START, END = BASE - timedelta(minutes=60), BASE + timedelta(minutes=1)
SERVICES = ["mq-broker", "cim-eap", "amhs-mcs"]
VALUES = ["S6F12", "lot.dispatch", "HSMS", "NOPE"]
EXPLICIT = {"@timestamp": {"type": "date"}, "service": {"properties": {"name": {"type": "keyword"}}},
            "log": {"properties": {"level": {"type": "keyword"}}}, "message": {"type": "text"}}
vl_file, es_file = HERE / "victoria_logs.json", HERE / "elasticsearch.json"
factory = json.loads(vl_file.read_text(encoding="utf-8"))["inserted"]["factory"]

# ── 寫資料（這支腳本唯一直連 VictoriaLogs、Elasticsearch 的地方）──
vl = httpx.Client(base_url=VL, timeout=30)
have = vl.post("/select/logsql/query", data={"query": '{dataset="factory"} | stats count() as n', "start": "2026-11-01T00:00:00Z"})
if json.loads(have.text.splitlines()[0])["n"] == "0":
    r = vl.post("/insert/jsonline", params={"_stream_fields": "dataset", "_msg_field": "message", "_time_field": "@timestamp"},
                content="\n".join(json.dumps(d) for d in factory))
    assert r.status_code == 200, r.text
    time.sleep(10)   # 寫入後要等幾秒才查得到
es = httpx.Client(base_url=ES, timeout=30)
es.delete("/rec-factory")
es.put("/rec-factory", json={"mappings": {"properties": EXPLICIT}}).raise_for_status()
lines = []
for doc in factory:
    lines += [json.dumps({"index": {}}), json.dumps({k: v for k, v in doc.items() if k != "dataset"}, ensure_ascii=False)]
r = es.post("/rec-factory/_bulk?refresh=true", content="\n".join(lines) + "\n", headers={"Content-Type": "application/x-ndjson"})
assert r.status_code == 200 and not r.json()["errors"], r.text[:300]


def datasource(name, kind, url, **extra):
    old = admin.get(f"/api/datasources/name/{name}")
    if old.status_code == 200:
        admin.delete(f"/api/datasources/uid/{old.json()['uid']}")
    r = admin.post("/api/datasources", json={"name": name, "type": kind, "access": "proxy", "url": url, **extra})
    r.raise_for_status()
    return r.json()["datasource"]["uid"]


vl_uid = datasource("victoria-logs", "victoriametrics-logs-datasource", VL)
es_uid = datasource("rec-elasticsearch", "elasticsearch", ES, jsonData={"index": "rec-*", "timeField": "@timestamp"})
seen: list[dict] = []


def recording(request: httpx.Request) -> httpx.Response:
    """跟 record_victoria.py（form）、record_elasticsearch.py（body）記同一種格式。"""
    with httpx.Client(timeout=30) as http:
        r = http.request(request.method, str(request.url), headers={k: v for k, v in request.headers.items() if k != "host"},
                         content=request.content)
    path = request.url.path.replace(vl_uid, "<uid>").replace(es_uid, "<uid>")
    if path.endswith("/_msearch"):
        req = {"method": request.method, "path": path, "body": request.content.decode()}
    else:
        req = {"method": request.method, "path": path, "params": dict(request.url.params),
               "form": dict(httpx.QueryParams(request.content.decode())) if request.method == "POST" else None}
    seen.append({"request": req, "status": r.status_code, "response": r.text})
    return httpx.Response(r.status_code, content=r.content, headers={"Content-Type": r.headers.get("content-type", "")})


grafana = Grafana(G, token, transport=httpx.MockTransport(recording), retries=0)


def record(into: dict, name: str, call):
    try:
        shown = json.dumps(call(), ensure_ascii=False, default=str)
    except GrafanaError as e:
        shown = f"GrafanaError: {e}"
    into[name] = seen[:]
    seen.clear()
    print(f"{name}: {len(into[name])} 個請求 -> {shown[:170]}")


vlogs = VictoriaLogs(grafana, vl_uid, LogFields(), '{dataset="factory"}')
elastic = Elasticsearch(grafana, es_uid, LogFields(), "rec-factory")
for path, store in ((vl_file, vlogs), (es_file, elastic)):
    data = json.loads(path.read_text(encoding="utf-8"))
    record(data["exchanges"], "sample", lambda: store.sample(SERVICES + ["nobody"], START, END, 2))
    record(data["exchanges"], "count_values", lambda: store.count_values(VALUES, SERVICES, START, END))
    record(data["exchanges"], "count_values_field",
           lambda: store.count_values(["LOT24A0031", "LOT-NOPE"], SERVICES, START, END, field="lot_id"))
    record(data["exchanges"], "services", lambda: store.services(START, END, 10))
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
admin.delete(f"/api/datasources/uid/{es_uid}")
