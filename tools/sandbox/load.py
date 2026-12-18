"""上傳的日誌檔 → VictoriaLogs 會存的那種資料列（`_time`、`_msg`、結構化的欄位）。

現場是收集端（fluent-bit）把檔案變成這種列：剖析時間、留訊息、改欄位名稱、補上系統與主機的名稱。沙盒在這裡替它做，
所以這裡的設定（欄位改名、時區、固定欄位）要跟現場收集端的設定一致，結果才對得起來；畫面上先給人看前幾筆剖析的結果。

只留結構化的欄位：文字訊息裡的 key=值、句型裡的編號由 Ontology 自己從 `_msg` 找（跟正式環境一樣），這裡不先拆。
讀檔的編碼判斷、格式判斷、檔名裡的日期沿用 tools/log_inventory.py。時間剖析不出來的那一筆不收（VictoriaLogs 會改用收到的時間，
那個時間跟事件無關），筆數照實回報。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from src.ontology import MESSAGE_KEYS, TIME_KEYS, parse_stamp, read_text
from tools.log_inventory import day_from_path, detect_format, sniff

FORMATS = ("jsonl", "w3c", "text")
STANDARD = ("service.name", "log.level", "host.name", "host.ip", "client.address")   # 預覽與缺口檢查看的欄位（README 第 9 節的統一欄位）
# 預設的欄位改名。JSON 的 level 照 deploy/fluent-bit/mq-broker.yaml；IIS 照 README 第 9 節（c-ip → client.address、s-ip → host.ip），
# deploy/fluent-bit/ 還沒有 IIS 範例，對齊前是暫定
DEFAULT_RENAMES = {"w3c": {"c-ip": "client.address", "s-ip": "host.ip", "s-computername": "host.name"},
                   "jsonl": {"level": "log.level"}, "text": {}}
# 純文字：時間後面緊接著的等級字樣（可以有中括號）拆成 log.level、從訊息拿掉，跟 deploy/fluent-bit/ 的 amhs-mcs、cim-eap 範例一樣
RE_TEXT_LEVEL = re.compile(r"^\[?(TRACE|DEBUG|INFO|WARN|WARNING|ERROR|FATAL|CRITICAL)\]?(?:\s+|$)", re.I)
DEFAULT_TZ = {"w3c": "+00:00", "jsonl": "+08:00", "text": "+08:00"}   # IIS 的 W3C 日誌預設寫 UTC；沒寫時區的其他格式預設台灣時間
PREVIEW_ROWS = 5


@dataclass
class FileSettings:
    service: str = ""                                          # 檔案裡沒有 service.name 時，整份都算這個系統
    format: str = "auto"                                       # auto／jsonl／w3c／text
    tz: str = ""                                               # 沒寫時區的時間當成哪一區（+08:00）；空的 = 照格式的預設
    renames: dict[str, str] | None = None                      # 欄位改名；None = 照格式的預設
    constants: dict[str, str] = field(default_factory=dict)    # 每一筆都補上的欄位（收集端加的 host.name、host.ip），檔案裡有的不蓋掉
    split_level: bool = True                                   # 純文字：行首的等級字樣拆成 log.level


@dataclass
class Loaded:
    rows: list[dict[str, Any]]
    format: str
    encoding: str
    tz: str
    renames: dict[str, str]
    records: int = 0           # 剖析出幾筆（多行的算一筆）
    no_time: int = 0           # 其中時間剖析不出來、沒收的
    no_service: int = 0        # 其中沒有系統名稱、沒收的
    problem: str = ""          # 整份讀不了的原因

    def summary(self) -> dict[str, Any]:
        coverage = {name: sum(1 for row in self.rows if row.get(name) not in (None, "")) for name in STANDARD}
        times = [row["_time"] for row in self.rows]
        return {"format": self.format, "encoding": self.encoding, "tz": self.tz, "renames": self.renames,
                "records": self.records, "rows": len(self.rows), "no_time": self.no_time, "no_service": self.no_service,
                "problem": self.problem, "coverage": coverage, "first": min(times, default=""), "last": max(times, default=""),
                "fields": sorted({k for row in self.rows for k in row if not k.startswith("_")}),
                "preview": self.rows[:PREVIEW_ROWS]}


def offset(text: str) -> timezone:
    """「+08:00」「-05:30」「UTC」→ timezone。看不懂就丟 ValueError（畫面上要讓人改，不默默當成 UTC）。"""
    s = text.strip().upper()
    if s in ("Z", "UTC", "+00:00", "0"):
        return timezone.utc
    sign = -1 if s.startswith("-") else 1
    hours, _, minutes = s.lstrip("+-").partition(":")
    try:
        return timezone(sign * timedelta(hours=int(hours), minutes=int(minutes or 0)))
    except ValueError as e:
        raise ValueError(f"時區要寫成 +08:00 這種格式：{text!r}") from e


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _when(value: Any, zone: timezone) -> datetime | None:
    """JSON 裡的時間：帶時區的照用；沒帶的當成 zone；數字是 epoch 秒或毫秒。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000 if value > 1e11 else value
        return datetime.fromtimestamp(seconds, timezone.utc)
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        stamp = parse_stamp(value.strip(), None)
        parsed = stamp[0] if stamp else None
    if parsed is None:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=zone)


def _flatten(doc: Any, prefix: str = "") -> list[tuple[str, Any]]:
    if isinstance(doc, dict):
        return [pair for k, v in doc.items() for pair in _flatten(v, f"{prefix}{k}.")]
    return [(prefix[:-1], doc)]


def _jsonl(fh: Any, zone: timezone) -> tuple[list[tuple[datetime | None, str, dict[str, Any]]], int]:
    out, bad = [], 0
    for line in fh:
        line = line.strip().lstrip("﻿")
        if not line:
            continue
        try:
            doc = json.loads(line)
        except ValueError:
            bad += 1
            continue
        flat = dict(_flatten(doc)) if isinstance(doc, dict) else {}
        time_key = next((k for k in TIME_KEYS if k in flat), None)
        message_key = next((k for k in MESSAGE_KEYS if k in flat), None)
        ts = _when(flat.get(time_key), zone) if time_key else None
        fields = {k: (json.dumps(v, ensure_ascii=False) if isinstance(v, list) else v) for k, v in flat.items()
                  if k not in (time_key, message_key) and v is not None}
        out.append((ts, str(flat.get(message_key) or "") if message_key else "", fields))
    return out, bad


def _w3c(fh: Any, zone: timezone) -> list[tuple[datetime | None, str, dict[str, Any]]]:
    """跟 src/ontology.read_w3c 同樣的欄位處理（去掉 date、time 與值是 - 的欄位），訊息用網址與查詢字串（同一個寫法）。"""
    cols: list[str] = []
    out = []
    for line in fh:
        line = line.rstrip("\r\n")
        if not line or line.startswith("#"):
            if line.startswith("#Fields:"):
                cols = line[len("#Fields:"):].split()
            continue
        parts = line.split(" ")
        if not cols or len(parts) != len(cols):
            continue
        row = dict(zip(cols, parts))
        try:
            ts = datetime.strptime(f"{row.get('date')} {row.get('time')}", "%Y-%m-%d %H:%M:%S").replace(tzinfo=zone)
        except ValueError:
            ts = None
        query = row.get("cs-uri-query", "-")
        message = f"{row.get('cs-uri-stem', '')} {query if query != '-' else ''}".strip()
        out.append((ts, message, {c: v for c, v in row.items() if c not in ("date", "time") and v != "-"}))
    return out


def _level(message: str, split: bool) -> tuple[str, dict[str, Any]]:
    m = RE_TEXT_LEVEL.match(message) if split else None
    return (message[m.end():], {"log.level": m[1].upper()}) if m else (message, {})


def load(path: str, filename: str, settings: FileSettings) -> Loaded:
    """讀一份暫存的上傳檔。filename 是原本的檔名（用來找檔名裡的日期，例如 IIS 的 u_ex261215）。"""
    encoding, head = sniff(path)
    if encoding is None:
        return Loaded([], settings.format, "", settings.tz, {}, problem="看起來是二進位檔（壓縮檔要先解開）")
    fmt = settings.format if settings.format in FORMATS else detect_format(head)
    tz = settings.tz or DEFAULT_TZ[fmt]
    renames = DEFAULT_RENAMES[fmt] if settings.renames is None else settings.renames
    try:
        zone = offset(tz)
    except ValueError as e:
        return Loaded([], fmt, encoding, tz, renames, problem=str(e))
    with open(path, encoding=encoding, errors="replace", newline="") as fh:
        if fmt == "jsonl":
            parsed, _ = _jsonl(fh, zone)
        elif fmt == "w3c":
            parsed = _w3c(fh, zone)
        else:
            day = day_from_path(filename)
            parsed = [(r.ts.replace(tzinfo=zone) if r.ts else None, *_level(r.text, settings.split_level)) for r in read_text(fh, head, day)]
    loaded = Loaded([], fmt, encoding, tz, renames, records=len(parsed))
    for ts, message, fields in parsed:
        if ts is None:
            loaded.no_time += 1
            continue
        row: dict[str, Any] = {"_time": iso(ts), "_msg": message}
        for key, value in fields.items():
            row[renames.get(key, key)] = value if isinstance(value, str) else json.dumps(value) if isinstance(value, bool) else str(value)
        for key, value in settings.constants.items():
            if value and row.get(key) in (None, ""):
                row[key] = value
        if not row.get("service.name"):
            if not settings.service:
                loaded.no_service += 1
                continue
            row["service.name"] = settings.service
        loaded.rows.append(row)
    return loaded
