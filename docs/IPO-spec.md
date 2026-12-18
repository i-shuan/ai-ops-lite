# Ontology 快照：實作規格（對照 `aiops-lite-IPO.pptx`）

> **讀法**：看 `docs/aiops-lite-IPO.pptx`（一頁：上半 Offline 離線排程、下半 Inline 告警觸發）對流程，讀這份寫程式。
> **狀態**：設計稿（2026-12-18），程式還沒動。這份跟 `CLAUDE.md` 衝突時以 `CLAUDE.md` 為準，並回報衝突，不要自己挑一邊。
> 數字標「起始值」的都是成本上限或預設值，未驗證泛化；要改先問。

---

## 0. 紅線（違反任何一條就不准合併）

| # | 紅線 | 出處 |
|---|---|---|
| R1 | **不存業務鍵的原始值**：`ontology_edges`／`ontology_runs` 只存欄位名稱、值的長相（`AA999A`）、比例與次數；值算完比例就丟 | CLAUDE.md 第 1 節「Ontology 快照的規則」1 |
| R2 | **`shared_key`、`hosted_on`、`access_log` 永遠不進 `grouping.failing_links`**（不拿來合併事故） | CLAUDE.md 第 1 節「系統關係」 |
| R3 | **不靠時間差判方向**：不跨主機比時間先後；方向只認結構化來源（`access_log`：被呼叫端記下的來源主機）；沒有就是「方向不明」 | CLAUDE.md 第 1 節「系統關係」 |
| R4 | **依據等級上限**：只靠 `shared_key`／`hosted_on`／`access_log` 被點名＝推測（`inference`）；缺席最多間接（`indirect`），不准變成直接 | CLAUDE.md 第 1 節「LLM 結論的規則」2、Ontology 規則 6 |
| R5 | **不加判斷門檻**：不准有「幾分鐘內」「比例低於多少就不用」「快照超過幾天算過期」這類數字；只能排序、算術、照實列出 | CLAUDE.md 第 99 節第 3 把尺 |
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

- `src/main.py`：在 `calls_touching` 旁邊多叫 `db.ontology_neighbors`，跟既有關係一起交給 `graph.prune` 的上限裁切。
- `src/evidence/collect.py`：證據包多兩包 `neighbors`、`absence`（第 4 節）；撈不到寫 `evidence["notes"]`。
- `src/evidence/grade.py`：`absence` 包裡的名稱**不算「原樣指名」**，最多 `indirect`（R4）。
- `src/grouping.py`：**`failing_links` 不改**；加測試鎖死 R2。

---

## 4. 證據包新增的兩包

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

---

## 7. 實作順序（每步一個 PR）

1. 核心搬家：`src/ontology.py`、`tools/log_inventory.py` 改 import。
2. `LogStore.sample`、`count_values`（兩種來源＋錄樣本）。
3. 資料表與 `db` 方法。
4. `src/snapshot.py`＋設定鍵＋Helm CronJob。**到這步先對現場日誌出報告人工核對**（`log_inventory` 判角色的比例未驗證泛化），事故流程還不動。
5. `access_log`：README 第 9 節加 `host.name`、`host.ip`、`client.address`，`LogFields.client_address`，`hosted_on` 記主機 IP，
   `graph.access_calls` 在快照排程裡寫 `observed_calls`。—— 已實作（第 5 步，見第 3 節）
6. 事故端：`neighbors`、`absence`、`grade` 上限、`failing_links` 鎖死測試；前後跑 `eval`。
7. 收尾：個案放 `eval/scenarios.py` 的 heldout；README 第 5、6、13、14 節。

---

## 8. 還沒定案：這次不要做

| 項目 | 卡在哪 |
|---|---|
| 變更事件（`event.kind=change`）與「事故前最近一次變更隔幾秒」 | 使用者還沒放行統一欄位加 `event.kind`；沒有資料來源前不寫程式 |
| 分析前讀知識庫 | 要先改 CLAUDE.md「查資料只有一把 Grafana Editor Token」 |
| `access_log` 以外的方向判定 | R3：沒有結構化來源就是方向不明 |
