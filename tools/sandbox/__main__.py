"""日誌沙盒（本機上傳驗證工具）：python -m tools.sandbox [--port 8765] [--llm config.yaml]

拿到現場的日誌檔，不用架 Grafana、VictoriaLogs、資料庫，在本機網頁上傳就看得到 Ontology 快照會切出什麼。
跟正式環境完全隔開：資料庫是暫存的 SQLite、不寫註記、不送出任何東西（設計見 docs/log-sandbox-design.md）。
--llm 給了才讀那份 config.yaml，而且只用它的 llm 一段：事故重播時按了「問 LLM」，證據才會送到那個網址（沙盒唯一會連出去的地方）。
"""
from __future__ import annotations

import argparse
import sys

from src.config import ConfigError, Settings
from src.main import setup_logging
from tools.sandbox.server import serve


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.sandbox", description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8765, help="本機的埠（只綁 127.0.0.1）")
    parser.add_argument("--llm", metavar="CONFIG", help="事故重播要問 LLM 時用這份 config.yaml 的 llm 一段（沒給 = 不問）")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    setup_logging(args.log_level)
    llm = None
    if args.llm:
        try:
            llm = Settings.load(args.llm)
        except (ConfigError, OSError) as e:
            print(f"讀不了 {args.llm}：{e}", file=sys.stderr)
            return 2
        if not (llm.llm_api_url and llm.llm_model):
            print(f"{args.llm} 沒有設定 llm.url、llm.model", file=sys.stderr)
            return 2
    serve(args.port, llm)
    return 0


if __name__ == "__main__":
    sys.exit(main())
