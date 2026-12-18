"""日誌沙盒（本機上傳驗證工具）：python -m tools.sandbox [--port 8765]

拿到現場的日誌檔，不用架 Grafana、VictoriaLogs、資料庫，在本機網頁上傳就看得到 Ontology 快照會切出什麼。
跟正式環境完全隔開：不讀 config.yaml、資料庫是暫存的 SQLite、不送出任何東西（設計見 docs/log-sandbox-design.md）。
"""
from __future__ import annotations

import argparse
import sys

from src.main import setup_logging
from tools.sandbox.server import serve


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.sandbox", description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8765, help="本機的埠（只綁 127.0.0.1）")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    setup_logging(args.log_level)
    serve(args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
