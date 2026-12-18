# CLAUDE.md - aiops-lite 開發規範

## 0. 這個 repo 是什麼

事件驅動的極簡 AIOps：公司 Grafana 的告警經 Webhook 推進來 → 等一段 debounce → 跨系統收斂成事故 → 收集證據交給 LLM → 寫回 Grafana 註記，
並把事故送給下游的 API（告警中心／派工）、對貼了修復流程標籤的告警送修復請求（Conductor）。後兩個出口沒有下游時是佔位。

原本的 aiops-platform（管線加可插拔算子、自帶偵測器、自己的 Grafana 與 Alertmanager chart）已經移除，要找請看 Git 歷史。
這裡沒有管線引擎、沒有算子註冊、沒有偵測演算法；不要照舊平台的寫法加回來，除非使用者明確要求。

唯一的背景工作是「Ontology 快照」：一個獨立排程定期從日誌抽出「看到過的結構」（服務住哪台主機、哪些服務共用同一種業務鍵、平常共用的比例），
存進 aiops-lite 自己的資料庫，給事故當下決定要陪查哪些鄰居、算「平常」的基準；順便讀一次 service graph 記進 `observed_calls`，讓一直沒出事的系統也在關係圖上（只記誰呼叫誰，跟一輪裡記的同一種邊、不拿來合併；使用者決定，2026-12-18）。它只記事實與比例，不判斷異常、不觸發任何事（使用者決定，2026-12-18；規則見第 1 節「Ontology 快照的規則」）。

---

## 1. 不可違背的界線

| 界線 | 內容 |
| :--- | :--- |
| **查資料只有一把 Grafana Editor Token** | 日誌、Trace、指標、註記全部經 Grafana（資料源代理、Annotations API）。日誌可以是 VictoriaLogs 或 Elasticsearch，Trace 可以是 VictoriaTraces 或 Tempo，指標一律是 VictoriaMetrics，不另外對 Prometheus 驗證（使用者決定，2026-11-27）（`logs.type`、`traces.type`；使用者決定日誌與 Trace 兩種都支援，2026-11-26）。嚴禁直連它們，也嚴禁直連產線資料庫 |
| **什麼算異常由各系統自己的 Grafana 規則決定** | 平台不判斷數值、不放偵測器。告警沒推進來，平台就什麼都不做。唯一照名稱略過的例外：規則名稱帶 `[Test]`／`[測試]` 的告警不收（`grafana.TEST_MARKS`；使用者決定，2026-12-02，略過的要列在回給 Grafana 的 problems 裡，不准無聲丟掉，也不准再加別的字樣）。指標走勢那包證據只做算術（基準、最大、倍數），不准加「超過多少算異常」的門檻；要抓趨勢就寫成 Grafana 規則（`README.md` 第 9 節） |
| **進只有一個、出只有四個** | 進：Grafana 告警 Webhook。出：Grafana 註記、事故 API、修復請求（`src/outputs.py`；使用者決定照架構圖加後兩個，2026-11-26）、知識庫（結案的分析記下來給之後檢索；使用者決定加，2026-11-29，**目前只有佔位、不送出**；只有寫入，分析前去查知識庫沒有做，要做得先改「查資料只有一把 Grafana Editor Token」這條）。除此之外不對外做任何事：不重啟、不改設定、不起子行程。新增出口要使用者明確要求 |
| **自動修復只認規則上的標籤** | 跑哪個修復流程只由告警規則上的 `aiops_remediation` 標籤決定（人事先寫好的）。**LLM 的推論不准觸發、也不准選擇修復流程**；只對還在響的告警、還沒結案的事故送；同一張事故、同一條告警、同一個流程只送一次；預設關閉。這幾條不准放寬 |
| **沒有下游就佔位，不准假裝送了** | 出口沒設網址（或修復沒有 enabled）：不送，只把本來會送的內容記進 `deliveries` 表，註記上寫「佔位，沒有送出」。送出去的格式是這個專案自己定的，沒有跟真的系統對過之前，文件不准寫成已經整合 |
| **LLM 的結論不准看起來像定論** | 註記第 2 行固定標 `[LLM 推論]` 或 `[未經分析]`；依據等級由程式判、不准往上調；LLM 不准產生網址、不准觸發或選擇修復。細則見下面「LLM 結論的規則」 |
| **系統關係只准從看到的資料來** | 沒有手寫的 `edges`（使用者決定移除，2026-11-27）。關係只有六個來源（使用者決定從三個擴成六個，2026-12-18）：<br>• 存在 `observed_calls`（`src/graph.py`，標來源）：Trace 資料庫自己的 service graph（Tempo 的指標或 VictoriaTraces 的相依關係）、事故的呼叫鏈、錯誤日誌裡原樣提到的已知系統名稱、**存取日誌記錄的來源主機**（`access_log`：B 的存取日誌的 `client.address` 對到的主機只住著 A 一個系統，才算 A 呼叫 B；對到好幾個或對不到就不記，使用者決定，2026-12-18）<br>• 存在 `ontology_edges`（Ontology 快照）：**`hosted_on`**（同一筆日誌同時有服務名稱與主機名稱）、**`shared_key`**（兩個服務的日誌共用同一種業務鍵的值；方向不明）<br>不准從「常常一起告警」或時間接近去推關係，也不准跨主機比時間先後去判方向。**合併事故的條件不准放寬**：兩個系統都在告警，而且這段時間它們之間有失敗的呼叫（那一段自己失敗才算）或一方的錯誤日誌指名另一方；只是平常有呼叫路徑不併；**`hosted_on`、`shared_key`、`access_log` 永遠不拿來合併**（`grouping.failing_links` 只收這一輪即時看到的，不讀這三種）。關係不算直接證據：只靠它被點名的系統，依據等級是推測；`hosted_on`、`shared_key` 一律是推測 |
| **資料源的缺口不在程式裡補** | 沒日誌、欄位對不上、時間戳錯，照實寫進證據的補充說明與文件的「已知限制」。格式差異只能用 `config.yaml` 的欄位對照吸收，不准寫業務特判 |
| **設定只有一份 `config.yaml`** | 唯一的環境變數是 `AIOPS_CONFIG_FILE`。鍵名打錯、型別不對、必填沒填，啟動時直接報錯 |
| **機密不進 Git** | Token、密碼只放 `config.yaml`／`secrets.values.yaml`（已被 `.gitignore` 排除）；Helm 用 Secret 掛載 |
| **單副本** | 一個 aiops-lite 對一個 Grafana，只跑 1 個副本（單一工作執行緒，debounce 狀態在記憶體）。Ontology 快照是**另一個 K8s CronJob**（同一個映像檔、同一份 `config.yaml`，只用 Grafana Token 與資料庫），不准塞進服務的工作執行緒；兩邊共用資料庫，所以部署時只能用 PostgreSQL，SQLite 只限本機開發（使用者決定，2026-12-18） |
| **不動公司的 Grafana 本體** | 只在它的介面或 API 上設 Contact Point、通知路由、資料源、儀表板；不改映像檔。外掛只有一個例外：日誌用 VictoriaLogs 時，它的資料源外掛（`victoriametrics-logs-datasource`）要請 Grafana 管理員裝；用 Elasticsearch、Tempo 不用裝任何外掛 |


### LLM 結論的規則

以上都是使用者決定的設計，要改先問。

1. **版面**：第 2 行固定是 `根因分析｜[LLM 推論] …` 或 `根因分析｜[未經分析] …`；底下是一條因果鏈（由原因到現象，最多 4 步）與最多 2 個別的解釋。鏈的順序是模型說的因果順序，程式不重排。
2. **依據等級**（直接證據／間接證據／推測）：由程式照證據判（`evidence.evidence_grade`），模型不給分數；註記上不印，結構化的等級照判、照排別的解釋、存在事故上、送進事故 API（`grade`）。
   等級講的是指向那個系統的證據有多直接，不是機率，文件與畫面都不准寫成機率或加 %。只出現在告警與關係邊的系統、模型自己標成推測的，一律是推測（這兩個把關不准拿掉）；不准讓模型的說法把等級往上調。
3. **快速檢視連結**：註記上「快速檢視｜Logs｜Metrics｜Traces」的 Grafana Explore 連結一律由程式組（`grafana.explore_url`）；不准讓 LLM 產生網址，也不准為了它多打任何 API。
4. **根因的講法**：講問題為什麼會發生，不是每次都指一個源頭系統（兩端共同構成的問題不硬選一個）。系統關係與機台批號欄位是有就用，沒有不算缺、註記不提。
5. **證據狀況**：註記上只在日誌查了卻對不上、查詢失敗時用一行補充；不印手上有幾筆的計數、沒有呼叫鏈、指標查了沒有資料、沒接哪些來源。完整的證據概況照舊交給 LLM。
6. **點名要有憑據**：有告警、在關係邊或呼叫鏈裡，或名稱原樣出現在送給模型的證據文字裡（關係邊是加分的、不是白名單）。證據裡完全找不到的名稱：是鏈的第一步或結論提到它就整份不採用，其餘的只拿掉那一個；機台批號找不到一律整份不採用。
7. **LLM 不通時不硬猜**（連不上、格式不對、整份不採用）：第 2 行寫 `[未經分析]` 加原因與什麼時候再試，底下直接列程式收集到的證據（原文與筆數，最多 5 行）。這幾行沒有經過模型，不准標成 `[LLM 推論]`，也不准加排名或判斷的字眼。
8. **建議**：每一條原因後面的「→ 建議：…」是模型寫給值班人員看的文字，只有經過模型分析時才有。**程式不准照著它做任何事**，也不准拿它觸發或選擇修復流程；建議裡夾了證據裡找不到的識別碼，只清掉那一步的建議。

### Ontology 快照的規則

使用者決定，2026-12-18；要改先問。

1. **只記看到的結構，不存原始值**：`ontology_edges` 存邊的種類、兩端、`detail`（欄位名稱、值的長相如 `AA999A`、包含比例；`hosted_on` 另存那台主機的 IP，是基礎設施的位址、不是業務鍵，使用者同意，2026-12-18）、`first_seen`、`last_seen`、`runs_seen`、`runs_both_active`；`ontology_runs` 存每次排程的時間窗、每個服務抽了幾筆、哪些服務查失敗。業務鍵的原始值算完比例就丟，不落地。`calls`／`mentions` 類的邊照舊寫 `observed_calls`，不另存一份。
2. **存在 aiops-lite 自己的資料庫**：不寫 Elasticsearch 或任何外部儲存（寫入要另一個有寫入權的帳號，等於多一把 Token）。人看報告發現切錯（例如一個網址前綴混了兩個系統），回頭改收日誌那一層，**不准手改快照、不准加覆寫表**。
3. **兩種數字分開**：抽幾筆、看多長的時間窗是**成本上限**，放 `config.yaml`，涵蓋了多少照實寫進 `ontology_runs`；「多像才算」的**判斷門檻**照第 99 節第 3 把尺不准新增。`log_inventory` 判角色的比例（`ONE_SHOT_SHARE` 等）是既有的判斷門檻，標「未驗證泛化」，上線前要拿真的現場日誌跑報告、人工對過一輪。
4. **雜訊與過期靠事實淘汰，不刪資料**：只在一次排程看過的邊是「候選」，不同天的兩次排程都看到才算確立；一個服務在某次排程完全沒日誌就標「靜默」，它的邊凍結、不扣分；只在兩端都有日誌的排程才計分（`runs_seen / runs_both_active`）。事故當下照這個比例與 `last_seen` 排序，再用 `graph.prune` 的上限裁切，不加「低於多少就不用」的門檻。
5. **出事當下只查快照裡的鄰居**：快照決定要陪查哪些服務與主機，即時查詢只對它們發；`shared_key` 的業務鍵只拿到 `shared_key` 鄰居去反查，不全文掃所有服務。
6. **缺席分三種，不准混**：找到／下游這段時間有日誌但沒有這個鍵（缺席，附「平常的包含比例」，依據等級最多間接）／下游這段時間整個沒日誌（資料缺口，寫進 `notes`，不算證據）。要先確認下游同一段時間有別的日誌進來，才算缺席。
7. **沒有快照不擋事故**：快照不存在就寫進 `notes`，該輪照常跑，只是少了鄰居與基準；有快照時證據附上它是哪一次排程抽的，程式不判斷「太舊」。

---

## 2. 檔案與依賴方向

```
grouping、promql、times、ontology（不依賴任何模組；ontology 只用標準函式庫）
   ▲
report、db、grafana、outputs
   ▲
logs、traces、graph（用 grafana）
   ▲
evidence（套件：collect 收集證據，用 grafana；logprep、traceprep、grade 是純函式。日誌與 Trace 的來源是傳進來的物件，不知道後面是哪一種）
   ▲
rca（組 Prompt、呼叫 LLM、檢查回答；用 evidence，排版交給 report）
   ▲
config（讀設定；用到上面各模組的選項型別）
   ▲
main（一輪的流程：照設定建來源物件、學系統關係、叫 rca、寫註記、叫 outputs）
   ▲
server（HTTP 服務與排程；流程只呼叫 main 的那一輪，另外直接用 db 落地 Webhook、用 grafana 解析它）

snapshot（Ontology 快照的排程入口，跟 main 同一層：用 main 的 log_store 建日誌來源、叫 ontology 算、寫 db；server 與 main 都不 import 它）
tools/log_inventory.py（離線讀檔的入口：只 import src.ontology；src 不准 import tools）
tools/sandbox/（日誌沙盒：本機網頁，用 src 的 logs、snapshot、db 跑在上傳的檔案上；tests 可以 import 它的 logsql，src 不准）
```

| 檔案 | 職責 |
| :--- | :--- |
| `src/server.py` | 收 Webhook（Bearer 驗證、先落地再回 200）、debounce、單一工作執行緒、`/healthz` |
| `src/main.py` | 「一輪」的流程 |
| `src/config.py` | 讀 `config.yaml`（嚴格檢查）：`Settings`、一般設定的對照表 `FIELDS`（欄位、區段、鍵、型別、範圍）與 `from_dict` |
| `src/grafana.py` | 解析 Webhook、Explore 網址（`explore_url`，純函式）、對 Grafana 的 HTTP（重試、錯誤訊息；重試後還是不通丟 `GrafanaUnreachable`：要對同一個來源連發很多條查詢的地方看到它就停，不准每一條都再等一次逾時）、資料源代理的通道（`Channel`／`DatasourceProxy`：代理路徑的前綴只寫在這裡）、指標查詢、註記 |
| `src/logs.py` | 日誌來源的介面（`LogStore`）與兩種實作（VictoriaLogs、Elasticsearch）：同一組方法，回同一種形狀 |
| `src/traces.py` | Trace 來源的介面（`TraceStore`）與兩種實作（VictoriaTraces、Tempo）：同一組方法，回同一種形狀（Jaeger 的） |
| `src/graph.py` | 系統之間的關係。查詢與算術：讀 Tempo 的 service graph（含延遲邊列表：事故期間與事故前的請求量、失敗率、p95、平均）、從日誌找提到的系統（只提供事實，要不要合併由 `grouping.failing_links` 決定）、存取日誌的來源位址對回呼叫端（`access_calls`，純函式，快照排程用）；子圖裁切：`prune`（兩跳、排序、上限，純函式）。格式化給 LLM 在 `evidence.relation` |
| `src/times.py` | 時間的解析（RFC3339，小數秒到奈秒）與給 LLM、下游看的 UTC 格式（純函式）。要讀或寫這兩種時間就用它，不要各寫一份 |
| `src/promql.py` | 時間窗（事故期間與事故前的基線，全部共用同一個定義）、PromQL 組裝、捨入與倍數（純函式，不連線） |
| `src/grouping.py` | 收斂（純函式）：同實體合併、有連結的併成一張、併入進行中事故、結案；**哪些連結可以拿來合併的規則也在這裡**（`failing_links`） |
| `src/evidence/` | 證據。別的模組一律 `from src import evidence as gather`，用 `__init__.py` 匯出的名稱（區域變數常叫 evidence） |
| `src/evidence/collect.py` | 對來源發查詢、組成一包證據（日誌、呼叫鏈含訊息佇列的連結、指標走勢、系統關係）；找失敗的 Trace（`recent_error_traces`／`chain_of`，合併事故時也用）。撈不到寫進 `notes`，不擋整輪 |
| `src/evidence/logprep.py` | 日誌的前處理（純函式）：樣板、同類歸併、數字範圍、計數用的詞、識別碼計數 |
| `src/evidence/traceprep.py` | 呼叫鏈的前處理（純函式）：`summarize_trace`、`linked_spans`、`calls_in` |
| `src/evidence/grade.py` | 依據等級的判定（`evidence_grade`，純函式） |
| `src/rca.py` | 組 Prompt、呼叫 LLM、幻覺檢查（每一步的建議也檢查）。只產生結構化的結果，不排版 |
| `src/report.py` | 註記上每一行的寫法都在這裡（純函式）：因果鏈與別的解釋的寫法（每一條後面接它的建議）、等級的字樣、LLM 不通時的說明與證據列表、整份註記的組裝；證據概況（`overview`、`overview_text`、`overview_brief`：手上有什麼、缺什麼與原因）。事故上結構化的分析結果（`chain`、`failure_kind`、`facts`、`evidence_brief`）→ 文字只在 `notes()`；別的模組要用分析結果就讀結構化的欄位，**不准反過來拆註記的文字** |
| `src/outputs.py` | 註記以外的三個出口：事故 API、修復請求、知識庫（含佔位、不重送、重試；知識庫目前只有佔位） |
| `src/db.py` | SQLAlchemy Core（SQLite／PostgreSQL），啟動自動建表與補欄位 |
| `src/ontology.py` | Ontology 的純函式核心（從 `tools/log_inventory.py` 搬來）：剖析日誌行、判欄位角色、算欄位之間的包含比例、算 `hosted_on`／`shared_key` 邊與計分。不連線、不讀設定 |
| `src/snapshot.py` | Ontology 快照的排程入口（K8s CronJob 跑 `python -m src.snapshot`）：經 `LogStore.services`／`LogStore.sample` 抽原文 → 候選鍵用 `LogStore.count_values` 到別的系統精確反查（同名欄位比值、其餘比訊息文字）→ 寫 `ontology_edges`／`ontology_runs`；另外讀一次最近一天的 service graph 寫 `observed_calls`（`source=service_graph`）。查失敗的服務記進 `ontology_runs`，不讓整次失敗 |
| `tools/log_inventory.py` | 現場人工探勘用的讀檔入口（報告不含原始值），核心用 `src.ontology` |
| `tools/sandbox/` | 日誌沙盒（`python -m tools.sandbox [--llm config.yaml]`）：上傳檔案 → 剖析成 VictoriaLogs 的資料列（`load.py`）→ 正式的 `VictoriaLogs` 類別經 `httpx.MockTransport` 問 `logsql.py`。頁籤一照資料的日期每天跑 `snapshot.run`；頁籤二照正式那一輪的順序叫 `main.observe` → `grouping.converge` → `main.evidence_for` → `main._analyze`，註記只用 `report.render` 排給人看（`core.py`）。只回日誌查詢、其他請求一律 400；LLM 只在給了 `--llm`、畫面上勾了才問；只綁 127.0.0.1、檢查 Host／Origin；資料庫是暫存的 SQLite。**判斷邏輯不准寫在這裡**：要改結果就改 `src/`，沙盒只負責剖析檔案與畫結果；`main.py` 那一輪的步驟改了，沙盒要跟著改（`tests/test_sandbox.py` 會壞） |

依賴方向不准反過來（例如 `grouping` import `grafana`）。目前沒有自動檢查，靠 code review。

---

## 3. 新東西放哪裡

 * **要調門檻、時間、欄位名稱、標籤名稱？** 不寫程式：改 `config.yaml`（Helm 是 `values.yaml` 或 `extraConfig`）。可調項目見 `config.example.yaml`，內部常數見 `README.md` 第 10 節。
 * **要讓某個系統的告警進來？** 不寫程式：在公司 Grafana 的規則貼標籤、設通知路由（`README.md` 第 9、11 節）。
 * **要讓指標走勢成為 RCA 證據？** 不寫程式：`config.yaml` 的 `metrics.queries` 加一條查詢。全部的輸入與最理想的狀態見 `README.md` 第 9 節。
 * **要改提示詞、或改證據交給 LLM 之前的處理？** 先照 `README.md` 第 12 節跑評估量出現況，改完再跑，數字記進那一節的表。合併的門檻是**防大崩壞**（使用者決定，2026-11-29，取代原本「留出只要變差就不合併」）：只有明顯退步才擋——開發用或留出的整體答對次數掉超過 10%，或改前穩定（5/5）的案例改後錯 2 次以上；掉 1～2 次在模型的正常浮動內，不擋，照實記進表、寫明是哪個案例。改動沒有動到提示詞與證據的內容時，這種小幅浮動不用加跑來證明。不准為了讓留出的案例過關去調程式。前處理只能歸類與計數，不准貼「暴增」「雜訊」這類要門檻的標籤。
 * **要讓日誌成為 RCA 證據？** 不寫程式：照 `README.md` 第 9 節的統一欄位規範送進 VictoriaLogs 或 Elasticsearch，範例在 `deploy/fluent-bit/`。
 * **要加新的設定項？** `src/config.py` 的 `Settings` 加欄位、`FIELDS` 加一列（型別與範圍）；清單或彼此有關的檢查才寫進 `from_dict`，同步更新 `config.example.yaml`、`README.md` 第 10 節、Helm `values.yaml`。
 * **要算時間窗或組 PromQL？** 用 `src/promql.py`（`Window`、`increase`／`quantile`／`mean`、`round4`、`ratio`），不要在各模組各寫一份。
 * **要加新的證據來源？** 對 Grafana 的呼叫寫在 `src/grafana.py`，收集寫在 `src/evidence/collect.py`、純粹的整理寫在 `logprep.py`／`traceprep.py`；撈不到要寫進 `evidence["notes"]`，不准讓整輪失敗。
 * **要讓 Ontology 多認一種結構（新的邊種類）？** 先問使用者：每多一種邊就是多一種關係來源，要改第 1 節「系統關係只准從看到的資料來」。認可後判斷寫在 `src/ontology.py`（純函式）、抽資料寫在 `src/snapshot.py`；新的邊預設是推測、不准進 `grouping.failing_links`。
 * **快照切錯了（服務切錯、鍵配錯）？** 不改快照、不加覆寫表：回頭改收日誌那一層（`deploy/fluent-bit/` 或各系統的欄位），或改 `src/ontology.py` 的通用規則讓同類情況一起變好。
 * **要支援另一種日誌或 Trace 的資料庫？** 在 `src/logs.py`／`src/traces.py` 加一個照 `LogStore`／`TraceStore` 的類別，回傳的形狀跟現有的一樣，`main.py` 的 `log_store`／`trace_store` 加一個選項。
   請求一律經通道（`self.channel.request(...)`，預設 `DatasourceProxy`），來源類別裡不准自己拼 `/api/datasources/proxy/...`。要直連資料來源的通道等於多一把 Token，要使用者先改第 1 節的界線。
   `src/evidence/`、`rca.py` 不准出現任何一種資料庫的名字或查詢語法。要有「同一批資料、兩種來源、整包證據一樣」的測試（`tests/test_backends.py`），樣本要從真的元件錄。
 * **要改送給下游的內容？** `src/outputs.py` 的 `incident_payload`／`remediation_payloads`／`rag_payload`；改了要換 `schema` 的版本號。跟真的下游對過之前，照實寫「格式自訂、未對接」。
 * **要加資料庫欄位？** `src/db.py`（啟動時會自動補欄位，不用另外寫遷移）。
 * **要改儀表板？** `dashboards/*.json`，在公司 Grafana 匯入。

---

## 4. 送出修改前的驗證

```bash
python -m pytest tests -q                                             # SQLite
TEST_DATABASE_URL=postgresql+psycopg://… python -m pytest tests -q    # PostgreSQL 再跑一遍
helm lint deploy/helm/aiops-lite                                      # 有動 chart 的時候
python -m eval.run --set tuning && python -m eval.run --set heldout   # 有動提示詞或證據前處理的時候：改之前、改之後各跑一次
python -m src.snapshot                                                # 有動 Ontology 的時候：對真的 Grafana 跑一次，回報抽了幾筆、幾條邊、哪些服務查失敗
```

測試用的 Grafana、VictoriaLogs、VictoriaTraces、Elasticsearch、Tempo 回應是實際錄下來的（`tests/fixtures/grafana13/`），不要手寫假的回應格式去取代。
假的 Grafana 用 `tools/sandbox/logsql.py`（只懂 `src/grafana.py` 會送的那幾種 LogsQL）照查詢條件篩資料；改了查詢的寫法，要對真的元件重跑 `record_victoria.py`，
並讓 `tests/test_grafana.py` 的「假的跟真的答案一樣」那兩個測試通過，不准只改 `tools/sandbox/logsql.py` 去迎合。

---

## 5. 發版與 Release Note

每次打 tag 後，馬上更新 `RELEASE_NOTES.md`：在最上面加一節（版本、日期），只寫這個 tag 與上一個 tag 之間動了什麼，文字精簡扼要。

 * **內容**：做什麼／動了哪些部分（用表格或條列）、升級注意（設定鍵、資料庫、不相容的地方）、驗證狀態、已知限制或未對接的項目。
 * **驗證狀態**照 §100：實測過的與沒測的分開寫，沒跑的就寫沒跑。
 * **一起對**：`deploy/helm/aiops-lite/Chart.yaml` 的 `version`／`appVersion` 與映像檔 tag 有沒有跟著版本；README 第 13 節的測試數。
 * 還沒打 tag 的內容不寫成已發版；舊的版本說明不改寫。

---

## 99. 開發行為與驗收鐵律

1. **不准拿環境或安全問題當不驗證的藉口**：開發與驗證用 `.gitignore` 排除的 `config.yaml`。缺資料或連線時，主動給最精簡的一行指令，不要求使用者走繁複流程。
2. **真實元件優先於單元測試**：「測試全過」不等於完成。動到查詢、Webhook、註記、LLM 的改動，要對真的 Grafana、設定會用到的那種日誌與 Trace 資料庫（動到共用的部分就兩種都要）、LLM 跑過；回報時貼實際的結果（撈到幾筆、漏掉什麼、誤撈什麼、LLM 的回應），不准只報「通過 N 個測試」。
3. **先拿到結果，周邊清理後置**：使用者要求跑驗證時，不主動轉去重構周邊。
4. **提案前先過五把尺**（使用者決定，2026-12-02）：調整現有功能、修現場問題時，提出改動前與改完後各量一次，中任何一條就是過度設計，換成更小的做法再提。
   回報時要寫出量的結果，不准只寫「已檢查」。
   1. **為了 1 個特例改了整個規則嗎？** 不准為某個案例、某個系統寫專屬的分支；要用一句通用的邏輯或一條提示詞原則涵蓋，類似的情況也要一起變好。
   2. **要別人配合改東西嗎？** 程式的設計不准靠別人維護對照表、白名單或自訂標籤才能動；能消化在 aiops-lite 內部（提示詞、現有設定）的就不往外推。
      這一條管的是程式設計，不是資料品質：系統名稱三邊一致、錯誤訊息寫出原因、測試規則不貼納管標籤，這些只能靠各系統，程式不替他們補（第 1 節「資料源的缺口不在程式裡補」），照實列成對方要做的事。
   3. **多了一個要人去調的魔術數字嗎？** 不加猜測性的門檻（幾分鐘、相似度多少）；靠看得到的事實（有沒有呼叫關係、事故前後的次數）。
   4. **程式變複雜了，效果卻沒變好嗎？** 不為「以後可能會有」先建抽象、工廠或設定欄位。改前改後跑評估：分數掉了就擋。
      分數沒變時（評估只量根因的系統有沒有在鏈裡，量不到註記好不好讀），要拿得出現場看得到的差別，拿不出來就不合併；
      分數沒掉也不代表沒事，有懷疑的案例要另外多問幾次（2026-12-02 的 h07：整套還在門檻內，多問 10 次才看出 8/10 掉到 3/10）。
   5. **半夜值班的人看得出差別嗎？** 每個改動都要對得上一個現場的痛點（少一句讓人誤會的話、多一段能直接拿去查的錯誤原文、少一張被測試告警弄髒的事故）；對不上的不做。
   不在這五把尺的範圍內、不准以「過度設計」為由拿掉的既定設計（使用者決定保留，為接下來的對接預留）：知識庫出口的佔位（`outputs.rag`）、
   資料來源的通道與介面（`grafana.Channel`／`DatasourceProxy`、`LogStore`／`TraceStore`）。

---

## 100. 測試誠實性

1. **不准改既有測試的數值或斷言去迎合程式**。行為真的變了要改斷言時，在 commit 訊息寫明原因與語意變更。
2. **程式不准知道自己在被測試**：不准有 `if is_test`、`if "mock" in …` 這類分支。隔離只能靠注入（`transport`、`run_round`、`db_url`）。
3. **狀態不准跨輪殘留**：這是常駐服務。新增旗標、快取、計數器時，要說明它在跨輪執行時怎麼重置；不准用模組層級或類別層級的可變狀態，也不准依賴重啟來重置。要跨重啟保留的（例如 LLM 退避次數）存資料庫。
4. **死區照實寫**：某種資料撈不到、某種情況判不出來，寫進文件的「已知限制」或測試的 docstring，不准換測試資料粉飾。
5. **不准用客製化補丁讓測試過關**：不准針對特定服務名、資料長度、場景寫分支或字面值比較。新增或調整門檻與常數時，寫明來源、驗證的資料、有沒有留出驗證；沒有就寫「未驗證泛化」。
6. **沒驗證的就說沒驗證**：文件的「驗證狀態」要分開寫實測過的與沒測過的；假資料跑出來的結果不准寫成產線結果。
