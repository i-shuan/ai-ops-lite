"""Ontology 的純函式核心：剖析日誌行、統計欄位、判欄位角色、算欄位之間的值重疊。

從 tools/log_inventory.py 搬來（使用者決定，2026-12-18），讓離線的日誌盤點工具與 Ontology 快照排程（src/snapshot.py）用同一套判斷。
不連線、不讀設定、不寫資料庫，只用標準函式庫（不依賴 src 的任何模組），所以也能跟 tools/log_inventory.py 一起複製到現場電腦跑。
所有判斷門檻都是起始值，未驗證泛化（見各常數的註解）；上線前要拿真的現場日誌跑報告、人工對過（CLAUDE.md 第 1 節 Ontology 快照的規則 3）。
時間不換時區：同一個來源裡比先後、算壽命，不跨來源比時間。
"""
from __future__ import annotations

import hashlib
import json
import re
import statistics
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
