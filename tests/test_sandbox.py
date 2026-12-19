"""tools/sandbox：上傳的檔案剖析成資料列、只回日誌查詢的假資料源、跟正式的快照是同一套邏輯、網頁只接受本機。"""
from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import HTTPServer

import httpx
import pytest

from src import snapshot
from src.db import Database
from src.grafana import Grafana
from src.logs import VictoriaLogs
from tests.conftest import FakeGrafana
from tools.sandbox import core
from tools.sandbox.core import Sandbox
from tools.sandbox.load import FileSettings
from tools.sandbox.server import make_handler

LOTS = [f"LOT{n:04d}" for n in range(30)]


def jsonl(days: list[int]) -> bytes:
    """web-portal：時間沒寫時區、欄位是巢狀的、批號只在訊息文字裡。"""
    out = []
    for d in days:
        for i, lot in enumerate(LOTS * 2):
            t = datetime(2026, 12, d, 9, 0) + timedelta(minutes=i * 3)
            out.append(json.dumps({"@timestamp": t.isoformat(), "service": {"name": "web-portal"},
                                   "host": {"name": "app-01", "ip": "10.0.0.1"}, "message": f"query lot={lot} by user u{i % 7}"}))
    return ("\n".join(out) + "\n").encode()


def text(days: list[int]) -> bytes:
    """lot-gw：純文字，有一筆帶兩行堆疊的錯誤。"""
    out = []
    for d in days:
        for i, lot in enumerate(LOTS * 2):
            t = datetime(2026, 12, d, 9, 0, 1) + timedelta(minutes=i * 3)
            out.append(f"{t:%Y-%m-%d %H:%M:%S} INFO dispatch lot_id={lot} to recipe")
        out += [f"2026-12-{d:02d} 12:30:00 ERROR failed lot_id=LOT0001", "  at Foo.bar(Foo.java:12)", "  at Baz.q(Baz.java:3)"]
    return ("\n".join(out) + "\n").encode()


def w3c(days: list[int]) -> bytes:
    """recipe-svc 的 IIS 日誌（UTC）：呼叫端是 lot-gw 的 IP。"""
    out = ["#Software: Microsoft Internet Information Services 10.0",
           "#Fields: date time s-ip cs-method cs-uri-stem cs-uri-query s-port c-ip sc-status s-computername"]
    for d in days:
        for i, lot in enumerate(LOTS * 2):
            t = datetime(2026, 12, d, 1, 0, 2) + timedelta(minutes=i * 3)
            out.append(f"{t:%Y-%m-%d %H:%M:%S} 10.0.0.3 GET /recipe/get lot={lot} 80 10.0.0.2 200 app-03")
    return ("\n".join(out) + "\n").encode()


@pytest.fixture
def sandbox():
    sb = Sandbox()
    yield sb
    sb.close()


def loaded(sb: Sandbox, days: list[int] = [16, 17]) -> Sandbox:
    sb.add("portal.jsonl", jsonl(days), FileSettings())
    sb.add("lotgw.log", text(days), FileSettings(service="lot-gw", constants={"host.name": "app-02", "host.ip": "10.0.0.2"}))
    sb.add("u_ex261216.log", w3c(days), FileSettings(service="recipe-svc"))
    return sb


# ── 剖析 ──
def test_each_format_becomes_victorialogs_rows_with_the_unified_fields(sandbox):
    loaded(sandbox, [16])
    portal, gw, recipe = (u.loaded for u in sandbox.uploads.values())
    assert (portal.format, gw.format, recipe.format) == ("jsonl", "text", "w3c")
    # JSON：巢狀攤平；沒寫時區的時間當成 +08:00（09:00 台灣 = 01:00 UTC）
    assert portal.rows[0] == {"_time": "2026-12-16T01:00:00.000000Z", "_msg": "query lot=LOT0000 by user u0",
                              "service.name": "web-portal", "host.name": "app-01", "host.ip": "10.0.0.1"}
    # 純文字：多行的錯誤併成一筆，系統名稱與主機由設定補上
    error = next(r for r in gw.rows if r.get("log.level") == "ERROR")   # 行首的等級拆成 log.level（見下面等級那個測試）
    assert error["_msg"].splitlines() == ["failed lot_id=LOT0001", "at Foo.bar(Foo.java:12)", "at Baz.q(Baz.java:3)"]
    assert (gw.records, len(gw.rows)) == (61, 61)
    assert {k: error[k] for k in ("service.name", "host.name", "host.ip")} == {"service.name": "lot-gw", "host.name": "app-02", "host.ip": "10.0.0.2"}
    # IIS：預設的欄位改名（README 第 9 節）、時間當 UTC、值是 - 的欄位不收
    assert {k: recipe.rows[0][k] for k in ("_time", "client.address", "host.ip", "host.name")} == {
        "_time": "2026-12-16T01:00:02.000000Z", "client.address": "10.0.0.2", "host.ip": "10.0.0.3", "host.name": "app-03"}
    assert recipe.rows[0]["_msg"] == "/recipe/get lot=LOT0000"


def test_what_cannot_be_parsed_is_counted_not_guessed(sandbox):
    # 行首只有時刻沒有日期、檔名也沒有日期：時間剖析不出來，整份都不收
    up = sandbox.add("app.log", b"09:00:01 INFO start\n09:00:02 INFO ok\n", FileSettings(service="x"))
    assert (up.loaded.records, up.loaded.no_time, up.loaded.rows) == (2, 2, [])
    # 同一份放進檔名有日期的路徑：日期從檔名補
    up = sandbox.add("logs/20261216/app.log", b"09:00:01 INFO start\n", FileSettings(service="x"))
    assert up.loaded.rows[0]["_time"] == "2026-12-16T01:00:01.000000Z"
    # 沒有 service.name、也沒填系統名稱：不收，照實數
    up = sandbox.add("noname.jsonl", b'{"time":"2026-12-16T01:00:00Z","message":"hi"}\n', FileSettings())
    assert (up.loaded.no_service, up.loaded.rows) == (1, [])
    # 設定補的欄位不蓋掉檔案裡本來就有的
    up = sandbox.add("h.jsonl", b'{"time":"2026-12-16T01:00:00Z","message":"hi","host.name":"real"}\n',
                     FileSettings(service="x", constants={"host.name": "filled"}))
    assert up.loaded.rows[0]["host.name"] == "real"
    # 時區寫錯：整份不讀，告訴人原因（不默默當成 UTC）
    up = sandbox.add("bad.jsonl", b'{"time":"2026-12-16T01:00:00","message":"hi"}\n', FileSettings(service="x", tz="Taipei"))
    assert "時區" in up.loaded.problem and up.loaded.rows == []


def test_changing_the_settings_reparses_the_same_file(sandbox):
    up = sandbox.add("u_ex261216.log", w3c([16]), FileSettings(service="recipe-svc"))
    assert "client.address" in up.loaded.rows[0]
    up = sandbox.update(up.id, FileSettings(service="recipe-svc", renames={}, tz="+08:00"))
    assert "client.address" not in up.loaded.rows[0] and up.loaded.rows[0]["c-ip"] == "10.0.0.2"
    assert up.loaded.rows[0]["_time"] == "2026-12-15T17:00:02.000000Z"


# ── 假的資料源：只回日誌查詢 ──
def test_the_sandbox_answers_log_queries_and_refuses_everything_else(sandbox):
    loaded(sandbox, [16])
    logs = sandbox.log_store(sandbox.settings())   # 正式的 VictoriaLogs 類別，經正式的 Grafana client 問沙盒
    day = datetime(2026, 12, 16, tzinfo=timezone.utc)
    assert logs.services(day, day + timedelta(days=1), 10) == ["lot-gw", "recipe-svc", "web-portal"]
    assert logs.count_logs(["lot-gw"], day, day + timedelta(days=1))["services"] == 61
    client = httpx.Client(transport=httpx.MockTransport(sandbox.handle), base_url=core.GRAFANA_URL)
    assert client.post(f"/api/datasources/proxy/uid/{core.UID}/select/logsql/query",
                       data={"query": "* | some_new_pipe", "start": "2026-12-16T00:00:00Z", "end": "2026-12-17T00:00:00Z"}).status_code == 400
    for method, path in [("POST", "/api/annotations"), ("GET", f"/api/datasources/proxy/uid/{core.UID}/api/v1/query_range"),
                         ("GET", f"/api/datasources/proxy/uid/{core.UID}/api/traces"), ("POST", "/incidents"),
                         ("POST", f"/api/datasources/proxy/uid/other/select/logsql/query")]:
        assert client.request(method, path).status_code == 400, path


# ── 跟正式的快照是同一套邏輯 ──
def test_the_snapshot_is_the_same_as_snapshot_run_on_the_same_rows(sandbox, tmp_path):
    result = loaded(sandbox).run_snapshot()
    sandbox_db = Database(sandbox.settings().database_url)
    try:
        got = sandbox_db.all_ontology_edges()
    finally:
        sandbox_db.close()
    # 同一批資料列交給測試的假 Grafana，直接叫 snapshot.run，每天一次
    fake = FakeGrafana(shift=timedelta(0))
    fake.logs = sorted((r for u in sandbox.uploads.values() for r in u.loaded.rows), key=lambda r: r["_time"])
    logs = VictoriaLogs(Grafana("http://grafana.test", "t", transport=fake.transport, retries=0), "vl", sandbox.settings().log_fields)
    db = Database(f"sqlite:///{tmp_path / 'direct.db'}")
    try:
        for day in sandbox.days():
            snapshot.run(sandbox.settings(), now=day + timedelta(days=1), logs=logs, db=db)
        want = db.all_ontology_edges()
    finally:
        db.close()
    assert [(e["kind"], e["a"], e["b"], e["key"], e["runs_seen"], e["runs_both_active"]) for e in got] == \
           [(e["kind"], e["a"], e["b"], e["key"], e["runs_seen"], e["runs_both_active"]) for e in want]
    # 畫面上看得到的：三個系統各住一台主機、存取日誌對出 lot-gw 呼叫 recipe-svc、兩天都看到的共用鍵是確立的
    kinds = {(e["kind"], e["a"], e["b"]) for e in result["edges"]}
    assert {("hosted_on", "web-portal", "app-01"), ("hosted_on", "lot-gw", "app-02"), ("hosted_on", "recipe-svc", "app-03"),
            ("access_log", "lot-gw", "recipe-svc")} <= kinds
    assert any(e["kind"] == "shared_key" and e["state"].startswith("確立") for e in result["edges"])
    # 關係圖只畫系統之間的線；主機是節點的標籤（IPO-spec 第 9.11 節 A），表格照樣列 hosted_on
    assert not any(l["target"].startswith("host:") or l["source"].startswith("host:") for l in result["lines"])
    assert result["hosts"] == {"lot-gw": ["app-02"], "recipe-svc": ["app-03"], "web-portal": ["app-01"]}
    assert result["days"] == ["2026-12-16", "2026-12-17"] and len(result["runs"]) == 2
    assert {c["service"] for c in result["candidates"]} >= {"recipe-svc"}
    # 鍵在哪裡講清楚：lot-gw 是純文字日誌，lot_id 是 Ontology 從訊息的 key=值 拆出來的，不是結構化欄位
    assert {(c["service"], c["where"]) for c in result["candidates"]} >= {("lot-gw", "訊息裡的 lot_id=…"), ("recipe-svc", "欄位 cs-uri-query")}


# ── 網頁 ──
@pytest.fixture
def served(sandbox):
    httpd = HTTPServer(("127.0.0.1", 0), make_handler(sandbox))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def test_upload_preview_and_snapshot_over_http(served):
    with httpx.Client(base_url=served) as client:
        assert "日誌沙盒" in client.get("/").text
        settings = json.dumps({"service": "批次閘道", "constants": {"host.name": "app-02"}}, ensure_ascii=False)
        state = client.put("/api/files", params={"name": "gw.log", "settings": settings}, content=text([16])).json()
        up = state["uploads"][0]
        assert up["rows"] == 61 and up["coverage"]["host.name"] == 61 and len(up["preview"]) == 5
        assert up["preview"][0]["service.name"] == "批次閘道"
        state = client.post(f"/api/files/{up['id']}", json={"service": "lot-gw", "renames": {}, "constants": {}}).json()
        assert state["uploads"][0]["preview"][0]["service.name"] == "lot-gw" and state["services"][0]["host.name"] == 0
        assert client.post("/api/snapshot").json()["days"] == ["2026-12-16"]
        assert client.post("/api/files/99", json={}).status_code == 404
        assert client.put("/api/files", params={"settings": '{"format": "csv"}'}, content=b"x").status_code == 400
        assert client.delete(f"/api/files/{up['id']}").json()["uploads"] == []
        assert client.post("/api/snapshot").status_code == 400   # 沒有資料：告訴人原因


def test_only_pages_opened_from_this_machine_get_an_answer(served):
    with httpx.Client(base_url=served) as client:
        assert client.get("/api/state", headers={"Host": "evil.example:80"}).status_code == 403   # DNS rebinding
        assert client.post("/api/snapshot", headers={"Origin": "https://evil.example"}).status_code == 403
        assert client.get("/api/state").status_code == 200


# ── 頁籤二：事故重播 ──
START = datetime(2026, 12, 16, 4, 0, tzinfo=timezone.utc)    # lot-gw 那筆 ERROR 在 12:30 台灣時間 = 04:30 UTC
NOW = datetime(2026, 12, 16, 4, 45, tzinfo=timezone.utc)


def test_plain_text_lines_get_their_level_like_the_fluent_bit_examples(sandbox):
    up = sandbox.add("lotgw.log", text([16]), FileSettings(service="lot-gw"))
    first = up.loaded.rows[0]
    assert (first["log.level"], first["_msg"]) == ("INFO", "dispatch lot_id=LOT0000 to recipe")
    error = next(r for r in up.loaded.rows if r["log.level"] == "ERROR")
    assert error["_msg"].splitlines()[0] == "failed lot_id=LOT0001"
    # 關掉就整行留在訊息裡，沒有等級欄位（畫面上會列成缺口）
    up = sandbox.update(up.id, FileSettings(service="lot-gw", split_level=False))
    assert "log.level" not in up.loaded.rows[0] and up.loaded.rows[0]["_msg"].startswith("INFO ")
    # JSON 的 level 照 mq-broker 範例改成 log.level
    up = sandbox.add("q.jsonl", b'{"time":"2026-12-16T01:00:00Z","level":"ERROR","message":"queue full"}\n', FileSettings(service="mq"))
    assert up.loaded.rows[0]["log.level"] == "ERROR"


def test_replay_runs_the_real_round_steps_without_the_llm_and_sends_nothing(sandbox):
    loaded(sandbox).run_snapshot()
    asked: list[str] = []
    handle = sandbox.handle
    sandbox.handle = lambda request: asked.append(request.url.path) or handle(request)
    result = sandbox.replay(["lot-gw"], START, NOW)
    [inc] = result["incidents"]
    assert inc["services"] == ["lot-gw"] and not inc["analyzed"] and inc["summary"].startswith("[未經分析]")
    # 正式的證據：撈到那筆錯誤，原文進了送給 LLM 的內容；頁籤一快照學到的存取日誌呼叫進了關係
    assert [e["message"].splitlines()[0] for e in inc["evidence"]["error_logs"]] == ["failed lot_id=LOT0001"]
    assert "failed lot_id=LOT0001" in inc["prompt"]
    assert {(e["upstream"], e["downstream"], e["source"]) for e in inc["evidence"]["edges"]} == {("recipe-svc", "lot-gw", "access_log")}
    assert result["relations_from_snapshot"] and result["llm"] is None
    # 只問了日誌：沒有註記、指標、Trace 的請求
    assert asked and set(asked) == {f"/api/datasources/proxy/uid/{core.UID}/select/logsql/query"}
    assert "根因分析｜[未經分析]" in inc["annotation"]


def test_replay_merges_only_what_the_real_rule_merges(sandbox):
    loaded(sandbox).run_snapshot()
    # recipe-svc 跟 lot-gw 之間只有存取日誌學到的呼叫，這段時間沒有失敗的呼叫、錯誤日誌也沒指名對方：不合併
    result = sandbox.replay(["lot-gw", "recipe-svc"], START, NOW)
    assert result["links"] == [] and sorted(i["services"][0] for i in result["incidents"]) == ["lot-gw", "recipe-svc"]


def test_replay_asks_the_llm_only_when_told_and_only_with_the_llm_settings(tmp_path):
    from src.config import Settings
    sent: list[httpx.Request] = []
    answer = {"summary": "lot-gw 處理 LOT0001 時失敗", "chain": [{"system": "lot-gw", "what": "failed lot_id=LOT0001"}],
              "alternatives": [], "actions": [], "systems": ["lot-gw"], "ids": ["LOT0001"]}
    reply = lambda r: sent.append(r) or httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(answer, ensure_ascii=False)}}]})
    llm = Settings(grafana_url="http://real-grafana.test", grafana_token="secret-grafana", webhook_token="w",
                   llm_api_url="http://llm.test/v1", llm_api_key="llm-key", llm_model="m")
    sb = Sandbox(llm=llm, llm_transport=httpx.MockTransport(reply))
    try:
        loaded(sb)
        assert sb.state()["llm"] == {"host": "llm.test", "model": "m"}   # 畫面只拿得到主機與模型
        sb.replay(["lot-gw"], START, NOW)
        assert sent == []                                                  # 沒說要問就不問
        [inc] = sb.replay(["lot-gw"], START, NOW, use_llm=True)["incidents"]
        assert len(sent) == 1 and sent[0].url.host == "llm.test" and sent[0].headers["authorization"] == "Bearer llm-key"
        assert "failed lot_id=LOT0001" in json.loads(sent[0].content)["messages"][1]["content"]
        assert inc["analyzed"] and inc["summary"].startswith("[LLM 推論]") and inc["chain"][0]["source"] == "lot-gw"
        assert sb.settings(with_llm=True).grafana_url == core.GRAFANA_URL   # 只借 llm 那一段，Grafana 還是沙盒自己
    finally:
        sb.close()
    with pytest.raises(ValueError, match="--llm"):
        loaded(Sandbox()).replay(["lot-gw"], START, NOW, use_llm=True)


def test_replay_over_http(served):
    with httpx.Client(base_url=served) as client:
        client.put("/api/files", params={"name": "gw.log", "settings": json.dumps({"service": "lot-gw"})}, content=text([16]))
        state = client.get("/api/state").json()
        assert state["services"][0]["first_error"] == "2026-12-16T04:30:00.000000Z" and state["snapshot"] is False
        got = client.post("/api/replay", json={"services": ["lot-gw"], "started_at": "2026-12-16 04:00:00", "now": "2026-12-16T04:45:00Z"})
        assert got.status_code == 200 and got.json()["incidents"][0]["evidence"]["error_logs"]
        assert client.post("/api/replay", json={"services": ["lot-gw"], "started_at": "x", "now": "y"}).status_code == 400
        assert client.post("/api/replay", json={"services": [], "started_at": "2026-12-16 04:00", "now": "2026-12-16 04:45"}).status_code == 400
        assert "--llm" in client.post("/api/replay", json={"services": ["lot-gw"], "started_at": "2026-12-16 04:00",
                                                          "now": "2026-12-16 04:45", "llm": True}).json()["error"]
