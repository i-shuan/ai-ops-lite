"""RCA：Python 不推理，只收集證據交給 LLM，再檢查它有沒有瞎編。

  1. 這個事故收斂的告警（系統、規則、開始時間、嚴重度、觸發當下的數值、是否已恢復）
  2. 系統之間的關係（從 service graph、呼叫鏈、錯誤日誌學到的，帶來源；Tempo 的還有延遲與基線）
  3. 事故時間窗內的錯誤日誌樣本（有就附，沒有就空）
  4. eqp_id／lot_id／carrier_id 在錯誤日誌裡的出現次數
  5. 關聯時間線：出現最多次的批號／載具，在各系統的紀錄照時間排好。工廠沒有 trace id，用它代替
  6b. 請求的日誌：用呼叫鏈的 trace id 回頭撈同一個請求的日誌（不限等級）
  6. 呼叫鏈：失敗請求實際的呼叫路徑。有埋點的 IT 服務才有
  7. 指標走勢（VictoriaMetrics）：設定的查詢在事故前後的數值變化。有設定才有

錯誤日誌交給 LLM 之前先處理過（src/evidence/collect.py 的 _profile_logs）：同類去重、各系統最早的錯誤不被擠掉、事故前後各出現幾筆、警告。
另外由程式產生「證據概況」（report.overview）：手上有哪些、缺哪些與原因。完整版交給 LLM（提示詞的第 0 節）；
註記上只在日誌查了卻對不上、查詢失敗時補一行（report.overview_brief）。
這些處理都只是歸類與計數：什麼算異常仍然由 Grafana 規則決定，這裡沒有任何門檻。

LLM 連不上、逾時、格式不對、或點名了證據裡沒有的系統／機台／批號：這裡回「沒有採用」（failure＝unreachable／rejected），不丟例外；
註記第 2 行由 main 寫成「[未經分析] 原因與什麼時候再試」，底下直接列程式收集到的證據。排程照常結束。

已知限制（照實寫）：
  - 送給 LLM 的日誌樣本**沒有遮罩**（沒有遮罩出口）。日誌裡的帳號、IP、業務機密
    要由產生日誌的系統先去識別化，或把 llm.url 指到公司內部的模型。
  - 幻覺檢查只擋「名稱不存在」：LLM 把存在的系統講錯因果，程式看不出來，所以第 2 行固定標 [LLM 推論]。
  - 工廠沒有 Trace 時，「集中在哪台機台／哪個批號」只是錯誤日誌的計數，不是因果證據。
  - 關聯時間線靠各系統日誌的時間戳排序：系統之間時鐘差幾秒，先後順序就可能是錯的。
  - 呼叫鏈只看得到有埋點、而且沒被取樣掉的請求。
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

from src import report
from src.evidence import GRADES, evidence_grade
from src.grouping import Incident

log = logging.getLogger("aiops_lite.rca")

# 夾數字的識別碼樣式（EQP-CVD-07、LOT24A0031）：幻覺檢查用它在摘要文字裡找「像機台／批號的字」（llm.id_pattern 的預設值）
DEFAULT_ID_PATTERN = r"[A-Za-z][A-Za-z0-9_.\-]*\d[A-Za-z0-9_.\-]*"

# 建議只准唯讀（使用者決定，2026-12-19：12/15 那次就是重啟無效，不能讓模型冒充值班人員下處置指令；寫「依 SOP 重啟」也一樣擋）。
# 只擋指示句：提到過去的事件或紀錄、要人去確認的（「確認 23:12 回收與 09:43 退版的關聯」）放行。
# 字串比對、字詞清單未驗證泛化：換個說法的變更（「下線」「停機」「調到 200」）擋不到；「確認之後退版的影響」這種寫法會被誤清。
CHANGE_COMMAND = re.compile(   # 具體的變更指令：不管語氣一律擋（DELETE 只認 DELETE FROM，HTTP 的 DELETE /api/… 不算）
    r"(?<![A-Za-z])(?:iisreset|kubectl\s+(?:delete|rollout|scale|apply|edit|patch|drain|cordon)|systemctl\s+(?:stop|restart)"
    r"|net\s+stop|rm\s+-rf|(?:restart|stop)-service|drop\s+(?:table|database|index)|truncate\s+table|delete\s+from"
    r"|kill\s+-?\d+)(?![A-Za-z])", re.IGNORECASE)
CHANGE_WORD = re.compile(      # 變更動詞：出現在指示語氣的位置才擋
    r"重啟|重新啟動|重開機|回收|退版|回滾|改設定|修改設定|調整設定|變更設定|刪除|擴充|擴容|縮容|殺掉|停止服務"
    r"|(?<![A-Za-z])(?:restart|reboot|shutdown|recycle|rollback|roll\s+back|delete|drop|kill|truncate)(?![A-Za-z])", re.IGNORECASE)
IMPERATIVE = re.compile(r"請|建議|執行|直接|先|再|就|後|把|將|立即|馬上|必要時|[依照]\s*SOP", re.IGNORECASE)
READ_ONLY = re.compile(r"確認|查看|檢查|核對|查詢|檢視|比對|了解|釐清|觀察|追查|調閱|翻查|說明|提供|回報")
CLAUSE = re.compile(r"[，,。；;：:！!？?\n]")


def changes_system(action: str) -> bool:
    """建議是不是叫人變更系統。變更指令一律算；變更詞要在指示語氣的位置才算：子句開頭，或前面最近的指示詞（請、先、就、依 SOP…）
    到它之間沒有確認、查看這類唯讀動詞（「請 DBA 評估擴充連線池」算，「請 DBA 確認 23:12 回收後的連線數」不算）。"""
    if CHANGE_COMMAND.search(action):
        return True
    for clause in CLAUSE.split(action):
        for word in CHANGE_WORD.finditer(clause):
            before = clause[:word.start()]
            if not before.strip():
                return True
            markers = list(IMPERATIVE.finditer(before))
            if markers and not READ_ONLY.search(before[markers[-1].end():]):
                return True
    return False


SYSTEM_PROMPT = """你是工廠與 IT 系統的資深 SRE，請根據證據用自然、精準的白話寫出事故分析與現場處置建議。

核心原則：
1. 嚴格依據證據，不編造未出現的系統、識別碼或指令；完整保留英文錯誤原文、Exception、API 與資料庫名稱供開發追查。
   system 與 systems 只能寫證據裡原樣出現的名稱（告警的系統，或日誌、關係邊、呼叫鏈裡寫到的元件），不要自己組合名稱或加括號說明；沒有合適的名稱就寫告警的系統。
   不要提 aiops-lite 缺哪些資料來源（沒接呼叫鏈、指標之類，程式會另外處理），也不要寫「指標無資料」；不要寫幾點幾分的時間（時間由程式另外附上，事故前後的分鐘數除外）。
2. 錯誤次數照抄「事故前 B 分鐘 N 次 → 期間 D 分鐘 M 次」；指標無異常直接寫平穩（如 Pod 無重啟、資源平穩），不寫繞口令。
3. 因果鏈由源頭排到現象（1～4 步）：
   - 先放沒有告警但證據直指的真正源頭，再交代所有本次告警系統；無因果關聯的系統在 summary 說明建議分開排查。
   - 區分真故障（缺資源、連不上、權限錯）與正常重試雜訊，真故障優先。
4. action 一句話講重點：源頭直接寫具體檢查點、唯讀查詢或轉交角色（如 DBA、平台組）去確認、評估；不寫任何變更動作或指令（重啟、回收、退版、改設定、刪除、擴充等），照 SOP 的也不寫，處置由值班人員決定；被拖累的系統直接寫暫時不用動，等源頭恢復後觀察即可。

輸出格式（只輸出一個 JSON 物件，不要 Markdown）：
{"summary": "繁體中文，150～200 字內，講清根因、影響與各系統關聯", "chain": [{"system": "系統名稱", "kind": "evidence 或 inference", "what": "一到兩句，包含具體現象、原文與次數變化", "action": "一句話唯讀的確認或轉交建議"}], "alternatives": [{"system": "系統名稱", "kind": "inference", "what": "一到兩句", "action": "一句話"}], "systems": ["點名的系統"], "ids": ["點名的機台／批號／載具"]}"""

MAX_CHAIN = 4          # 因果鏈最多幾步（版面的上限）
MAX_ALTERNATIVES = 2   # 另外最多列幾個別的解釋（版面的上限）
MIN_NAME_CHARS = 3   # 名稱至少這麼長，才用「原樣出現在證據文字裡」當憑據：一兩個字的名稱在任何文字裡都找得到。沒有依據的數字，未驗證泛化
@dataclass(frozen=True)
class LlmOptions:
    """呼叫 LLM 與檢查回答的選項（config.yaml 的 llm.*；都是選填，下面是預設值）。"""
    timeout_seconds: float = 60.0
    temperature: float | None = None     # None = 不送，用模型的預設值
    system_prompt: str = ""              # 空字串 = 用內建的 SYSTEM_PROMPT；來自 llm.system_prompt_file
    id_pattern: str = DEFAULT_ID_PATTERN  # 空字串 = 不檢查摘要文字裡的識別碼（systems／ids 清單照樣檢查）


def build_prompt(evidence: dict[str, Any], summary_of_evidence: str = "") -> str:
    dump = lambda x: json.dumps(x, ensure_ascii=False, indent=1)
    # 人工覆寫檔（ontology-overrides.yaml）釘的關係：只有出現時才多一句，沒有時提示詞一字不差
    manual = ("source 是 manual 的不是觀察到的，是人工在覆寫檔裡寫的（pinned 帶 reason 與 added_at，寫了多久要自己看）；"
              "有 pinned 的其他來源是人工也確認過的。人寫的關係只是線索，不代表這次有呼叫、有失敗。"
              if any(e.get("pinned") for e in evidence["edges"]) else "")
    head = f"【0. 證據概況（程式統計的事實：已有的證據；缺的、查詢失敗的、沒接的各自讓哪一種分析做不了）】\n{summary_of_evidence}\n\n" if summary_of_evidence else ""
    text = (f"{head}【1. 本次收斂的告警（依開始時間排序；values 是觸發當下規則各節點的數值）】\n{dump(evidence['anomalies'])}\n\n"
            f"【2. 系統上下游關係（upstream 的問題會影響 downstream。有 source 的是程式觀察到的：service_graph、trace＝downstream 實際呼叫過 upstream；"
            f"log＝downstream 的錯誤日誌提到過 upstream，方向不一定對。kind 是 messaging 的是經訊息佇列的非同步關係：upstream 送訊息給 downstream，"
            f"upstream 或佇列出問題會讓 downstream 收不到或處理失敗，downstream 出問題通常不會回頭影響 upstream。requests、failed 是這段時間這條呼叫的請求數與失敗數。hops：1＝直接連到告警的系統，2＝再隔一個。有些邊另外有這段時間與事故前 {evidence.get('baseline_minutes', 30)} 分鐘（基線）的數字：rps＝每秒請求數、error_rate_pct＝失敗率（%）、p95_ms＝第 95 百分位的耗時、avg_ms＝平均耗時，加 _baseline 的是基線，_ratio＝事故期間 ÷ 基線；latency_from 是耗時取自哪一端（server＝被呼叫的自己量的，client＝呼叫的那一端量的、含網路，沒埋點的資料庫只有這一端）。p95 是從直方圖的桶內插出來的，桶寬粗時不準（比最小的那一桶還快的呼叫，彼此分不出差別），快的呼叫看平均。這些只是數字，哪一段變慢、上下游的請求量差幾倍、是不是重試放大，要你自己比對{'。' + manual if manual else ''}）】\n{dump(evidence['edges'])}\n\n"
            f"【3. 事故時間窗內的錯誤日誌樣本（同一種錯誤只列最早的一筆原文；similar_in_sample 是樣本裡同類的筆數）】\n"
            f"{dump(evidence['error_logs'])}\n\n"
            f"【4. 錯誤日誌裡各識別碼的出現次數】\n{dump(evidence['id_counts'])}\n\n")
    windows = evidence.get("count_windows") or {}
    counts_note = (f"during＝事故期間 {windows.get('during_minutes', '?')} 分鐘內的筆數，before＝事故前 {windows.get('before_minutes', '?')} 分鐘內的筆數；"
                   f"new=true 表示事故前一筆都沒有；沒有這些欄位的是數不出來。"
                   f"numbers_in_sample＝example 裡會變的數字在同類樣本中的範圍：in_example 只是最早那一筆剛好寫的值，不要當成固定的事實")
    # pattern（把數字換成 * 的樣板）只是程式歸類用的，不給模型看：它會把樣板裡的字當成真的名稱照抄
    # （現場遇到的：k8s 被寫成 k*s）。模型看 example，那是原文。
    shown = lambda rows: [{k: v for k, v in row.items() if k != "pattern"} for row in rows]
    found_earlier = [r for r in evidence.get("last_errors") or [] if "minutes_before_window" in r]   # 往回也沒有的只寫在證據概況，不另外佔一段
    if found_earlier:
        text += ("【3p. 時間窗內沒有錯誤日誌的系統，往回找到的最後一筆錯誤（minutes_before_window＝它比事故時間窗的起點早幾分鐘。"
                 "只是時間與原文：它在告警之前就停了，跟這次有沒有關係程式沒有判斷）】\n"
                 f"{dump(found_earlier)}\n\n")
    if evidence.get("error_patterns"):
        text += (f"【3d. 主要的錯誤種類與事故前後的次數（example 是這一種錯誤最早的一筆原文；{counts_note}）】\n"
                 f"{dump(shown(evidence['error_patterns']))}\n\n")
    if evidence.get("warnings"):
        text += (f"【3e. 警告（等級是警告的日誌，還不是錯誤；{counts_note}）】\n{dump(shown(evidence['warnings']))}\n\n")
    if evidence.get("hosts"):
        text += ("【3h. 主機：告警系統與陪查鄰居各跑在哪幾台主機（Ontology 快照最近一次看到的）。"
                 "同一台主機不代表彼此有關係，只在整台主機出問題（幾個系統同時沒有日誌、同時出錯）時才用得上】\n"
                 f"{dump(evidence['hosts'])}\n\n")
    if evidence.get("neighbors"):
        neighbors = [{"system": n["system"], "via": n["via"], **({"alerting": True} if n.get("alerting") else {}),
                      "error_patterns": shown(n["error_patterns"])} for n in evidence["neighbors"]]
        also = ("alerting=true 的這段時間其實也在告警（屬於另一張事故），這裡一樣只查了輕量的一包；其餘"
                if any(n.get("alerting") for n in neighbors) else "")
        hand = ("；via 帶 pinned＝這條關係是人工在覆寫檔寫的（reason、added_at），source 是 manual 的只有人講、沒有觀察到"
                if any(v.get("pinned") for n in neighbors for v in n["via"]) else "")
        text += (f"【3n. 陪查鄰居：{also}這些系統**沒有告警**，因為跟告警系統有關係才順便查（via＝被拉進來的原因："
                 "service_graph、trace、log、access_log 是觀察到的呼叫關係，hops 是隔幾層；shared_key＝兩邊日誌常出現同樣的業務鍵（key 是欄位名稱）" + hand + "）。只查了錯誤種類與事故前後的次數（" + counts_note + "）。"
                 "error_patterns 是空的＝時間窗內沒有查到它的錯誤：可能真的沒有錯誤，也可能日誌沒有送進來，程式沒有分。"
                 "被拉進來不代表跟這次有關；平常就有的錯誤（new=false）不要當成這次的原因）】\n"
                 f"{dump(neighbors)}\n\n")
    if evidence.get("absence"):
        lines = [f"shared_key（{r['key']}）：{r['system']} 這段時間出現 {r['values']} 個值，{r['neighbor']} 事故前命中 "
                 f"{round(100 * r['before_found'] / r['before_values'])}%（{r['before_found']}/{r['before_values']}），"
                 f"事故期間命中 {round(100 * r['found'] / r['values'])}%（{r['found']}/{r['values']}）；"
                 f"{r['neighbor']} 這段時間有其他日誌 {r['neighbor_logs']} 筆" for r in evidence["absence"]]
        text += ("【3a. 缺席證據：告警系統這段時間出現的業務鍵，在平常會一起出現的系統裡集體找不到（程式統計，事故前是同長度的時間窗、同一套查詢；"
                 "只有落差大到不太可能是巧合才列出）。缺席只說明這些值沒出現在那個系統，**不說明是誰的問題**：上游沒把它們送出去，下游一樣會沒有】\n"
                 + "\n".join(lines) + "\n\n")
    if evidence.get("timelines"):
        text += ("【5. 關聯時間線：同一個批號／載具在各系統的紀錄，由舊到新（只代表先後，不代表因果；各系統時鐘可能有誤差）】\n"
                 f"{dump(evidence['timelines'])}\n\n")
    if evidence.get("call_chains"):
        text += ("【6. 呼叫鏈：失敗請求實際的呼叫路徑（called_by 是呼叫它的系統；origin=true 是底下沒有其他失敗呼叫的失敗點）】\n"
                 f"{dump(evidence['call_chains'])}\n\n")
    if evidence.get("trace_logs"):
        text += ("【6b. 請求的日誌：用上面呼叫鏈的編號找到的、同一個請求在各系統留下的日誌，不限等級，由舊到新】\n"
                 f"{dump(evidence['trace_logs'])}\n\n")
    if evidence.get("metrics"):
        text += ("【7. 指標走勢：各系統的數值在事故前後的變化（baseline 是事故開始前的中位數；during 是事故開始後；"
                 "points 是整段時間平均抽樣的點，時間是 UTC。只說明數值怎麼變，不代表因果）】\n"
                 f"{dump(evidence['metrics'])}\n\n")
    return text + f"【補充】{'；'.join(evidence['notes']) or '無'}"


def call_llm(api_url: str, api_key: str, model: str, prompt: str, transport: httpx.BaseTransport | None = None,
             timeout: float = 60.0, temperature: float | None = None, system_prompt: str = "") -> str:
    """OpenAI 相容的 chat completions。llm.url 可以是 …/v1 或完整的 …/chat/completions。失敗丟例外。
    temperature 預設不送（用模型自己的預設值）：有些模型只接受預設值，硬送 0 會被 400 拒絕（實測 gpt-6-luna 就是）。"""
    url = api_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    with httpx.Client(timeout=timeout, transport=transport) as http:
        r = http.post(url, headers={"Authorization": f"Bearer {api_key}"} if api_key else {}, json={
            "model": model, **({} if temperature is None else {"temperature": temperature}),
            "messages": [{"role": "system", "content": system_prompt or SYSTEM_PROMPT},
                         {"role": "user", "content": prompt}]})
    r.raise_for_status()
    return str(r.json()["choices"][0]["message"]["content"])


def parse_answer(text: str) -> Any:
    """LLM 的回答 → JSON。模型常把 JSON 包在 ```json … ``` 裡：先拿掉。不是 JSON 丟 ValueError。"""
    return json.loads(text.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip())


def read_answer(text: str, evidence: dict[str, Any], *, id_pattern: str = DEFAULT_ID_PATTERN) -> tuple[str, list[dict[str, Any]]]:
    """幻覺檢查：LLM 點名的系統與機台／批號必須真的在證據裡。通過回傳 (摘要, 可能的原因)，不通過丟 ValueError。

    什麼叫「在證據裡」：是告警的系統、關係邊或呼叫鏈裡的系統，**或者名稱原樣出現在送給模型的證據文字裡**（不分大小寫）。
    後者是為了日誌訊息裡指名的元件：`Cannot connect to MariaDb`、`datasource vmselect-…-k8s-stack returned 503`。
    它們沒有告警、也沒有人把它寫進關係邊，但確實是日誌寫的，不是模型編的。關係邊有寫當然更好，沒寫不該擋掉分析
    （使用者的決定，2026-11-26，現場 AP1105 的兩張事故就是這樣被退回的）。
    證據裡完全找不到的名稱：排第一的可能原因是它、或結論的句子提到它 → 整份不採用；只是排在後面的可能原因 → 只拿掉那一個。

    回傳的清單是因果鏈的每一步（role="chain"，由原因到現象，最多 MAX_CHAIN 步，照模型給的順序）接著別的解釋
    （role="alternative"，最多 MAX_ALTERNATIVES 個，照等級排），每個是 {source, role, grade, reason}。
    **模型不給分數**：grade 由 evidence_grade() 照證據判定；模型自己標成推測（kind=inference）的一律是 inference（只會往下調）。
    找不到憑據的名稱：鏈的第一步、或結論提到它 → 整份不採用；其餘的 → 只拿掉那一個。"""
    answer = parse_answer(text)
    summary = " ".join(str(answer["summary"]).split())
    if not summary:
        raise ValueError("summary 是空的")
    proof = Grounding.of(evidence)
    unknown = _ungrounded_names(answer, summary, proof)
    candidates = _graded_steps(_planned_steps(answer), proof, evidence, unknown, id_pattern)
    # 摘要與理由的文字裡夾數字的識別碼（機台、批號樣式）也要在證據裡找得到：防它只寫在句子裡、沒列進 ids
    # 泛稱（HTTP2、v2 這類）不在證據裡也會被擋：樣式不合用就改 llm.id_pattern，設成空字串 = 關掉這一項
    if id_pattern:
        for sentence in (summary, *(c["reason"] for c in candidates)):
            unknown += [t for t in re.findall(id_pattern, sentence) if t not in proof.corpus]
    if unknown:
        raise ValueError(f"點名了證據裡沒有的名稱：{sorted(set(map(str, unknown)))}")
    return summary, candidates   # 不截斷：攔腰切斷的句子會被當成故障（使用者決定，2026-11-29）


@dataclass(frozen=True)
class Grounding:
    """幻覺檢查的憑據：已知的系統（告警、關係邊、時間線、呼叫鏈、請求的日誌裡的）、識別碼統計，以及比對用的證據文字。"""
    systems: frozenset[str]
    ids: frozenset[str]
    corpus: str     # 比對用的文字 = 送給模型的那些內容
    lowered: str

    @classmethod
    def of(cls, evidence: dict[str, Any]) -> "Grounding":
        systems = {a["system"] for a in evidence["anomalies"]} | {e[k] for e in evidence["edges"] for k in ("upstream", "downstream")}
        # 時間線與呼叫鏈裡實際出現的系統也算有憑據（例如呼叫鏈指到一個沒有告警、也不在關係邊裡的資料庫）
        systems |= {s for group in (evidence.get("timelines") or [], evidence.get("call_chains") or [], evidence.get("trace_logs") or [])
                    for item in group for s in item.get("systems") or []}
        systems |= {n["system"] for n in evidence.get("neighbors") or []}   # 陪查鄰居：程式查過的系統
        ids = {v for counts in evidence["id_counts"].values() for v in counts}
        # pattern（數字換成 * 的樣板）模型看不到，也不能當憑據：k*s 不是真的名稱
        visible = {**evidence, **{key: [{k: v for k, v in row.items() if k != "pattern"} for row in evidence.get(key) or []]
                                  for key in ("error_patterns", "warnings")},
                   "neighbors": [{**n, "error_patterns": [{k: v for k, v in row.items() if k != "pattern"} for row in n["error_patterns"]]}
                                 for n in evidence.get("neighbors") or []]}
        corpus = json.dumps(visible, ensure_ascii=False)
        return cls(frozenset(systems), frozenset(ids), corpus, corpus.lower())

    def has(self, name: Any) -> bool:
        """這個名稱有憑據：是已知的系統，或原樣（不分大小寫）出現在證據文字裡。太短的名稱不用文字比對（隨便都對得到）。"""
        text = str(name).strip()
        return text in self.systems or (len(text) >= MIN_NAME_CHARS and text.lower() in self.lowered)


def _ungrounded_names(answer: dict[str, Any], summary: str, proof: Grounding) -> list[Any]:
    """回答的 systems、ids 清單裡找不到憑據的名稱。"""
    # systems 清單是模型自己列的「我提到了誰」。清單裡找不到憑據的名稱，只有當結論的句子真的提到它才算問題
    unknown = [s for s in answer.get("systems") or [] if not proof.has(s) and str(s).strip() and str(s).lower() in summary.lower()]
    # ids：在識別碼統計裡，或原樣出現在送給模型的證據裡（跟摘要文字同一個標準）都算有憑據。
    # 只認統計會誤擋兩種真的有憑據的情況：日誌沒拆欄位、機台與批號只寫在訊息文字裡；以及有拆欄位但沒排進 top_ids 的。
    # 這是字串比對：編出來的 EQP-1 剛好是證據裡 EQP-10 的開頭時擋不到（摘要文字的檢查本來就有同樣的限制）。
    unknown += [i for i in answer.get("ids") or [] if i not in proof.ids and not (isinstance(i, str) and i.strip() and i in proof.corpus)]
    return unknown


def _planned_steps(answer: dict[str, Any]) -> list[tuple[str, Any]]:
    """回答裡的因果鏈（chain，由原因到現象）與別的解釋（alternatives），照順序：[(role, item)]。
    舊的格式（頂層 source、candidates 排行）2026-11-29 起不收：寫了也當成沒有。"""
    as_list = lambda value: value if isinstance(value, list) else []
    return [("chain", item) for item in as_list(answer.get("chain"))[:MAX_CHAIN]] \
        + [("alternative", item) for item in as_list(answer.get("alternatives"))[:MAX_ALTERNATIVES]]


def _graded_steps(planned: list[tuple[str, Any]], proof: Grounding, evidence: dict[str, Any], unknown: list[Any],
                  id_pattern: str = DEFAULT_ID_PATTERN) -> list[dict[str, Any]]:
    """每一步檢查憑據、判依據等級：[{source, role, grade, reason, action}]。找不到憑據的：鏈的第一步加進 unknown（整份不採用），
    其餘只拿掉那一個。鏈照模型給的因果順序，不重排；別的解釋照等級排（穩定排序）。
    action 是針對這一步的建議（選填；不截斷：攔腰切斷的句子會被當成故障，使用者決定，2026-12-02）：夾了證據裡找不到的識別碼，
    或叫人變更系統（changes_system），就只清掉這一步的 action，這一步照留。"""
    candidates: list[dict[str, Any]] = []
    for rank, (role, item) in enumerate(planned):
        name = str(item.get("system") or "" if isinstance(item, dict) else "").strip()
        if not name:
            raise ValueError("chain／alternatives 的每一項都要有 system")
        if not proof.has(name):
            if rank == 0:   # 鏈的第一步就是結論說的源頭：它沒有憑據，整份不能用
                unknown.append(name)
            continue        # 其餘的：只拿掉這一個，其他照用
        # 模型自己說這一步是推測的（證據沒有直接寫）：不管那個系統有多少證據，這一步就是推測
        inferred = str(item.get("kind") or "").strip().lower() == "inference"
        action = " ".join(item["action"].split()) if isinstance(item.get("action"), str) else ""
        if id_pattern and any(token not in proof.corpus for token in re.findall(id_pattern, action)):
            action = ""
        if changes_system(action):   # 只准唯讀：叫人變更系統的建議，不管有沒有憑據都清掉
            action = ""
        candidates.append({"source": name, "role": role, "grade": "inference" if inferred else evidence_grade(name, evidence),
                           "reason": " ".join(str(item.get("what") or "").split()), "action": action})
    return [c for c in candidates if c["role"] == "chain"] + sorted((c for c in candidates if c["role"] == "alternative"),
                                                                   key=lambda c: GRADES.index(c["grade"]))


@dataclass(frozen=True)
class Analysis:
    line: str          # 註記的「根因分析」那一行：[LLM 推論] … 或 [未經分析] …
    analyzed: bool     # 是不是通過檢查的 LLM 推論
    reason: str        # 沒通過的原因
    chain: list[dict[str, Any]]   # 因果鏈與別的解釋：[{source, role, grade, reason, action}]；沒有就是空的
    failure: str = ""  # 沒有分析的話是哪一種：unreachable（連不上、逾時、回錯誤碼）／rejected（有回答但沒通過檢查）；其餘是空的


def analyze_full(incident: Incident, evidence: dict[str, Any], *, api_url: str, api_key: str, model: str,
                 transport: httpx.BaseTransport | None = None, options: LlmOptions = LlmOptions(),
                 overview_text: str = "") -> Analysis:
    """問 LLM 並檢查回答。任何失敗都退回原始摘要（沒有可能原因），不丟例外。"""
    fallback = f"[未經分析] {report.raw_summary(incident)}"
    if not api_url or not model:
        return Analysis(fallback, False, "沒有設定 llm.url、llm.model", [])
    try:
        prompt = build_prompt(evidence, overview_text)
        log.debug("事故 %s 送給 LLM 的內容：\n%s", incident.uid, prompt)
        answer = call_llm(api_url, api_key, model, prompt, transport, timeout=options.timeout_seconds,
                          temperature=options.temperature, system_prompt=options.system_prompt)
        log.debug("事故 %s LLM 的原始回應：%s", incident.uid, answer)
        summary, candidates = read_answer(answer, evidence, id_pattern=options.id_pattern)
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as e:  # ValueError 含 JSON 解析失敗
        reason = f"{type(e).__name__}: {e}"[:300]
        log.warning("事故 %s 的 LLM 分析沒有採用：%s", incident.uid, reason)
        # 連不上、逾時、回 4xx／5xx 是「LLM 不通」；其餘是它有回答、但格式不對或沒通過幻覺檢查
        return Analysis(fallback, False, reason, [], failure="unreachable" if isinstance(e, httpx.HTTPError) else "rejected")
    return Analysis(f"[LLM 推論] {summary}", True, "", candidates)
