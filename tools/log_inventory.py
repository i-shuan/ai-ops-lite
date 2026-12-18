"""日誌盤點（離線工具）：讀幾份日誌檔，列出裡面有哪些欄位、各自像什麼角色、從哪裡來、跨來源有哪些欄位的值重疊。

用途：建 ontology 之前，先確認「只看資料、不手寫類型」能不能自己分出批號、機台、動作這些東西。
不是 aiops-lite 服務的一部分：不讀 config.yaml、不連 Grafana、不寫資料庫，src/ 不准 import 它。
核心（剖析、統計、判角色、值重疊）在 src/ontology.py，跟 Ontology 快照共用。只用標準函式庫，Python 3.9 以上：

    python -m tools.log_inventory --source gw="D:/logs/gw/*.txt" --source web="D:/logs/iis/**/*.log" --out report.md

拿到沒有這個 repo 的電腦上跑：把 src/ontology.py 跟這個檔複製到同一個資料夾，改用 python log_inventory.py …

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
import json
import os
import re
import sys
from collections import Counter
from datetime import datetime
from typing import Any

try:
    from src.ontology import (FieldStat, Source, analyse, read_jsonl, read_text, read_w3c, shape, template_id)
except ImportError:   # 只複製兩個檔到現場電腦：ontology.py 跟這個檔在同一個資料夾
    from ontology import (FieldStat, Source, analyse, read_jsonl, read_text, read_w3c, shape, template_id)  # type: ignore[no-redef]

REPORT_FIELDS = 40              # 每個來源在報告裡列幾個欄位
RE_PATH_DAYS = (re.compile(r"u_ex(\d{2})(\d{2})(\d{2})", re.I), re.compile(r"(?<!\d)(20\d{2})[-_.]?(\d{2})[-_.]?(\d{2})(?!\d)"))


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
