# Ontology 與查證範圍：現行規格

> **讀法**：流程對照 `docs/aiops-lite-IPO.pptx`（一頁：上半 Offline 每天的快照、下半 Inline 告警觸發的一輪），程式照這份寫。
> 介面（Webhook、證據包、四個出口、資料表）的完整欄位在 `docs/IPO.md`；使用與部署在 `README.md`。
> 這份只寫**現在的樣子**。跟 `CLAUDE.md` 衝突時以 `CLAUDE.md` 為準，並回報衝突，不要自己挑一邊。
> 數字標「起始值」的都是成本上限或預設值，未驗證泛化；要改先問。

---

## 0. 紅線（違反任何一條就不准合併）

| # | 紅線 | 出處 |
|---|---|---|
| R1 | **不存業務鍵的原始值**：`ontology_edges`／`ontology_runs` 只存欄位名稱、值的長相（`AA999A`）、比例與次數；值算完比例就丟 | CLAUDE.md 第 3 節 |
| R2 | **`shared_key`、`hosted_on`、`access_log`、覆寫檔的 `pin` 永遠不進 `grouping.failing_links`**（不拿來合併事故）。`failing_links` 只認這一輪即時看到的失敗呼叫與錯誤指名 | CLAUDE.md 第 3 節 |
| R2 例外 | **同輪防風暴**（使用者決定）：同一輪裡，系統全被另一張事故的陪查範圍涵蓋的事故，可以附掛（`attached_to`）、不另外分析。只決定要不要分析，不合併事故、不改 `failing_links`（第 4.5 節） | CLAUDE.md 第 3 節 |
| R3 | **不靠時間差判方向**：不跨主機比時間先後；方向只認結構化來源（`access_log`：被呼叫端記下的來源位址）；沒有就是「方向不明」 | CLAUDE.md 第 3 節 |
| R4 | **依據等級上限**：只靠關係（`shared_key`、`access_log`、`pin`）被點名＝推測（`inference`）；缺席最多間接（`indirect`） | CLAUDE.md 第 2、3 節 |
| R5 | **不加判斷門檻**：不准有「幾分鐘內」「比例低於多少就不用」「快照超過幾天算過期」這類數字；只能排序、算術、照實列出。**唯一例外**：缺席證據的收錄門檻（第 4.3 節，使用者決定），只決定要不要交給模型 | CLAUDE.md 第 1 節 |
| R6 | **不多開 Token、不寫外部儲存**：快照只寫 aiops-lite 自己的資料庫；日誌只經 `LogStore`（Grafana 資料源代理）唯讀 | CLAUDE.md 第 1 節 |
| R7 | **資料庫不手改**：切錯回頭改收集端（`deploy/fluent-bit/`）或 `src/ontology.py` 的通用規則。人工只准寫在 `ontology-overrides.yaml`（第 4.4 節），讀的時候疊上去，不寫進資料庫 | CLAUDE.md 第 3 節 |
| R8 | **排程不進服務的工作執行緒**：K8s CronJob，同映像檔、同 `config.yaml`；部署只用 PostgreSQL，SQLite 只限本機 | CLAUDE.md 第 1 節 |
| R9 | **知識庫不讀**：`outputs.rag` 維持佔位；分析前不查知識庫 | CLAUDE.md 第 1 節 |

---

## 1. 設定鍵

加設定項的做法：`Settings` 加欄位、`FIELDS` 加一列，同步 `config.example.yaml`、README 第 10 節；常用的才進 Helm `values.yaml`，其餘寫在 `extraConfig`。
下表除了缺席證據的兩個門檻，全部是**成本上限**（只影響涵蓋範圍），不是判斷門檻。

| 鍵 | 型別／範圍 | 起始值 | 意思 |
|---|---|---|---|
| `ontology.window_hours` | int 1～168 | 24 | 一次快照看多長的時間窗 |
| `ontology.sample_size` | int 100～50000 | 2000 | 每個系統抽幾筆原文 |
| `ontology.max_keys` | int 1～200 | 20 | 每個系統最多拿幾個候選鍵去反查 |
| `ontology.max_values_per_key` | int 1～500 | 50 | 每個候選鍵最多拿幾個值去反查 |
| `ontology.overrides_file` | 路徑 | 空的 | 人工覆寫檔（第 4.4 節）；空的＝沒有覆寫。Helm 用 `ontology.overrides` 放內容 |
| `logs.max_neighbors` | int 0～20 | 5 | 一張事故最多陪查幾個鄰居；0＝不查 |
| `logs.max_absence_checks` | int 0～10 | 2 | 最多對幾個鄰居比缺席；0＝不做 |
| `logs.absence_sample_size` | int 10～10000 | 500 | 告警系統每個時間窗抽幾筆來取值 |
| `logs.absence_max_values` | int 1～500 | 50 | 每個時間窗最多拿幾個不重複的值去反查 |
| `logs.absence_tolerance_seconds` | int 0～3600 | 60 | 窗尾扣掉幾秒不取值、鄰居往前多查幾秒 |
| `logs.absence_alpha` | float 0～0.5 | 0.001 | **收錄門檻**（R5 例外）：當下命中這麼少的機率小於它才寫進證據 |
| `logs.absence_min_values` | int 1～500 | 5 | **收錄門檻**：事故前與當下都至少要有幾個不重複的值 |
| `traces.graph_retention_days` | int 0～365 | 30 | `observed_calls` 多久沒再看到就丟掉；0＝不學、不用、也不跨系統合併 |

排程時間只在 Helm：`values.yaml` 的 `ontology.schedule`（cron 字串，起始值 `"0 3 * * *"`），不進 `config.yaml`。
沒有 `ontology.enabled`：CronJob 沒部署就等於沒開；事故端看不到快照就照「沒有快照」處理（第 5 節）。

---

## 2. 資料表（`src/db.py`，啟動自動建表、補欄位）

### `ontology_edges`（一條邊一列，跨排程累積，不刪）

| 欄位 | 型別 | 說明 |
|---|---|---|
| `id` | Integer PK | |
| `kind` | String(16) NOT NULL | `hosted_on`／`shared_key` |
| `a` | String(255) NOT NULL | `hosted_on`：系統；`shared_key`：兩個系統字母序較小的那個 |
| `b` | String(255) NOT NULL | `hosted_on`：主機；`shared_key`：較大的那個（方向不明，所以排序存） |
| `key` | String(255) NOT NULL default `''` | `shared_key`：`"<a 的欄位>↔<b 的欄位>"`；`hosted_on`：空字串 |
| `detail` | JSON（Text） | 見下 |
| `first_seen`、`last_seen` | DateTime(tz) NOT NULL | 第一次、最後一次在排程裡看到 |
| `runs_seen` | Integer NOT NULL | 看到這條邊的排程次數 |
| `runs_both_active` | Integer NOT NULL | 兩端都有日誌、而且真的比到的排程次數（分母） |
| `last_run_id` | Integer | 最後更新它的那次排程 |

唯一鍵：`UNIQUE(kind, a, b, key)`。

`detail`（`shared_key`）：
```json
{"key_fields": {"a": "lot_id", "b": "msg#p1"}, "pattern": "AA999A",
 "ratio": {"a_in_b": 0.97, "b_in_a": 0.41}, "values_checked": 50}
```
`detail`（`hosted_on`）：`{"records": 1834, "ips": ["10.0.0.2"]}`（這次同時出現的筆數、同一筆日誌上的 `host.ip`）。**不准出現任何一個鍵值。**

狀態由欄位推導，不另存（`ontology.status`）：
- **確立**：`runs_seen >= 2` 而且 `first_seen` 與 `last_seen` 不同一天（同一天重跑兩次仍是候選）。
- **候選**：其餘。
- **活躍比例**：`runs_seen / runs_both_active`。只排序，不設門檻（R5）。

### `ontology_runs`（一次排程一列）

| 欄位 | 型別 | 說明 |
|---|---|---|
| `id` | Integer PK | |
| `started_at`、`finished_at` | DateTime(tz) | `finished_at` 空＝跑到一半掛了；事故端只讀有寫完的 |
| `window_start`、`window_end` | DateTime(tz) | |
| `sampled` | JSON | `{"svc-a": 2000, "svc-b": 312}` |
| `silent` | JSON | 這次完全沒日誌的系統（它的邊這次不計分：`runs_seen`、`runs_both_active` 都不動） |
| `failed` | JSON | `{"svc-c": "GrafanaUnreachable"}` |
| `edges_written` | Integer | |
| `access_log` | JSON | 每個被呼叫端的來源位址：對到唯一系統 `matched`／自己 `self`／好幾個系統 `ambiguous`／對不到 `no_owner` 各幾筆 |
| `overrides` | JSON／NULL | 人工覆寫檔的回頭清單 `{pins_learned, blocks_unmatched}`，格式錯是 `{error}`；NULL＝沒設覆寫檔（第 4.4 節） |

### 相關的其他表

- `observed_calls`：看到的呼叫關係，`source` 是 `service_graph`／`trace`／`log`／`access_log`；`traces.graph_retention_days` 沒再看到就清掉。
- `incidents.attached_to`：附掛到哪張事故（第 4.5 節）；NULL＝沒有附掛。

---

## 3. 離線：每天的 Ontology 快照（`python -m src.snapshot`，Helm 的 CronJob）

```python
def run(settings: Settings, *, now: datetime, logs: LogStore, db: Database, grafana: Grafana | None = None) -> dict   # 回傳這次的 ontology_runs 內容
```

流程：`db.start_run` → service graph（有給 `grafana` 時，第 3.4 節）→ `logs.services` → `logs.sample` → `ontology.hosted_on` →
`graph.access_calls` 寫 `observed_calls`（第 3.3 節）→ `ontology.candidates` →
每個候選：別的系統有同名欄位的用 `count_values(field=…)`，其餘系統比對訊息文字 → `ontology.shared_key_edge`／`is_seen` →
`ontology.score_run` → `db.upsert_ontology_edges` → 覆寫檔回頭清單（第 4.4 節）→ `db.finish_run`。
「分母」只在兩端都有日誌、而且這次真的比到時才加：沒排進候選、查詢失敗、靜默都不動（凍結）。

### 3.1 `src/logs.py`（`LogStore` 兩種實作；樣本從真元件錄，`tests/test_backends.py` 兩邊對照）

```python
def services(self, start, end, limit) -> list[str]
    # 時間窗內有日誌的系統，筆數多的在前。ES 用 terms 聚合：系統欄位要是 keyword（text 會回錯，不在程式裡補）
def sample(self, services, start, end, size) -> dict[str, list[dict]]
    # 每個系統各取最新 size 筆、不限等級、帶全部欄位；沒日誌的系統是空清單
def count_values(self, values, services, start, end, field="") -> dict[str, dict[str, int]]
    # {值: {系統: 筆數}}，沒出現補 0。field 空＝比對訊息文字；有給＝那個欄位的值完全一樣
```

### 3.2 `src/ontology.py`（純函式、只用標準函式庫）

```python
def sources_from_rows(rows_by_service, skip=()) -> list[Source]     # sample 的結果 → 每個系統一個 Source（主機欄位不當鍵）
def hosted_on(rows_by_service) -> dict[(系統, 主機), {"records", "ips"}]   # 主機欄位照 HOST_ORDER 取第一個，順便記這台主機的 IP
def ip_owners(hosted_edges) -> dict[位址, set[系統]]                   # 主機名稱與它的 IP 都算這台主機的位址
def address(value) -> str                                              # IP 去連接埠／中括號／::ffff:；主機名稱轉小寫；不查 DNS
def candidates(sources, structured, *, max_keys, max_values) -> list[dict]
    # 角色在 KEY_ROLES 的欄位，出現越多筆越前面；值只在記憶體
def shared_key_edge(service, field, other, other_field, *, found, checked, pattern) -> dict   # 兩端照字母序、比例記方向、沒有原始值
def is_seen(found) -> bool                                             # 共用的值 ≥ MIN_SHARED_VALUES（3）
def score_run(existing, observed, evaluated, now) -> list[dict]        # 只動「兩端都有日誌而且真的比到」的邊
def status(edge) -> str                                                # "確立"／"候選"（推導，不存）
```

### 3.3 `access_log`（存取日誌的來源位址 → 呼叫關係）

欄位：請求來源位址叫 **`client.address`**（IIS 的 `c-ip` 由收集端改名），主機自己的 IP 叫 **`host.ip`**（IIS 的 `s-ip`），跟 `service.name`、`host.name` 同一套 OpenTelemetry 命名。

```python
# src/graph.py
def access_calls(rows_by_service, owners, field) -> (pairs, coverage)   # 位址只對到一個系統、而且不是自己，才算呼叫
```

- **IP 對不上主機名稱**：`hosted_on` 的 `detail.ips` 記下同一筆日誌的 `host.ip`，`ip_owners` 讓主機名稱和 IP 都指回同一批系統。呼叫端沒寫 `host.ip` 就對不到（資料缺口，不查 DNS 補）。
- **一個 IP 住好幾個系統**：分不出是誰呼叫的，**不記**，筆數寫進 `ontology_runs.access_log` 的 `ambiguous`。不是門檻，是「對不準就不猜」（R3）。
- **負載平衡器／代理**：`client.address` 是直接連進來的那一端。代理自己有送日誌就記成「代理 → 被呼叫端」（這是真的），否則 `no_owner`；不讀 `X-Forwarded-For`。
- **主機搬家**：用最新看到的主機（這次有日誌的系統只看這次的主機），舊 IP 不會留在對照裡造成誤判。
- **不進合併**（R2）：寫進 `observed_calls` 只給事故當線索。

### 3.4 service graph

有給 `grafana` 時另外讀一次 service graph（`main.service_graph_of`，跟一輪用的同一個讀法；Tempo 的區間、VictoriaTraces 的 lookback 最長一天），
寫 `observed_calls`（`source=service_graph`，只記誰呼叫誰）。一輪只在有新告警時讀，這裡讓沒出過事的系統也記得到。
讀不到只記 log，不寫進 `ontology_runs.failed`、不影響日誌的部分。

### 3.5 `src/db.py`

```python
def start_run(self, window_start, window_end, now) -> int
def finish_run(self, run_id, *, sampled, silent, failed, edges_written, now, overrides=None) -> None
def latest_run(self) -> dict | None                                  # 最後一次 finished_at 不為空的排程
def upsert_ontology_edges(self, rows, run_id) -> int                 # 照寫不計分；時間可以是 ISO 字串
def all_ontology_edges(self) -> list[dict]                           # 計分要用全部的邊
def ontology_neighbors(self, services, limit) -> list[dict]          # 碰到這些系統的 shared_key，照活躍比例、last_seen 排序；不回 hosted_on、不設門檻
def hosted_on_edges(self, services) -> list[dict]                    # 這些系統自己的主機（給主機標籤用）
def call_pairs(self) -> list[tuple[str, str]]                        # 學到的呼叫關係（給覆寫檔回頭清單用）
```

---

## 4. 線上：告警觸發的一輪

```
收斂 → 讀覆寫檔 → 照嚴重度排序 → 每張事故：【同輪防風暴？】→ 查證範圍 → 收證據（主體全套、鄰居輕量、缺席） → LLM → 把關 → 寫回
```

### 4.1 給 LLM 的關係（提示詞第 2 節）

`main.relations_for`：`observed_calls` 從告警系統撈兩跳（`db.calls_touching`，先取 500 條候選），疊上覆寫檔（第 4.4 節），`graph.prune` 裁成最多 20 條；
一跳的在前，同一跳照延遲變成基線的幾倍由大到小。關係只是線索：只因為在關係邊上被點名的系統，等級是推測。

### 4.2 查證範圍：陪查鄰居與主機標籤

`graph.scope(members, relations, ontology_edges, limit) -> (neighbors, cut)`，純函式。

| 層 | 是誰 | 查什麼 | 進提示詞的樣子 |
|---|---|---|---|
| 告警主體 | `incident.services` | 全套：錯誤日誌、樣板與前後次數、警告、識別碼、時間線、呼叫鏈、請求的日誌、指標 | 照第 1、3～7 節 |
| 陪查鄰居 | 關係上**沒有告警**的系統 | **輕量**：錯誤種類、每種一筆原文、事故期間與事故前各幾筆。不查指標、Trace、時間線、請求的日誌、警告 | 第 3n 節，標明「沒有告警，因為跟告警系統有關係才查」，每個鄰居帶 `via` |

鄰居從哪來、怎麼排：
1. 呼叫關係一跳（邊的一端是告警系統）→ 兩跳 → Ontology 的 `shared_key`。同一種照傳進來的順序。
2. **Ontology 的邊只用確立的**（`ontology.status`）；候選的可能還是雜訊（例如同主機的 User-Agent 被當成業務鍵），不拿來擴大查詢。覆寫檔 `pin` 的邊視同確立。
3. **同主機不是鄰居**：一台 IIS 掛十幾個站時多半無關。`hosted_on` 只當系統的主機標籤，不當陪查來源。
4. 數量上限 `logs.max_neighbors`（成本上限）。超過的照上面的順序截掉，截掉幾個寫進 `notes`。
5. 跳數照「邊有沒有碰到告警系統」算，不讀列上的 `hops`。

每個鄰居的 `via`：`{"source", "hops"}`（呼叫關係）或 `{"source": "shared_key", "key", "member", "fields": {"member", "neighbor"}, "ratio"}`；人工釘的另外帶 `pinned`（`reason`、`added_at`）。
`fields` 讓缺席證據知道兩邊各查哪個欄位；`ratio` 是快照量到的平常比例，只拿來排序。

查詢：告警主體的查詢全部做完才查鄰居；三次日誌查詢（`search_errors` 最新的錯誤、`error_profile` 各鄰居最早的幾筆、`count_phrases` 計數），不管幾個鄰居。
只用 `error_profile` 不夠：鄰居平常就在報的錯誤會把事故當下的新錯誤擠出樣本，所以跟告警系統一樣再撈一次最新的。
某個來源 `GrafanaUnreachable` 就停（第 5 節），鄰居逾時不影響主體的證據。

防雜訊與等級：
- 鄰居的錯誤**一定帶事故前後的次數**；數不出次數的不給。平常就在報的錯誤是 `new=false`，模型看得出來。
- 鄰居自己的新錯誤（`new=true`）＝`direct`、平常就有的＝`indirect`（`grade.neighbor_patterns`）；只因為關係被拉進來、自己沒錯誤的＝`inference`。

**主機標籤**（證據 `hosts`、提示詞第 3h 節）：
- `graph.host_labels(db.hosted_on_edges(systems), systems)`：告警系統與鄰居各跑在哪幾台主機。只取每個系統**最近一次快照看到的**主機（`hosted_on` 邊從不刪，搬過家的舊主機全列會誤導）。不要求確立：主機是同一筆日誌上寫的，不是推論。
- 兩個以上告警系統在同一台時，證據概況寫「A、B 都在 VWEB2001」（`report.shared_hosts`）。整台主機掛掉時，那幾個系統的日誌筆數會是 0，現有的「一筆日誌都沒有」已經講得出來。程式只照實列出，不判斷。
- 提示詞寫明「同一台主機不代表有關係」。
- **代價**：同主機、沒告警、自己有新錯誤的系統（例如共用 IIS 應用程式集區）不會被陪查。

### 4.3 缺席證據（證據 `absence`、提示詞第 3a 節，`src/evidence/absence.py`）

只對**經確立的 `shared_key`（或 `pin`）進來的鄰居**做，照離線比例排序，最多 `logs.max_absence_checks` 個；鄰居那一包之後才做（最後一個）。
只做告警系統那一側是**結構化欄位**的鍵（`fields.member` 不是訊息文字）；從訊息文字抽值要 regex，屬於收集端的事（第 6 節）。

**基準是事故前同長度的時間窗、同一套查詢現量的命中率**，不是快照存的 24 小時比例：時間窗、挑值的方法都不同，拿來比會把「尺度不同」誤當成「批號消失」。
處理延遲、窗尾截斷、兩邊寫法對不上這類系統性的偏差，兩個窗一樣，會相抵。

| 步驟 | 做法 |
|---|---|
| 取值 | 告警系統 `sample`（最新 `absence_sample_size` 筆）取不重複值，最多 `absence_max_values` 個；值只取 `[窗起點, 窗終點 − tol]`（窗尾才出現的批號，鄰居可能還沒處理到） |
| 反查 | 鄰居 `count_values(值, [鄰居], [窗起點 − tol, 窗終點], 欄位)`；事故窗、事故前窗各一次 |
| 分缺席與缺口 | 鄰居 `count_logs`：這段時間一筆日誌都沒有＝缺口 |
| 門檻（R5 唯一例外） | 事故前的命中率加一加二平滑（`(命中+1)/(比對+2)`），照它算「當下命中這麼少（或更少）」的二項左尾機率 < `absence_alpha`，而且兩個窗都至少 `absence_min_values` 個值 |

查詢量：告警系統抽樣 2 次（所有鄰居共用），每個鄰居反查 2 次、數日誌 1 次；起始值最多 8 次。Elasticsearch 的 `count_values` 是一個值一個子查詢，一次 `_msearch` 送出。

結果三種：

| 結果 | 條件 | 怎麼用 |
|---|---|---|
| `absent` | 鄰居這段時間有別的日誌，而且過了門檻 | 寫進 `absence`，最多間接（R4） |
| `gap` | 鄰居這段時間一筆日誌都沒有 | 只寫 `notes`（資料缺口），不算證據 |
| 沒過門檻 | — | 什麼都不寫（不把雜訊交給模型） |

進提示詞的只有數字，不放值、不放原文：

`【3a. 缺席證據】shared_key（lot_id↔lot_id）：line-ctl 這段時間出現 12 個批號，pack-svc 事故前命中 92%（24/26），事故期間命中 0%（0/12）；pack-svc 這段時間有其他日誌 340 筆。`

段落說明寫明：**缺席只說明批號沒出現在下游，不說明是誰的問題**。上游沒把批號送出去，下游一樣會沒有。`absence` 裡的名稱不算「原樣指名」（不進 `mentions`），`Grounding` 也不因為它多認系統。

限制：
- 兩邊 `lot_id` 寫法不一樣（例如上游帶 `.4` 後綴）時，事故前的命中率本來就低，門檻永遠過不了：不會誤報，但等於沒做。
- 問題在事故前的窗就已經開始（下游早就死了、告警很晚才響），基準跟著變低，結果是漏報。
- α 與最少值數只在人造案例上跑過，未驗證泛化。

### 4.4 人工覆寫檔 `ontology-overrides.yaml`（`src/overrides.py`）

補冷啟動、月跑批次還沒學到的關係（`pin`），或緊急擋掉學錯的假邊（`block`）。放 Git、掛載進容器。

```yaml
block:
  - {type: shared_key, services: [svc-a, svc-b], reason: 兩邊都印出預設值 NONE 造成假邊}
pin:
  - {type: calls, caller: line-ctl, callee: new-pack-svc, reason: 還沒接 Trace, added_at: 2026-12-19}
  - type: shared_key
    services: [line-ctl, new-pack-svc]
    fields: {line-ctl: lot_id, new-pack-svc: batch_no}
    reason: 新系統上線冷啟動
    added_at: 2026-12-19
```

- **讀的時候疊上去**：自動學到的 − `block` ＋ `pin`。資料庫照舊只存自動學的、照舊禁止手改；覆寫檔只存人工的，兩邊互不覆蓋。
- **每一輪開始時重讀**：不用重啟，也沒有跨輪狀態。讀不到或格式錯，這一輪不套用、寫進這一輪的錯誤（狀態 degraded），**不沿用上一版**（沿用等於留跨輪狀態）。
- **格式嚴格**（`overrides.parse`）：頂層只有 `block`、`pin`；`type` 只有 `shared_key`、`calls`；`hosted_on` 不開放（主機是標籤，`host.name` 寫錯要在收集端修）。
  `block` 要 `type`、`services`、`reason`；`pin shared_key` 要 `services`、`fields`、`reason`、`added_at`；`pin calls` 要 `caller`、`callee`、`reason`、`added_at`。
  `services` 是兩個不同的名稱、`fields` 的鍵要等於那兩個系統、`caller` 不等於 `callee`、`reason` 不是空的、`added_at` 是日期。錯一處整份不收，一次列出全部的錯。
- **比對的鍵**：
  - `shared_key`：無方向，兩個系統名稱比對；同一對的多條邊（鍵欄位不同），`block` 會一起擋。
  - `calls`：`pin` 有方向（給 LLM 的上下游就靠這個）；`block` 兩個方向都擋、所有來源都擋。
  - 同一對又 `pin` 又 `block`：**`block` 優先**（止血是緊急的那一方）。
- **疊在哪**：只疊在 `main.relations_for`（呼叫關係）與 `db.ontology_neighbors`（`shared_key`）讀出來的東西上。`observe`／`failing_links` 不讀，也不寫進 `observed_calls`。
  - 只靠 `pin` 補上的呼叫關係 `source` 是 `manual`；已經學到的那幾列留著、加 `pinned`（`reason`、`added_at`）。
  - `pin` 的 `shared_key` 視同確立、帶 `fields`，缺席證據照樣能比（基準是現量的，不需要快照的比例）。
- **影響範圍**：只影響查證範圍（提示詞第 2 節的關係、陪查鄰居、缺席比對）。**永遠不拿來合併事故**（R2）。只靠 `pin` 拉進來的系統等級是推測。
- **提示詞**：只有出現人工釘的關係時，第 2 節與第 3n 節各多一句「這是人寫的、不代表這次有呼叫或失敗」；沒有時一字不差。
- **回頭清單**（`overrides.review`，每天的快照寫進 `ontology_runs.overrides`）：系統名稱不比對資料庫（冷啟動的名稱本來就還沒出現），改成照實列出：
  - 已經自動學到、可以刪的 `pin`：呼叫關係已經看到，或 `shared_key` 已經確立；
  - 對不到任何東西的 `block`：只要對得到任何一條（候選也算）就不是過期的。

  不設過期（R5），要人回頭清。
- **部署**：Helm `ontology.overrides` 放內容，產生自己的 ConfigMap，服務與快照都**整個目錄**掛在 `/etc/aiops-overrides`（`subPath` 掛的檔案永遠不會更新），不算進重啟的 checksum。kubelet 同步大約一分鐘，所以緊急 `block` 不是秒級。
- **日誌沙盒沒接**：沙盒的事故重播不讀覆寫檔。

### 4.5 同輪防風暴（附掛）

圖上連在一起的告警，同一輪只分析一次（`main.process` 的分析迴圈）：
1. 這一輪要分析的事故照嚴重度、開始時間、uid 排序。順序決定誰是主事故，所以一定要固定。
2. 事故 X 分析完，如果 **LLM 分析成功**、而且**陪查鄰居的日誌查詢成功**（`sources.neighbors` 是 ok／empty），X 這次的陪查鄰居記成「被 X 涵蓋」。
   這個集合只活在這一輪的記憶體裡，不設 TTL，這一輪結束就丟。主事故失敗時，被它涵蓋的照常分析；沒設 LLM 時也就不附掛。
3. 輪到事故 Y 時，Y 的**每一個**系統都已被涵蓋，就不查日誌、不問 LLM，附掛到第一個系統的那一張（`attached_to = X`）；有一個沒被涵蓋就照常分析。
4. 同一輪也在告警的鄰居，在 X 的證據裡標 `alerting: true`；提示詞第 3n 節只在有這種鄰居時多一句，模型才不會因為「沒有告警」低估它。

- **`attached_to` 存在 `incidents` 表**：它是事故本身的事實（跟 `analyzed` 一樣），不是跨輪的上色狀態。不存的話，Y 下一輪會因為「還沒分析成功」被重新分析。
- **解除**：Y 的成員或嚴重度變了（`fresh`），或 X 已經結案、找不到，就清掉 `attached_to`、照常分析。兩個都是事件，不是時間門檻。
- **Y 的註記**：第 2 行 `[未經分析] 已納入同一輪事故 X（系統）的分析`，附 X 的註記標籤 `aiops-incident:X`（Grafana 的註記沒有可以直接開的連結）。告警不丟、事故不併，Y 還是自己一張。
- **事故 API 沒有獨立的 `attached_to` 欄位**（schema 還是 v5）：附掛只看得到 summary 與 `analyzed=false`。下游要分辨就要換版號。
- **代價（使用者接受）**：同一個 debounce 時間窗內，相鄰的系統剛好**獨立**壞掉，會被附掛、不會獨立分析，要等它的成員變了或主事故結案。
  Y 在 X 的分析裡只是陪查鄰居，只有錯誤種類與次數；Y 其實是源頭時，X 只能靠輕量證據推它。
- **跨輪不上色**：風暴拖得比 debounce 長時，後面進來的告警在下一輪照常分析。安全的方向：會多分析，不會少分析。
- **孤島風暴不在程式內設上限**：圖上互不相連的大量告警（網路、DNS 掛掉），附掛消不掉。一輪的結果要整輪跑完才寫進資料庫（`main._write_out`），收件匣的告警也是那時才刪；
  一輪超過 `healthcheck.stuck_seconds` 被存活探針重啟（約 45 秒後），這一輪全部白做，重啟後又是同樣長的一輪，**會一直重啟、寫不出註記**。
  唯一的對策是 `stuck_seconds` 大於一輪最長的耗時（大約事故數 ×（日誌查詢逾時＋LLM 逾時））。

---

## 5. 例外處理

| 情況 | 怎麼做 | 不准做 |
|---|---|---|
| 沒有任何快照（`latest_run()` 是 None） | 沒有 `shared_key` 鄰居、沒有缺席證據、沒有主機標籤；其餘照常 | 不准退回「全文掃所有系統找鍵」 |
| 快照很舊 | 照用 | 不准設「超過幾天算過期」（R5） |
| `GrafanaUnreachable`（事故端） | 這一步對同一個來源**停止後續查詢**，`notes` 寫明；該輪照常跑完 | 不准每條都再等一次逾時；不准讓整輪失敗 |
| `GrafanaUnreachable`（排程端） | 停止對這個來源的查詢；已完成的系統照寫；沒做到的記進 `ontology_runs.failed`；`finish_run` 照寫 | 不准把沒查到的邊扣分 |
| 某個系統查詢失敗 | 記 `failed`，它的邊這次不計分 | |
| 某個系統這次沒日誌 | 記 `silent`，它的邊凍結 | 不准扣分、不准刪 |
| 排程跑到一半被砍 | `finished_at` 留空；事故端只讀 `finished_at` 不為空的那次 | |
| 覆寫檔讀不到或格式錯 | 這一輪不套用、寫進錯誤（degraded）；快照的 `ontology_runs.overrides` 寫 `{error}` | 不准沿用上一版 |
| 主事故分析失敗 | 被它涵蓋的事故照常分析 | 不准兩張都沒有分析 |

---

## 6. 收集端的資料契約

平台只提供「資料契約（README 第 9 節）＋通用參考範例（`deploy/fluent-bit/`）」，各系統團隊照範例改自己的收集設定；平台不寫哪個系統的正規表示式或對照表。資料缺口在收集端修，程式不補。

範例：
- `deploy/fluent-bit/iis-w3c.yaml`：照 `cs-uri-stem` 路徑前綴拆 `service.name`（Lua 對照表，對不到記成 `iis-unmapped`）、`c-ip`→`client.address`、`s-ip`→`host.ip`、補 `host.name`；W3C 的時間是 UTC，不設時區偏移；照狀態碼給等級是註解掉的選配段，預設 `INFO`。
  **存取日誌只留契約欄位、`message` 縮成「方法 路徑 狀態碼 耗時」**：留著 User-Agent 與帳號的話，同一台 IIS 的每個系統值都一樣，會被學成假的 `shared_key`。業務鍵從應用程式日誌抽。
- `deploy/fluent-bit/app-text.yaml`：多行合併（以時間開頭的行是新紀錄）、等級統一大寫（`Result[ERROR]`、`[Warning]` 都拆得出來）、照檔案路徑補 `service.name`（一個系統一個 input）、補 `host.name`／`host.ip`、時區偏移、Lua 抽 `lot_id`。
  tail 開了 multiline 之後 `key` 設定沒有作用，整筆在 `log` 欄位，要先拆再改名成 `message`。
- 兩份都用 Fluent Bit 5.2.0（Linux 容器）＋ VictoriaLogs v1.17.0 以假資料實測過；Windows 版 Fluent Bit（路徑寫法、`${COMPUTERNAME}`）沒測過。

| 統一欄位 | 現場常見的不一致 | 收集端怎麼洗 | 要注意 |
|---|---|---|---|
| `service.name` | 一份 IIS 存取日誌（同一個站台）混了十幾個系統；應用程式文字檔各系統各一份 | IIS：照路徑前綴拆。文字檔：照檔案路徑補固定的名稱 | 要跟告警的 `service` 標籤**完全一樣**，也最好跟別的系統錯誤訊息裡的寫法一樣：`graph.mentions` 比完整名稱（不分大小寫），寫成 `MMS` 對不到 `mms-web` |
| `lot_id` | 只在訊息文字裡，兩邊寫法不同（`LOT=` 鍵值、嵌在字串裡帶小數點後綴） | 各自用正規表示式抽成 `lot_id` 欄位 | **兩邊抽出來的值要一模一樣**，快照與缺席證據才比得到；後綴算不算批號由兩邊團隊講好 |
| `log.level`＋多行 | 等級寫成 `Result[ERROR]`、例外在下一行；IIS W3C 沒有等級欄位 | 先多行合併，再把等級統一成大寫 `ERROR`／`WARN`／`INFO` | IIS 不給等級的話，存取日誌只拿來學關係，不當錯誤證據 |
| `@timestamp` | IIS W3C 是 UTC；應用程式文字檔是本地時間、沒寫時區 | 解析時補上時區偏移，寫成 RFC3339 | **每一筆都帶時區**（`Z` 或 `+08:00` 都可以）。沒帶時區的本地時間被當成 UTC，時間線整整錯 8 小時 |
| `host.name`／`host.ip`／`client.address` | 文字檔沒有主機欄位；IIS 的來源位址叫 `c-ip` | 每台主機的收集端補 `host.name`、`host.ip`；`c-ip`→`client.address`、`s-ip`→`host.ip` | 多站主機發出去的呼叫在 `access_log` 是 `ambiguous`，這時鄰居只能靠 `shared_key`、錯誤指名與 service graph |

驗收工具：`tools/log_inventory.py` 或日誌沙盒頁籤一（`docs/log-sandbox-design.md`）。沙盒不讀 `.evtx`：Windows 事件記錄要先匯出成文字或 CSV。

---

## 7. 沒做的（凍結或不做）

| 項目 | 狀態 | 代價 |
|---|---|---|
| 變更證據（換版、重啟、回收；`event.kind`） | **凍結**：現場沒有 Windows 事件記錄的樣本，拿到樣本再談格式 | 根因是「什麼變了」的事故，根因不在證據裡；查證範圍與缺席最多把出問題的下游指出來，為什麼出問題還要人翻 |
| Windows 事件記錄（ASP.NET 未處理例外、集區回收） | 不收：沒有樣本 | 下游「零錯誤」可能是沒收事件記錄，缺席證據可能是在補收集端的洞 |
| 每輪分析上限 | **不做**（使用者決定）：孤島風暴由基礎設施扛（第 4.5 節） | 見第 4.5 節的重啟循環 |
| 陪查鄰居撈警告 | 不撈 | 鄰居只有錯誤種類 |
| `access_log` 以外的方向判定 | 不做（R3） | 沒有結構化來源就是方向不明 |
| 分析前讀知識庫 | 不做（R9） | 要先改 CLAUDE.md「查資料只有一把 Grafana Editor Token」 |
| 附掛在事故 API 上的獨立欄位 | 沒做（schema v5 不變） | 下游只能從 summary 分辨 |

---

## 8. 測試與評估對照

| 測試檔 | 鎖的事 |
|---|---|
| `tests/test_ontology.py` | 只看過一次＝候選；同一天兩次仍是候選；不同天兩次＝確立；靜默時 `runs_seen`、`runs_both_active` 都不動；兩端都活著但沒看到 → 只有分母加一；`detail` 裡沒有任何原始值 |
| `tests/test_ontology_db.py` | `ontology_edges` 唯一鍵、`upsert` 累加；`ontology_neighbors` 不回 `hosted_on`；SQLite 與 PostgreSQL |
| `tests/test_backends.py` | `sample`、`count_values`：VictoriaLogs 與 Elasticsearch 同一批資料結果一樣（樣本從真元件錄） |
| `tests/test_snapshot.py` | `GrafanaUnreachable` 中途發生：已完成的照寫、`failed` 有記、`finish_run` 有寫 |
| `tests/test_scope.py` | 鄰居的排序、上限、`via`；只用確立的 Ontology 邊；同主機不是鄰居、只是標籤；鄰居只發輕量查詢；只靠關係進來的鄰居是推測；只有 `shared_key`／`hosted_on`／`access_log` 的兩個告警系統**不合併**（R2） |
| `tests/test_absence.py` | 門檻兩側、窗尾扣除、缺口與缺席分得開；`absence` 的名稱不會是 `direct`（R4）；沒有確立的 `shared_key` 就不做；查詢次數不超過上限 |
| `tests/test_overrides.py` | 格式嚴格（一次列出全部的錯）；`block` 兩個方向、`block` 優先；`pin` 沒學到才補 `manual`；`pin` 的 `shared_key` 視同確立、帶 `fields`；每輪重讀；格式錯不套用、degraded；`pin` 不合併（R2）；快照的回頭清單；提示詞只在有 `pin` 時多一句 |
| `tests/test_same_round.py` | 連通的兩張只分析一次、附掛不合併；有一個系統沒被涵蓋就照常分析；下一輪不重新分析附掛的；成員變了、主事故結案就解除；主事故分析失敗就不附掛 |

真元件驗證：`python -m src.snapshot` 對真的 Grafana 跑一次，回報每個系統抽幾筆、幾條邊、哪些系統失敗。

評估案例（`eval/scenarios.py`，名稱與批號都是合成的，只能驗證「程式照設計動作」）：

| 案例 | 鎖的事 |
|---|---|
| s13 | 原因只在沒告警的下游自己的日誌裡（查證範圍）；平常就報錯的另一個鄰居不能帶偏 |
| s14 | 下游零錯誤、批號在下游集體消失，只有確立的 `shared_key`（缺席證據） |
| s15 | 反例：結構跟 s14 一樣、批號照常出現，原因在上游；缺席證據不能出現 |
| s16 | 剛上線的下游只有覆寫檔 `pin` 連得到，原因只在它的日誌裡 |

真的有沒有用，要等現場兩邊的 `lot_id` 洗成同一種寫法後，用去識別化的真實日誌在日誌沙盒看一次。
