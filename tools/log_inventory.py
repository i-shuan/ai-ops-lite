"""日誌盤點（離線工具）：讀幾份日誌檔，列出裡面有哪些欄位、各自像什麼角色、從哪裡來、跨來源有哪些欄位的值重疊。

用途：建 ontology 之前，先確認「只看資料、不手寫類型」能不能自己分出批號、機台、動作這些東西。
不是 aiops-lite 服務的一部分：不讀 config.yaml、不連 Grafana、不寫資料庫，src/ 不准 import 它。
只用標準函式庫，把這一個檔案複製到有日誌的電腦，用 Python 3.9 以上就能跑：

    python log_inventory.py --source gw="D:/logs/gw/*.txt" --source web="D:/logs/iis/**/*.log" --out report.md

--source 的格式是「名稱=檔案」，檔案可以是萬用字元（** 會往下找子資料夾）或資料夾（底下全部的檔案）。名稱自己取，報告用它稱呼這個來源。
報告預設不含任何原始值：值只用「長相」表示（大寫→A、小寫→a、數字→9、中文→字），可以貼出去討論。
加 --raw 會多列原文用字：遮掉編號後的訊息句型、句型裡會換的字、應用的路徑、被提到的名稱。貼出去之前自己看過。

怎麼判斷（每個角色在報告裡都附上依據，判錯時看得出是哪一條）：
  欄位     結構化的直接用（IIS W3C 的欄位、JSON 的鍵）；文字訊息裡的 key=值、key[值]、key: 值；句型裡被遮掉的編號（{句型}#p1…）；
           幾個句型只差一個字時，那個位置也算一個欄位（{骨架}#w{位置}，通常是動作或結果的種類）
  角色     看值的行為：有幾種、只出現一次的比例、同一個值從第一次到最後一次隔多久（佔整段時間的比例）、值有沒有也出現在別的來源
  同一實體 兩個欄位的值重疊（較小那一邊有多少比例也在另一邊）
  應用     W3C 日誌依網址的第一層路徑再分
  提及     某個來源的文字裡原樣出現別的來源、應用或主機的名稱
所有門檻都是起始值，未驗證泛化（見各常數的註解）。時間不換時區：同一個來源裡比先後、算壽命，不跨來源比時間。
"""
from __future__ import annotations

import argparse
import codecs
import glob
import hashlib
import json
import os
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime
from itertools import combinations
from typing import Any, Iterable, Iterator

# ── 門檻（起始值，未驗證泛化）──
ENUM_MAX_DISTINCT = 20          # 種類不超過這麼多，算狀態／列舉
ONE_SHOT_SHARE = 0.9            # 這麼多比例的值只出現一次，算請求／交易編號
LONG_LIVED_SHARE = 0.5          # 同一個值的活躍時間（中位數）佔整段時間這麼多以上，算資源；以下算流程物件
NUMERIC_SHARE = 0.9             # 這麼多比例的值是數字，算數值
TEXT_SHARE = 0.5                # 這麼多比例的值有空白，算文字
REFERENCE_SHARE = 0.5           # 這麼多比例的值是已知名稱，算參照
MIN_SHARED_VALUES = 3           # 兩個欄位至少共用這麼多個值，才列成重疊
SAME_ENTITY_CONTAINMENT = 0.5   # 較小那一邊有這麼多比例的值也在另一邊，算同一種實體
MAX_POSTING = 20                # 一個值出現在超過這麼多個欄位，太普遍，不拿來比重疊
MIN_NAME_CHARS = 3              # 名稱至少這麼長才拿來比對參照與提及（跟 src/rca.py 同一個理由）

# ── 防止記憶體爆掉的上限 ──
MAX_VALUES_PER_FIELD = 50_000
MAX_FIELDS_PER_SOURCE = 300
MAX_TOKENS_PER_SOURCE = 50_000
MAX_MESSAGE_CHARS = 2000
MAX_PARAMS = 5                  # 一個句型最多取前幾個被遮掉的編號當欄位
REPORT_FIELDS = 40              # 每個來源在報告裡列幾個欄位

HOST_FIELDS = {"s-computername", "host", "host.name", "hostname", "s-ip", "host.ip"}
TIME_KEYS = ("@timestamp", "timestamp", "time", "ts", "datetime")
MESSAGE_KEYS = ("message", "msg", "body", "body.text", "log")

# ── 時間 ──
_TIME = r"(?P<h>\d{1,2}):(?P<mi>\d{2}):(?P<s>\d{2})(?:[.,:](?P<f>\d{1,7}))?"
_AMPM = r"上午|下午|AM|PM|am|pm"
_LEAD = r"^[\[(\s]{0,3}"
RE_YMD = re.compile(_LEAD + r"(?P<y>\d{4})[-/.](?P<mo>\d{1,2})[-/.](?P<d>\d{1,2})[ T]+(?:(?P<p1>" + _AMPM + r")\s*)?"
                    + _TIME + r"(?:\s*(?P<p2>" + _AMPM + r")(?![A-Za-z]))?")
RE_MDY = re.compile(_LEAD + r"(?P<mo>\d{1,2})/(?P<d>\d{1,2})/(?P<y>\d{4})[ T]+(?:(?P<p1>" + _AMPM + r")\s*)?"
                    + _TIME + r"(?:\s*(?P<p2>" + _AMPM + r")(?![A-Za-z]))?")
RE_HMS = re.compile(_LEAD + _TIME + r"(?!\d)")
RE_PATH_DAYS = (re.compile(r"u_ex(\d{2})(\d{2})(\d{2})", re.I), re.compile(r"(?<!\d)(20\d{2})[-_.]?(\d{2})[-_.]?(\d{2})(?!\d)"))

# ── 欄位與句型 ──
RE_KV_EQ = re.compile(r"(?<![\w.\-])([A-Za-z_][\w.\-]{0,40})=([^\s~,;&|\])\"'<>]{1,120})")
RE_KV_BRACKET = re.compile(r"(?<!\w)([A-Za-z_]\w{0,40})\[([^\[\]\r\n]{1,120})\]")
RE_KV_COLON = re.compile(r"(?<![\w./\-])([A-Za-z_][\w\-]{1,40})\s*[:：]\s*([^\s,;~|\[(][^\s,;~|]{0,119})")
NOT_KEYS = {"http", "https", "ftp", "file", "net.tcp"}
RE_HAS_DIGIT = re.compile(r"[\w.\-:/\\@]*\d[\w.\-:/\\@]*", re.ASCII)
RE_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_\-]{2,40}", re.ASCII)
RE_NUM = re.compile(r"-?\d+(?:\.\d+)?")
RE_IPV4 = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?")
RE_GUID = re.compile(r"[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}")
RE_ERROR = re.compile(r"\b(?:ERROR|FATAL|CRITICAL|EXCEPTION|FAIL(?:ED|URE)?)\b|Exception|錯誤|失敗", re.I)
RE_WARN = re.compile(r"\b(?:WARN|WARNING)\b|警告", re.I)


class Record:
    __slots__ = ("ts", "fields", "template", "words", "text", "lines", "level", "app", "status")

    def __init__(self, ts: datetime | None, fields: list[tuple[str, str]], text: str, *, template: str | None = None,
                 words: list[str] | None = None, lines: int = 1, level: str = "other", app: str | None = None, status: str | None = None):
        self.ts, self.fields, self.text, self.template, self.words = ts, fields, text, template, words
        self.lines, self.level, self.app, self.status = lines, level, app, status


def _build(m: re.Match, y: int, mo: int, d: int) -> datetime | None:
    groups = m.groupdict()
    hour, ampm = int(m["h"]), (groups.get("p1") or groups.get("p2") or "").lower()
    if ampm in ("下午", "pm") and hour < 12:
        hour += 12
    elif ampm in ("上午", "am") and hour == 12:
        hour = 0
    try:
        return datetime(y, mo, d, hour, int(m["mi"]), int(m["s"]), int(((m["f"] or "") + "000000")[:6]))
    except ValueError:
        return None


def parse_stamp(line: str, day: datetime | None) -> tuple[datetime | None, int] | None:
    """行首是時間就回 (時間, 時間字串的長度)；只有時刻沒有日期時用 day 補日期，補不到時間是 None。不是時間開頭回 None。"""
    for rx in (RE_YMD, RE_MDY):
        m = rx.match(line)
        if m:
            return _build(m, int(m["y"]), int(m["mo"]), int(m["d"])), m.end()
    m = RE_HMS.match(line)
    if m:
        return (_build(m, day.year, day.month, day.day) if day else None), m.end()
    return None


def day_from_path(path: str) -> datetime | None:
    """路徑裡的日期（IIS 的 u_ex261215、資料夾 20261216）：取最後一個。"""
    found = None
    for i, rx in enumerate(RE_PATH_DAYS):
        for m in rx.finditer(path.replace("\\", "/")):
            y = int(m[1]) + (2000 if i == 0 else 0)
            try:
                found = datetime(y, int(m[2]), int(m[3]))
            except ValueError:
                continue
    return found


def extract_kv(text: str) -> list[tuple[str, str]]:
    out = [(k, v) for k, v in RE_KV_EQ.findall(text)]
    out += [(k, v.strip()) for k, v in RE_KV_BRACKET.findall(text) if v.strip()]
    out += [(k, v) for k, v in RE_KV_COLON.findall(text) if k.lower() not in NOT_KEYS and not v.startswith("//")]
    return [(k, v.rstrip("])}>.,")) for k, v in out if v.rstrip("])}>.,")]


def make_template(line: str) -> tuple[str, list[str]]:
    """key=值、key[值] 的值換成 <*>，其餘含數字的字串也換成 <*>（被換掉的依序回傳）。"""
    s = RE_KV_EQ.sub(lambda m: f"{m[1]}=<*>", line[:MAX_MESSAGE_CHARS])
    s = RE_KV_BRACKET.sub(lambda m: f"{m[1]}[<*>]", s)
    params: list[str] = []

    def mask(m: re.Match) -> str:
        params.append(m.group(0))
        return "<*>"

    s = RE_HAS_DIGIT.sub(mask, s)
    return re.sub(r"\s+", " ", s).strip()[:200], params


def template_id(template: str) -> str:
    return "t" + hashlib.sha1(template.encode("utf-8")).hexdigest()[:5]


def level_of(text: str) -> str:
    return "error" if RE_ERROR.search(text) else "warn" if RE_WARN.search(text) else "other"


def shape(value: str) -> str:
    if RE_NUM.fullmatch(value):
        return "<數字>"
    if RE_IPV4.fullmatch(value):
        return "<IP>"
    if RE_GUID.fullmatch(value):
        return "<GUID>"
    if value.startswith("/") and "/" in value[1:]:
        return "<路徑>"
    out = []
    for ch in value[:24]:
        out.append("A" if "A" <= ch <= "Z" else "a" if "a" <= ch <= "z" else "9" if "0" <= ch <= "9"
                   else "字" if ord(ch) > 127 else ch)
    s = re.sub(r"(.)\1{3,}", lambda m: f"{m[1]}{{{len(m[0])}}}", "".join(out))
    return s + ("…" if len(value) > 24 else "")


# ── 讀檔 ──
def sniff(path: str) -> tuple[str | None, str]:
    """(編碼, 開頭的文字)。編碼 None = 看起來是二進位檔。"""
    with open(path, "rb") as fh:
        head = fh.read(65536)
    if head.startswith(codecs.BOM_UTF16_LE) or head.startswith(codecs.BOM_UTF16_BE):
        enc = "utf-16"
    elif head.startswith(codecs.BOM_UTF8):
        enc = "utf-8-sig"
    elif b"\x00" in head:
        return None, ""
    else:
        try:
            codecs.getincrementaldecoder("utf-8")().decode(head, final=False)
            enc = "utf-8"
        except UnicodeDecodeError:
            enc = "cp950"   # 繁中 Windows 的預設編碼；解不出來的字換成 �，不中斷
    return enc, head.decode(enc, errors="replace")


def detect_format(head: str) -> str:
    for line in head.splitlines()[:50]:
        s = line.strip().lstrip("\ufeff")
        if not s:
            continue
        if s.startswith("#Software:") or s.startswith("#Fields:"):
            return "w3c"
        if s.startswith("{"):
            try:
                json.loads(s)
                return "jsonl"
            except ValueError:
                return "text"
        return "text"
    return "text"


def read_w3c(lines: Iterable[str]) -> Iterator[Record]:
    cols: list[str] = []
    for line in lines:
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
            ts = datetime.strptime(f"{row.get('date')} {row.get('time')}", "%Y-%m-%d %H:%M:%S")
        except ValueError:
            ts = None
        fields = [(c, v) for c, v in row.items() if c not in ("date", "time") and v != "-"]
        query = row.get("cs-uri-query", "-")
        if query != "-":
            fields += [(f"cs-uri-query.{k}", v) for k, _, v in (p.partition("=") for p in query.split("&")) if k and v]
        stem, status = row.get("cs-uri-stem", ""), row.get("sc-status", "")
        app = stem.strip("/").split("/")[0].lower() if stem.strip("/") else None
        level = "error" if status.startswith("5") else "warn" if status.startswith("4") else "other"
        yield Record(ts, fields, f"{stem} {query if query != '-' else ''}", level=level, app=app, status=status)


def _flatten(doc: Any, prefix: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(doc, dict):
        for k, v in doc.items():
            yield from _flatten(v, f"{prefix}{k}.")
    else:
        yield prefix[:-1], doc


def read_jsonl(lines: Iterable[str]) -> Iterator[Record]:
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        flat = {k: v for k, v in _flatten(doc) if v is not None and not isinstance(v, (list, dict))}
        ts = None
        for key in TIME_KEYS:
            if isinstance(flat.get(key), str):
                stamp = parse_stamp(flat[key], None)
                ts = stamp[0] if stamp else None
                break
        message = next((str(flat[k]) for k in MESSAGE_KEYS if k in flat), "")
        fields = [(k, str(v)) for k, v in flat.items() if k not in TIME_KEYS and k not in MESSAGE_KEYS]
        template, params, words = None, [], None
        if message:
            fields += extract_kv(message[:MAX_MESSAGE_CHARS])
            template, params = make_template(message.splitlines()[0])
            words = template.split(" ")
        tid = template_id(template) if template else ""
        fields += [(f"{tid}#p{i}", v) for i, v in enumerate(params[:MAX_PARAMS], 1)]
        yield Record(ts, fields, message[:MAX_MESSAGE_CHARS], template=template, words=words, level=level_of(message))


def read_text(lines: Iterable[str], head: str, day: datetime | None) -> Iterator[Record]:
    """行首是時間的算一筆的開頭，後面不是時間開頭的行（例外的堆疊、續行）併進同一筆。整份都沒有時間開頭的行：一行一筆。"""
    stamped = any(parse_stamp(line, day) is not None for line in head.splitlines()[:200])
    current: list[Any] | None = None   # [時間, 第一行, 其餘的行, 行數]

    def finish(cur: list[Any]) -> Record:
        ts, first, rest, count = cur
        body = "\n".join([first] + rest)[:MAX_MESSAGE_CHARS]
        template, params = make_template(first)
        fields = extract_kv(body) + [(f"{template_id(template)}#p{i}", v) for i, v in enumerate(params[:MAX_PARAMS], 1)]
        return Record(ts, fields, body, template=template, words=template.split(" "), lines=count, level=level_of(body))

    for line in lines:
        line = line.rstrip("\r\n").lstrip("\ufeff")
        if not line.strip():
            continue
        stamp = parse_stamp(line, day) if stamped else None
        if not stamped or stamp is not None or current is None:
            if current is not None:
                yield finish(current)
            current = [stamp[0], line[stamp[1]:].strip(), [], 1] if stamp else [None, line.strip(), [], 1]
        else:
            current[3] += 1
            if sum(len(x) for x in current[2]) < MAX_MESSAGE_CHARS:
                current[2].append(line.strip())
    if current is not None:
        yield finish(current)


# ── 統計 ──
class FieldStat:
    """一個欄位：每個值 → [次數, 第一次, 最後一次]；長相與數字比例照「不同的值」算。"""

    def __init__(self) -> None:
        self.count = 0
        self.records = 0
        self.values: dict[str, list[Any]] = {}
        self.truncated = False
        self.numeric = 0
        self.spaced = 0
        self.shapes: Counter = Counter()

    def add(self, value: str, ts: datetime | None, times: int = 1) -> None:
        self.count += times
        slot = self.values.get(value)
        if slot is None:
            if len(self.values) >= MAX_VALUES_PER_FIELD:
                self.truncated = True
                return
            self.values[value] = [times, ts, ts]
            self.numeric += bool(RE_NUM.fullmatch(value))
            self.spaced += " " in value.strip()
            self.shapes[shape(value)] += 1
            return
        slot[0] += times
        if ts is not None:
            if slot[1] is None or ts < slot[1]:
                slot[1] = ts
            if slot[2] is None or ts > slot[2]:
                slot[2] = ts


class Source:
    def __init__(self, name: str) -> None:
        self.name = name
        self.files: list[dict[str, Any]] = []
        self.records = self.multiline = self.with_ts = self.dropped_fields = 0
        self.first: datetime | None = None
        self.last: datetime | None = None
        self.levels: Counter = Counter()
        self.fields: dict[str, FieldStat] = {}
        self.templates: Counter = Counter()
        self.template_words: dict[str, list[str]] = {}
        self.apps: Counter = Counter()
        self.app_status: dict[str, Counter] = defaultdict(Counter)
        self.hosts: set[str] = set()
        self.tokens: Counter = Counter()

    def add(self, rec: Record) -> None:
        self.records += 1
        self.multiline += rec.lines > 1
        self.levels[rec.level] += 1
        if rec.ts is not None:
            self.with_ts += 1
            self.first = rec.ts if self.first is None or rec.ts < self.first else self.first
            self.last = rec.ts if self.last is None or rec.ts > self.last else self.last
        seen: set[str] = set()
        for name, value in rec.fields:
            stat = self.fields.get(name)
            if stat is None:
                if len(self.fields) >= MAX_FIELDS_PER_SOURCE:
                    self.dropped_fields += 1
                    continue
                stat = self.fields[name] = FieldStat()
            stat.add(value, rec.ts)
            if name not in seen:
                stat.records += 1
                seen.add(name)
            if name.lower() in HOST_FIELDS and len(value) >= MIN_NAME_CHARS:
                self.hosts.add(value)
        if rec.template:
            self.templates[rec.template] += 1
            self.template_words.setdefault(rec.template, rec.words or [])
        if rec.app:
            self.apps[rec.app] += 1
            self.app_status[rec.app][(rec.status or "?")[:1] + "xx"] += 1
        for tok in set(RE_TOKEN.findall(rec.text)):
            if tok in self.tokens or len(self.tokens) < MAX_TOKENS_PER_SOURCE:
                self.tokens[tok] += 1

    def span(self) -> float | None:
        return (self.last - self.first).total_seconds() if self.first and self.last and self.last > self.first else None

    def add_slots(self) -> dict[str, list[str]]:
        """幾個句型只差同一個位置的一個字（而且那個字不是 <*>）：那個位置算一個欄位，值是那些字、次數是句型的次數。
        回傳 {欄位名稱: 句型}，報告用。"""
        groups: dict[tuple, list[tuple[str, str]]] = defaultdict(list)
        for template, words in self.template_words.items():
            for i, word in enumerate(words):
                if word != "<*>":
                    groups[(len(words), i, tuple(words[:i]), tuple(words[i + 1:]))].append((word, template))
        slots: dict[str, list[str]] = {}
        for (_, i, before, after), members in groups.items():
            if len({w for w, _ in members}) < 2:
                continue
            name = f"{template_id(' '.join(before + ('_',) + after))}#w{i + 1}"
            if name in self.fields or len(self.fields) >= MAX_FIELDS_PER_SOURCE:
                continue
            stat = self.fields[name] = FieldStat()
            for word, template in members:
                stat.add(word, None, self.templates[template])
                stat.records += self.templates[template]
            slots[name] = sorted({t for _, t in members})
        return slots


def informative(value: str) -> bool:
    if len(value) < MIN_NAME_CHARS:
        return False
    return not (RE_NUM.fullmatch(value) and len(value.lstrip("-").replace(".", "")) < 5)


def overlaps(sources: list[Source]) -> list[dict[str, Any]]:
    """兩兩欄位共用的值（只比有資訊量的值、種類多於列舉的欄位）。containment = 共用 ÷ 較小那一邊的種類數。"""
    ids: list[tuple[str, str]] = []
    sizes: list[int] = []
    index: dict[str, list[int]] = defaultdict(list)
    for src in sources:
        for name, stat in src.fields.items():
            if len(stat.values) <= ENUM_MAX_DISTINCT:
                continue
            fid, size = len(ids), 0
            ids.append((src.name, name))
            for value in stat.values:
                if informative(value):
                    index[value].append(fid)
                    size += 1
            sizes.append(size)
    shared: Counter = Counter()
    for fids in index.values():
        if 2 <= len(fids) <= MAX_POSTING:
            for a, b in combinations(sorted(set(fids)), 2):
                shared[(a, b)] += 1
    pairs = []
    for (a, b), n in shared.items():
        if n >= MIN_SHARED_VALUES:
            pairs.append({"a": ids[a], "b": ids[b], "shared": n, "containment": n / max(1, min(sizes[a], sizes[b]))})
    return sorted(pairs, key=lambda p: (-p["containment"], -p["shared"]))


def entity_groups(pairs: list[dict[str, Any]]) -> list[set[tuple[str, str]]]:
    parent: dict[tuple[str, str], tuple[str, str]] = {}

    def find(x: tuple[str, str]) -> tuple[str, str]:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for p in pairs:
        if p["containment"] >= SAME_ENTITY_CONTAINMENT:
            parent[find(p["a"])] = find(p["b"])
    groups: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    for x in list(parent):
        groups[find(x)].add(x)
    return sorted(groups.values(), key=lambda g: (-len({s for s, _ in g}), -len(g)))


def known_names(sources: list[Source]) -> dict[str, str]:
    """名稱（小寫）→ 它是誰的名稱（來源）。來源名稱、W3C 的應用（第一層路徑）、主機名稱與 IP。"""
    names: dict[str, str] = {}
    for src in sources:
        for name in [src.name, *src.apps, *src.hosts]:
            if len(name) >= MIN_NAME_CHARS:
                names.setdefault(name.lower(), src.name)
    return names


def names_in(token: str, names: dict[str, str], exclude: str) -> list[str]:
    """token 是某個已知名稱，或以它開頭、後面接的不是小寫字母（OrderValidation 算提到 order，Message 不算提到 mes）。"""
    low = token.lower()
    out = []
    for name, origin in names.items():
        if origin == exclude or not low.startswith(name):
            continue
        if len(token) == len(name) or not token[len(name)].islower():
            out.append(name)
    return out


def fmt_duration(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    for limit, unit, div in ((120, "秒", 1), (7200, "分", 60), (172800, "小時", 3600)):
        if seconds < limit:
            return f"{seconds / div:.0f} {unit}" if div == 1 else f"{seconds / div:.1f} {unit}"
    return f"{seconds / 86400:.1f} 天"


def classify(stat: FieldStat, span: float | None, partners: list[str], ref_share: float) -> tuple[str, str]:
    """(角色, 依據)。"""
    distinct = len(stat.values)
    recurring = [v for v in stat.values.values() if v[0] >= 2]
    one_shot = 1 - len(recurring) / distinct if distinct else 0
    if ref_share >= REFERENCE_SHARE:
        return "參照", f"{ref_share:.0%} 的值是已知的來源、應用或主機名稱"
    if distinct <= ENUM_MAX_DISTINCT:
        return "狀態／列舉", f"只有 {distinct} 種值"
    if stat.spaced / distinct >= TEXT_SHARE:
        return "文字", f"{stat.spaced / distinct:.0%} 的值有空白"
    also = f"；值也出現在 {', '.join(partners)}" if partners else ""
    if not partners and stat.numeric / distinct >= NUMERIC_SHARE:
        return "數值", f"{stat.numeric / distinct:.0%} 的值是數字，{distinct} 種"
    if one_shot >= ONE_SHOT_SHARE:
        return "請求／交易編號", f"{one_shot:.0%} 的值只出現一次{also}"
    lives = [(v[2] - v[1]).total_seconds() for v in recurring if v[1] is not None and v[2] is not None]
    if not lives or not span:
        return "識別碼（沒有時間，分不出壽命）", f"{distinct} 種值、{1 - one_shot:.0%} 重複出現{also}"
    life = statistics.median(lives)
    share = life / span
    why = f"同一個值活躍約 {fmt_duration(life)}（中位數），佔整段 {fmt_duration(span)} 的 {share:.0%}{also}"
    if share >= LONG_LIVED_SHARE:
        return "資源", why
    return ("流程物件" if partners else "流程物件（只在這個來源）"), why


def analyse(sources: list[Source]) -> dict[str, Any]:
    slots = {src.name: src.add_slots() for src in sources}
    pairs = overlaps(sources)
    names = known_names(sources)
    strong = [p for p in pairs if p["containment"] >= SAME_ENTITY_CONTAINMENT]
    partners: dict[tuple[str, str], set[str]] = defaultdict(set)
    for p in strong:
        if p["a"][0] != p["b"][0]:
            partners[p["a"]].add(f"{p['b'][0]}.{p['b'][1]}")
            partners[p["b"]].add(f"{p['a'][0]}.{p['a'][1]}")
    roles: dict[tuple[str, str], tuple[str, str]] = {}
    for src in sources:
        for name, stat in src.fields.items():
            if not stat.values:
                continue
            if name in slots[src.name]:
                roles[(src.name, name)] = ("動作／種類", f"{len(slots[src.name][name])} 個句型只差這個位置的字，{len(stat.values)} 種")
                continue
            refs = sum(1 for v in stat.values if names_in(v, names, src.name))
            roles[(src.name, name)] = classify(stat, src.span(), sorted(partners[(src.name, name)]), refs / len(stat.values))
    mentions: dict[str, Counter] = {}
    for src in sources:
        counter: Counter = Counter()
        for tok, n in src.tokens.items():
            for name in names_in(tok, names, src.name):
                counter[name] += n
        mentions[src.name] = counter
    return {"slots": slots, "pairs": pairs, "groups": entity_groups(pairs), "roles": roles, "mentions": mentions, "names": names}


# ── 報告 ──
def _when(t: datetime | None) -> str:
    return t.strftime("%Y-%m-%d %H:%M:%S") if t else "—"


def _shapes(stat: FieldStat, n: int = 3) -> str:
    total = sum(stat.shapes.values()) or 1
    return "、".join(f"`{s}` {c / total:.0%}" for s, c in stat.shapes.most_common(n))


def render(sources: list[Source], result: dict[str, Any], show_raw: bool) -> str:
    out = ["# 日誌盤點報告", "",
           f"產生時間 {datetime.now():%Y-%m-%d %H:%M}。值一律只寫長相（大寫→A、小寫→a、數字→9、中文→字），"
           + ("**這份加了 --raw，句型、應用路徑、名稱是原文用字，貼出去之前自己看過。**" if show_raw else "不含原始值。"),
           "時間照檔案原樣，不換時區：壽命只在同一個來源裡算。判斷門檻是起始值、未驗證泛化。", ""]

    out += ["## 1. 來源", "", "| 來源 | 檔案 | 格式 | 編碼 | 紀錄 | 多行併成一筆 | 有時間 | 時間範圍 | 錯誤字眼／警告字眼／其他 |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for src in sources:
        fmts = "、".join(sorted({f["format"] for f in src.files}))
        encs = "、".join(sorted({f["encoding"] for f in src.files if f["encoding"]}))
        lv = src.levels
        out.append(f"| {src.name} | {len(src.files)} | {fmts or '—'} | {encs or '—'} | {src.records} | {src.multiline} | "
                   f"{src.with_ts / src.records:.0%} | {_when(src.first)} ～ {_when(src.last)} | "
                   f"{lv['error']}／{lv['warn']}／{lv['other']} |" if src.records else
                   f"| {src.name} | {len(src.files)} | {fmts or '—'} | {encs or '—'} | 0 | — | — | — | — |")
    skipped = [f for src in sources for f in src.files if f.get("skipped")]
    if skipped:
        out += ["", "略過的檔案：" + "；".join(f"{os.path.basename(f['path'])}（{f['skipped']}）" for f in skipped)]

    apps = [src for src in sources if src.apps]
    if apps:
        out += ["", "## 2. 應用（W3C 日誌依網址第一層路徑再分；沒加 --raw 只寫長相）", "",
                "| 來源 | 應用（路徑） | 筆數 | 佔比 | 2xx／3xx／4xx／5xx |", "| --- | --- | --- | --- | --- |"]
        for src in apps:
            total = sum(src.apps.values())
            for app, n in src.apps.most_common(30):
                st = src.app_status[app]
                out.append(f"| {src.name} | {'/' + app + '/' if show_raw else shape(app)} | {n} | {n / total:.0%} | {st['2xx']}／{st['3xx']}／{st['4xx']}／{st['5xx']} |")
            if len(src.apps) > 30:
                out.append(f"| {src.name} | 另外 {len(src.apps) - 30} 個 | | | |")
        hosts = sum(len(src.hosts) for src in sources)
        if hosts:
            out += ["", f"主機名稱與 IP：{hosts} 個（只拿來比對參照與提及，不列出）。"]

    roles, groups = result["roles"], result["groups"]
    out += ["", "## 3. 實體類型候選（值重疊的欄位歸成一類）", ""]
    if not groups:
        out.append("沒有任何兩個欄位的值重疊到門檻以上。")
    for i, group in enumerate(groups, 1):
        members = sorted(group)
        kinds = Counter(roles[m][0] for m in members if m in roles)
        srcs = sorted({s for s, _ in members})
        out.append(f"**候選 {i}**：{kinds.most_common(1)[0][0] if kinds else '—'}；出現在 {len(srcs)} 個來源（{', '.join(srcs)}）")
        for m in members:
            stat = next(s for s in sources if s.name == m[0]).fields[m[1]]
            out.append(f"- `{m[0]}.{m[1]}`：{len(stat.values)} 種值，長相 {_shapes(stat, 2)}；角色 {roles.get(m, ('—',))[0]}")
        out.append("")
    pairs = result["pairs"][:20]
    if pairs:
        out += ["值重疊最高的欄位組合（共用值 ÷ 較小一邊的種類數）：", "", "| 欄位 | 欄位 | 共用的值 | 重疊 |", "| --- | --- | --- | --- |"]
        out += [f"| {p['a'][0]}.{p['a'][1]} | {p['b'][0]}.{p['b'][1]} | {p['shared']} | {p['containment']:.0%} |" for p in pairs]

    out += ["", "## 4. 欄位", ""]
    for src in sources:
        if not src.fields:
            continue
        ranked = sorted(src.fields.items(), key=lambda kv: -kv[1].records)
        out += [f"### {src.name}", "", "| 欄位 | 出現在 | 種類 | 長相 | 角色 | 依據 |", "| --- | --- | --- | --- | --- | --- |"]
        for name, stat in ranked[:REPORT_FIELDS]:
            role, why = roles.get((src.name, name), ("—", ""))
            trunc = "（超過上限，只算前面的）" if stat.truncated else ""
            out.append(f"| `{name}` | {stat.records / src.records:.0%} | {len(stat.values)}{trunc} | {_shapes(stat)} | {role} | {why} |")
        hidden = len(ranked) - REPORT_FIELDS + src.dropped_fields
        if hidden > 0:
            out.append(f"\n另外 {hidden} 個欄位較少出現，沒有列出。")
        out.append("")

    out += ["## 5. 提及（文字裡原樣出現別的來源、應用或主機的名稱）", ""]
    rows = [(src, name, n) for src, counter in result["mentions"].items() for name, n in counter.most_common(10)]
    if rows:
        out += ["| 來源 | 提到的名稱 | 名稱屬於 | 筆數 |", "| --- | --- | --- | --- |"]
        out += [f"| {src} | {name if show_raw else shape(name)} | {result['names'][name]} | {n} |" for src, name, n in rows]
    else:
        out.append("沒有。")

    if show_raw:
        out += ["", "## 6. 句型（原文用字）", ""]
        for src in sources:
            if not src.templates:
                continue
            out += [f"### {src.name}（共 {len(src.templates)} 種）", "", "| 代號 | 筆數 | 句型 |", "| --- | --- | --- |"]
            out += [f"| {template_id(t)} | {n} | `{t[:160]}` |" for t, n in src.templates.most_common(30)]
            for name, templates in result["slots"].get(src.name, {}).items():
                words = sorted(src.fields[name].values)
                out.append(f"\n`{name}`（句型裡會換的字）：{'、'.join(words[:15])}；出自 {len(templates)} 個句型")
            out.append("")
    return "\n".join(out) + "\n"


# ── 命令列 ──
def expand(pattern: str) -> list[str]:
    if os.path.isdir(pattern):
        return sorted(os.path.join(d, f) for d, _, files in os.walk(pattern) for f in files)
    return sorted(p for p in glob.glob(pattern, recursive=True) if os.path.isfile(p))


def parse_source(arg: str) -> tuple[str, str]:
    name, sep, pattern = arg.partition("=")
    if not sep or not name or any(c in name for c in "/\\*?:"):
        pattern = arg
        name = os.path.basename(os.path.dirname(arg.rstrip("/\\")) or arg) or "source"
    return name, pattern


def read_source(name: str, paths: list[str], progress: Any = None) -> Source:
    src = Source(name)
    for path in paths:
        info: dict[str, Any] = {"path": path, "encoding": None, "format": "—"}
        src.files.append(info)
        try:
            enc, head = sniff(path)
        except OSError as e:
            info["skipped"] = f"讀不到：{e.strerror}"
            continue
        if enc is None:
            info["skipped"] = "看起來是二進位檔（壓縮檔要先解開）"
            continue
        info["encoding"], info["format"] = enc, detect_format(head)
        before = src.records
        with open(path, encoding=enc, errors="replace", newline="") as fh:
            if info["format"] == "w3c":
                records = read_w3c(fh)
            elif info["format"] == "jsonl":
                records = read_jsonl(fh)
            else:
                records = read_text(fh, head, day_from_path(path))
            for rec in records:
                src.add(rec)
        if progress:
            progress(f"{name}: {path}（{info['format']}、{enc}）{src.records - before} 筆")
    return src


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="日誌盤點：列出欄位、角色、來源與跨來源的值重疊（報告預設不含原始值）")
    ap.add_argument("--source", action="append", required=True, metavar="名稱=檔案",
                    help="一個來源；檔案可以是萬用字元（** 往下找）或資料夾。可以給很多次")
    ap.add_argument("--out", help="報告寫到這個檔案（UTF-8 Markdown）；沒給就印出來")
    ap.add_argument("--raw", action="store_true", help="多列原文用字：句型、句型裡會換的字、應用路徑、被提到的名稱")
    args = ap.parse_args(argv)

    def progress(msg: str) -> None:
        print(msg, file=sys.stderr)

    sources = []
    for arg in args.source:
        name, pattern = parse_source(arg)
        paths = expand(pattern)
        if not paths:
            progress(f"{name}: 找不到符合 {pattern} 的檔案")
        sources.append(read_source(name, paths, progress))
    text = render(sources, analyse(sources), args.raw)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text)
        progress(f"報告寫到 {args.out}")
    else:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8")
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
