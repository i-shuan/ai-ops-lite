# Ontology 快照：實作規格（對照 `aiops-lite-IPO.pptx`）

> **讀法**：看 `docs/aiops-lite-IPO.pptx`（一頁：上半 Offline 離線排程、下半 Inline 告警觸發）對流程，讀這份寫程式。
> **狀態**：第 1～5 步已實作（#64～#69）。事故端（原本的第 6 步）**改成第 9 節的草案**（2026-12-19）。盤點結論已回：順序 6.1 收集端參考範例（已實測）→ 6.2 查證範圍（已實作，`feat/scope-6.2`）→ 6.4 缺席證據，6.3 變更證據凍結；第 3 節「事故端」與第 4 節保留原設計當對照。
> 這份跟 `CLAUDE.md` 衝突時以 `CLAUDE.md` 為準，並回報衝突，不要自己挑一邊。
> 數字標「起始值」的都是成本上限或預設值，未驗證泛化；要改先問。

---

## 0. 紅線（違反任何一條就不准合併）

| # | 紅線 | 出處 |
|---|---|---|
| R1 | **不存業務鍵的原始值**：`ontology_edges`／`ontology_runs` 只存欄位名稱、值的長相（`AA999A`）、比例與次數；值算完比例就丟 | CLAUDE.md 第 1 節「Ontology 快照的規則」1 |
| R2 | **`shared_key`、`hosted_on`、`access_log` 永遠不進 `grouping.failing_links`**（不拿來合併事故） | CLAUDE.md 第 1 節「系統關係」 |
| R2 例外 | 同一輪裡，跟另一張事故有學到的關係（呼叫關係、`shared_key`）的告警可以附掛、不另外分析（第 9.11 節 D，2026-12-19 使用者決定）。只影響要不要分析，不合併事故、不改 `failing_links` | CLAUDE.md 第 3 節 |
| R3 | **不靠時間差判方向**：不跨主機比時間先後；方向只認結構化來源（`access_log`：被呼叫端記下的來源主機）；沒有就是「方向不明」 | CLAUDE.md 第 1 節「系統關係」 |
| R4 | **依據等級上限**：只靠 `shared_key`／`hosted_on`／`access_log` 被點名＝推測（`inference`）；缺席最多間接（`indirect`），不准變成直接 | CLAUDE.md 第 1 節「LLM 結論的規則」2、Ontology 規則 6 |
| R5 | **不加判斷門檻**：不准有「幾分鐘內」「比例低於多少就不用」「快照超過幾天算過期」這類數字；只能排序、算術、照實列出。**唯一例外**：缺席證據的收錄門檻（第 9.10 節 B，2026-12-19 使用者決定），只決定要不要交給模型 | CLAUDE.md 第 99 節第 3 把尺 |
| R6 | **不多開 Token、不寫外部儲存**：快照只寫 aiops-lite 自己的資料庫；日誌只經 `LogStore`（Grafana 資料源代理）唯讀 | CLAUDE.md 第 1 節 |
| R7 | **不手改快照、不加覆寫表**：切錯回頭改收集端（`deploy/fluent-bit/`）或 `src/ontology.py` 的通用規則 | CLAUDE.md 第 1 節「Ontology 快照的規則」2 |
| R8 | **排程不進服務的工作執行緒**：K8s CronJob，同映像檔、同 `config.yaml`；部署只用 PostgreSQL，SQLite 只限本機 | CLAUDE.md 第 1 節「單副本」 |
| R9 | **知識庫不讀**：`outputs.rag` 維持佔位；分析前查知識庫不在這次範圍 | CLAUDE.md 第 1 節「進只有一個、出只有四個」 |

---

## 1. 設定鍵（`config.yaml` 新增 `ontology:` 區段）

照 CLAUDE.md 第 3 節「要加新的設定項」：`Settings` 加欄位、`FIELDS` 加一列，同步 `config.example.yaml`、README 第 10 節、Helm `values.yaml`。
這幾個全部是**成本上限**（只影響涵蓋範圍，涵蓋多少寫進 `ontology_runs`），不是判斷門檻。

| 鍵 | 型別／範圍 | 起始值 | 意思 |
|---|---|---|---|
| `ontology.window_hours` | int 1～168 | 24 | 一次排程看多長的時間窗 |
| `ontology.sample_size` | int 100～50000 | 2000 | 第一段每個服務抽幾筆原文 |
| `ontology.max_keys` | int 1～200 | 20 | 每個服務最多拿幾個候選鍵進第二段 |
| `ontology.max_values_per_key` | int 1～500 | 50 | 每個候選鍵最多拿幾個值去反查 |

排程時間只在 Helm：`values.yaml` 的 `ontology.schedule`（cron 字串，起始值 `"0 3 * * *"`），不進 `config.yaml`。
沒有 `ontology.enabled`：CronJob 沒部署就等於沒開；事故端看不到快照就照「沒有快照」處理（第 5 節）。

---

## 2. 資料表（`src/db.py`，啟動自動建表）

### `ontology_edges`（一條邊一列，跨排程累積，不刪）

| 欄位 | 型別 | 說明 |
|---|---|---|
| `id` | Integer PK | |
| `kind` | String(16) NOT NULL | `hosted_on`／`shared_key` |
| `a` | String(255) NOT NULL | `hosted_on`：服務；`shared_key`：兩個服務字母序較小的那個 |
| `b` | String(255) NOT NULL | `hosted_on`：主機；`shared_key`：較大的那個（方向不明，所以排序存） |
| `key` | String(255) NOT NULL default `''` | `shared_key`：`"<a 的欄位>↔<b 的欄位>"`；`hosted_on`：空字串 |
| `detail` | JSON（Text） | 見下 |
| `first_seen`、`last_seen` | DateTime(tz) NOT NULL | 第一次、最後一次在排程裡看到 |
| `runs_seen` | Integer NOT NULL | 看到這條邊的排程次數 |
| `runs_both_active` | Integer NOT NULL | 兩端都有日誌的排程次數（分母） |
| `last_run_id` | Integer | 最後更新它的那次排程 |

唯一鍵：`UNIQUE(kind, a, b, key)`。

`detail`（`shared_key`）：
```json
{"key_fields": {"a": "lot_id", "b": "msg#p1"}, "pattern": "AA999A",
 "ratio": {"a_in_b": 0.97, "b_in_a": 0.41}, "values_checked": 50}
```
`detail`（`hosted_on`）：`{"records": 1834}`（這次同時出現的筆數）。**不准出現任何一個鍵值。**

狀態由欄位推導，不另存：
- **確立**：`runs_seen >= 2` 而且 `first_seen` 與 `last_seen` 不同一天（同一天重跑兩次仍是候選）。
- **候選**：其餘。
- **活躍比例**：`runs_seen / runs_both_active`。只排序，不設門檻（R5）。

### `ontology_runs`（一次排程一列）

| 欄位 | 型別 | 說明 |
|---|---|---|
| `id` | Integer PK | |
| `started_at`、`finished_at` | DateTime(tz) | `finished_at` 空＝跑到一半掛了 |
| `window_start`、`window_end` | DateTime(tz) | |
| `sampled` | JSON | `{"svc-a": 2000, "svc-b": 312}` |
| `silent` | JSON | 這次完全沒日誌的服務（它的邊這次不計分：`runs_seen`、`runs_both_active` 都不動） |
| `failed` | JSON | `{"svc-c": "GrafanaUnreachable"}` |
| `edges_written` | Integer | |

`observed_calls`：不改表，`source` 多一個值 `access_log`。`ontology_runs` 多一欄 `access_log`（JSON：每個被呼叫端的來源位址
對到唯一系統 `matched`／自己 `self`／好幾個系統 `ambiguous`／對不到 `no_owner` 各幾筆）。

---

## 3. 函式簽名

### `src/logs.py`（`LogStore` 兩種實作都有；樣本從真元件錄，`tests/test_backends.py` 兩邊對照）—— 已實作（#67、第 4 步）

```python
def services(self, start: datetime, end: datetime, limit: int) -> list[str]: ...
    # 時間窗內有日誌的系統，筆數多的在前。ES 用 terms 聚合：系統欄位要是 keyword（text 會回錯，不在程式裡補）
def sample(self, services: list[str], start: datetime, end: datetime, size: int) -> dict[str, list[dict[str, Any]]]: ...
    # 每個系統各取最新 size 筆、不限等級、帶全部欄位；沒日誌的系統是空清單
def count_values(self, values: list[str], services: list[str], start: datetime, end: datetime, field: str = "") -> dict[str, dict[str, int]]: ...
    # {值: {系統: 筆數}}，沒出現補 0。field 空 = 比對訊息文字；有給 = 那個欄位的值完全一樣
```

原本寫「結構化鍵用 `search_timeline`」不可行：它不分系統計數，算不出「A 的值有多少在 B」。改成 `count_values(field=…)`。
原本沒寫要抽哪些系統：只抽「看過的系統」會漏掉從沒告警的下游，所以加 `services()` 從日誌列出。

### `src/ontology.py`（純函式、只用標準函式庫）—— 已實作（第 4 步）

```python
def sources_from_rows(rows_by_service, skip=()) -> list[Source]          # sample 的結果 → 每個系統一個 Source（主機欄位不當鍵）
def hosted_on(rows_by_service) -> dict[tuple[str, str], int]              # (系統, 主機) → 筆數；主機欄位照 HOST_ORDER 取第一個
def candidates(sources, structured, *, max_keys, max_values) -> list[dict]
    # 角色在 KEY_ROLES 的欄位，出現越多筆越前面；帶 structured（之後用欄位比對還是文字比對）與值（只在記憶體）
def shared_key_edge(service, field, other, other_field, *, found, checked, pattern) -> dict   # 兩端照字母序、比例記方向、沒有原始值
def is_seen(found: int) -> bool                                             # 共用的值 ≥ MIN_SHARED_VALUES（既有門檻）
def score(edge, *, seen, both_active, now, detail=None) -> dict | None
def score_run(existing, observed, evaluated, now) -> list[dict]             # 只動「兩端都有日誌而且真的比到」的邊
def status(edge) -> str                                                     # "確立"／"候選"（推導，不存）
```

### `src/snapshot.py`（排程入口：`python -m src.snapshot`，Helm 的 CronJob）—— 已實作（第 4 步）

```python
def run(settings: Settings, *, now: datetime, logs: LogStore, db: Database, grafana: Grafana | None = None) -> dict   # 回傳這次的 ontology_runs 內容
```

流程：`db.start_run` → `logs.services` → `logs.sample` → `ontology.hosted_on`、`ontology.candidates` →
每個候選：別的系統有同名欄位的用 `count_values(field=…)`，其餘系統比對訊息文字 → `ontology.shared_key_edge`／`is_seen` →
`ontology.score_run` → `db.upsert_ontology_edges` → `db.finish_run`。
「分母」只在兩端都有日誌、而且這次真的比到時才加：沒排進候選、查詢失敗、靜默都不動（凍結）。

有給 `grafana` 時另外讀一次 service graph（`main.service_graph_of`，跟一輪用的同一個讀法；Tempo 的區間、VictoriaTraces 的 lookback 最長一天），寫 `observed_calls`（`source=service_graph`，只記誰呼叫誰）。一輪只在有新告警時讀，這裡讓沒出過事的系統也記得到（使用者決定，2026-12-18，為了關係圖完整）。跟一輪記的是同一種邊：照樣是給事故的線索（`calls_touching`），**不進合併**（`failing_links` 只收那一輪即時讀到的）。讀不到只記 log，不寫進 `ontology_runs.failed`、不影響日誌的部分。

### `access_log`（第 5 步）—— 已實作

欄位定案：請求來源位址叫 **`client.address`**（OpenTelemetry 的命名，跟 `service.name`、`host.name` 同一套；IIS 的 `c-ip` 由收集端改名），
主機自己的 IP 叫 **`host.ip`**（IIS 的 `s-ip`）。使用者決定，2026-12-18。

```python
# src/ontology.py
def address(value: str) -> str                                   # IP 去連接埠／中括號／::ffff:、寫成標準形式；主機名稱轉小寫；不查 DNS
def hosted_on(rows_by_service) -> dict[(系統, 主機), {"records": int, "ips": list[str]}]   # 主機名稱之外，順便記這台主機的 IP
def ip_owners(hosted_edges) -> dict[位址, set[系統]]                 # 主機名稱與它的 IP 都算這台主機的位址
# src/graph.py
def access_calls(rows_by_service, owners, field) -> (pairs, coverage)   # 位址只對到一個系統、而且不是自己，才算呼叫
```

- **IP 對不上主機名稱**：`hosted_on` 的 `detail.ips` 記下同一筆日誌的 `host.ip`，`ip_owners` 讓主機名稱和 IP 都指回同一批系統。呼叫端沒寫 `host.ip` 就對不到（資料缺口，不查 DNS 補）。
- **一個 IP 住好幾個系統**：分不出是誰呼叫的，**不記**，筆數寫進 `ontology_runs.access_log` 的 `ambiguous`。不是門檻，是「對不準就不猜」（R3）。
- **負載平衡器／代理**：`client.address` 是直接連進來的那一端。代理自己有送日誌就記成「代理 → 被呼叫端」（這是真的），否則 `no_owner`；不讀 `X-Forwarded-For`。
- **主機搬家**：用最新看到的主機（這次有日誌的系統只看這次的主機），舊 IP 不會留在對照裡造成誤判。
- **不進合併**：寫進 `observed_calls` 只給事故當線索（`calls_touching`）；`grouping.failing_links` 只收這一輪即時看到的，讀不到它（R2）。

### `src/db.py` —— 已實作（#66）

```python
def start_run(self, window_start, window_end, now) -> int
def finish_run(self, run_id, *, sampled, silent, failed, edges_written, now) -> None
def latest_run(self) -> dict | None                                            # 最後一次 finished_at 不為空的排程
def upsert_ontology_edges(self, rows: list[dict], run_id: int) -> int         # 照寫不計分；時間可以是 ISO 字串
def all_ontology_edges(self) -> list[dict]                                     # 計分要用全部的邊
def ontology_neighbors(self, services: list[str], limit: int) -> list[dict]   # 照活躍比例、last_seen 排序；不設門檻
```

### 事故端（不改簽名，只加內容）

> **已被第 9 節草案取代**：`neighbors` 這一包改成「查證範圍」階段；`absence` 凍結，照第 9.6 節的退場條件決定做不做。下面留著當對照。

- `src/main.py`：在 `calls_touching` 旁邊多叫 `db.ontology_neighbors`，跟既有關係一起交給 `graph.prune` 的上限裁切。
- `src/evidence/collect.py`：證據包多兩包 `neighbors`、`absence`（第 4 節）；撈不到寫 `evidence["notes"]`。
- `src/evidence/grade.py`：`absence` 包裡的名稱**不算「原樣指名」**，最多 `indirect`（R4）。
- `src/grouping.py`：**`failing_links` 不改**；加測試鎖死 R2。

---

## 4. 證據包新增的兩包

> **草案調整（第 9 節）**：`neighbors` 不另成一包，改由查證範圍決定要陪查誰；`absence` 凍結（第 9.6 節）。做的話，`absence` 的三種結果照下表不變。

```json
"neighbors": [{"system": "svc-b", "kind": "shared_key", "key": "lot_id↔msg#p1",
               "active_ratio": 0.83, "last_seen": "2026-12-17T03:12:00Z", "run": 42}],
"absence":   [{"key": "lot_id", "values": 5, "neighbor": "svc-b", "result": "absent",
               "usual_ratio": 0.97, "neighbor_logs_in_window": 1204}]
```

`result` 只有三種：

| 值 | 條件 | 怎麼用 |
|---|---|---|
| `found` | 鄰居在這段時間有這些值 | 一般事實 |
| `absent` | 鄰居這段時間**有別的日誌**（`neighbor_logs_in_window > 0`），但沒有這些值 | 缺席證據，最多間接 |
| `gap` | 鄰居這段時間**一筆日誌都沒有** | 不放進 `absence`；改寫 `notes`（資料缺口），不算證據 |

只對 `shared_key` 鄰居反查，不全文掃所有服務。

---

## 5. 例外處理

| 情況 | 怎麼做 | 不准做 |
|---|---|---|
| 沒有任何快照（`latest_run()` 是 None） | `notes` 寫「沒有 Ontology 快照」；不產生 `neighbors`、`absence`；其餘照常 | 不准退回「全文掃所有服務找鍵」（違反 CLAUDE.md Ontology 規則 5） |
| 快照很舊 | 照用；`neighbors` 帶 `run` 與 `last_seen`，讓人與模型自己看 | 不准設「超過幾天算過期」（R5） |
| `GrafanaUnreachable`（事故端） | 這一步對同一個來源**停止後續查詢**，`notes` 寫明；該輪照常跑完 | 不准每條都再等一次逾時；不准讓整輪失敗 |
| `GrafanaUnreachable`（排程端） | 停止對這個來源的查詢；已完成的服務照寫；沒做到的記進 `ontology_runs.failed`；`finish_run` 照寫 | 不准把沒查到的邊扣分 |
| 某個服務查詢失敗 | 記 `failed`，它的邊這次不計分 | |
| 某個服務這次沒日誌 | 記 `silent`，它的邊凍結 | 不准扣分、不准刪 |
| 排程跑到一半被砍 | `finished_at` 留空；事故端只讀 `finished_at` 不為空的那次 | |

---

## 6. 測試清單

| 測試檔 | 要鎖的事 |
|---|---|
| `tests/test_ontology.py` | 只看過一次＝候選；同一天兩次仍是候選；不同天兩次＝確立；靜默時 `runs_seen`、`runs_both_active` 都不動；兩端都活著但沒看到 → 只有分母加一；`detail` 裡沒有任何原始值（拿測資的值去搜序列化後的 JSON，一個都不能出現） |
| `tests/test_log_inventory.py` | 既有的照舊全綠（核心搬家後） |
| `tests/test_backends.py` | `sample`、`count_values`：VictoriaLogs 與 Elasticsearch 同一批資料結果一樣（樣本從真元件錄，不手寫） |
| `tests/test_db.py`（或既有檔） | `ontology_edges` 唯一鍵；`upsert` 累加；SQLite 與 PostgreSQL 各跑一次 |
| `tests/test_grouping.py` | 兩個系統都在告警、之間只有 `shared_key`／`hosted_on`／`access_log` → **不合併**（R2） |
| `tests/test_grade.py`（或既有檔） | 只出現在 `neighbors`／`absence` 的系統：等級不會是 `direct`（R4） |
| `tests/test_collect.py`（或既有檔） | `absent` 與 `gap` 分得開：鄰居整段沒日誌 → 進 `notes`、不進 `absence`；沒有快照 → `notes` 有一行、不全文掃 |
| `tests/test_snapshot.py` | `GrafanaUnreachable` 中途發生：已完成的照寫、`failed` 有記、`finish_run` 有寫 |

真元件驗證（CLAUDE.md 第 4、99 節）：`python -m src.snapshot` 對真的 Grafana 跑一次，回報每個服務抽幾筆、幾條邊、哪些服務失敗；動到證據內容前後各跑 `eval`（tuning 與 heldout）。

**第 9 節草案要加的測試**（定案後才寫）：

| 測試檔 | 要鎖的事 |
|---|---|
| `tests/test_graph.py`（查證範圍的純函式） | 告警主體不會同時出現在鄰居裡；鄰居數不超過上限；每個鄰居都帶來源；`shared_key` 鄰居只在設定打開時才出現 |
| `tests/test_collect.py`（或既有檔） | 陪查鄰居只發輕量查詢：不查指標、Trace、時間線、請求的日誌；鄰居的錯誤一定帶事故前後的次數；鄰居查詢逾時不擋告警主體的證據 |
| `tests/test_backends.py` | 變更紀錄的查詢：VictoriaLogs 與 Elasticsearch 同一批資料結果一樣（樣本從真元件錄） |
| `tests/test_grade.py`（或既有檔） | 只出現在 `changes` 的系統＝`inference`；只靠關係被拉進範圍、自己沒有錯誤的鄰居＝`inference` |
| `tests/test_rca*.py` | 提示詞裡陪查鄰居與告警系統分在不同節、有標明「沒有告警」；`changes` 那一節有「時間在前不代表是原因」的說明 |

---

## 7. 實作順序（每步一個 PR）

1. 核心搬家：`src/ontology.py`、`tools/log_inventory.py` 改 import。
2. `LogStore.sample`、`count_values`（兩種來源＋錄樣本）。
3. 資料表與 `db` 方法。
4. `src/snapshot.py`＋設定鍵＋Helm CronJob。**到這步先對現場日誌出報告人工核對**（`log_inventory` 判角色的比例未驗證泛化），事故流程還不動。
5. `access_log`：README 第 9 節加 `host.name`、`host.ip`、`client.address`，`LogFields.client_address`，`hosted_on` 記主機 IP，
   `graph.access_calls` 在快照排程裡寫 `observed_calls`。—— 已實作（第 5 步，見第 3 節）
6. 事故端：**改成第 9 節的草案，拆成下面幾步**（2026-12-19）。依資料依賴排：先確認現場有什麼資料，再決定程式要做哪些。
   - **6.0 現場四項盤點**：已回結論（2026-12-19，第 9.5 節）。`feat/readonly-actions` 已合併（#74）。
   - **6.1 收集端參考範例**：平台只提供「資料契約（README 第 9 節）＋通用參考範例」，不替各系統客製清洗規則（使用者決定，2026-12-19）。`deploy/fluent-bit/` 補 `iis-w3c.yaml`、`app-text.yaml` 兩份，示範五個欄位怎麼洗（第 9.4 節）；各系統團隊照自己的日誌改。Windows 事件記錄先不做（沒有樣本）。
   - **6.2 查證範圍**：第 9.2 節；`failing_links` 鎖死測試（R2）照原計畫一起做；前後跑 `eval`。**已實作**（2026-12-19，跟第 9.9 節不同的地方見該節最後）。
   - **6.3 變更證據**：**凍結**（2026-12-19，使用者決定暫緩 `event.kind`）。代價見第 9.3 節。
   - **6.4 缺席證據**：盤點 ① 成立，解凍（第 9.6 節）；接在 6.2 之後做，前後跑 `eval`。
   - 順序：**6.1 → 6.2 → 6.4**。6.1 沒做完，6.2 的 `service.name` 與 6.4 的 `lot_id` 都對不起來。
7. 收尾：個案放 `eval/scenarios.py` 的 heldout（只當驗收，不拿來調程式）；README 第 5、6、13、14 節。

---

## 8. 還沒定案：這次不要做

| 項目 | 卡在哪 |
|---|---|
| `event.kind` 與 6.3 變更證據 | **暫緩**（使用者決定，2026-12-19）：現場沒有 Windows 事件記錄的樣本。拿到樣本再談格式 |
| 各系統的清洗規則（`#Fields:` 欄位順序、每筆紀錄的開頭格式、時區偏移、路徑前綴對照） | **不擋 6.1**：參考範例用通用格式示範，各系統團隊照現場改（2026-12-19） |
| IIS 存取日誌要不要照狀態碼給 `log.level` | 各系統選配，範例裡是註解掉的一段（第 9.4 節）；不給的話存取日誌只學關係、不當錯誤證據 |
| `lot_id` 的寫法對齊 | 由共用批號的兩邊團隊講好（後綴算不算批號）。平台不決定，但 **6.4 驗收前要確認**：兩邊抽出來的值不一樣，快照比不到，缺席證據就不成立 |
| 陪查鄰居的輕量查詢要不要也撈警告 | 先不撈；6.2 做完看鄰居的錯誤夠不夠用再談 |
| 第 9 節的三個設定鍵與起始值 | 名稱與數字都是暫定，見第 9.7 節 |
| 分析前讀知識庫 | 要先改 CLAUDE.md「查資料只有一把 Grafana Editor Token」 |
| `access_log` 以外的方向判定 | R3：沒有結構化來源就是方向不明 |

---

## 9. 草案：查證範圍與變更證據（2026-12-19）

> **狀態**：草案，程式沒動。盤點結論已回（第 9.5 節）：**6.2 查證範圍、6.4 缺席證據放行；6.3 變更證據凍結**。6.1 參考範例已寫（第 9.4 節），6.2 的最小實作計畫在第 9.9 節。
>
> **為什麼改**：拿 12/15 個案從頭走一遍，原設計有兩個結構缺口：
> 1. 只看「哪裡壞」（告警、錯誤日誌、關係），沒有「什麼變了」（換版、回收、重啟）。根因在變更時，證據裡根本沒有它，LLM 寫不出來。
> 2. 證據只對告警的系統查。沒告警的下游就算已經在關係邊上（`relations_for` 從 `observed_calls` 撈兩跳，含 `access_log`），也沒有人去查它的日誌。
>
> 另外，「下游零錯誤」可能不是真的沒錯，而是**收集缺口**：ASP.NET 未處理的例外寫在 Windows 事件記錄，不在 IIS 的檔案日誌；`deploy/fluent-bit/` 目前沒有 IIS 與 Windows 事件記錄的範本。這一點由第 9.5 節第 ④ 項確認。是缺口的話，先在收集端補（CLAUDE.md 第 1 節「資料缺口在收集端修」），不寫推論去繞。

### 9.1 在流程裡的位置

```
收斂 → 【查證範圍】 → 收證據（主體全套、鄰居輕量） → LLM → 把關 → 寫回
```

- 範圍每次分析算一次。成員或嚴重度沒變就不重新分析，也不重算範圍（沿用 `main.py` 現在的規則）；**不為了看鄰居有沒有變化而每輪重查**。
- 第 3 節原本的 `neighbors` 那一包不做，改由這個階段決定要陪查誰。

### 9.2 查證範圍：分兩層

| 層 | 是誰 | 查什麼 | 進提示詞的樣子 |
|---|---|---|---|
| 告警主體 | `incident.services` | 現有的全套：錯誤日誌、樣板與前後次數、警告、識別碼、時間線、呼叫鏈、請求的日誌、指標，加上變更（9.3） | 照現在 |
| 陪查鄰居 | 從關係挑出來、沒有告警的系統 | **輕量**：錯誤樣板加事故前後的次數（每種只給一筆原文）、變更（9.3）。**不查**指標、Trace、時間線、請求的日誌、警告 | 另開一節，標明「陪查鄰居：沒有告警，因為跟告警系統有關係才查」，每個鄰居帶被拉進來的來源 |

鄰居從哪來、怎麼排：
- `observed_calls`：沿用 `relations_for` 的結果，取邊上的系統，一跳的排在兩跳前面。
- `ontology_edges` 的 `shared_key`：盤點 ① 成立，放行。
- ~~`ontology_edges` 的 `hosted_on`：跟告警主體在同一台主機的系統，排在最後。~~ **9.11 A 改掉了**：同主機不再拉成鄰居，主機只當標籤。
- 數量上限是成本上限（9.7）。超過的照上面的順序截掉，被截掉幾個寫進 `notes`。

一機多站的影響：同一個 IP 住了好幾個系統，從那台主機發出去的呼叫在 `access_log` 一律是 `ambiguous`、不記關係（README 第 14 節）。上游住在多站主機上時，`access_log` 拉不到它的下游，這時鄰居只能靠 `shared_key`、錯誤指名與 service graph。

防雜訊：
- 鄰居的錯誤**一定帶事故前後的次數**。平常就在報的錯誤會是 `new=false`，模型看得出來；數不出次數的不給。
- 依據等級照現有規則：鄰居自己日誌裡的新錯誤是它自己的事實，照樣可以是 `direct`；平常就有的錯誤是 `indirect`；只因為關係被拉進範圍、自己沒有錯誤的是 `inference`。

查詢量與逾時：
- 鄰居多三種查詢：錯誤樣板、前後次數、變更。`error_profile`、`count_phrases` 本來就一次吃多個系統，可以把鄰居合成一批查；實際多幾次，實作時再量。
- 某個來源 `GrafanaUnreachable` 時，照第 5 節停掉後續查詢；**鄰居的查詢排在告警主體之後**，逾時不影響主體的證據。

### 9.3 變更證據（新的一包 `changes`）

> **凍結（2026-12-19）**：使用者決定暫緩 `event.kind`，現場沒有 Windows 事件記錄的樣本。**代價**：根因是「什麼變了」的事故（例如 12/15，退版留下的問題被定期回收引爆），根因照樣不在證據裡；6.2、6.4 最多把出問題的下游指出來，為什麼出問題還是要人去翻。下面的設計留著，拿到樣本再定。

- **是什麼**：服務的換版、重啟、回收、設定變更紀錄。只列事實，不判斷是不是原因（偵測權在 Grafana）。
- **來源**（都經 Grafana，不多開 Token）：
  1. 日誌庫裡標了 `event.kind=change` 的紀錄，由收集端標記（9.4），例如 IIS 集區回收、ASP.NET 應用程式重啟、Windows 服務啟停、K8s 事件。格式待定。
  2. Grafana 註記（選用）：有 CI 的團隊換版時寫一筆。要別的團隊配合（五把尺第 ② 條），所以只當選用，沒接不影響。
- **查詢的雙上限**（都是成本上限，不是判斷門檻）：
  - 時間：從「事故開始 − 回溯上限」到事故時間窗的結束。
  - 筆數：每個服務最新的 K 筆。
  - 理由：日誌庫不設時間範圍的查詢很貴；兩個上限一起，每天的定期回收不會灌爆，太久以前的換版也不會塞進來。
- **程式只做算術**：
  - 每筆變更距離事故開始幾秒。
  - 同一台主機才對齊：這個服務第一筆新錯誤（`new=true`）之前，它自己最近一筆變更隔幾秒。
  - 跨主機只列時間、不比先後（R3）。
- **等級**：`changes` **不加進** `grade.DIRECT_EVIDENCE`。只出現在變更裡的系統＝`inference`。提示詞另開一節，寫明「時間在前不代表是原因；定期回收每天都有」。
- **撈不到時**：
  - 沒有變更紀錄的來源：`sources` 標 `off`，`notes` 寫一行。
  - 有來源、這段時間沒有：標 `empty`，照實寫「這段時間沒有變更紀錄」。
- **已知死區**（要寫進 README 第 14 節）：
  - 人工遠端蓋檔案這個動作本身沒有紀錄，除非主機開了檔案稽核。只看得到它造成的重啟，而且要收集端有收。
  - 變更早於回溯上限的看不到。12/15 的變更與事故隔約 14 小時，在起始值內；但週五換版、週一出事會隔約 60 小時，超過起始值。要不要拉長，看盤點。

### 9.4 收集端（平台給契約與參考範例，各系統團隊改自己的收集設定，不用改程式）

盤點（2026-12-19）發現五個欄位跟 README 第 9 節的統一規範對不上。資料缺口在收集端修，程式不補（CLAUDE.md 第 1 節）。

**邊界**（使用者決定，2026-12-19）：平台提供「資料契約＋通用參考範例」，各系統團隊照範例改自己的設定；平台不寫哪個系統的正規表示式或對照表。範例：
- `deploy/fluent-bit/iis-w3c.yaml`：照 `cs-uri-stem` 路徑前綴拆 `service.name`（Lua 對照表，對不到記成 `iis-unmapped`）、`c-ip`→`client.address`、`s-ip`→`host.ip`、補 `host.name`；W3C 的時間是 UTC，不設時區偏移；照狀態碼給等級是註解掉的選配段，預設 `INFO`。
- `deploy/fluent-bit/app-text.yaml`：多行合併（以時間開頭的行是新紀錄）、等級統一大寫（`Result[ERROR]`、`[Warning]` 都拆得出來）、照檔案路徑補 `service.name`（一個系統一個 input）、補 `host.name`／`host.ip`、時區偏移、Lua 抽 `lot_id`。
- 兩份都用 **Fluent Bit 5.2.0（Linux 容器）＋ VictoriaLogs v1.17.0 實測過**（2026-12-19，假資料、CRLF 換行）：系統名稱拆得對、對不到的記成 `iis-unmapped`、多行合併、等級統一（`Result[ERROR]`、`[Warning]`→`WARN`）、`lot_id`、兩邊時區對到同一秒、寫進 VictoriaLogs 的欄位都對。實測抓到一個問題已修：tail 開了 multiline 之後 `key` 設定沒有作用，整筆在 `log` 欄位，要先拆再改名成 `message`。沒測過 Windows 版 Fluent Bit（路徑寫法、`${COMPUTERNAME}`）。
- **存取日誌只留契約欄位、`message` 改成短的一行**（`iis-w3c.yaml`）：2026-12-19 用 `src/ontology.py` 模擬同一台 IIS 上的兩個系統，
  原始整行當訊息、留著 User-Agent 與帳號時，快照把帳號、User-Agent 選成候選業務鍵（同一台主機的每個系統值都一樣 → 會學成假的 `shared_key`）；
  換成「方法 路徑 狀態碼 耗時」的短訊息、拿掉那些欄位後一個候選都不剩。這是 README 第 9 節「`message` 放原始訊息」的例外，只用在存取日誌；
  業務鍵從應用程式日誌抽。照 CLAUDE.md「切錯改收集端」，不在 `src/ontology.py` 加特判。

下表是五個欄位各要注意什麼：

| 統一欄位 | 現場的不一致 | 收集端怎麼洗 | 要注意 |
|---|---|---|---|
| `service.name` | 一份 IIS 存取日誌（同一個站台 W3SVC）混了十幾個系統；應用程式文字檔各系統各一份 | IIS：照 `cs-uri-stem` 的路徑前綴拆出系統名稱。文字檔：照檔案路徑補固定的系統名稱 | 名稱要跟告警的 `service` 標籤**完全一樣**，也最好跟別的系統錯誤訊息裡的寫法一樣：`graph.mentions` 比的是完整名稱（不分大小寫），寫成 `MMS` 對不到 `mms-web`。路徑前綴對照表放收集端設定，不進 `src/` |
| `lot_id` | 只在訊息文字裡，兩邊寫法不同：下游是 `LOT=` 鍵值，上游直接嵌在字串裡、還帶小數點後綴 | 各自用正規表示式抽成 `lot_id` 欄位 | **兩邊抽出來的值要一模一樣**，快照的 `count_values` 才比得到。上游的後綴算不算批號的一部分，要現場確認；不一樣就要在收集端去掉，或決定兩邊都保留 |
| `log.level`＋多行 | 上游的等級寫成 `Result[ERROR]`，例外訊息在下一行，被拆成兩筆；IIS W3C 沒有等級欄位 | 先做多行合併（需要每筆新紀錄的開頭格式），再把等級統一成大寫 `ERROR`／`WARN`／`INFO` | IIS 存取日誌照 `sc-status` 對到等級，是收集端的寫法決定，**要使用者定**（第 8 節）。不給等級的話，存取日誌只拿來學關係，不當錯誤證據 |
| `@timestamp` | IIS W3C 用 UTC；應用程式文字檔是本地時間、沒寫時區 | 解析時補上實際的時區偏移，寫成 RFC3339 | 重點是**每一筆都帶時區**（`Z` 或 `+08:00` 都可以，`times.py` 都讀得懂），不是統一成哪一種。沒帶時區的本地時間被當成 UTC，時間線會整整錯 8 小時 |
| `host.name`／`host.ip`／`client.address` | 文字檔沒有主機欄位；IIS 的來源位址叫 `c-ip` | 每台主機的收集端補 `host.name`、`host.ip`；IIS 的 `c-ip` 改名 `client.address`、`s-ip` 改名 `host.ip` | 多站主機的 `access_log` 會是 `ambiguous`（第 9.2 節） |

**Windows 事件記錄**（應用程式記錄裡的 ASP.NET 未處理例外、系統記錄裡的集區回收）：這次**不做**，沒有樣本。拿到樣本後跟 6.3 一起做；收哪些事件來源與事件 ID、預設設定會不會寫，都要現場確認。

### 9.5 現場四項盤點（6.0）

| # | 看什麼 | 決定什麼 | 結論（2026-12-19，使用者用去識別化的真實日誌盤點） |
|---|---|---|---|
| ① | 上下游兩個系統平常有沒有印同一種業務鍵（批號之類），重疊比例多少 | 6.4 缺席證據做不做；查證範圍要不要用 `shared_key` 鄰居 | **成立**：兩邊共用批號、共同出現的比例高。`shared_key` 照原設計只學無向的共同出現與包含比例，不靠時間差判方向（R3）。前提是 6.1 把兩邊的 `lot_id` 洗成同一種寫法 |
| ② | 存取日誌的 `client.address` 覆蓋率，對不對得回系統 | 靠 `access_log` 能拉進多少鄰居 | **沒量到覆蓋率**。但發現一份 IIS 存取日誌混了十幾個系統：要先拆 `service.name`；多站主機發出的呼叫會是 `ambiguous` |
| ③ | 回收、重啟、部署紀錄有沒有進日誌庫，長什麼樣 | `event.kind` 的格式；9.3 的來源 1 能不能用 | **沒有樣本**，6.3 凍結。另外發現：錯誤訊息裡寫的是系統名稱、不是主機名稱（錯誤指名用得上）；上游的等級與例外跨行，要做多行合併 |
| ④ | 12/15 當時，下游的 Windows 事件記錄裡有沒有錯誤 | 「零錯誤」是真的，還是收集缺口 | **沒有答案**（沒有 Windows 事件記錄的樣本）。所以 6.4 缺席證據可能是在補一個收集端的洞；拿到樣本後要回頭確認 |

工具：`tools/log_inventory.py` 或日誌沙盒頁籤一。沙盒只讀 JSON lines、IIS W3C、純文字，**不讀 `.evtx`**：Windows 事件記錄要先匯出成文字或 CSV。

### 9.6 缺席證據（6.4）的退場條件

- **第 ① 項沒有共用鍵**：砍掉快照裡 `shared_key` 的學習和第 4 節 `absence` 的設計。`hosted_on`、`access_log` 保留。
- **有共用鍵**：照第 3 節「事故端」、第 4 節做，但接在查證範圍上：只對範圍裡的 `shared_key` 鄰居反查。
- 不論哪一種，「缺席最多間接」（R4）不變。
- **結果（2026-12-19）**：第 ① 項成立，6.4 解凍，排在 6.1、6.2 之後。第 ④ 項還沒有答案：如果之後發現下游的錯誤其實寫在沒收的 Windows 事件記錄裡，先補收集，再回頭看 6.4 還有沒有必要。

### 9.7 設定鍵（名稱與起始值都暫定）

| 鍵 | 起始值 | 意思 |
|---|---|---|
| `logs.max_neighbors` | 5 | 一張事故最多陪查幾個鄰居 |
| `logs.change_lookback_hours` | 48 | 變更往回查多久（6.3 凍結，先不加） |
| `logs.max_changes` | 5 | 每個服務最多給幾筆變更（6.3 凍結，先不加） |

照 CLAUDE.md 加設定項的做法：`Settings`、`FIELDS`、`config.example.yaml`、README 第 10 節、Helm `values.yaml` 一起改。三個都是成本上限，未驗證泛化。

### 9.8 跟現有決定的衝突

| 衝突 | 說明 | 決定（2026-12-19，使用者） |
|---|---|---|
| README 第 16 節第 2 點 | 2026-11-28 決定先不要「沒有 trace id 時，用 service graph 補撈鄰居系統的日誌」，程式已移除。陪查鄰居的輕量查詢等於把它帶回來，而且鄰居來源比 service graph 更廣 | **推翻**，放行 6.2。做 6.2 時同步改 README 第 16 節 |
| 統一欄位加 `event.kind` | 6.3 的來源 1 要靠它 | **暫緩**：沒有 Windows 事件記錄的樣本，6.3 凍結 |

### 9.9 6.2 查證範圍：最小實作計畫（一個 PR）

只做「主體全套＋鄰居輕量」，不做變更（6.3 凍結）、不做缺席（6.4 另一個 PR）。

| # | 檔案 | 做什麼 |
|---|---|---|
| 1 | `tests/`（先寫、先紅） | 加一個**現在會錯**的評估案例（tuning）：根因只在沒告警的鄰居自己的錯誤日誌裡，告警系統的日誌沒有指名它。照 README 第 12 節「新想法先加一個現在會錯的案例」，先量出改前是錯的 |
| 2 | `src/graph.py` | 純函式 `scope(members, relations, ontology_edges, limit) -> (neighbors, cut)`：從關係邊取系統、去掉告警主體；排序 `observed_calls` 一跳 → 兩跳 → `shared_key` → `hosted_on`；每個鄰居帶 `via`（來源與跳數）；超過上限的截掉，回傳截掉幾個 |
| 3 | `src/db.py` | `ontology_neighbors(services, limit)`（第 3 節已列簽名、還沒實作）：`shared_key` 取兩端碰到告警主體的邊；`hosted_on` 取跟告警主體同一台主機的系統。照活躍比例、`last_seen` 排序，不設門檻 |
| 4 | `src/main.py` | `evidence_for` 裡在 `relations_for` 之後算範圍，把鄰居傳給 `collect_evidence`（新的關鍵字參數，預設空，舊的呼叫不變） |
| 5 | `src/evidence/collect.py` | 告警主體的查詢全部做完後，才對鄰居發輕量查詢：沿用 `error_profile` 與 `count_phrases`（一次吃多個系統），結果放進新的一包 `neighbors`（每個鄰居：`system`、`via`、錯誤樣板與事故前後次數、每種一筆原文）。`GrafanaUnreachable` 就停，寫 `notes`；被截掉幾個也寫 `notes`；`sources["neighbors"]` 記 off／failed／empty／ok |
| 6 | `src/evidence/grade.py` | 鄰居自己的新錯誤（`new=true`）＝`direct`、平常就有的＝`indirect`；只因為關係被拉進來、自己沒錯誤的維持 `inference`。`DIRECT_EVIDENCE` 加 `neighbors` |
| 7 | `src/rca.py` | 提示詞另開一節【陪查鄰居：沒有告警，因為跟告警系統有關係才查】，每個鄰居寫出 `via` |
| 8 | `src/report.py` | `overview` 認得 `neighbors` 這一包（有幾個鄰居、查詢失敗、被截掉） |
| 9 | `src/config.py` | `logs.max_neighbors`（起始值 5，成本上限）；`FIELDS`、`config.example.yaml`、README 第 10 節、Helm `values.yaml` 一起改 |
| 10 | `eval/run.py` | eval 直接呼叫 `collect_evidence`、關係邊寫在案例裡，不經 `main.evidence_for`：要跟著叫同一個 `graph.scope`，不然評估量不到 6.2。`tests/test_eval_smoke.py` 會擋住忘了改 |
| 11 | `tests/` | 第 6 節列的草案測試，加上 `failing_links` 鎖死（R2）：兩個系統都在告警、之間只有 `shared_key`／`hosted_on`／`access_log` → 不合併 |
| 12 | README | 第 5、6、14 節；第 16 節第 2 點改成「2026-12-19 推翻，改由查證範圍做」 |

驗證：`pytest` 全套；評估改前改後各跑 tuning 與 heldout（第 1 項的新案例要從錯變對，其他不退步）；日誌沙盒頁籤二看一次鄰居那一包長什麼樣。

風險：
- **既有案例的證據會變**：評估案例的關係邊本來就有沒告警的系統（例如依賴沒告警的那幾題），6.2 之後它們會多一包鄰居，提示詞變長，可能影響現在 5/5 的題目。這正是改前改後要量的。
- **查詢量**：每個鄰居多兩種查詢（合成一批），實際多幾次、多久，要在評估環境量。

實作時跟上表不同的地方（2026-12-19）：
- **第 3 項不用寫**：`db.ontology_neighbors` 早就有了（有測試），直接用。
- **Ontology 的邊只用確立的**（`ontology.status`，不同天看過兩次）：表上沒寫。候選的邊可能還是雜訊（例如同主機的 User-Agent 被當成業務鍵），不拿來擴大查詢（目標 2）。
- **鄰居多三次日誌查詢，不是兩次**：只用 `error_profile`（各系統最早的幾筆）的話，鄰居平常就在報的錯誤會把事故當下的新錯誤擠出樣本
  （s13 就是這樣：最早的 3 筆全是 `cache warmup skipped`）。所以跟告警系統一樣，再加一次 `search_errors`（最新的一批）。
- **跳數照「邊有沒有碰到告警系統」算**，不讀列上的 `hops`：兩跳那條邊靠近告警系統的那一端已經是一跳的鄰居。
- **第 6 項沒有把 `neighbors` 整包加進 `DIRECT_EVIDENCE`**：整包加進去，鄰居的名稱一定出現在自己那一列，沒錯誤的鄰居也會變成 `indirect`。改成只看鄰居自己的錯誤種類（`grade.neighbor_patterns`）。
- **第 9 項 Helm 不用改**：`values.yaml` 只列常用的鍵，其他鍵照舊寫在 `extraConfig`。
- **測試輔助改了一處**：`tests/conftest.py` 的 `error_searches` 原本用「最新在前的錯誤查詢」當「收集了幾次證據」，鄰居也用同一種查詢，
  改成只數連警告一起撈的那一次（告警系統的）。三個測試的 `sources` 預期值補上新的鍵 `neighbors`。


### 9.10 6.4 缺席證據：最小實作計畫（已實作，`feat/absence-6.4`）

> 2026-12-19 照使用者的方向寫：分「平常學基準」與「事故時比對」兩段，只做輕量統計、嚴格防誤報、只交摘要。
> 跟使用者提案不同的三處（A、B、C）**使用者 2026-12-19 同意**；B 寫進 R5 與 CLAUDE.md 第 1 節當唯一例外。
> 實作跟下表不同的地方：事故前的命中率加一加二平滑（`(命中+1)/(比對+2)`）：不平滑的話事故前 26/26 是 100%，當下少 1 個就會被判成不可能。
> 第 2 項 `scope` 的 via 帶 `member`、`fields`、`ratio`；第 3 項的檔名是 `src/evidence/absence.py`。

**A. 比對的基準：現場量「事故前同長度的時間窗」，離線比例只拿來挑鄰居**
- 快照已經存了包含比例（`detail.ratio` 的 `a_in_b`／`b_in_a`、`values_checked`），**離線這段不用改程式**。
- 但它跟事故窗**不是同一把尺**，不能直接拿來比：
  - 時間窗：快照是 24 小時（`ontology.window_hours`），事故窗約 15 分鐘。
  - 值怎麼挑：快照拿出現次數最多的 50 個值去比，比例會偏高；事故比的是窗內全部的值。
  - 只留最後一次排程的結果，可能是好幾天前。
  - 拿來比會把「尺度不同」誤當成「批號消失」。
- 改成事故當下，對**事故前同長度的時間窗**用**完全一樣的方法**再量一次當基準：同一個鄰居、同一天、同一套查詢。
  處理延遲、窗尾截斷、兩邊批號寫法對不上這類系統性的偏差，兩個窗一樣，會相抵。代價是每個鄰居多 1 次查詢。
- 離線比例的用途：只挑「確立的 `shared_key`」鄰居、照比例排序決定先比誰。不設門檻（R5）。

**B. 防誤報：用一個機率門檻，取代「≥5 個、平常 ≥70%、當下 ≤20%」三個數字**
- 三個數字各自會出錯：
  - 平常 92%、當下 50 個裡只命中 40%：已經很異常，但沒到 ≤20%，不報。
  - 平常 70%、當下 5 個命中 1 個（20%）：會報，但純靠運氣也有 3% 的機會這樣。
- 建議改成：**照事故前的命中率，當下命中這麼少的機率 < α**（二項分布的左尾，α 起始 0.001），
  再加兩個樣本下限：當下與事故前都至少 5 個不重複的值。一個旋鈕，小樣本自動變嚴。
- **這是判斷門檻**，違反 R5 與 CLAUDE.md 第 1 節「不加門檻」。要做就要改規則，寫成例外：
  - 這個門檻只決定「這條缺席證據要不要寫進證據」，不是偵測異常、不觸發告警。
  - 等級鎖在最多間接（R4 不變）。
  - α 與樣本下限都標「未驗證泛化」。

**C. 時間窗容忍：不是兩邊各放寬幾秒，而是主體的值少取窗尾一段**
- 主體在窗尾才出現的批號，下游可能還沒處理到。兩邊各放寬幾秒擋不住，事故窗的終點又是「現在」，往後放寬也沒有資料。
- 做法：
  - 主體的值只取 `[窗起點, 窗終點 − tol]`。
  - 鄰居查 `[窗起點 − tol, 窗終點]`。
  - 事故前的窗同樣處理。
  - `tol` 起始 60 秒（盤點說兩邊多半在同一秒）。
- 處理延遲比 `tol` 長的系統：事故前的窗一樣被截，基準跟著變低，結果是漏報，不會誤報。

**離線／線上分工**

| 段 | 做什麼 | 存什麼 |
|---|---|---|
| 離線（快照，不改） | 照舊學 `shared_key`，記包含比例、反查了幾個值 | 只有欄位名稱、比例、次數，不存值（現狀） |
| 線上（事故） | 查證範圍裡經 `shared_key` 進來的鄰居（確立的），照離線比例排序，最多 `logs.max_absence_checks` 個：主體抽值 → 鄰居反查，事故窗與事故前窗各一次 → 過門檻才寫進證據 | 不存；值只活在這一次分析的記憶體裡 |

**查詢與成本（沿用現有的 `LogStore` 方法，不加新的查詢，不用重錄樣本）**

| 查詢 | 現有方法 | 次數 |
|---|---|---|
| 主體在窗內的值（不限等級） | `sample`（最新 N 筆，`logs.absence_sample_size` 起始 500）＋ Python 取不重複值，最多 `logs.absence_max_values` 起始 50 個 | 2（事故窗、事故前窗，所有鄰居共用） |
| 鄰居有沒有這些值 | `count_values(值, [鄰居], 窗, 欄位)` | 每個鄰居 2 |
| 鄰居窗內有沒有任何日誌（分缺席與缺口） | `count_logs([鄰居], 窗)` | 每個鄰居 1 |

- `max_absence_checks` 起始 2，最多 2 + 3×2 = 8 次查詢。
- Elasticsearch 的 `count_values` 是一個值一個子查詢，50 個值 = 50 個子查詢，一次 `_msearch` 送出。
- 只做主體那一側是**結構化欄位**的鍵（`key_fields` 不是訊息文字）。從訊息文字抽值要 regex，屬於收集端的事（第 9.4 節）。

**結果三種（第 4 節的表不變）**
- `absent`：鄰居窗內有別的日誌，但過了門檻，代表批號集體不見 → 寫進 `absence`，最多間接。
- `gap`：鄰居窗內一筆日誌都沒有 → 只寫 `notes`（資料缺口），不當證據。
- 沒過門檻：什麼都不寫（不把雜訊交給模型）。

**進提示詞的樣子**（只有摘要，不放原始日誌）：

`【3a. 缺席證據】shared_key（lot_id↔lot_id）：line-ctl 這段時間出現 12 個批號，pack-svc 事故前命中 92%（24/26），事故期間命中 0%（0/12）；pack-svc 這段時間有其他日誌 340 筆。`

段落說明寫明：**缺席只說明批號沒出現在下游，不說明是誰的問題**。上游沒把批號送出去，下游一樣會沒有。

**實作項目**

| # | 檔案 | 做什麼 |
|---|---|---|
| 1 | `eval/scenarios.py`（先寫、先紅） | 驗收題 s14（下面），先量出改前是錯的；再加一題反例 s15 |
| 2 | `src/graph.py` | `scope` 的 `shared_key` via 多帶兩邊的欄位與離線比例（`fields: {主體: 欄位, 鄰居: 欄位}`、`ratio`），不然事故時不知道主體用哪個欄位 |
| 3 | `src/evidence/absence.py`（新，純函式） | 取值（窗尾扣 `tol`）、算命中率、二項左尾、判 `absent`／`gap`／不寫。沒有 I/O，好測 |
| 4 | `src/evidence/collect.py` | 鄰居那一包做完之後才做（最後一個）：發上表的查詢、呼叫第 3 項、結果放 `absence`；`GrafanaUnreachable` 就停；`sources["absence"]` |
| 5 | `src/evidence/grade.py` | `absence` 裡的名稱最多 `indirect`；不算「原樣指名」（不進 `mentions`） |
| 6 | `src/rca.py` | 第 3a 節（只放摘要）；`Grounding` 不因為 `absence` 多認系統（鄰居本來就在 `neighbors`） |
| 7 | `src/report.py` | `overview` 認得 `absence`（有幾條缺席、缺口） |
| 8 | `src/config.py` 等 | `logs.max_absence_checks`（2，0＝不做）、`absence_sample_size`（500）、`absence_max_values`（50）、`absence_tolerance_seconds`（60）、`absence_alpha`（0.001）、`absence_min_values`（5）；`config.example.yaml`、README 第 10 節 |
| 9 | `eval/run.py` | 案例可以寫 `ontology` 邊（確立的 `shared_key`），傳給 `graph.scope` 與第 4 項；`test_eval_smoke` 擋忘了改 |
| 10 | `tests/` | 第 3 項的純函式：門檻兩側、窗尾扣除、缺口與缺席分得開；`absence` 的名稱不會是 `direct`（R4）；沒有確立的 `shared_key` 就不做；查詢次數不超過上限 |
| 11 | README、CLAUDE.md | 第 5、6、7、14 節；**B 若通過，改 R5 與 CLAUDE.md 第 1 節的措辭**（「異動須先問」） |

**驗收題（完全合成的名稱與批號，比照 12/15 的結構）**
- **s14（tuning，要從錯變對）**：
  - 上游 `line-ctl` 告警。它的錯誤日誌帶 `lot_id`（`QX` 開頭），只寫「等不到確認、逾時」，**不提下游的名字**。
  - 下游 `pack-svc` 沒告警、零錯誤：事故前有一般日誌帶同一批批號，事故期間只剩心跳之類、不帶批號的一般日誌。
  - 兩者之間沒有呼叫關係，只有一條確立的 `shared_key`（`lot_id↔lot_id`）。
  - 答案：鏈裡要有 `pack-svc`，摘要要提到它。改前模型只看得到 `pack-svc`「被拉進來、沒錯誤」，應該會指向上游。
- **s15（tuning，防誤報）**：結構一樣，但下游的批號照常出現，原因在上游自己（例如設定檔壞了）。`absence` 不能出現，答案是上游。
- 兩題都只能驗證「程式照設計動作」。真的有沒有用，要等現場兩邊的 `lot_id` 洗成同一種寫法後，用 12/15 那種真實日誌在日誌沙盒看一次（第 8 節的前提）。

**風險**
- **缺席分不出是誰的錯**：上游送不出去，下游一樣沒有批號。所以等級最多間接、提示詞寫明。這是 R4 存在的原因，不是 6.4 新增的。
- **前提沒到位就全是漏報**：兩邊 `lot_id` 寫法不一樣（例如上游帶 `.4` 後綴）時，事故前的命中率本來就低，門檻永遠過不了。不會誤報，但 6.4 等於沒做。
- **事故前的窗也壞了**：問題在事故前的窗就已經開始（下游早就死了、告警很晚才響），基準跟著變低，結果是漏報。可以改成「事故前的窗基準太低時，退回用離線比例」，但那又把不同尺度的數字拿來比，最小版先不做。


### 9.11 草案：主機改成節點標籤、人工覆寫檔、同輪上色（A、B、D 已實作）

> 2026-12-19。LLM 遮罩與合規交給 AI Gateway 之後，aiops-lite 本體剩這幾件。**使用者 2026-12-19 全部同意**：B 改寫 CLAUDE.md 第 3 節的「無手寫邊」，D 在 R2 記明「同輪防風暴例外」（兩處都已寫進 CLAUDE.md 與本文件第 1 節的表）。

**A. 主機改成節點的標籤，不再是陪查的來源**
- **存的東西不變**：`ontology_edges` 的 `hosted_on` 本來就是「系統 → 主機」，不是系統跟系統的邊。`access_log` 也要靠它記的 IP 對回系統，所以不刪。
- **會長成毛線球，是因為讀的地方**：`graph.scope` 把同主機的系統拉成陪查鄰居。改成：
  - `scope` 不再從 `hosted_on` 拉鄰居（刪掉第 4 順位），邊只剩呼叫關係與 `shared_key`。
  - 告警系統與鄰居各帶 `host` 標籤（一個系統跑在多台主機上就是清單）。
  - `db.ontology_neighbors` 的 `hosted_on` 只取「這些系統自己的主機」，不再取同主機的其他系統。
  - **實作時的取捨**：
    - `ontology_neighbors` 改成完全不回 `hosted_on`（也就不佔它的上限），主機另外由 `db.hosted_on_edges` 取。
    - 標籤取每個系統「快照最近一次看到的」主機（`graph.host_labels`）：`hosted_on` 邊從不刪，搬過家的舊主機全列會誤導「兩個系統在同一台」。
    - 不要求確立：主機是同一筆日誌上寫的，不是推論。
    - 證據多一包 `hosts`、提示詞第 3h 節；「A、B 都在 X」的判斷放在 `report.shared_hosts`（`report` 在 `graph` 下層，不能反過來 import）。
    - 日誌沙盒與 Grafana 儀表板 `aiops-ontology-graph.json` 的關係圖也一起改：主機不畫成點和線，是節點的標籤；關係清單照樣列 `hosted_on`。
- **同主機排查變成獨立的輔助條件，不多查**：證據裡列出告警系統各自的主機。兩個以上告警系統在同一台時，證據概況寫「A、B 都在 VWEB2001」。
  整台主機掛掉時，那幾個系統的日誌筆數會是 0，現有的「一筆日誌都沒有」已經講得出來。程式只照實列出，不判斷。
- **代價**：同主機、沒告警、自己有新錯誤的系統（例如共用 IIS 應用程式集區）不會再被陪查。

**B. 人工覆寫檔 `ontology-overrides.yaml`（放 Git，掛載進容器）**
- 資料庫照舊只存自動學的，覆寫檔只存人工的，**讀的時候在記憶體裡疊上去**，兩邊互不覆蓋。資料庫照舊禁止手改。
- **比對的鍵**：
  - `shared_key`：無方向，兩個系統名稱排序後比對；鍵欄位不同的多條邊，`block` 會一起擋。
  - `calls`：有方向（給 LLM 的上下游就靠這個）。`pin` 一定要寫 `caller`、`callee`；`block` 兩個方向都擋，所有來源都擋。
  - `hosted_on` **不開放覆寫**：主機是標籤，`host.name` 寫錯要在收集端修。
- **格式嚴格**：未知的鍵或 `type`、缺 `reason`、`pin` 缺 `added_at`，就是格式錯。格式錯的那一輪不套用覆寫，寫進這一輪的錯誤（狀態 degraded），**不沿用上一版**（沿用等於留跨輪狀態）。
- **系統名稱不比對資料庫**：冷啟動的名稱本來就還沒出現。改由每天的快照在 `ontology_runs` 照實列出兩件事，給人回頭清：
  - 「已經自動學到、可以刪的 `pin`」；
  - 「已經對不到任何東西的 `block`」。
- **疊合的規則**：一個純函式 `graph.overlay`，算法是自動學到的 − `block` ＋ `pin`。`main.evidence_for`、`eval/run.py`、日誌沙盒都用它。
  - 同一個鍵兩邊都有時，留自動學的（帶比例與次數），via 加 `pinned: true`。
- **影響範圍**：只影響「查證範圍」，也就是提示詞第 2 節的關係、6.2 陪查、6.4 缺席。
  - **永遠不拿來合併事故**：`failing_links` 只看這一輪的失敗呼叫與錯誤指名，不讀資料庫，也不讀覆寫檔（R2 不變）。
  - 只靠 `pin` 拉進來的系統等級是推測。via 寫 `manual`，帶 `reason` 與 `added_at`，人和模型都看得出是人講的、講了多久。不設過期（R5）。
- **`pin` 一條 `shared_key`** 視同確立，6.4 照樣能比：基準是事故前的窗現量的，不需要快照的比例。`fields` 必填。
- **更新到線上**：
  - 覆寫檔**每一輪開始時重讀**，不用重啟，也沒有跨輪狀態。路徑寫在 `config.yaml` 的 `ontology.overrides_file`，空的＝沒有覆寫。
  - **坑**：ConfigMap 用 `subPath` 掛載的話，檔案永遠不會更新，要整個目錄掛。kubelet 同步大約要一分鐘，所以緊急封鎖不是秒級。
- **CLAUDE.md 第 3 節改寫**：「無手寫邊」改成「手寫只准寫在 `ontology-overrides.yaml`（`pin`／`block`），只影響查證範圍、永不合併；資料庫照舊禁手改」。
- **實作時的取捨（`feat/overrides-9.11b`）**：
  - 疊合放在 `src/overrides.py`（跟 `ontology` 同層，純函式），不是 `graph.overlay`：解析、格式檢查、疊合、回頭清單放一起。
  - 只疊在 `main.relations_for`（呼叫關係）與 `db.ontology_neighbors`（`shared_key`）讀出來的東西上。`observe`／`failing_links` 不讀，也不寫進 `observed_calls`。
  - 只靠 `pin` 補上的呼叫關係 `source` 是 `manual`；已經學到的那幾列留著、加 `pinned`（`reason`、`added_at`）。`shared_key` 的 `pin` 視同確立，via 帶 `pinned`。
  - **同一對又 `pin` 又 `block`：`block` 優先**（止血是緊急的那一方）。
  - 回頭清單：`pin` 要等自動學到**而且確立**才列成可以刪；`block` 只要對得到任何一條（候選也算）就不是過期的。寫在 `ontology_runs.overrides`；格式錯寫 `{"error": ...}`。
  - 提示詞只有出現人工釘的關係時，第 2 節與第 3n 節各多一句；沒有時一字不差。
  - Helm：`ontology.overrides` 放覆寫檔的內容，產生自己的 ConfigMap，服務與快照都整個目錄掛在 `/etc/aiops-overrides`；不算進重啟的 checksum。
  - **日誌沙盒沒接**：沙盒的事故重播照舊不讀覆寫檔。

**C. 每輪分析上限：不做（使用者 2026-12-19 決定）**
- 告警風暴只靠 D。圖上互不相連的大量孤島同時告警（網路、DNS 掛掉），D 消不掉，程式內**不設上限、不排隊**，由基礎設施層扛：調大 `healthcheck.stuck_seconds`。
- **坑（已查程式）**：一輪的結果要整輪跑完才寫進資料庫（`main._write_out`），收件匣的告警也是那時才刪。一輪被 Kubernetes 重啟（存活探針：`/healthz` 卡超過 `stuck_seconds` 後約 45 秒）的話，這一輪全部白做，重啟後從頭再跑同樣長的一輪，**會一直重啟、一條註記都寫不出去**，不是變慢而已。
  所以「K8s 重啟」不是兜底；真的會撐過去的只有「`stuck_seconds` 大於一輪最長的耗時」。最長大約是事故數 ×（日誌查詢逾時＋LLM 逾時 60 秒）。

**D. 同輪上色（連通風暴：圖上連在一起的告警，同一輪只分析一次）**
- **前提是 A 先做**：主機不再是陪查來源，上色才不會把同主機的十幾個站一起吞掉。D 依賴 A，不能比 A 早上線。
- **怎麼做**（`main.process` 的分析迴圈）：
  1. 這一輪要分析的事故照嚴重度、開始時間排序。順序決定誰是主事故，所以一定要固定。
  2. 分析完事故 X，把 X 這次的陪查鄰居（6.2 的 `neighbors`，經 6.4 比對的也在裡面）放進**這一輪**的已上色集合，記下「被 X 上色」。
  3. 輪到事故 Y 時，如果 Y 的**每一個**系統都已上色，就不查日誌、不問 LLM，直接附掛到 X。只要有一個系統沒上色，就照常分析。
  4. 上色集合只活在這一輪的記憶體裡，不設 TTL（R5），這一輪結束就丟。
- **附掛要記在 Y 那張事故上（`attached_to = X`）**，這不是跨輪的上色狀態，是事故本身的事實，跟 `analyzed` 一樣存在 `incidents` 表。
  - **一定要存的原因**：分析迴圈對「還沒分析成功」的進行中事故，下一輪會再分析一次（`can_analyze and not inc.analyzed`）。只放在記憶體的話，Y 下一輪就會被重新分析，上色只是把工作往後推一輪。
  - **什麼時候解除**：Y 的成員或嚴重度變了（`fresh`），或 X 已經結案而 Y 還在告警，就清掉 `attached_to`，照常分析。這兩個都是事件，不是時間門檻。
- **Y 的註記**：第 2 行照 CLAUDE.md 第 2 節固定寫 `[未經分析]`，原因寫「已納入同輪事故 X 的分析」，附 X 的連結。告警不丟、事故不併，Y 還是自己一張。
- **X 的提示詞要改一處**：Y 的系統出現在 X 的陪查鄰居裡，但它其實**有告警**。現在第 3n 節寫死「這些系統沒有告警」，會跟事實矛盾。
  所以同一輪也在告警的鄰居要標 `alerting: true`，提示詞照實寫，模型才不會因為「沒有告警」低估它。
- **Y 只拿到輕量證據**：它在 X 的分析裡只是陪查鄰居，只有錯誤種類與次數，沒有呼叫鏈、時間線、警告、指標。
  如果 Y 其實是真正的源頭（例如上游先壞），X 的分析就只能靠輕量證據推它。
- **R2 的例外（使用者 2026-12-19 決定）**：同一輪裡，跟另一張事故有學到的關係（呼叫關係、`shared_key`）的告警，可以不另外分析、附掛過去。
  - 代價是刻意接受的：同一個 debounce 時間窗內，相鄰的系統剛好**獨立**壞掉，會被附掛、不會獨立分析，要等它的成員變了或主事故結案。
  - 只影響「要不要另外分析」，不合併事故，也不改 `failing_links`。
- **跨輪不上色**：風暴拖得比 debounce 長時，後面進來的告警在下一輪照常分析。這是安全的方向：會多分析，不會少分析（卡死的風險見 C）。
- **實作時的取捨（`feat/same-round-9.11d`）**：
  - 只有 **LLM 分析成功**、而且**陪查鄰居的日誌查詢成功**（`sources.neighbors` 是 ok／empty）的事故才涵蓋別人。主事故失敗時被它涵蓋的照常分析，不然兩張都沒有分析。
    沒設定 LLM 時也就不附掛：那時分析只有原始摘要，省下來的只有日誌查詢。
  - 系統被不同的事故涵蓋時，附掛到第一個系統的那一張。
  - 註記第 2 行寫「已納入同一輪事故 X（系統）的分析」，附 X 的註記標籤 `aiops-incident:X`，不是網址：Grafana 的註記沒有可以直接開的連結。
  - **事故 API 沒改**（schema 還是 v5）：附掛只看得到第 2 行的 summary（`analyzed=false`），沒有獨立的 `attached_to` 欄位。下游要分辨就要換版號，這次沒做。
  - 提示詞第 3n 節只在有 `alerting` 鄰居時多一句；沒有時一字不差，所以評估（一次一張事故）的提示詞不會變。

**實作項目（A、B 可以分開成兩個 PR；D 依賴 A）**

| # | 件 | 檔案 | 做什麼 |
|---|---|---|---|
| 1 | A | `src/graph.py`、`src/db.py`、`src/rca.py`、`src/report.py` | `scope` 刪 `hosted_on` 順位；鄰居與告警系統帶 `host`；證據概況列同主機的告警系統；提示詞拿掉 `hosted_on` 的說明 |
| 2 | A | `tests/test_scope.py` | `hosted_on` 排序的測試改成「同主機不會變成鄰居、只變成標籤」 |
| 3 | B | `src/overrides.py`（新，跟 `ontology` 同層）、`src/config.py` | 讀檔與格式檢查、`overlay` 純函式；`ontology.overrides_file` |
| 4 | B | `src/main.py`、`eval/run.py`、`tools/sandbox` | 每輪重讀覆寫檔、疊合；格式錯寫進這一輪的錯誤 |
| 5 | B | `src/snapshot.py`、`src/db.py` | `ontology_runs` 多記可以刪的 `pin` 與對不到東西的 `block` |
| 6 | B | `tests/` | 疊合的三種情境；`block` 兩個方向；格式錯不套用；`pin` 只拉進範圍、不合併（R2）、等級是推測 |
| 8 | D | `src/main.py`、`src/db.py`、`src/grouping.py` | 同輪上色集合；`incidents.attached_to`（新欄位，舊表自動補欄位）；成員變了或主事故結案就解除 |
| 9 | D | `src/evidence/collect.py`、`src/rca.py`、`src/report.py` | 同輪也在告警的鄰居標 `alerting: true`、提示詞照實寫；附掛的註記第 2 行與連結 |
| 10 | D | `tests/` | 連通的兩張只分析一次；有一個系統沒上色就照常分析；下一輪不會重新分析附掛的；成員變了、主事故結案就解除；`failing_links` 沒有被改到（R2 只例外在分析，不在合併） |
| 11 | 全部 | README、Helm（ConfigMap 掛整個目錄） | 第 5、10、11、14 節（CLAUDE.md 已經先改了規則） |

**驗證**：
- A 跑評估改前改後：評估案例沒有 `hosted_on`，預期不變，有變就是副作用。
- B 不動提示詞與證據內容，跑 pytest，加一題「`pin` 補上冷啟動的下游」的評估案例。
- D 會改提示詞（`alerting: true`），要跑評估改前改後。評估一次只跑一張事故，量不到附掛本身，附掛只能靠 `test_main` 那種整輪的測試。
