# Ontology 快照：實作規格（對照 `ipo-1`、`ipo-2` 兩份 IPO）

> **讀法**：看 `docs/ipo-1-ontology-snapshot.pptx`（離線排程）、`docs/ipo-2-incident-analysis.pptx`（告警觸發）對流程，讀這份寫程式。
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

`observed_calls`：不改表，`source` 多一個值 `access_log`。

---

## 3. 函式簽名

### `src/logs.py`（`LogStore` 兩種實作都要；`tests/test_backends.py` 補「同一批資料、兩種來源、結果一樣」）

```python
def sample(self, services: list[str], start: datetime, end: datetime, size: int) -> list[dict[str, Any]]: ...
    # 每個服務各取最多 size 筆，不限等級；回傳的列跟 search_errors 同一種形狀（多帶原始欄位）
def count_values(self, values: list[str], start: datetime, end: datetime) -> dict[str, dict[str, int]]: ...
    # 全文找每個值，依 service.name 分組計數：{值: {服務: 筆數}}。給藏在訊息文字裡的鍵用；
    # 結構化欄位的鍵照舊用 search_timeline(field, values, ...)
```

### `src/ontology.py`（純函式、只用標準函式庫；核心從 `tools/log_inventory.py` 搬來，`tools/` 改成 import 它）

```python
def candidates(rows: list[dict], *, max_keys: int) -> list[Candidate]          # 欄位、長相、角色、這個服務的值（只在記憶體）
def containment(a_values: set[str], b_values: set[str]) -> float              # |A∩B| / |A|
def hosted_on(rows: list[dict], fields: LogFields) -> dict[tuple[str, str], int]   # (服務, 主機) → 筆數
def score(edge: dict | None, *, seen: bool, both_active: bool, now: datetime) -> dict   # 回傳要寫回的欄位
def status(edge: dict) -> str                                                 # "確立"／"候選"
```

### `src/snapshot.py`（排程入口：`python -m src.snapshot`，跟 `main` 同一層）

```python
def run(settings: Settings, *, now: datetime, logs: LogStore, db: Database) -> dict   # 回傳這次的 ontology_runs 列
```

流程：`db.start_run` → 每個服務 `logs.sample` → `ontology.candidates` → 結構化鍵用 `search_timeline`、文字鍵用 `count_values` → `ontology.containment` → `ontology.score` → `db.upsert_ontology_edges` → `db.finish_run`。

### `src/db.py`

```python
def start_run(self, window_start, window_end, now) -> int
def finish_run(self, run_id, *, sampled, silent, failed, edges_written, now) -> None
def upsert_ontology_edges(self, rows: list[dict], run_id: int) -> int
def ontology_neighbors(self, services: list[str], limit: int) -> list[dict]   # 照活躍比例、last_seen 排序；不設門檻
def latest_run(self) -> dict | None                                            # 最後一次 finished_at 不為空的排程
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
5. `access_log`：README 第 9 節加「請求來源 IP」欄位、`LogFields` 跟著加、`graph.py` 寫 `observed_calls`。
6. 事故端：`neighbors`、`absence`、`grade` 上限、`failing_links` 鎖死測試；前後跑 `eval`。
7. 收尾：個案放 `eval/scenarios.py` 的 heldout；README 第 5、6、13、14 節。

---

## 8. 還沒定案：這次不要做

| 項目 | 卡在哪 |
|---|---|
| 變更事件（`event.kind=change`）與「事故前最近一次變更隔幾秒」 | 使用者還沒放行統一欄位加 `event.kind`；沒有資料來源前不寫程式 |
| 分析前讀知識庫 | 要先改 CLAUDE.md「查資料只有一把 Grafana Editor Token」 |
| `access_log` 以外的方向判定 | R3：沒有結構化來源就是方向不明 |
| 請求來源 IP 的欄位名稱 | 未定；第 5 步開工前要定 |
