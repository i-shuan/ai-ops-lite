"""日誌沙盒的網頁：只綁 127.0.0.1、一次處理一個請求（一個人在本機用，不用鎖）。

  GET    /                 頁面
  GET    /api/state        上傳了哪些檔案、每份剖析的結果與前幾筆預覽、各系統的欄位涵蓋
  PUT    /api/files?name=&settings=  上傳一份檔案（本文就是檔案原文；settings 是剖析設定的 JSON）
  POST   /api/files/<id>   改一份檔案的設定並重新剖析（本文是設定的 JSON）
  DELETE /api/files/<id>   拿掉一份檔案
  POST   /api/snapshot     照資料的日期每天跑一次 Ontology 快照，回結果
  POST   /api/replay       事故重播：{services, started_at, now, llm}（時間是 UTC 的 ISO 字串）；llm 是 true 才問 LLM（要 --llm）

只接受 Host 是 127.0.0.1／localhost 的請求（擋 DNS rebinding：別的網站不能借瀏覽器讀到上傳的日誌）；
會改東西的請求帶了 Origin 就要是自己。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from tools.sandbox.core import Sandbox
from tools.sandbox.load import FORMATS, FileSettings

log = logging.getLogger("aiops-lite.sandbox")
PAGE = Path(__file__).with_name("page.html")
MAX_UPLOAD_BYTES = 200 * 1024 * 1024   # 一份檔案最多這麼大（整份讀進記憶體）。成本上限


def file_settings(raw: Any) -> FileSettings:
    """畫面送來的設定 → FileSettings。格式不對丟 ValueError（回 400，讓人改）。"""
    if not isinstance(raw, dict):
        raise ValueError("設定要是 JSON 物件")
    fmt = str(raw.get("format") or "auto")
    if fmt != "auto" and fmt not in FORMATS:
        raise ValueError(f"格式只能是 auto、{'、'.join(FORMATS)}")
    renames = raw.get("renames")
    for name, value in (("renames", renames), ("constants", raw.get("constants") or {})):
        if value is not None and not (isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())):
            raise ValueError(f"{name} 要是「欄位: 文字」的物件")
    return FileSettings(service=str(raw.get("service") or "").strip(), format=fmt, tz=str(raw.get("tz") or "").strip(),
                        renames=renames, constants=dict(raw.get("constants") or {}), split_level=raw.get("split_level") is not False)


def utc(raw: Any, name: str) -> datetime:
    try:
        t = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
    except ValueError as e:
        raise ValueError(f"{name} 要寫成 2026-12-16 02:00:00 這種格式（UTC）") from e
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def make_handler(sandbox: Sandbox) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            log.debug(fmt, *args)

        def _send(self, status: int, body: bytes, kind: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, data: Any) -> None:
            self._send(status, json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"), "application/json; charset=utf-8")

        def _allowed(self) -> bool:
            port = self.server.server_address[1]
            hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
            if self.headers.get("Host") not in hosts:
                self._json(403, {"error": "只接受從 127.0.0.1 或 localhost 開的頁面"})
                return False
            origin = self.headers.get("Origin")
            if self.command != "GET" and origin and urlsplit(origin).netloc not in hosts:
                self._json(403, {"error": "不接受別的網站送來的請求"})
                return False
            return True

        def _body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_UPLOAD_BYTES:
                raise ValueError(f"檔案超過 {MAX_UPLOAD_BYTES // 1024 // 1024} MB：先切小一點（或只取幾天）")
            return self.rfile.read(length)

        def _route(self) -> None:
            url = urlsplit(self.path)
            parts = url.path.strip("/").split("/")
            if self.command == "GET" and url.path == "/":
                self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            elif self.command == "GET" and url.path == "/api/state":
                self._json(200, sandbox.state())
            elif self.command == "PUT" and url.path == "/api/files":
                query = parse_qs(url.query)
                name = (query.get("name") or ["upload.log"])[0]
                settings = file_settings(json.loads((query.get("settings") or ["{}"])[0]))
                sandbox.add(name, self._body(), settings)
                self._json(200, sandbox.state())
            elif parts[:2] == ["api", "files"] and len(parts) == 3 and parts[2].isdigit() and int(parts[2]) in sandbox.uploads:
                if self.command == "POST":
                    sandbox.update(int(parts[2]), file_settings(json.loads(self._body() or b"{}")))
                elif self.command == "DELETE":
                    sandbox.remove(int(parts[2]))
                else:
                    raise LookupError
                self._json(200, sandbox.state())
            elif self.command == "POST" and url.path == "/api/replay":
                raw = json.loads(self._body() or b"{}")
                services = raw.get("services") or []
                if not (isinstance(services, list) and all(isinstance(s, str) for s in services)):
                    raise ValueError("services 要是系統名稱的清單")
                self._json(200, sandbox.replay(services, utc(raw.get("started_at"), "告警開始"), utc(raw.get("now"), "分析的時間點"),
                                               use_llm=raw.get("llm") is True))
            elif self.command == "POST" and url.path == "/api/snapshot":
                if not sandbox.days():
                    raise ValueError("還沒有可用的資料列：先上傳檔案，並確認時間與系統名稱剖析得出來")
                self._json(200, sandbox.run_snapshot())
            else:
                raise LookupError

        def _handle(self) -> None:
            if not self._allowed():
                return
            try:
                self._route()
            except LookupError:
                self._json(404, {"error": "沒有這個路徑或檔案"})
            except ValueError as e:   # 含 JSON 解析失敗
                self._json(400, {"error": str(e)})
            except Exception as e:     # 沙盒是開發工具：把原因顯示在畫面上，log 留完整的堆疊
                log.exception("處理 %s %s 失敗", self.command, self.path)
                self._json(500, {"error": f"{type(e).__name__}: {e}"})

        do_GET = do_PUT = do_POST = do_DELETE = _handle

    return Handler


def serve(port: int, llm: Any = None) -> None:
    """llm：--llm 讀進來的 Settings（只用 llm 一段）；None = 事故重播不問 LLM。"""
    sandbox = Sandbox(llm=llm)
    httpd = HTTPServer(("127.0.0.1", port), make_handler(sandbox))
    log.info("日誌沙盒：http://127.0.0.1:%d/（只在本機；資料在 %s，結束就刪）", port, sandbox.workdir)
    view = sandbox.llm_view()
    log.info("事故重播的 LLM：%s", f"按了「問 LLM」才送到 {view['host']}（{view['model']}）" if view else "沒有（啟動時加 --llm config.yaml 才能問）")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        sandbox.close()
