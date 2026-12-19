"""缺席證據的判定（純函式，IPO-spec 第 9.10 節）：告警系統這段時間出現的業務鍵（批號…），在有確立 shared_key 的鄰居裡還找不找得到。

  values_in        從抽樣的日誌取不重複的值（窗尾扣掉容忍秒數：窗尾才出現的值，鄰居可能還沒處理到）
  left_tail        二項分布的左尾：照事故前的命中率，當下命中這麼少（或更少）的機率
  judge            absent（批號集體不見、鄰居有別的日誌）／gap（鄰居一筆日誌都沒有：資料缺口）／None（不寫）

**收錄門檻是 R5 的例外**（2026-12-19 使用者決定）：門檻只決定「這條缺席證據要不要交給模型」，不偵測異常、不觸發任何東西；
等級最多間接（R4）。基準不是快照存的 24 小時比例（尺度不同），是事故前同長度的時間窗、用同一套查詢現量的。
α、最少幾個值都是起始值，只在人造案例上跑過，未驗證泛化。
"""
from __future__ import annotations

from datetime import datetime
from math import comb
from typing import Any

from src.evidence.logprep import dig, stamp
from src.logs import TIME_FIELD


def values_in(rows: list[dict[str, Any]], field: str, until: datetime, limit: int) -> list[str]:
    """rows 是 LogStore.sample 的一個系統（最新的在前）：時間不晚於 until 的列裡，field 的不重複值，新的在前，最多 limit 個。"""
    out: dict[str, None] = {}
    for row in rows:
        value = dig(row, field)
        if value in (None, "") or stamp(dig(row, TIME_FIELD)) > until:
            continue
        out.setdefault(str(value), None)
        if len(out) >= limit:
            break
    return list(out)


def hits(values: list[str], counts: dict[str, dict[str, int]], neighbor: str) -> int:
    """count_values 的結果裡，有幾個值在鄰居至少出現一筆。"""
    return sum(1 for v in values if counts.get(v, {}).get(neighbor, 0) > 0)


def usual_rate(hit: int, checked: int) -> float:
    """事故前的命中率，加一加二平滑（(命中+1)/(比對+2)）：事故前 26/26 不會變成 100%，不然當下少 1 個就算不可能。"""
    return (hit + 1) / (checked + 2)


def left_tail(k: int, n: int, p: float) -> float:
    """命中率是 p 時，n 個裡命中不超過 k 個的機率。"""
    return sum(comb(n, i) * p ** i * (1 - p) ** (n - i) for i in range(k + 1))


def judge(*, now_hits: int, now_values: int, before_hits: int, before_values: int, neighbor_logs: int,
          alpha: float, min_values: int) -> str | None:
    """absent／gap／None。兩個窗都至少要 min_values 個值，不然不寫（少量的值偶爾漏掉不代表什麼）；
    鄰居當下一筆日誌都沒有是 gap（沒送日誌和批號不見分不出來，只寫進 notes）；
    其餘照事故前的命中率算左尾，小於 alpha 才是 absent。事故前本來就幾乎沒命中的（寫法對不上、處理延遲比容忍長），左尾不會小，不寫。"""
    if now_values < min_values or before_values < min_values:
        return None
    if neighbor_logs == 0:
        return "gap"
    return "absent" if left_tail(now_hits, now_values, usual_rate(before_hits, before_values)) < alpha else None
