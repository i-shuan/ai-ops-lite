"""人工覆寫 Ontology 的關係（IPO-spec 第 9.11 節 B）：`ontology-overrides.yaml`，放 Git、掛載進容器，**每一輪重讀**。

資料庫照舊只存自動學的、照舊禁止手改；這裡的東西只在**讀的時候**疊上去（自動學到的 − block ＋ pin），兩邊互不覆蓋。
只影響「查證範圍」：提示詞第 2 節的關係、6.2 陪查、6.4 缺席。**永遠不拿來合併事故**：grouping.failing_links 只看這一輪的
失敗呼叫與錯誤指名，不讀資料庫、也不讀這裡（R2）。只靠 pin 拉進來的系統等級最多推測（程式判，pin 不會讓它變成證據）。

格式（未知的鍵、type、缺 reason、pin 缺 added_at 都是格式錯；格式錯整份不套用，不沿用上一版）：

    block:
      - type: shared_key            # shared_key 或 calls；calls 兩個方向、所有來源都擋
        services: [svc-a, svc-b]
        reason: 兩邊都印出預設值 NONE 造成假邊
    pin:
      - type: shared_key            # 視同確立；fields 寫兩邊各用哪個欄位（6.4 缺席比對要用）
        services: [line-ctl, new-pack-svc]
        fields: {line-ctl: lot_id, new-pack-svc: batch_no}
        reason: 新系統上線冷啟動，先手動補邊
        added_at: 2026-12-19
      - type: calls                 # 呼叫關係有方向：caller 呼叫 callee
        caller: line-ctl
        callee: new-pack-svc
        reason: 新系統還沒接 Trace
        added_at: 2026-12-19

hosted_on 不開放覆寫：主機是節點的標籤（第 9.11 節 A），host.name 寫錯要在收集端修。
系統名稱不比對資料庫：冷啟動的名稱本來就還沒出現。每天的快照另外列出「已經學到、可以刪的 pin」與「對不到東西的 block」。
沒有過期（R5）：要人回頭清。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from typing import Any

import yaml

TYPES = ("shared_key", "calls")
BLOCK_KEYS = {"type", "services", "reason"}
PIN_KEYS = {"shared_key": {"type", "services", "fields", "reason", "added_at"},
            "calls": {"type", "caller", "callee", "reason", "added_at"}}
MANUAL = "manual"   # 只靠 pin 進來的呼叫關係，source 記成這個


class OverridesError(ValueError):
    """覆寫檔讀不到或格式錯。訊息列出每一處錯在哪裡。"""


@dataclass(frozen=True)
class Overrides:
    blocks: tuple[dict[str, Any], ...] = ()   # {"type", "pair": frozenset({a, b}), "reason"}
    pins: tuple[dict[str, Any], ...] = ()     # shared_key：{"type", "pair", "fields": {系統: 欄位}, "note"}；calls：{"type", "caller", "callee", "note"}

    def __bool__(self) -> bool:
        return bool(self.blocks or self.pins)


NONE = Overrides()


def read(path: str) -> Overrides:
    """讀覆寫檔。path 空的 = 沒有覆寫。設了路徑卻讀不到、或格式錯，都丟 OverridesError（呼叫端寫進這一輪的錯誤，不套用）。"""
    if not path:
        return NONE
    try:
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f)
    except OSError as e:
        raise OverridesError(f"讀不到覆寫檔 {path}：{e.strerror or e}") from e
    except yaml.YAMLError as e:
        raise OverridesError(f"覆寫檔 {path} 不是合法的 YAML：{e}") from e
    return parse(data)


def parse(data: Any) -> Overrides:
    """YAML 讀出來的內容 → Overrides。錯一處就整份不收（OverridesError 一次列出全部的錯）。"""
    if data is None:
        return NONE
    problems: list[str] = []
    if not isinstance(data, dict):
        raise OverridesError("覆寫檔最外層要是 block／pin 兩個清單")
    for key in sorted(set(data) - {"block", "pin"}):
        problems.append(f"不認得的鍵 {key!r}（只有 block、pin）")
    blocks, pins = [], []
    for section, keep in (("block", blocks), ("pin", pins)):
        items = data.get(section) or []
        if not isinstance(items, list):
            problems.append(f"{section} 要是清單")
            continue
        for n, item in enumerate(items, 1):
            where = f"{section} 第 {n} 項"
            got = _entry(section, item, where, problems)
            if got is not None:
                keep.append(got)
    if problems:
        raise OverridesError("；".join(problems))
    return Overrides(tuple(blocks), tuple(pins))


def _entry(section: str, item: Any, where: str, problems: list[str]) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        problems.append(f"{where} 要是一組 鍵: 值")
        return None
    kind = item.get("type")
    if kind == "hosted_on":
        problems.append(f"{where}：hosted_on 不開放覆寫（主機是標籤，host.name 寫錯在收集端修）")
        return None
    if kind not in TYPES:
        problems.append(f"{where}：type 要是 shared_key 或 calls，寫的是 {kind!r}")
        return None
    allowed = BLOCK_KEYS if section == "block" else PIN_KEYS[kind]
    before = len(problems)
    for key in sorted(set(item) - allowed):
        problems.append(f"{where}：不認得的鍵 {key!r}")
    for key in sorted(allowed - set(item)):
        problems.append(f"{where}：缺 {key}")
    reason = item.get("reason")
    if "reason" in item and not (isinstance(reason, str) and reason.strip()):
        problems.append(f"{where}：reason 要寫原因")
    if section == "pin" and "added_at" in item and _day(item["added_at"]) is None:
        problems.append(f"{where}：added_at 要是日期（YYYY-MM-DD），寫的是 {item['added_at']!r}")
    if section == "block" or kind == "shared_key":
        pair = item.get("services")
        if "services" in item and not (isinstance(pair, list) and len(pair) == 2 and all(_name(s) for s in pair) and pair[0] != pair[1]):
            problems.append(f"{where}：services 要是兩個不同的系統名稱")
            pair = None
    if section == "pin" and kind == "shared_key" and pair and "fields" in item:
        fields = item["fields"]
        if not (isinstance(fields, dict) and set(fields) == set(pair) and all(_name(v) for v in fields.values())):
            problems.append(f"{where}：fields 要寫兩個系統各用哪個欄位（鍵是 services 裡的兩個名稱）")
    if section == "pin" and kind == "calls":
        for key in ("caller", "callee"):
            if key in item and not _name(item[key]):
                problems.append(f"{where}：{key} 要是系統名稱")
        if _name(item.get("caller")) and item.get("caller") == item.get("callee"):
            problems.append(f"{where}：caller 跟 callee 是同一個系統")
    if len(problems) != before:
        return None
    note = {"reason": reason.strip(), **({"added_at": _day(item["added_at"])} if section == "pin" else {})}
    if section == "block":
        return {"type": kind, "pair": frozenset(item["services"]), "reason": note["reason"]}
    if kind == "shared_key":
        return {"type": kind, "pair": frozenset(item["services"]), "fields": dict(item["fields"]), "note": note}
    return {"type": kind, "caller": item["caller"], "callee": item["callee"], "note": note}


def _name(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value == value.strip()


def _day(value: Any) -> str | None:
    if isinstance(value, date):
        return value.isoformat()[:10]
    if isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        try:
            return date.fromisoformat(value).isoformat()
        except ValueError:
            return None
    return None


# ── 讀的時候疊上去（純函式）：自動學到的 − block ＋ pin ──

def _blocked(overrides: Overrides, kind: str, a: str, b: str) -> bool:
    return any(x["type"] == kind and x["pair"] == frozenset((a, b)) for x in overrides.blocks)


def calls(overrides: Overrides, services: list[str] | set[str], rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """呼叫關係（db.calls_touching 的列）疊上覆寫：block 掉的兩個方向、所有來源都拿掉；pin 的碰到 services 才加。
    同一對 (caller, callee) 已經自動學到：留自動學的那幾列（有來源、次數），加上 pinned；沒學到才加一列 source＝manual。"""
    wanted = set(services)
    out = [dict(r) for r in rows if not _blocked(overrides, "calls", r["caller"], r["callee"])]
    for pin in overrides.pins:
        if pin["type"] != "calls" or not ({pin["caller"], pin["callee"]} & wanted):
            continue
        if _blocked(overrides, "calls", pin["caller"], pin["callee"]):
            continue   # 同一對又 pin 又 block：block 優先（止血是緊急的那一方）
        same = [r for r in out if (r["caller"], r["callee"]) == (pin["caller"], pin["callee"])]
        for r in same:
            r["pinned"] = pin["note"]
        if not same:
            out.append({"caller": pin["caller"], "callee": pin["callee"], "source": MANUAL, "kind": "", "pinned": pin["note"]})
    return out


def ontology_edges(overrides: Overrides, services: list[str] | set[str], edges: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Ontology 的邊（db.ontology_neighbors 的形狀）疊上覆寫，只處理 shared_key（hosted_on 不開放覆寫，原樣留著）。
    同一對系統已經自動學到：留自動學的（帶比例與次數），加上 pinned，視同確立；沒學到才加一條 pin 的邊。"""
    wanted = set(services)
    out = [dict(e) for e in edges if not (e["kind"] == "shared_key" and _blocked(overrides, "shared_key", e["a"], e["b"]))]
    for pin in overrides.pins:
        if pin["type"] != "shared_key" or not (pin["pair"] & wanted) or _blocked(overrides, "shared_key", *sorted(pin["pair"])):
            continue
        a, b = sorted(pin["pair"])
        same = [e for e in out if e["kind"] == "shared_key" and (e["a"], e["b"]) == (a, b)]
        for e in same:
            e["pinned"] = pin["note"]
        if not same:
            fa, fb = pin["fields"][a], pin["fields"][b]
            out.append({"kind": "shared_key", "a": a, "b": b, "key": f"{fa}↔{fb}",
                        "detail": {"key_fields": {"a": fa, "b": fb}}, "pinned": pin["note"]})
    return out


def review(overrides: Overrides, calls_seen: list[tuple[str, str]], shared_keys: list[tuple[str, str, bool]]) -> dict[str, list[dict[str, Any]]]:
    """給人回頭清的清單（每天的快照寫進 ontology_runs）：已經自動學到、可以刪的 pin；對不到任何自動學到的東西的 block。
    calls_seen 是 observed_calls 的 (caller, callee)；shared_keys 是 ontology_edges 的 shared_key (a, b, 確立了沒)。
    pin 要等自動學到**而且確立**才算可以刪；block 只要對得到任何一條（候選也算）就不是過期的。只照實列出，不自動刪。"""
    seen_calls = set(calls_seen)
    established = {frozenset((a, b)) for a, b, ok in shared_keys if ok}
    any_key = {frozenset((a, b)) for a, b, _ok in shared_keys}
    learned = []
    for pin in overrides.pins:
        if pin["type"] == "calls" and (pin["caller"], pin["callee"]) in seen_calls:
            learned.append({"type": "calls", "caller": pin["caller"], "callee": pin["callee"], **pin["note"]})
        elif pin["type"] == "shared_key" and pin["pair"] in established:
            learned.append({"type": "shared_key", "services": sorted(pin["pair"]), **pin["note"]})
    unmatched = [{"type": x["type"], "services": sorted(x["pair"]), "reason": x["reason"]} for x in overrides.blocks
                 if not (x["pair"] in any_key if x["type"] == "shared_key"
                         else any(frozenset(c) == x["pair"] for c in seen_calls))]
    return {"pins_learned": learned, "blocks_unmatched": unmatched}
